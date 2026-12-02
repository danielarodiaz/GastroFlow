from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from gastroflow.domain.enums import EstadoPedido, ReglaPrecioCombo, TipoPromocion, UnidadVenta
from gastroflow.domain.errors import ValidationError
from gastroflow.domain.order_state import assert_valid_order_transition
from gastroflow.models import Categoria, ComboRegla, Producto, ProductoCategoria, Promocion, PromocionProducto
from gastroflow.models import PromocionCategoria, PromocionItem
from gastroflow.models import ProductoPresentacion, PresentacionCategoria, ReglaPrecioPresentacion
from gastroflow.services.orders import EVENTS_CONTEXT_CODE, OrderItemInput, OrderService, normalize_phone


def _session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE categoria (
                    id INTEGER PRIMARY KEY,
                    codigo VARCHAR(50) NOT NULL UNIQUE,
                    nombre VARCHAR(120) NOT NULL,
                    descripcion_publica VARCHAR,
                    foto_url VARCHAR(500),
                    orden INTEGER NOT NULL,
                    visible_cliente BOOLEAN NOT NULL,
                    es_automatica BOOLEAN NOT NULL,
                    cantidad_minima_total INTEGER,
                    prioridad INTEGER NOT NULL,
                    acumulable BOOLEAN NOT NULL,
                    activa BOOLEAN NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE producto (
                    id INTEGER PRIMARY KEY,
                    codigo VARCHAR(50) NOT NULL UNIQUE,
                    nombre VARCHAR(140) NOT NULL,
                    descripcion VARCHAR,
                    fotos JSON,
                    unidad_venta VARCHAR(20) NOT NULL,
                    activo BOOLEAN NOT NULL
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE producto_categoria (
                    id INTEGER PRIMARY KEY,
                    producto_id INTEGER NOT NULL,
                    categoria_id INTEGER NOT NULL,
                    precio NUMERIC(12, 2) NOT NULL,
                    descripcion_publica VARCHAR,
                    foto_url VARCHAR(500),
                    visible BOOLEAN NOT NULL,
                    permite_pedido_especial BOOLEAN NOT NULL DEFAULT 0,
                    orden INTEGER NOT NULL,
                    destacado BOOLEAN NOT NULL,
                    activo BOOLEAN NOT NULL,
                    UNIQUE(producto_id, categoria_id)
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE combo_regla (
                    id INTEGER PRIMARY KEY,
                    producto_a_id INTEGER NOT NULL,
                    producto_b_id INTEGER NOT NULL,
                    requiere_confirmacion BOOLEAN NOT NULL,
                    regla_precio VARCHAR(20) NOT NULL,
                    precio_fijo_combo NUMERIC(12, 2)
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE promocion (
                    id INTEGER PRIMARY KEY,
                    codigo VARCHAR(80) NOT NULL UNIQUE,
                    nombre VARCHAR(140) NOT NULL,
                    tipo VARCHAR(40) NOT NULL,
                    cantidad_minima INTEGER NOT NULL,
                    precio_unitario_promocional NUMERIC(12, 2) NOT NULL,
                    precio_total_promocional NUMERIC(12, 2),
                    activa BOOLEAN NOT NULL,
                    vigencia_desde DATETIME,
                    vigencia_hasta DATETIME
                )
                """
            )
        )
        connection.execute(
            text(
                """
                CREATE TABLE promocion_producto (
                    id INTEGER PRIMARY KEY,
                    promocion_id INTEGER NOT NULL,
                    producto_id INTEGER NOT NULL,
                    UNIQUE(promocion_id, producto_id)
                )
                """
            )
        )
    PromocionCategoria.__table__.create(engine)
    PromocionItem.__table__.create(engine)
    return Session(engine)


def _catalog(session: Session) -> dict[str, int]:
    lista_horno = Categoria(codigo="LISTA_HORNO", nombre="Lista para hornear")
    lista_comer = Categoria(codigo="LISTA_COMER", nombre="Lista para comer")
    eventos = Categoria(
        codigo="EVENTOS",
        nombre="Eventos",
        cantidad_minima_total=10,
    )
    mayorista = Categoria(
        codigo="MAYORISTA",
        nombre="Mayorista",
        visible_cliente=False,
        es_automatica=True,
        cantidad_minima_total=10,
        prioridad=100,
    )
    muzza = Producto(codigo="PROD-MUZZA", nombre="Muzzarella", unidad_venta=UnidadVenta.PIEZA)
    especial = Producto(codigo="PROD-ESP", nombre="Especial", unidad_venta=UnidadVenta.PIEZA)
    prepizza = Producto(codigo="PROD-PREPIZZA", nombre="Prepizza", unidad_venta=UnidadVenta.UNIDAD)
    session.add_all([lista_horno, lista_comer, eventos, mayorista, muzza, especial, prepizza])
    session.flush()
    for product, standard, event, wholesale in (
        (muzza, "5500.00", "5200.00", "4500.00"),
        (especial, "7000.00", "6600.00", "6000.00"),
    ):
        session.add_all(
            [
                ProductoCategoria(
                    producto_id=product.id or 0,
                    categoria_id=lista_horno.id or 0,
                    precio=Decimal(standard),
                ),
                ProductoCategoria(
                    producto_id=product.id or 0,
                    categoria_id=eventos.id or 0,
                    precio=Decimal(event),
                ),
                ProductoCategoria(
                    producto_id=product.id or 0,
                    categoria_id=mayorista.id or 0,
                    precio=Decimal(wholesale),
                ),
            ]
        )
    session.add(
        ProductoCategoria(
            producto_id=prepizza.id or 0,
            categoria_id=lista_comer.id or 0,
            precio=Decimal("1300.00"),
        )
    )
    session.add(
        ComboRegla(
            producto_a_id=muzza.id or 0,
            producto_b_id=especial.id or 0,
            requiere_confirmacion=False,
            regla_precio=ReglaPrecioCombo.PROMEDIO,
        )
    )
    session.commit()
    return {
        "lista_horno": lista_horno.id or 0,
        "lista_comer": lista_comer.id or 0,
        "eventos": eventos.id or 0,
        "mayorista": mayorista.id or 0,
        "muzza": muzza.id or 0,
        "especial": especial.id or 0,
        "prepizza": prepizza.id or 0,
    }


def test_order_transition_allows_expected_path() -> None:
    assert_valid_order_transition(EstadoPedido.PEDIDO, EstadoPedido.EN_PROCESO)
    assert_valid_order_transition(EstadoPedido.EN_PROCESO, EstadoPedido.ENTREGADO)


def test_order_transition_rejects_terminal_regression() -> None:
    with pytest.raises(ValidationError):
        assert_valid_order_transition(EstadoPedido.ENTREGADO, EstadoPedido.EN_PROCESO)


def test_prepizza_presentations_use_packages_for_pricing_and_units_for_production() -> None:
    with _session() as session:
        ids = _catalog(session)
        engine = session.get_bind()
        ProductoPresentacion.__table__.create(engine)
        PresentacionCategoria.__table__.create(engine)
        ReglaPrecioPresentacion.__table__.create(engine)
        pack = ProductoPresentacion(
            producto_id=ids["prepizza"], codigo="PACK_3", nombre="Paquete x3",
            unidades_fisicas=3,
        )
        session.add(pack)
        session.flush()
        session.add(PresentacionCategoria(
            presentacion_id=pack.id or 0, categoria_id=ids["lista_comer"],
            precio=Decimal("3500.00"), cantidad_minima_seleccion=1,
        ))
        session.add(ReglaPrecioPresentacion(
            codigo="MAYORISTA_PREPIZZA_PACK_3", nombre="Precio mayorista",
            presentacion_id=pack.id or 0, categoria_id=ids["lista_comer"],
            cantidad_minima=5, precio_presentacion=Decimal("2500.00"),
        ))
        session.commit()

        regular = OrderService(session)._price_items([
            OrderItemInput(ids["prepizza"], 0, contexto_origen="LISTA_COMER",
                           presentacion_id=pack.id, cantidad_presentaciones=4)
        ])
        wholesale = OrderService(session)._price_items([
            OrderItemInput(ids["prepizza"], 0, contexto_origen="LISTA_COMER",
                           presentacion_id=pack.id, cantidad_presentaciones=5)
        ])

        assert regular[0].item.cantidad == 12
        assert regular[0].subtotal == Decimal("14000.00")
        assert wholesale[0].item.cantidad == 15
        assert wholesale[0].subtotal == Decimal("12500.00")
        assert wholesale[0].promocion_nombre == "Precio mayorista"


def test_event_prepizza_pack_starts_at_five_and_costs_3000_per_pack() -> None:
    with _session() as session:
        ids = _catalog(session)
        engine = session.get_bind()
        ProductoPresentacion.__table__.create(engine)
        PresentacionCategoria.__table__.create(engine)
        ReglaPrecioPresentacion.__table__.create(engine)
        session.add(ProductoCategoria(
            producto_id=ids["prepizza"], categoria_id=ids["eventos"], precio=Decimal("3000.00"),
        ))
        pack = ProductoPresentacion(
            producto_id=ids["prepizza"], codigo="PACK_3", nombre="Paquete x3",
            unidades_fisicas=3,
        )
        session.add(pack)
        session.flush()
        session.add(PresentacionCategoria(
            presentacion_id=pack.id or 0, categoria_id=ids["eventos"],
            precio=Decimal("3000.00"), cantidad_minima_seleccion=5,
        ))
        session.commit()

        with pytest.raises(ValidationError, match="cantidad mínima.*5"):
            OrderService(session)._price_items([
                OrderItemInput(ids["prepizza"], 0, contexto_origen="EVENTOS",
                               presentacion_id=pack.id, cantidad_presentaciones=4)
            ])
        priced = OrderService(session)._price_items([
            OrderItemInput(ids["prepizza"], 0, contexto_origen="EVENTOS",
                           presentacion_id=pack.id, cantidad_presentaciones=5)
        ])

        assert priced[0].item.cantidad == 15
        assert priced[0].subtotal == Decimal("15000.00")


def test_combo_price_uses_average_rule() -> None:
    combo = ComboRegla(
        producto_a_id=1,
        producto_b_id=2,
        requiere_confirmacion=False,
        regla_precio=ReglaPrecioCombo.PROMEDIO,
    )

    price = OrderService(session=None)._combo_price(  # type: ignore[arg-type]
        combo,
        Decimal("5500.00"),
        Decimal("7000.00"),
    )

    assert price == Decimal("6250.00")


def test_normalize_phone_uses_argentine_national_format() -> None:
    assert normalize_phone(" +54 9 381 555-1234 ") == "3815551234"
    assert normalize_phone("0054 381 555-1234") == "3815551234"
    assert normalize_phone("0381 555-1234") == "3815551234"
    assert normalize_phone("381 15 555-1234") == "3815551234"


@pytest.mark.parametrize("phone", ["", "381543860", "123", "+54 381 12"])
def test_normalize_phone_rejects_incomplete_numbers(phone: str) -> None:
    with pytest.raises(ValidationError, match="10 dígitos"):
        normalize_phone(phone)


def test_standard_order_with_10_units_uses_automatic_wholesale_price() -> None:
    with _session() as session:
        ids = _catalog(session)

        priced_items = OrderService(session)._price_items(
            [OrderItemInput(producto_id=ids["muzza"], cantidad=10)]
        )

        assert priced_items[0].categoria_venta_id == ids["mayorista"]
        assert priced_items[0].categoria_venta_codigo == "MAYORISTA"
        assert priced_items[0].precio_unitario == Decimal("4500.00")
        assert priced_items[0].subtotal == Decimal("45000.00")


def test_events_order_with_12_units_keeps_events_price() -> None:
    with _session() as session:
        ids = _catalog(session)

        priced_items = OrderService(session)._price_items(
            [OrderItemInput(producto_id=ids["muzza"], cantidad=12)],
            contexto_origen=EVENTS_CONTEXT_CODE,
        )

        assert priced_items[0].categoria_venta_id == ids["eventos"]
        assert priced_items[0].precio_unitario == Decimal("5200.00")


def test_events_order_below_minimum_is_rejected() -> None:
    with _session() as session:
        ids = _catalog(session)

        with pytest.raises(ValidationError, match="La cantidad minima de compra para Eventos debe ser de 10 unidades"):
            OrderService(session)._price_items(
                [OrderItemInput(producto_id=ids["muzza"], cantidad=9)],
                contexto_origen=EVENTS_CONTEXT_CODE,
            )


@pytest.mark.parametrize("event_units", [1, 9, 10, 11])
def test_events_minimum_counts_only_events_and_preview_remains_available(event_units):
    with _session() as session:
        ids = _catalog(session)
        events = session.get(Categoria, ids["eventos"])
        events.cantidad_minima_total = None  # The business minimum also applies without configuration.
        session.commit()
        items = [
            OrderItemInput(producto_id=ids["muzza"], cantidad=event_units - 1 or 1, contexto_origen="EVENTOS"),
            OrderItemInput(producto_id=ids["especial"], cantidad=1, contexto_origen="EVENTOS"),
            OrderItemInput(producto_id=ids["muzza"], cantidad=10, contexto_origen="LISTA_HORNO"),
            OrderItemInput(producto_id=ids["prepizza"], cantidad=12, contexto_origen="LISTA_COMER"),
        ]
        if event_units == 1:
            items.pop(1)
        service = OrderService(session)
        preview = service._price_items(items, enforce_event_minimum=False)
        assert preview[0].categoria_venta_codigo == "EVENTOS"
        assert preview[0].precio_unitario == Decimal("5200.00")
        assert preview[-2].categoria_venta_codigo == "MAYORISTA"
        assert preview[-1].categoria_venta_codigo == "LISTA_COMER"
        if event_units < 10:
            with pytest.raises(ValidationError, match="La cantidad minima de compra para Eventos debe ser de 10 unidades"):
                service._price_items(items)
        else:
            assert service._price_items(items) == preview


def test_public_cart_wholesale_label_tracks_actual_pricing_and_removal(monkeypatch):
    import asyncio
    from urllib.parse import unquote

    from gastroflow.states import public_order_state
    from gastroflow.states.public_order_state import PublicOrderState

    with _session() as session:
        ids = _catalog(session)
        monkeypatch.setattr(public_order_state, "_price_public_cart", lambda items: OrderService(session)._price_items(
            items, enforce_event_minimum=False,
        ))
        state = PublicOrderState(_reflex_internal_init=True)
        state.cart = [
            {"producto_id": ids["muzza"], "nombre": "Muzzarella", "cantidad": 2, "precio": "5500",
             "categoria": "Lista para hornear", "categoria_codigo": "LISTA_HORNO"},
            {"producto_id": ids["especial"], "nombre": "Especial", "cantidad": 10, "precio": "7000",
             "categoria": "Lista para hornear", "categoria_codigo": "LISTA_HORNO"},
            {"producto_id": ids["prepizza"], "nombre": "Prepizza", "cantidad": 12, "precio": "1300",
             "categoria": "Lista para comer", "categoria_codigo": "LISTA_COMER"},
            {"producto_id": ids["muzza"], "nombre": "Muzzarella", "cantidad": 1, "precio": "5200",
             "categoria": "Eventos", "categoria_codigo": "EVENTOS"},
        ]

        async def run():
            await state._refresh_cart_total()
            assert not state.technical_error
            assert [item["categoria_display"] for item in state.cart] == [
                "Lista para hornear / Mayorista", "Lista para hornear / Mayorista", "Lista para comer", "Eventos",
            ]
            assert [item["categoria_codigo"] for item in state.cart] == [
                "LISTA_HORNO", "LISTA_HORNO", "LISTA_COMER", "EVENTOS",
            ]
            assert state.cart[0]["subtotal_display"] == "9000,00"
            assert "LISTA PARA HORNEAR / MAYORISTA" in unquote(state._build_whatsapp_url("PED-1", Decimal("1")))
            _ = [event async for event in state.remove_cart_item(ids["especial"], "LISTA_HORNO")]
            assert state.cart[0]["categoria_display"] == "Lista para hornear"
            assert state.cart[0]["subtotal_display"] == "11000,00"
            assert "MAYORISTA" not in unquote(state._build_whatsapp_url("PED-1", Decimal("1")))

        asyncio.run(run())


def test_combos_count_as_one_unit_each_for_wholesale_threshold() -> None:
    with _session() as session:
        ids = _catalog(session)

        priced_items = OrderService(session)._price_items(
            [
                OrderItemInput(
                    producto_id=ids["muzza"],
                    producto_combo_id=ids["especial"],
                    cantidad=10,
                )
            ]
        )

        assert priced_items[0].categoria_venta_id == ids["mayorista"]
        assert priced_items[0].precio_unitario == Decimal("5250.00")


def test_package_promotion_keeps_exact_total() -> None:
    with _session() as session:
        ids = _catalog(session)
        promo = Promocion(
            codigo="PROMO_PREPIZZA_3",
            nombre="3 PREPIZZAS",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=3,
            precio_unitario_promocional=Decimal("1166.67"),
            precio_total_promocional=Decimal("3500.00"),
        )
        session.add(promo)
        session.flush()
        session.add(PromocionProducto(promocion_id=promo.id or 0, producto_id=ids["muzza"]))
        session.add(PromocionCategoria(promocion_id=promo.id, categoria_id=ids["lista_horno"]))
        session.commit()

        priced_items = OrderService(session)._price_items(
            [OrderItemInput(producto_id=ids["muzza"], cantidad=3)]
        )

        assert priced_items[0].precio_unitario == Decimal("1166.67")
        assert priced_items[0].subtotal == Decimal("3500.00")


@pytest.mark.parametrize("pair", ["especial_calabresa", "napolitana_fugazzetta"])
@pytest.mark.parametrize(
    "first_quantity,second_quantity,expected_total",
    [
        (1, 0, "9000.00"),
        (0, 1, "9000.00"),
        (2, 0, "15000.00"),
        (0, 2, "15000.00"),
        (1, 1, "15000.00"),
        (2, 1, "24000.00"),
        (1, 2, "24000.00"),
        (2, 2, "30000.00"),
        (3, 2, "39000.00"),
    ],
)
def test_quantity_promotion_pools_eligible_flavors_in_same_category(
    pair: str,
    first_quantity: int,
    second_quantity: int,
    expected_total: str,
) -> None:
    with _session() as session:
        ids = _catalog(session)

        def add_oven_product(code: str, name: str) -> int:
            product = Producto(codigo=code, nombre=name, unidad_venta=UnidadVenta.PIEZA)
            session.add(product)
            session.flush()
            session.add(ProductoCategoria(
                producto_id=product.id or 0,
                categoria_id=ids["lista_horno"],
                precio=Decimal("9000.00"),
            ))
            return product.id or 0

        if pair == "especial_calabresa":
            first_id = ids["especial"]
            special_price = session.exec(select(ProductoCategoria).where(
                ProductoCategoria.producto_id == first_id,
                ProductoCategoria.categoria_id == ids["lista_horno"],
            )).one()
            special_price.precio = Decimal("9000.00")
            session.add(special_price)
            second_id = add_oven_product("PROD-CALABRESA", "Calabresa")
        else:
            first_id = add_oven_product("PROD-NAPOLITANA", "Napolitana")
            second_id = add_oven_product("PROD-FUGAZZETTA", "Fugazzetta")

        promo = Promocion(
            codigo=f"PROMO_{pair.upper()}_2",
            nombre=f"Promo flexible {pair}",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=2,
            precio_unitario_promocional=Decimal("7500.00"),
        )
        session.add(promo)
        session.flush()
        session.add_all([
            PromocionProducto(promocion_id=promo.id or 0, producto_id=first_id),
            PromocionProducto(promocion_id=promo.id or 0, producto_id=second_id),
            PromocionCategoria(promocion_id=promo.id or 0, categoria_id=ids["lista_horno"]),
        ])
        session.commit()

        requested = []
        if first_quantity:
            requested.append(OrderItemInput(first_id, first_quantity, contexto_origen="LISTA_HORNO"))
        if second_quantity:
            requested.append(OrderItemInput(second_id, second_quantity, contexto_origen="LISTA_HORNO"))
        priced = OrderService(session)._price_items(requested)

        assert sum(line.subtotal for line in priced) == Decimal(expected_total)
        if first_quantity + second_quantity >= 2:
            assert any(line.promocion_nombre == promo.nombre for line in priced)
        else:
            assert not any(line.promocion_nombre for line in priced)


def test_flexible_promotion_uses_leftovers_that_maximize_customer_saving() -> None:
    with _session() as session:
        ids = _catalog(session)
        promo = Promocion(
            codigo="PROMO_FLEXIBLE_MEJOR_AHORRO",
            nombre="Promo flexible",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=2,
            precio_unitario_promocional=Decimal("5000.00"),
        )
        session.add(promo)
        session.flush()
        session.add_all([
            PromocionProducto(promocion_id=promo.id or 0, producto_id=ids["muzza"]),
            PromocionProducto(promocion_id=promo.id or 0, producto_id=ids["especial"]),
            PromocionCategoria(promocion_id=promo.id or 0, categoria_id=ids["lista_horno"]),
        ])
        session.commit()

        priced = OrderService(session)._price_items([
            OrderItemInput(ids["muzza"], 1, contexto_origen="LISTA_HORNO"),
            OrderItemInput(ids["especial"], 2, contexto_origen="LISTA_HORNO"),
        ])

        assert [line.subtotal for line in priced] == [Decimal("5500.00"), Decimal("10000.00")]
        assert not priced[0].promocion_nombre
        assert priced[1].promocion_nombre == promo.nombre


def test_fugazzetta_and_napolitana_special_orders_receive_flexible_promotion() -> None:
    with _session() as session:
        ids = _catalog(session)

        def add_special(code: str, name: str, price: str) -> int:
            product = Producto(codigo=code, nombre=name, unidad_venta=UnidadVenta.PIEZA)
            session.add(product)
            session.flush()
            session.add(ProductoCategoria(
                producto_id=product.id or 0,
                categoria_id=ids["lista_horno"],
                precio=Decimal(price),
                visible=False,
                permite_pedido_especial=True,
            ))
            return product.id or 0

        fugazzetta_id = add_special("PROD-FUGA-ESPECIAL", "Fugazzetta", "7500.00")
        napolitana_id = add_special("PROD-NAPO-ESPECIAL", "Napolitana", "8000.00")
        promo = Promocion(
            codigo="PROMO_FUGA_NAPO_HORNO_2",
            nombre="FUGAZZETTA Y NAPOLITANA X2",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=2,
            precio_unitario_promocional=Decimal("7000.00"),
        )
        session.add(promo)
        session.flush()
        session.add_all([
            PromocionProducto(promocion_id=promo.id or 0, producto_id=fugazzetta_id),
            PromocionProducto(promocion_id=promo.id or 0, producto_id=napolitana_id),
            PromocionCategoria(promocion_id=promo.id or 0, categoria_id=ids["lista_horno"]),
        ])
        session.commit()

        priced = OrderService(session)._price_items([
            OrderItemInput(fugazzetta_id, 1, contexto_origen="LISTA_HORNO"),
            OrderItemInput(napolitana_id, 1, contexto_origen="LISTA_HORNO"),
        ])

        assert [line.subtotal for line in priced] == [Decimal("7000.00"), Decimal("7000.00")]
        assert all(line.promocion_nombre == promo.nombre for line in priced)
        assert all(line.es_especial and line.requiere_confirmacion for line in priced)


@pytest.mark.parametrize("quantity", range(1, 10))
@pytest.mark.parametrize(
    "minimum,base_price,promo_unit,package_total,context",
    [
        (2, "6500", "6000", None, "LISTA_HORNO"),
        (3, "1300", "1166.67", "3500", "LISTA_COMER"),
        (3, "1300", "1200", None, "LISTA_COMER"),
    ],
)
def test_promotions_charge_remainder_at_base_price(quantity, minimum, base_price, promo_unit, package_total, context):
    with _session() as session:
        ids = _catalog(session)
        product_id = ids["muzza"] if context == "LISTA_HORNO" else ids["prepizza"]
        category_id = ids["lista_horno"] if context == "LISTA_HORNO" else ids["lista_comer"]
        relation = session.exec(select(ProductoCategoria).where(
            ProductoCategoria.producto_id == product_id,
            ProductoCategoria.categoria_id == category_id,
        )).one()
        relation.precio = Decimal(base_price)
        session.add(relation)
        promo = Promocion(
            codigo="PROMO_REGRESSION", nombre="Promo por grupos",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=minimum, precio_unitario_promocional=Decimal(promo_unit),
            precio_total_promocional=Decimal(package_total) if package_total else None,
        )
        session.add(promo)
        session.flush()
        session.add(PromocionProducto(promocion_id=promo.id, producto_id=product_id))
        session.add(PromocionCategoria(promocion_id=promo.id, categoria_id=category_id))
        session.commit()
        item = OrderService(session)._price_items([
            OrderItemInput(producto_id=product_id, cantidad=quantity, contexto_origen=context),
        ])[0]
        groups, remainder = divmod(quantity, minimum)
        group_price = Decimal(package_total) if package_total else Decimal(promo_unit) * minimum
        expected = groups * group_price + remainder * Decimal(base_price)
        assert item.subtotal == expected
        assert item.precio_unitario == (expected / quantity).quantize(Decimal("0.01"))


def test_best_promotion_is_selected_using_complete_groups_and_base_price_remainder():
    with _session() as session:
        ids = _catalog(session)
        relation = session.exec(select(ProductoCategoria).where(
            ProductoCategoria.producto_id == ids["muzza"],
            ProductoCategoria.categoria_id == ids["lista_horno"],
        )).one()
        relation.precio = Decimal("6500")
        session.add(relation)
        for minimum, unit_price in [(2, "6000"), (3, "6100")]:
            promo = Promocion(
                codigo=f"PROMO_{minimum}", nombre=f"Promo de {minimum}",
                tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
                cantidad_minima=minimum, precio_unitario_promocional=Decimal(unit_price),
            )
            session.add(promo)
            session.flush()
            session.add(PromocionProducto(promocion_id=promo.id, producto_id=ids["muzza"]))
            session.add(PromocionCategoria(promocion_id=promo.id, categoria_id=ids["lista_horno"]))
        session.commit()
        item = OrderService(session)._price_items([OrderItemInput(producto_id=ids["muzza"], cantidad=3)])[0]
        assert item.subtotal == Decimal("18300.00")


def test_public_cart_displays_discount_only_for_complete_promotion_groups(monkeypatch):
    import asyncio

    from gastroflow.states import public_order_state
    from gastroflow.states.public_order_state import PublicOrderState

    with _session() as session:
        ids = _catalog(session)
        relation = session.exec(select(ProductoCategoria).where(
            ProductoCategoria.producto_id == ids["muzza"],
            ProductoCategoria.categoria_id == ids["lista_horno"],
        )).one()
        relation.precio = Decimal("6500")
        session.add(relation)
        promo = Promocion(
            codigo="PROMO_MUZZA_HORNO_2", nombre="Muzzarella x2",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=2, precio_unitario_promocional=Decimal("6000"),
        )
        session.add(promo)
        session.flush()
        session.add(PromocionProducto(promocion_id=promo.id, producto_id=ids["muzza"]))
        session.add(PromocionCategoria(promocion_id=promo.id, categoria_id=ids["lista_horno"]))
        session.commit()
        monkeypatch.setattr(public_order_state, "_price_public_cart", lambda items: OrderService(session)._price_items(items))
        state = PublicOrderState(_reflex_internal_init=True)
        state.cart = [{"producto_id": ids["muzza"], "nombre": "Muzzarella", "cantidad": 3,
            "precio": "6500", "categoria": "Lista para hornear", "categoria_codigo": "LISTA_HORNO"}]
        asyncio.run(state._refresh_cart_total())
        assert not state.technical_error
        assert state.cart[0]["subtotal_display"] == "18500,00"
        assert state.cart[0]["promo_label"] == "Promo aplicada: $-1000,00"
        assert state.cart_total_display == "18500,00"


def test_mixed_context_items_keep_each_promotion() -> None:
    with _session() as session:
        ids = _catalog(session)
        promo_especial = Promocion(
            codigo="PROMO_ESPECIAL_HORNO_2",
            nombre="2 ESPECIALES HORNO",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=2,
            precio_unitario_promocional=Decimal("6500.00"),
        )
        promo_prepizza = Promocion(
            codigo="PROMO_PRE_PIZZA_3",
            nombre="3 PREPIZZAS",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=3,
            precio_unitario_promocional=Decimal("1166.67"),
            precio_total_promocional=Decimal("3500.00"),
        )
        session.add_all([promo_especial, promo_prepizza])
        session.flush()
        session.add_all(
            [
                PromocionProducto(promocion_id=promo_especial.id or 0, producto_id=ids["especial"]),
                PromocionProducto(promocion_id=promo_prepizza.id or 0, producto_id=ids["prepizza"]),
                PromocionCategoria(promocion_id=promo_especial.id, categoria_id=ids["lista_horno"]),
                PromocionCategoria(promocion_id=promo_prepizza.id, categoria_id=ids["lista_comer"]),
            ]
        )
        session.commit()

        priced_items = OrderService(session)._price_items(
            [
                OrderItemInput(producto_id=ids["especial"], cantidad=2, contexto_origen="LISTA_HORNO"),
                OrderItemInput(producto_id=ids["prepizza"], cantidad=3, contexto_origen="LISTA_COMER"),
            ]
        )

        assert priced_items[0].subtotal == Decimal("13000.00")
        assert priced_items[1].subtotal == Decimal("3500.00")


def test_single_non_default_context_item_keeps_its_promotion() -> None:
    with _session() as session:
        ids = _catalog(session)
        promo = Promocion(
            codigo="PROMO_PRE_PIZZA_3",
            nombre="3 PREPIZZAS",
            tipo=TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
            cantidad_minima=3,
            precio_unitario_promocional=Decimal("1166.67"),
            precio_total_promocional=Decimal("3500.00"),
        )
        session.add(promo)
        session.flush()
        session.add(PromocionProducto(promocion_id=promo.id or 0, producto_id=ids["prepizza"]))
        session.add(PromocionCategoria(promocion_id=promo.id, categoria_id=ids["lista_comer"]))
        session.commit()

        priced_items = OrderService(session)._price_items(
            [OrderItemInput(producto_id=ids["prepizza"], cantidad=3, contexto_origen="LISTA_COMER")]
        )

        assert priced_items[0].categoria_venta_id == ids["lista_comer"]
        assert priced_items[0].subtotal == Decimal("3500.00")


def test_combo_regla_migration_defines_symmetric_unique_index() -> None:
    migration = "alembic/versions/0001_initial_schema.py"
    with open(migration, encoding="utf-8") as file:
        content = file.read()

    assert "CREATE UNIQUE INDEX uq_combo_regla_par" in content
    assert "LEAST(producto_a_id, producto_b_id)" in content
    assert "GREATEST(producto_a_id, producto_b_id)" in content
