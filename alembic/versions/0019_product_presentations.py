"""Reusable product presentations and volume pricing."""

from alembic import op
import sqlalchemy as sa


revision = "0019_product_presentations"
down_revision = "0018_notice_rich_text"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "producto_presentacion",
        sa.Column("producto_id", sa.Integer(), nullable=False),
        sa.Column("codigo", sa.String(50), nullable=False),
        sa.Column("nombre", sa.String(100), nullable=False),
        sa.Column("unidades_fisicas", sa.Integer(), nullable=False),
        sa.Column("orden", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("activa", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.CheckConstraint("unidades_fisicas > 0", name="ck_presentacion_unidades_fisicas"),
        sa.ForeignKeyConstraint(["producto_id"], ["producto.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("producto_id", "codigo", name="uq_producto_presentacion_codigo"),
    )
    op.create_index("ix_producto_presentacion_producto_id", "producto_presentacion", ["producto_id"])
    op.create_table(
        "presentacion_categoria",
        sa.Column("presentacion_id", sa.Integer(), nullable=False),
        sa.Column("categoria_id", sa.Integer(), nullable=False),
        sa.Column("precio", sa.Numeric(12, 2), nullable=False),
        sa.Column("cantidad_minima_seleccion", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("orden", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("visible", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("activa", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.CheckConstraint("cantidad_minima_seleccion > 0", name="ck_presentacion_categoria_minimo"),
        sa.ForeignKeyConstraint(["categoria_id"], ["categoria.id"]),
        sa.ForeignKeyConstraint(["presentacion_id"], ["producto_presentacion.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("presentacion_id", "categoria_id", name="uq_presentacion_categoria"),
    )
    op.create_index("ix_presentacion_categoria_presentacion_id", "presentacion_categoria", ["presentacion_id"])
    op.create_index("ix_presentacion_categoria_categoria_id", "presentacion_categoria", ["categoria_id"])
    op.create_table(
        "regla_precio_presentacion",
        sa.Column("codigo", sa.String(80), nullable=False),
        sa.Column("nombre", sa.String(140), nullable=False),
        sa.Column("presentacion_id", sa.Integer(), nullable=False),
        sa.Column("categoria_id", sa.Integer(), nullable=False),
        sa.Column("cantidad_minima", sa.Integer(), nullable=False),
        sa.Column("precio_presentacion", sa.Numeric(12, 2), nullable=False),
        sa.Column("activa", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.CheckConstraint("cantidad_minima > 0", name="ck_regla_presentacion_minimo"),
        sa.ForeignKeyConstraint(["categoria_id"], ["categoria.id"]),
        sa.ForeignKeyConstraint(["presentacion_id"], ["producto_presentacion.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("codigo", name="uq_regla_precio_presentacion_codigo"),
    )
    op.create_index("ix_regla_precio_presentacion_codigo", "regla_precio_presentacion", ["codigo"])
    op.create_index("ix_regla_precio_presentacion_presentacion_id", "regla_precio_presentacion", ["presentacion_id"])
    op.create_index("ix_regla_precio_presentacion_categoria_id", "regla_precio_presentacion", ["categoria_id"])

    op.add_column("pedido_item", sa.Column("presentacion_id", sa.Integer(), nullable=True))
    op.add_column("pedido_item", sa.Column("presentacion_nombre", sa.String(100), nullable=True))
    op.add_column("pedido_item", sa.Column("cantidad_presentaciones", sa.Integer(), nullable=True))
    op.add_column("pedido_item", sa.Column("unidades_por_presentacion", sa.Integer(), nullable=True))
    op.add_column("pedido_item", sa.Column("precio_presentacion", sa.Numeric(12, 2), nullable=True))
    op.create_foreign_key(
        "fk_pedido_item_presentacion", "pedido_item", "producto_presentacion",
        ["presentacion_id"], ["id"],
    )

    connection = op.get_bind()
    prepizza = connection.execute(sa.text(
        "SELECT id FROM producto WHERE "
        "UPPER(REPLACE(REPLACE(nombre, ' ', ''), '-', '')) LIKE '%PREPIZZA%' "
        "ORDER BY activo DESC, id LIMIT 1"
    )).scalar()
    categories = dict(connection.execute(sa.text(
        "SELECT codigo, id FROM categoria WHERE codigo IN ('PRE_PIZZAS', 'EVENTOS')"
    )).all())
    if prepizza and "PRE_PIZZAS" in categories and "EVENTOS" in categories:
        presentation_ids = {}
        for code, name, units, order in (
            ("UNIDAD", "Individual", 1, 1),
            ("PACK_2", "Paquete x2", 2, 2),
            ("PACK_3", "Paquete x3", 3, 3),
        ):
            presentation_ids[code] = connection.execute(sa.text(
                "INSERT INTO producto_presentacion "
                "(producto_id, codigo, nombre, unidades_fisicas, orden, activa) "
                "VALUES (:product, :code, :name, :units, :order, true) RETURNING id"
            ), {"product": prepizza, "code": code, "name": name, "units": units, "order": order}).scalar_one()

        prepizzas = categories["PRE_PIZZAS"]
        events = categories["EVENTOS"]
        for code, price, minimum, order in (
            ("UNIDAD", 1300, 1, 1), ("PACK_2", 2500, 1, 2), ("PACK_3", 3500, 1, 3),
        ):
            connection.execute(sa.text(
                "INSERT INTO presentacion_categoria "
                "(presentacion_id, categoria_id, precio, cantidad_minima_seleccion, orden, visible, activa) "
                "VALUES (:presentation, :category, :price, :minimum, :order, true, true)"
            ), {"presentation": presentation_ids[code], "category": prepizzas,
                "price": price, "minimum": minimum, "order": order})
        connection.execute(sa.text(
            "INSERT INTO presentacion_categoria "
            "(presentacion_id, categoria_id, precio, cantidad_minima_seleccion, orden, visible, activa) "
            "VALUES (:presentation, :category, 3000, 5, 1, true, true)"
        ), {"presentation": presentation_ids["PACK_3"], "category": events})
        connection.execute(sa.text(
            "INSERT INTO regla_precio_presentacion "
            "(codigo, nombre, presentacion_id, categoria_id, cantidad_minima, precio_presentacion, activa) "
            "VALUES ('MAYORISTA_PREPIZZA_PACK_3', 'Precio mayorista', :presentation, :category, 5, 2500, true)"
        ), {"presentation": presentation_ids["PACK_3"], "category": prepizzas})

        exists = connection.execute(sa.text(
            "SELECT 1 FROM producto_categoria WHERE producto_id=:product AND categoria_id=:category"
        ), {"product": prepizza, "category": events}).first()
        if not exists:
            connection.execute(sa.text(
                "INSERT INTO producto_categoria "
                "(producto_id, categoria_id, precio, visible, permite_pedido_especial, orden, destacado, activo) "
                "VALUES (:product, :category, 3000, true, false, 99, false, true)"
            ), {"product": prepizza, "category": events})
        connection.execute(sa.text(
            "UPDATE promocion SET activa=false "
            "WHERE codigo IN ('PROMO_PRE_PIZZA_2', 'PROMO_PRE_PIZZA_3')"
        ))

    for table_name in (
        "producto_presentacion", "presentacion_categoria", "regla_precio_presentacion",
    ):
        op.execute(f'ALTER TABLE public."{table_name}" ENABLE ROW LEVEL SECURITY')
        op.execute(
            f'REVOKE ALL PRIVILEGES ON TABLE public."{table_name}" '
            "FROM anon, authenticated, service_role"
        )


def downgrade() -> None:
    op.drop_constraint("fk_pedido_item_presentacion", "pedido_item", type_="foreignkey")
    for column in (
        "precio_presentacion", "unidades_por_presentacion", "cantidad_presentaciones",
        "presentacion_nombre", "presentacion_id",
    ):
        op.drop_column("pedido_item", column)
    op.drop_table("regla_precio_presentacion")
    op.drop_table("presentacion_categoria")
    op.drop_table("producto_presentacion")
