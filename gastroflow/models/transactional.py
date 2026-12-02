from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional

from sqlalchemy import Boolean, Column, Enum as SAEnum, JSON, Numeric, String, Text
from sqlmodel import Field, SQLModel

from gastroflow.domain.enums import EstadoPedido, FormaPago, RolUsuario
from gastroflow.models.base import IdMixin, coordinate_column, money_column, quantity_column, timestamp_field


class UsuarioBase(SQLModel):
    username: str = Field(index=True, unique=True, max_length=80)
    rol: RolUsuario = Field(sa_column=Column(SAEnum(RolUsuario, name="rol_usuario"), nullable=False))
    activo: bool = Field(default=True, sa_column=Column(Boolean, nullable=False))
    permisos: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))


class Usuario(UsuarioBase, IdMixin, table=True):
    __tablename__ = "usuario"

    created_at: datetime = timestamp_field()
    updated_at: datetime = timestamp_field()
    password_hash: str = Field(max_length=255)


class UsuarioCreate(UsuarioBase):
    password: str = Field(min_length=8, max_length=128)


class UsuarioRead(UsuarioBase):
    id: int
    created_at: datetime
    updated_at: datetime


class CambioAdministrativo(IdMixin, table=True):
    __tablename__ = "cambio_administrativo"

    usuario_id: Optional[int] = Field(default=None, foreign_key="usuario.id", index=True)
    usuario_nombre: str = Field(max_length=80)
    seccion: str = Field(max_length=60, index=True)
    accion: str = Field(max_length=30)
    registro_id: Optional[int] = Field(default=None)
    resumen: str = Field(sa_column=Column(Text, nullable=False))
    datos_anteriores: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    datos_nuevos: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = timestamp_field()


class ClienteBase(SQLModel):
    nombre_apellido: str = Field(max_length=160)
    telefono: Optional[str] = Field(default=None, index=True, unique=True, max_length=40)


class Cliente(ClienteBase, IdMixin, table=True):
    __tablename__ = "cliente"

    created_at: datetime = timestamp_field()
    updated_at: datetime = timestamp_field()


class ClienteCreate(ClienteBase):
    pass


class ClienteRead(ClienteBase):
    id: int
    created_at: datetime
    updated_at: datetime


class PedidoBase(SQLModel):
    codigo: str = Field(index=True, unique=True, max_length=30)
    fecha_entrega: date
    horario_entrega: Optional[time] = None
    cliente_id: int = Field(foreign_key="cliente.id")
    direccion_delivery: str
    direccion_lat: Optional[Decimal] = Field(default=None, sa_column=coordinate_column())
    direccion_lng: Optional[Decimal] = Field(default=None, sa_column=coordinate_column())
    zona_envio_id: Optional[int] = Field(default=None, foreign_key="zona_envio.id")
    costo_envio: Decimal = Field(sa_column=money_column())
    forma_pago: FormaPago = Field(
        sa_column=Column(SAEnum(FormaPago, name="forma_pago"), nullable=False)
    )
    estado: EstadoPedido = Field(
        sa_column=Column(SAEnum(EstadoPedido, name="estado_pedido"), nullable=False)
    )
    observaciones: Optional[str] = None
    monto_total: Decimal = Field(sa_column=money_column())


class Pedido(PedidoBase, IdMixin, table=True):
    __tablename__ = "pedido"

    submission_token: Optional[str] = Field(default=None, unique=True, max_length=36)

    created_at: datetime = timestamp_field()
    updated_at: datetime = timestamp_field()


class PedidoCreate(PedidoBase):
    pass


class PedidoRead(PedidoBase):
    id: int
    created_at: datetime
    updated_at: datetime


class PedidoItemBase(SQLModel):
    pedido_id: int = Field(foreign_key="pedido.id", index=True)
    producto_id: int = Field(foreign_key="producto.id")
    producto_combo_id: Optional[int] = Field(default=None, foreign_key="producto.id")
    categoria_venta_id: int = Field(foreign_key="categoria.id")
    cantidad: int = Field(gt=0)
    precio_unitario: Decimal = Field(sa_column=money_column())
    subtotal: Decimal = Field(sa_column=money_column())
    es_especial: bool = Field(default=False)
    presentacion_id: Optional[int] = Field(default=None, foreign_key="producto_presentacion.id")
    presentacion_nombre: Optional[str] = Field(default=None, max_length=100)
    cantidad_presentaciones: Optional[int] = Field(default=None)
    unidades_por_presentacion: Optional[int] = Field(default=None)
    precio_presentacion: Optional[Decimal] = Field(default=None, sa_column=money_column(nullable=True))


class PedidoItem(PedidoItemBase, IdMixin, table=True):
    __tablename__ = "pedido_item"


class PedidoItemCreate(PedidoItemBase):
    pass


class PedidoItemRead(PedidoItemBase):
    id: int


class PedidoPagoBase(SQLModel):
    pedido_id: int = Field(foreign_key="pedido.id", index=True)
    forma_pago: FormaPago = Field(
        sa_column=Column(SAEnum(FormaPago, name="forma_pago"), nullable=False)
    )
    monto: Decimal = Field(sa_column=money_column())


class PedidoPago(PedidoPagoBase, IdMixin, table=True):
    __tablename__ = "pedido_pago"


class PedidoPagoCreate(PedidoPagoBase):
    pass


class PedidoPagoRead(PedidoPagoBase):
    id: int


class PedidoItemAgregadoBase(SQLModel):
    pedido_item_id: int = Field(foreign_key="pedido_item.id", index=True)
    agregado_id: int = Field(foreign_key="agregado.id")
    agregado_nombre: str = Field(max_length=140)
    cantidad: int = Field(gt=0)
    precio_unitario: Decimal = Field(sa_column=money_column())
    subtotal: Decimal = Field(sa_column=money_column())


class PedidoItemAgregado(PedidoItemAgregadoBase, IdMixin, table=True):
    __tablename__ = "pedido_item_agregado"


class PedidoItemAgregadoCreate(PedidoItemAgregadoBase):
    pass


class PedidoItemAgregadoRead(PedidoItemAgregadoBase):
    id: int


class PedidoRevision(IdMixin, table=True):
    __tablename__ = "pedido_revision"

    pedido_id: int = Field(foreign_key="pedido.id", index=True)
    usuario_id: Optional[int] = Field(
        default=None, foreign_key="usuario.id", ondelete="SET NULL", index=True
    )
    usuario_nombre: str = Field(max_length=80)
    accion: str = Field(max_length=40)
    motivo: str = Field(sa_column=Column(Text, nullable=False))
    resumen_anterior: str = Field(sa_column=Column(Text, nullable=False))
    resumen_nuevo: str = Field(sa_column=Column(Text, nullable=False))
    created_at: datetime = timestamp_field()


class GastoBase(SQLModel):
    codigo: str = Field(index=True, unique=True, max_length=30)
    fecha: date
    lugar_texto: str
    lugar_lat: Optional[Decimal] = Field(default=None, sa_column=coordinate_column())
    lugar_lng: Optional[Decimal] = Field(default=None, sa_column=coordinate_column())
    observaciones: Optional[str] = None
    medio_pago: Optional[str] = Field(default=None, max_length=40)
    destinatario_pago: Optional[str] = Field(default=None, max_length=160)
    identificador_pago: Optional[str] = Field(default=None, index=True, max_length=120)
    monto_total: Decimal = Field(sa_column=money_column())


class Gasto(GastoBase, IdMixin, table=True):
    __tablename__ = "gasto"

    created_at: datetime = timestamp_field()
    updated_at: datetime = timestamp_field()


class GastoCreate(GastoBase):
    pass


class GastoRead(GastoBase):
    id: int
    created_at: datetime
    updated_at: datetime


class GastoDetalleBase(SQLModel):
    gasto_id: int = Field(foreign_key="gasto.id", index=True)
    motivo_gasto_id: int = Field(foreign_key="motivo_gasto.id")
    marca_id: Optional[int] = Field(default=None, foreign_key="marca.id")
    descripcion: Optional[str] = None
    cantidad: Decimal = Field(sa_column=quantity_column())
    unidad_medida: str = Field(max_length=40)
    precio_unitario: Decimal = Field(sa_column=money_column())
    subtotal: Decimal = Field(sa_column=money_column())


class GastoDetalle(GastoDetalleBase, IdMixin, table=True):
    __tablename__ = "gasto_detalle"


class GastoDetalleCreate(GastoDetalleBase):
    pass


class GastoDetalleRead(GastoDetalleBase):
    id: int


class GastoDocumento(IdMixin, table=True):
    __tablename__ = "gasto_documento"

    gasto_id: Optional[int] = Field(
        default=None, foreign_key="gasto.id", ondelete="SET NULL", index=True
    )
    nombre_archivo: str = Field(max_length=255)
    archivo_url: str = Field(max_length=500)
    contenido_sha256: str = Field(index=True, unique=True, max_length=64)
    tipo_contenido: str = Field(max_length=120)
    estado: str = Field(default="confirmado", max_length=30)
    motor_lectura: Optional[str] = Field(default=None, max_length=50)
    qr_contenido: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    texto_extraido: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    datos_extraidos: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    confianza: Optional[Decimal] = Field(
        default=None, sa_column=Column(Numeric(5, 4), nullable=True)
    )
    created_at: datetime = timestamp_field()
    updated_at: datetime = timestamp_field()
