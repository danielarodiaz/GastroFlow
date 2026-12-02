from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, time
from decimal import Decimal, ROUND_DOWN
from urllib.parse import quote
from sqlalchemy import text

from sqlmodel import Session, select

from gastroflow.domain.enums import EstadoPedido, FormaPago, PermisoUsuario, ReglaPrecioCombo, TipoPromocion
from gastroflow.domain.errors import ValidationError
from gastroflow.domain.order_state import assert_valid_order_transition
from gastroflow.models import (
    Agregado,
    AgregadoCategoria,
    Categoria,
    Cliente,
    ComboRegla,
    Pedido,
    PedidoItem,
    PedidoItemAgregado,
    PedidoPago,
    PedidoRead,
    Producto,
    ProductoCategoria,
    ProductoPresentacion,
    PresentacionCategoria,
    ReglaPrecioPresentacion,
    Promocion,
    PromocionCategoria,
    PromocionItem,
    PromocionProducto,
    UsuarioRead,
    ZonaEnvio,
)
from gastroflow.services.codes import next_business_code
from gastroflow.services.combo_rules import HALF_PIZZA_CONTEXTS

MONEY_QUANT = Decimal("0.01")
DEFAULT_CONTEXT_CODE = "LISTA_HORNO"
EVENTS_CONTEXT_CODE = "EVENTOS"
EVENTS_MINIMUM_UNITS = 10
EVENTS_MINIMUM_MESSAGE = "La cantidad minima de compra para Eventos debe ser de 10 unidades"
WHOLESALE_CONTEXT_CODE = "MAYORISTA"
WHOLESALE_ELIGIBLE_CONTEXTS = frozenset({DEFAULT_CONTEXT_CODE})


@dataclass(frozen=True)
class OrderAddonInput:
    agregado_id: int
    cantidad: int = 1


@dataclass(frozen=True)
class OrderItemInput:
    producto_id: int
    cantidad: int
    producto_combo_id: int | None = None
    contexto_origen: str | None = None
    agregados: tuple[OrderAddonInput, ...] = ()
    presentacion_id: int | None = None
    cantidad_presentaciones: int | None = None


@dataclass(frozen=True)
class OrderPaymentInput:
    forma_pago: FormaPago
    monto: Decimal


@dataclass(frozen=True)
class PublicOrderInput:
    nombre_apellido: str
    telefono: str
    fecha_entrega: date
    direccion_delivery: str
    forma_pago: FormaPago
    items: list[OrderItemInput]
    horario_entrega: time | None = None
    zona_envio_id: int | None = None
    direccion_lat: Decimal | None = None
    direccion_lng: Decimal | None = None
    observaciones: str | None = None
    contexto_origen: str = DEFAULT_CONTEXT_CODE
    submission_token: str | None = None
    pagos: tuple[OrderPaymentInput, ...] = ()


@dataclass(frozen=True)
class CreatedOrderResult:
    pedido: PedidoRead
    whatsapp_url: str | None
    es_especial: bool = False


@dataclass(frozen=True)
class PricedItem:
    item: OrderItemInput
    precio_unitario: Decimal
    categoria_venta_id: int
    subtotal: Decimal
    requiere_confirmacion: bool
    categoria_venta_codigo: str = ""
    precio_base: Decimal | None = None
    promocion_nombre: str = ""
    es_especial: bool = False
    agregados: tuple["PricedAddon", ...] = ()

    @property
    def total(self) -> Decimal:
        return self.subtotal + sum(
            (agregado.subtotal for agregado in self.agregados), Decimal("0.00")
        )


@dataclass(frozen=True)
class PricedAddon:
    agregado_id: int
    nombre: str
    cantidad: int
    precio_unitario: Decimal
    subtotal: Decimal


class OrderService:
    def __init__(self, session: Session):
        self.session = session

    def create_public_order(self, data: PublicOrderInput) -> CreatedOrderResult:
        if data.submission_token:
            # Serialize retries across workers before touching the customer or order.
            if self.session.get_bind().dialect.name == "postgresql":
                self.session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:token, 0))"), {"token": data.submission_token})
            existing = self.session.exec(select(Pedido).where(Pedido.submission_token == data.submission_token)).first()
            if existing is not None:
                special = self.session.exec(select(PedidoItem).where(
                    PedidoItem.pedido_id == existing.id, PedidoItem.es_especial == True,
                )).first() is not None
                return CreatedOrderResult(pedido=self._to_read(existing), whatsapp_url=None, es_especial=special)
        if not data.items:
            raise ValidationError("El pedido debe tener al menos un item.")
        if not data.nombre_apellido.strip():
            raise ValidationError("El nombre y apellido son obligatorios.")

        if data.zona_envio_id is not None:
            from gastroflow.services.public_notices import assert_delivery_available
            assert_delivery_available(self.session, data.fecha_entrega, data.horario_entrega)

        cliente = self._upsert_cliente(data.nombre_apellido, data.telefono)
        codigo = next_business_code(self.session, "pedido_codigo_seq", "PED")
        costo_envio = self._snapshot_delivery_cost(data.zona_envio_id)
        priced_items = self._price_items(data.items, data.contexto_origen)
        monto_items = sum((priced_item.total for priced_item in priced_items), Decimal("0"))
        monto_total = self._money(monto_items + costo_envio)
        payments = self._validated_payments(data, monto_total)
        requires_confirmation = any(item.requiere_confirmacion for item in priced_items)
        estado = (
            EstadoPedido.PENDIENTE_CONFIRMACION
            if requires_confirmation
            else EstadoPedido.PEDIDO
        )

        pedido = Pedido(
            submission_token=data.submission_token,
            codigo=codigo,
            fecha_entrega=data.fecha_entrega,
            horario_entrega=data.horario_entrega,
            cliente_id=cliente.id or 0,
            direccion_delivery=data.direccion_delivery.strip(),
            direccion_lat=data.direccion_lat,
            direccion_lng=data.direccion_lng,
            zona_envio_id=data.zona_envio_id,
            costo_envio=costo_envio,
            forma_pago=(payments[0].forma_pago if len(payments) == 1 else FormaPago.MIXTO),
            estado=estado,
            observaciones=data.observaciones,
            monto_total=monto_total,
        )
        self.session.add(pedido)
        self.session.flush()

        for priced_item in priced_items:
            pedido_item = PedidoItem(
                pedido_id=pedido.id or 0,
                producto_id=priced_item.item.producto_id,
                producto_combo_id=priced_item.item.producto_combo_id,
                categoria_venta_id=priced_item.categoria_venta_id,
                cantidad=priced_item.item.cantidad,
                precio_unitario=priced_item.precio_unitario,
                subtotal=priced_item.subtotal,
                es_especial=priced_item.es_especial,
                presentacion_id=priced_item.item.presentacion_id,
                presentacion_nombre=(
                    self.session.get(ProductoPresentacion, priced_item.item.presentacion_id).nombre
                    if priced_item.item.presentacion_id else None
                ),
                cantidad_presentaciones=priced_item.item.cantidad_presentaciones,
                unidades_por_presentacion=(
                    priced_item.item.cantidad // priced_item.item.cantidad_presentaciones
                    if priced_item.item.cantidad_presentaciones else None
                ),
                precio_presentacion=(
                    self._money(priced_item.subtotal / priced_item.item.cantidad_presentaciones)
                    if priced_item.item.cantidad_presentaciones else None
                ),
            )
            self.session.add(pedido_item)
            self.session.flush()
            for agregado in priced_item.agregados:
                self.session.add(PedidoItemAgregado(
                    pedido_item_id=pedido_item.id or 0,
                    agregado_id=agregado.agregado_id,
                    agregado_nombre=agregado.nombre,
                    cantidad=agregado.cantidad,
                    precio_unitario=agregado.precio_unitario,
                    subtotal=agregado.subtotal,
                ))

        for payment in payments:
            self.session.add(PedidoPago(
                pedido_id=pedido.id or 0,
                forma_pago=payment.forma_pago,
                monto=payment.monto,
            ))

        self.session.commit()
        self.session.refresh(pedido)
        whatsapp_url = self._build_whatsapp_url(pedido, data, priced_items) if requires_confirmation else None
        return CreatedOrderResult(pedido=self._to_read(pedido), whatsapp_url=whatsapp_url,
            es_especial=any(item.es_especial for item in priced_items))

    def transition_order(
        self,
        pedido_id: int,
        next_state: EstadoPedido,
        current_user: UsuarioRead,
    ) -> PedidoRead:
        from gastroflow.services.auth import AuthService

        AuthService(self.session).require_permission(current_user, PermisoUsuario.PEDIDOS)
        pedido = self.session.get(Pedido, pedido_id)
        if pedido is None:
            raise ValidationError("Pedido inexistente.")

        assert_valid_order_transition(pedido.estado, next_state)
        if pedido.estado == EstadoPedido.PENDIENTE_CONFIRMACION and next_state == EstadoPedido.EN_PROCESO:
            if self.session.exec(select(PedidoItem).where(
                PedidoItem.pedido_id == pedido.id, PedidoItem.es_especial == True,
            )).first() is not None:
                raise ValidationError("Primero aceptá la disponibilidad del pedido especial.")
        pedido.estado = next_state
        self.session.add(pedido)
        self.session.commit()
        self.session.refresh(pedido)
        return self._to_read(pedido)

    def _upsert_cliente(self, nombre_apellido: str, telefono: str) -> Cliente:
        normalized_phone = normalize_phone(telefono)

        cliente = self.session.exec(
            select(Cliente).where(Cliente.telefono == normalized_phone)
        ).first()
        if cliente is None:
            cliente = Cliente(
                nombre_apellido=nombre_apellido.strip(),
                telefono=normalized_phone,
            )
            self.session.add(cliente)
            self.session.flush()
        else:
            cliente.nombre_apellido = nombre_apellido.strip() or cliente.nombre_apellido
            self.session.add(cliente)
            self.session.flush()
        return cliente

    def _snapshot_delivery_cost(self, zona_envio_id: int | None) -> Decimal:
        if zona_envio_id is None:
            return Decimal("0.00")

        zona = self.session.get(ZonaEnvio, zona_envio_id)
        if zona is None or not zona.activa:
            raise ValidationError("Zona de envio inexistente.")
        return self._money(zona.costo)

    def _price_items(
        self,
        items: list[OrderItemInput],
        contexto_origen: str = DEFAULT_CONTEXT_CODE,
        *,
        enforce_event_minimum: bool = True,
    ) -> list[PricedItem]:
        from gastroflow.services.promotion_packages import apply_package_promotions

        priced = self._price_context_items(items, contexto_origen, enforce_event_minimum=enforce_event_minimum)
        contexts = [item.contexto_origen or contexto_origen for item in items]
        promoted = apply_package_promotions(self.session, priced, contexts)
        return [
            replace(
                priced_item,
                agregados=self._price_addons(
                    priced_item.item.agregados,
                    priced_item.categoria_venta_id,
                ),
            )
            for priced_item in promoted
        ]

    def _price_addons(
        self,
        addon_inputs: tuple[OrderAddonInput, ...],
        category_id: int,
    ) -> tuple[PricedAddon, ...]:
        if not addon_inputs:
            return ()
        quantities: dict[int, int] = {}
        for addon_input in addon_inputs:
            if addon_input.cantidad <= 0:
                raise ValidationError("La cantidad del agregado debe ser mayor a cero.")
            quantities[addon_input.agregado_id] = (
                quantities.get(addon_input.agregado_id, 0) + addon_input.cantidad
            )
        addons = self.session.exec(
            select(Agregado)
            .join(AgregadoCategoria, AgregadoCategoria.agregado_id == Agregado.id)
            .where(
                Agregado.id.in_(quantities),
                Agregado.activo == True,
                AgregadoCategoria.categoria_id == category_id,
            )
        ).all()
        by_id = {addon.id or 0: addon for addon in addons}
        missing = set(quantities) - set(by_id)
        if missing:
            raise ValidationError("Uno de los agregados no está disponible para esta categoría.")
        return tuple(
            PricedAddon(
                agregado_id=addon_id,
                nombre=by_id[addon_id].nombre,
                cantidad=quantity,
                precio_unitario=self._money(by_id[addon_id].precio),
                subtotal=self._money(by_id[addon_id].precio * quantity),
            )
            for addon_id, quantity in quantities.items()
        )

    def _validated_payments(
        self,
        data: PublicOrderInput,
        order_total: Decimal,
    ) -> tuple[OrderPaymentInput, ...]:
        raw = data.pagos or (OrderPaymentInput(data.forma_pago, order_total),)
        amounts: dict[FormaPago, Decimal] = {}
        for payment in raw:
            if payment.forma_pago == FormaPago.MIXTO:
                raise ValidationError("Detalla los importes de efectivo y transferencia.")
            amount = self._money(payment.monto)
            if amount <= 0:
                raise ValidationError("Los importes de pago deben ser mayores a cero.")
            amounts[payment.forma_pago] = amounts.get(payment.forma_pago, Decimal("0")) + amount
        payments = tuple(
            OrderPaymentInput(payment_type, self._money(amount))
            for payment_type, amount in amounts.items()
        )
        if self._money(sum((payment.monto for payment in payments), Decimal("0"))) != order_total:
            raise ValidationError("La suma de los pagos debe coincidir con el total del pedido.")
        return payments

    def _price_context_items(
        self,
        items: list[OrderItemInput],
        contexto_origen: str = DEFAULT_CONTEXT_CODE,
        *,
        enforce_event_minimum: bool = True,
    ) -> list[PricedItem]:
        context_by_index = [
            item.contexto_origen or contexto_origen
            for item in items
        ]
        unique_contexts = set(context_by_index)
        if len(unique_contexts) == 1:
            contexto_origen = next(iter(unique_contexts))
        if len(set(context_by_index)) > 1:
            grouped_results: dict[int, PricedItem] = {}
            for context in dict.fromkeys(context_by_index):
                indexed_group = [
                    (index, item)
                    for index, item in enumerate(items)
                    if context_by_index[index] == context
                ]
                group_items = [
                    OrderItemInput(
                        producto_id=item.producto_id,
                        cantidad=item.cantidad,
                        producto_combo_id=item.producto_combo_id,
                        agregados=item.agregados,
                        presentacion_id=item.presentacion_id,
                        cantidad_presentaciones=item.cantidad_presentaciones,
                    )
                    for _, item in indexed_group
                ]
                priced_group = self._price_context_items(group_items, context, enforce_event_minimum=enforce_event_minimum)
                for (index, _), priced_item in zip(indexed_group, priced_group):
                    grouped_results[index] = PricedItem(
                        item=priced_item.item,
                        precio_unitario=priced_item.precio_unitario,
                        categoria_venta_id=priced_item.categoria_venta_id,
                        subtotal=priced_item.subtotal,
                        requiere_confirmacion=priced_item.requiere_confirmacion,
                        categoria_venta_codigo=priced_item.categoria_venta_codigo,
                        precio_base=priced_item.precio_base,
                        es_especial=priced_item.es_especial,
                        promocion_nombre=priced_item.promocion_nombre,
                        agregados=priced_item.agregados,
                    )
            return [grouped_results[index] for index in range(len(items))]

        origin_category = self._get_category_by_code(contexto_origen)
        items, presentation_prices = self._normalize_presentations(items, origin_category)
        products = self._load_products(items)
        sale_category = self._resolve_sale_category(
            items, contexto_origen, origin_category, enforce_event_minimum=enforce_event_minimum,
        )
        category_prices = self._prices_for_category(sale_category.id or 0)
        origin_relations = {relation.producto_id: relation for relation in self.session.exec(
            select(ProductoCategoria).where(ProductoCategoria.categoria_id == origin_category.id, ProductoCategoria.activo == True)
        ).all()}
        special_by_index = {}
        for index, item in enumerate(items):
            product_ids = {item.producto_id}
            if item.producto_combo_id is not None:
                product_ids.add(item.producto_combo_id)
            for product_id in product_ids:
                relation = origin_relations.get(product_id)
                if relation is None or not products[product_id].activo or not (relation.visible or relation.permite_pedido_especial):
                    raise ValidationError("El producto no está disponible en la categoría elegida.")
            special_by_index[index] = item.producto_combo_id is not None or any(
                origin_relations[product_id].permite_pedido_especial for product_id in product_ids
            )
        priced_items: list[PricedItem] = []
        for index, item in enumerate(items):
            if item.cantidad <= 0:
                raise ValidationError("La cantidad debe ser mayor a cero.")
            product = products[item.producto_id]
            special = special_by_index[index]
            # Availability approval is independent from the applicable sales tariff.
            presentation_price = presentation_prices.get(index)
            base_price = (
                presentation_price[0].precio / presentation_price[1]
                if presentation_price is not None
                else self._item_base_price(product.id or 0, category_prices, is_combo=False)
            )

            requires_confirmation = special
            unit_price = self._money(base_price)
            subtotal = (
                self._money(presentation_price[0].precio * (item.cantidad_presentaciones or 0))
                if presentation_price is not None
                else self._money(base_price * item.cantidad)
            )
            if item.producto_combo_id is not None:
                self._validate_combo_origin(item, origin_category)
                combo_product = products[item.producto_combo_id]
                combo_base_price = self._item_base_price(combo_product.id or 0, category_prices, is_combo=True)
                combo_rule = self._get_combo_rule(product.id or 0, combo_product.id or 0)
                unit_price = self._money(self._combo_price(combo_rule, base_price, combo_base_price))
                subtotal = unit_price * item.cantidad
                base_price = unit_price
                requires_confirmation = special or combo_rule.requiere_confirmacion

            unit_price = self._money(unit_price)
            priced_items.append(
                PricedItem(
                    item=item,
                    precio_unitario=unit_price,
                    categoria_venta_id=sale_category.id or 0,
                    subtotal=self._money(subtotal),
                    requiere_confirmacion=requires_confirmation,
                    categoria_venta_codigo=sale_category.codigo,
                    precio_base=base_price,
                    es_especial=special,
                )
            )
        priced_items = self._apply_presentation_volume_rules(priced_items, origin_category.id or 0)
        if sale_category.codigo in {EVENTS_CONTEXT_CODE, WHOLESALE_CONTEXT_CODE}:
            return priced_items
        return self._apply_quantity_promotions(priced_items, sale_category.id or 0)

    def _normalize_presentations(
        self, items: list[OrderItemInput], origin_category: Categoria,
    ) -> tuple[list[OrderItemInput], dict[int, tuple[PresentacionCategoria, int]]]:
        """Convert commercial packages into physical production units."""
        presentation_ids = {item.presentacion_id for item in items if item.presentacion_id is not None}
        if not presentation_ids:
            return items, {}
        presentations = {
            row.id: row for row in self.session.exec(select(ProductoPresentacion).where(
                ProductoPresentacion.id.in_(presentation_ids), ProductoPresentacion.activa == True,
            )).all()
        }
        links = {
            row.presentacion_id: row for row in self.session.exec(select(PresentacionCategoria).where(
                PresentacionCategoria.presentacion_id.in_(presentation_ids),
                PresentacionCategoria.categoria_id == origin_category.id,
                PresentacionCategoria.activa == True,
                PresentacionCategoria.visible == True,
            )).all()
        }
        normalized: list[OrderItemInput] = []
        prices: dict[int, tuple[PresentacionCategoria, int]] = {}
        for index, item in enumerate(items):
            if item.presentacion_id is None:
                normalized.append(item)
                continue
            presentation = presentations.get(item.presentacion_id)
            link = links.get(item.presentacion_id)
            if presentation is None or link is None or presentation.producto_id != item.producto_id:
                raise ValidationError("La presentación elegida no está disponible en esta categoría.")
            if item.producto_combo_id is not None:
                raise ValidationError("Las presentaciones no se pueden combinar como mitad y mitad.")
            package_quantity = item.cantidad_presentaciones
            if package_quantity is None or package_quantity < link.cantidad_minima_seleccion:
                raise ValidationError(
                    f"La cantidad mínima para {presentation.nombre} es {link.cantidad_minima_seleccion}."
                )
            normalized.append(replace(
                item,
                cantidad=package_quantity * presentation.unidades_fisicas,
            ))
            prices[index] = (link, presentation.unidades_fisicas)
        return normalized, prices

    def _apply_presentation_volume_rules(
        self, priced_items: list[PricedItem], category_id: int,
    ) -> list[PricedItem]:
        presentation_ids = {
            line.item.presentacion_id for line in priced_items if line.item.presentacion_id is not None
        }
        if not presentation_ids:
            return priced_items
        rules = self.session.exec(select(ReglaPrecioPresentacion).where(
            ReglaPrecioPresentacion.presentacion_id.in_(presentation_ids),
            ReglaPrecioPresentacion.categoria_id == category_id,
            ReglaPrecioPresentacion.activa == True,
        )).all()
        result = list(priced_items)
        for index, line in enumerate(priced_items):
            quantity = line.item.cantidad_presentaciones or 0
            eligible = [rule for rule in rules if rule.presentacion_id == line.item.presentacion_id
                        and quantity >= rule.cantidad_minima]
            if not eligible:
                continue
            rule = max(eligible, key=lambda candidate: candidate.cantidad_minima)
            subtotal = self._money(rule.precio_presentacion * quantity)
            if subtotal >= line.subtotal:
                continue
            result[index] = replace(
                line,
                subtotal=subtotal,
                precio_unitario=self._money(subtotal / line.item.cantidad),
                promocion_nombre=rule.nombre,
            )
        return result

    @staticmethod
    def _validate_combo_origin(item: OrderItemInput, category: Categoria) -> None:
        # Both presentations were already checked against the origin relations.
        if category.codigo not in HALF_PIZZA_CONTEXTS:
            raise ValidationError("Mitad y mitad está disponible en Lista para hornear y Lista para comer.")
        if item.producto_id == item.producto_combo_id:
            raise ValidationError("Elegí dos sabores distintos para mitad y mitad.")

    def _resolve_sale_category(
        self,
        items: list[OrderItemInput],
        contexto_origen: str,
        origin_category: Categoria,
        *,
        enforce_event_minimum: bool = True,
    ) -> Categoria:
        if not origin_category.activa:
            raise ValidationError("El contexto de venta no esta activo.")
        if origin_category.es_automatica:
            raise ValidationError("El contexto automatico no puede seleccionarse manualmente.")

        if contexto_origen == EVENTS_CONTEXT_CODE:
            if enforce_event_minimum and self._total_order_units(items) < EVENTS_MINIMUM_UNITS:
                raise ValidationError(EVENTS_MINIMUM_MESSAGE)
            return origin_category

        if contexto_origen in WHOLESALE_ELIGIBLE_CONTEXTS:
            wholesale_category = self._get_category_by_code(WHOLESALE_CONTEXT_CODE)
            wholesale_minimum = wholesale_category.cantidad_minima_total or 0
            if (
                wholesale_category.activa
                and wholesale_minimum > 0
                and self._total_order_units(items) >= wholesale_minimum
            ):
                return wholesale_category

        return origin_category

    @staticmethod
    def _total_order_units(items: list[OrderItemInput]) -> int:
        return sum(item.cantidad for item in items)

    def _load_products(self, items: list[OrderItemInput]) -> dict[int, Producto]:
        product_ids = {item.producto_id for item in items}
        product_ids.update(item.producto_combo_id for item in items if item.producto_combo_id is not None)
        products = self.session.exec(select(Producto).where(Producto.id.in_(product_ids))).all()
        product_by_id = {product.id or 0: product for product in products}
        missing = product_ids - set(product_by_id)
        if missing:
            raise ValidationError(f"Productos inexistentes: {sorted(missing)}.")
        return product_by_id

    def _get_category_by_code(self, code: str) -> Categoria:
        category = self.session.exec(select(Categoria).where(Categoria.codigo == code)).first()
        if category is None:
            raise ValidationError(f"Contexto de venta inexistente: {code}.")
        return category

    def _prices_for_category(self, category_id: int) -> dict[int, Decimal]:
        rows = self.session.exec(
            select(ProductoCategoria).where(
                ProductoCategoria.categoria_id == category_id,
                ProductoCategoria.activo == True,  # noqa: E712
            )
        ).all()
        return {row.producto_id: row.precio for row in rows}

    def _item_base_price(
        self,
        product_id: int,
        category_prices: dict[int, Decimal],
        *,
        is_combo: bool,
    ) -> Decimal:
        if product_id not in category_prices:
            raise ValidationError("El producto no tiene precio configurado para el contexto.")
        return category_prices[product_id]

    def _apply_quantity_promotions(
        self,
        priced_items: list[PricedItem],
        category_id: int,
    ) -> list[PricedItem]:
        """Apply complete promo groups across all eligible products in a category."""
        promotions = self.session.exec(
            select(Promocion).join(PromocionCategoria, PromocionCategoria.promocion_id == Promocion.id).where(
                Promocion.activa == True,  # noqa: E712
                Promocion.tipo == TipoPromocion.PRECIO_UNITARIO_POR_CANTIDAD,
                PromocionCategoria.categoria_id == category_id,
                ~select(PromocionItem.id).where(PromocionItem.promocion_id == Promocion.id).exists(),
            )
        ).all()
        if not promotions:
            return priced_items
        links = self.session.exec(select(PromocionProducto).where(
            PromocionProducto.promocion_id.in_([promotion.id for promotion in promotions])
        )).all()
        products_by_promotion: dict[int, set[int]] = {}
        for link in links:
            products_by_promotion.setdefault(link.promocion_id, set()).add(link.producto_id)

        candidates: list[tuple[Decimal, int, str, dict[int, Decimal]]] = []
        for promotion in promotions:
            eligible_product_ids = products_by_promotion.get(promotion.id, set())
            eligible_indexes = [
                index
                for index, line in enumerate(priced_items)
                if line.item.producto_id in eligible_product_ids
                and line.item.producto_combo_id is None
                and line.item.presentacion_id is None
                and line.precio_base is not None
            ]
            eligible_quantity = sum(priced_items[index].item.cantidad for index in eligible_indexes)
            group_count = eligible_quantity // promotion.cantidad_minima
            discounted_units = group_count * promotion.cantidad_minima
            if not discounted_units:
                continue

            # When a group has leftovers, discount the units that maximize the
            # customer's saving and leave the cheapest eligible units at base price.
            consumed: dict[int, int] = {}
            remaining = discounted_units
            for index in sorted(
                eligible_indexes,
                key=lambda item_index: (priced_items[item_index].precio_base, -item_index),
                reverse=True,
            ):
                units = min(priced_items[index].item.cantidad, remaining)
                if units:
                    consumed[index] = units
                    remaining -= units
                if not remaining:
                    break

            promotional_total = self._money(
                group_count * (
                    promotion.precio_total_promocional
                    if promotion.precio_total_promocional is not None
                    else promotion.precio_unitario_promocional * promotion.cantidad_minima
                )
            )
            selected_base_total = sum(
                (priced_items[index].precio_base or Decimal("0")) * units
                for index, units in consumed.items()
            )
            if promotional_total >= selected_base_total:
                continue
            shares = self._allocate_promotion_total(
                promotional_total,
                [consumed[index] for index in consumed],
            )
            totals = {
                index: self._money(
                    shares[position]
                    + (priced_items[index].precio_base or Decimal("0"))
                    * (priced_items[index].item.cantidad - consumed[index])
                )
                for position, index in enumerate(consumed)
            }
            saving = sum(priced_items[index].subtotal - total for index, total in totals.items())
            if saving > 0:
                candidates.append((saving, promotion.id or 0, promotion.nombre, totals))

        result = list(priced_items)
        used_indexes: set[int] = set()
        for _, _, promotion_name, totals in sorted(candidates, key=lambda entry: (-entry[0], entry[1])):
            if used_indexes.intersection(totals):
                continue
            for index, subtotal in totals.items():
                quantity = priced_items[index].item.cantidad
                result[index] = replace(
                    priced_items[index],
                    subtotal=subtotal,
                    precio_unitario=self._money(subtotal / quantity),
                    promocion_nombre=promotion_name,
                )
            used_indexes.update(totals)
        return result

    @staticmethod
    def _allocate_promotion_total(total: Decimal, quantities: list[int]) -> list[Decimal]:
        """Allocate an exact package total by discounted units, including residual cents."""
        total_units = sum(quantities)
        raw = [total * Decimal(quantity) / Decimal(total_units) for quantity in quantities]
        shares = [amount.quantize(MONEY_QUANT, rounding=ROUND_DOWN) for amount in raw]
        residual_cents = int((total - sum(shares)) / MONEY_QUANT)
        order = sorted(
            range(len(quantities)),
            key=lambda index: raw[index] - shares[index],
            reverse=True,
        )
        for index in order[:residual_cents]:
            shares[index] += MONEY_QUANT
        return shares

    def _get_combo_rule(self, product_a_id: int, product_b_id: int) -> ComboRegla:
        combo_rule = self.session.exec(
            select(ComboRegla).where(
                (
                    (ComboRegla.producto_a_id == product_a_id)
                    & (ComboRegla.producto_b_id == product_b_id)
                )
                | (
                    (ComboRegla.producto_a_id == product_b_id)
                    & (ComboRegla.producto_b_id == product_a_id)
                )
            )
        ).first()
        if combo_rule is None:
            raise ValidationError("La combinacion de productos no esta habilitada.")
        return combo_rule

    @staticmethod
    def _combo_price(
        combo_rule: ComboRegla,
        product_a_price: Decimal,
        product_b_price: Decimal,
    ) -> Decimal:
        if combo_rule.regla_precio == ReglaPrecioCombo.MAYOR_VALOR:
            return max(product_a_price, product_b_price)
        if combo_rule.regla_precio == ReglaPrecioCombo.PROMEDIO:
            return (product_a_price + product_b_price) / Decimal("2")
        if combo_rule.precio_fijo_combo is None:
            raise ValidationError("El combo con precio fijo no tiene precio configurado.")
        return combo_rule.precio_fijo_combo

    def _build_whatsapp_url(
        self,
        pedido: Pedido,
        data: PublicOrderInput,
        priced_items: list[PricedItem],
    ) -> str:
        lines = [
            f"Pedido {pedido.codigo} requiere confirmacion",
            f"Cliente: {data.nombre_apellido}",
            f"Telefono: {normalize_phone(data.telefono)}",
            f"Entrega: {data.fecha_entrega.strftime('%d-%m-%Y')}",
            f"Horario: {data.horario_entrega.strftime('%H:%M') if data.horario_entrega else 'Sin especificar'}",
            f"Total: {pedido.monto_total}",
        ]
        if any(item.es_especial for item in priced_items):
            lines.extend(["Pedido especial — pendiente de aceptación de disponibilidad.",
                "No realizar pagos hasta que el local acepte la disponibilidad."])
        for priced_item in priced_items:
            lines.append(
                f"- Producto {priced_item.item.producto_id}"
                f"{' + ' + str(priced_item.item.producto_combo_id) if priced_item.item.producto_combo_id else ''}"
                f" x{priced_item.item.cantidad}: {priced_item.precio_unitario}"
                f"{' (pedido especial)' if priced_item.es_especial else ''}"
            )
        return f"https://wa.me/?text={quote(chr(10).join(lines))}"

    @staticmethod
    def _money(value: Decimal) -> Decimal:
        return Decimal(value).quantize(MONEY_QUANT)

    @staticmethod
    def _to_read(pedido: Pedido) -> PedidoRead:
        return PedidoRead(
            id=pedido.id or 0,
            codigo=pedido.codigo,
            fecha_entrega=pedido.fecha_entrega,
            horario_entrega=pedido.horario_entrega,
            cliente_id=pedido.cliente_id,
            direccion_delivery=pedido.direccion_delivery,
            direccion_lat=pedido.direccion_lat,
            direccion_lng=pedido.direccion_lng,
            zona_envio_id=pedido.zona_envio_id,
            costo_envio=pedido.costo_envio,
            forma_pago=pedido.forma_pago,
            estado=pedido.estado,
            observaciones=pedido.observaciones,
            monto_total=pedido.monto_total,
            created_at=pedido.created_at,
            updated_at=pedido.updated_at,
        )


def normalize_phone(phone: str) -> str:
    digits = "".join(char for char in phone if char.isdigit())
    if digits.startswith("00549"):
        digits = digits[5:]
    elif digits.startswith("0054"):
        digits = digits[4:]
    elif digits.startswith("549"):
        digits = digits[3:]
    elif digits.startswith("54") and len(digits) > 10:
        digits = digits[2:]
    if digits.startswith("0"):
        digits = digits[1:]
    # Accept the legacy domestic mobile form AREA + 15 + NUMBER.
    if len(digits) == 12:
        positions = [position for position in range(2, 5) if digits[position:position + 2] == "15"]
        if len(positions) == 1:
            position = positions[0]
            digits = digits[:position] + digits[position + 2:]
    if len(digits) != 10 or digits.startswith("0"):
        raise ValidationError(
            "Ingresa un celular argentino válido de 10 dígitos, por ejemplo 3813543860."
        )
    return digits
