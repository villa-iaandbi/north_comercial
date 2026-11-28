import hashlib
import re
from decimal import Decimal
from typing import Optional

from django.db import models


def _clave_tenant(token: Optional[str], valor: Optional[str]) -> str:
    """
    Llave primaria por tenant para tablas cuya PK es un código de negocio:
    evita colisiones entre empresas ('CJ01-1' o 'DEV-CJ01-1' existe en todas).
    Sin token devuelve el valor tal cual.
    """
    val = str(valor or '').strip()
    tok = str(token or '').strip()
    if not tok or not val:
        return val
    prefijo = f"{hashlib.sha1(tok.encode('utf-8')).hexdigest()[:8]}~"
    if val.startswith(prefijo):
        return val
    return f"{prefijo}{val}"

class PosTurno(models.Model):
    id_turno = models.BigAutoField(primary_key=True)
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    caja_id = models.CharField(max_length=20, default='CAJA-01')
    usuario = models.CharField(max_length=50, default='cajero')
    base_economica = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    fch_apertura = models.DateTimeField(auto_now_add=True)
    fch_cierre = models.DateTimeField(null=True, blank=True)
    estado = models.CharField(max_length=15, default='ABIERTO') # 'ABIERTO', 'CERRADO'
    tot_ventas_efectivo = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    tot_ventas_tarjeta = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    tot_ventas_transferencia = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    id_documento_cierre = models.CharField(max_length=20, null=True, blank=True)

    def __str__(self):
        return f"Turno #{self.id_turno} ({self.caja_id}) - {self.estado}"


class PosTicketHeader(models.Model):
    # PK = ticket_id; con tenant se guarda como '<hash8>~<ticket_id>' (ver pos.views._clave_tenant).
    ticket_id = models.CharField(max_length=80, primary_key=True)
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    turno = models.ForeignKey(PosTurno, on_delete=models.CASCADE, related_name='tickets')
    id_tercero = models.CharField(max_length=20, default='222222222222')
    nom_tercero = models.CharField(max_length=200, default='VENTAS MASIVAS (CONSUMIDOR FINAL)')
    fch_ticket = models.DateTimeField()
    tot_mercancia = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    tot_iva = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    tot_ticket = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    descuento_promocion = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    pago_efectivo = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    pago_tarjeta = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    pago_transferencia = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    pago_puntos = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    pago_bono = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    codigo_bono_redimido = models.CharField(max_length=250, blank=True, default='')
    puntos_ganados = models.IntegerField(default=0)
    puntos_redimidos_ticket = models.IntegerField(default=0)
    cambio = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    # Respuesta del datáfono TEF (pago con tarjeta)
    tef_aprobacion = models.CharField(max_length=50, blank=True, default='')
    tef_franquicia = models.CharField(max_length=50, blank=True, default='')
    tef_ultimos4 = models.CharField(max_length=10, blank=True, default='')
    tef_recibo = models.CharField(max_length=50, blank=True, default='')
    tef_respuesta_raw = models.TextField(blank=True, default='')
    sync_status = models.BooleanField(default=True)
    consolidado_cierre = models.BooleanField(default=False)

    @property
    def numero_ticket(self):
        """Número visible del tiquete (sin el prefijo interno de tenant)."""
        return re.sub(r'^[0-9a-f]{8}~', '', self.ticket_id or '')

    def __str__(self):
        return f"Ticket {self.ticket_id} - ${self.tot_ticket}"


class PosTicketDetail(models.Model):
    ticket = models.ForeignKey(PosTicketHeader, on_delete=models.CASCADE, related_name='items')
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    id_articulo = models.CharField(max_length=15)
    referencia = models.CharField(max_length=30, blank=True, default='')
    nom_articulo = models.CharField(max_length=150)
    cantidad = models.DecimalField(max_digits=12, decimal_places=2)
    vlr_unitario = models.DecimalField(max_digits=15, decimal_places=2)
    porc_descuento = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0'))
    # Descuento de promoción en COP asignado a ESTA línea (0 = sin promoción). Valor exacto del POS.
    descuento_valor = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    porc_iva = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0'))
    vlr_iva = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    tot_linea = models.DecimalField(max_digits=15, decimal_places=2)
    # Agrupación de artículos compuestos / anchetas
    grupo_compuesto = models.CharField(max_length=120, blank=True, default='')

    def __str__(self):
        return f"{self.id_articulo} x {self.cantidad}"


# ==========================================
# PROMOCIONES Y FIDELIZACIÓN (CAPÍTULO 7)
# ==========================================

class PrPromocion(models.Model):
    id_promocion = models.BigAutoField(primary_key=True)
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    nom_promocion = models.CharField(max_length=150)
    fch_inicio = models.DateTimeField()
    fch_fin = models.DateTimeField()
    activo = models.BooleanField(default=True)
    prioridad = models.IntegerField(default=1)

    # --- Motor de promociones v2 (todos con default seguro: no rompen registros existentes) ---
    ALCANCE_CHOICES = [
        ('TODA_TIENDA', 'Toda la tienda'),
        ('GRUPO', 'Grupo / Marca'),
        ('LINEA', 'Línea'),
        ('PRODUCTO', 'Un producto'),
        ('SELECCION_PRODUCTOS', 'Varios productos'),
    ]
    TIPO_BENEFICIO_CHOICES = [
        ('DESCUENTO_PORC', 'Porcentaje de descuento (%)'),
        ('DESCUENTO_VALOR', 'Valor fijo ($)'),
        ('N_ESIMA_UNIDAD', 'N-ésima unidad (Ej: 2da al 50%, 2x1, 3x2)'),
    ]
    # Días de vigencia semanal: "0,1,2,3,4,5,6" (0=Lunes ... 6=Domingo). Vacío = todos los días.
    dias_semana = models.CharField(max_length=20, blank=True, default='')
    monto_minimo = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    alcance = models.CharField(max_length=30, choices=ALCANCE_CHOICES, default='TODA_TIENDA')
    # IDs separados por coma según el alcance (ID_GRUPO / ID_LINEA / ID_ARTICULO). Vacío si TODA_TIENDA.
    alcance_valores = models.TextField(blank=True, default='')
    tipo_beneficio = models.CharField(max_length=30, choices=TIPO_BENEFICIO_CHOICES, default='DESCUENTO_PORC')
    # % en escala 0-100 (DESCUENTO_PORC y N_ESIMA_UNIDAD) o monto en $ (DESCUENTO_VALOR).
    valor_beneficio = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # N_ESIMA_UNIDAD: 2 = 2da unidad / 2x1, 3 = 3x2, etc.
    cada_n_unidades = models.PositiveSmallIntegerField(default=2)

    def __str__(self):
        return f"Promoción: {self.nom_promocion}"


class PrCondicion(models.Model):
    TIPO_CONDICION_CHOICES = (
        ('MONTO_MINIMO', 'Monto Mínimo de Compra'),
        ('PRODUCTO', 'Producto Específico'),
        ('CLIENTE', 'Cliente Específico'),
    )
    id_condicion = models.BigAutoField(primary_key=True)
    promocion = models.ForeignKey(PrPromocion, on_delete=models.CASCADE, related_name='condiciones')
    tipo_condicion = models.CharField(max_length=30, choices=TIPO_CONDICION_CHOICES)
    valor_condicion = models.CharField(max_length=100) # ej: '50000', 'ART-101', '222222222222'
    cantidad_minima = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('1'))

    def __str__(self):
        return f"Condición {self.tipo_condicion}: {self.valor_condicion}"


class PrAccion(models.Model):
    TIPO_ACCION_CHOICES = (
        ('DESCUENTO_PORC', 'Porcentaje de Descuento (%)'),
        ('DESCUENTO_VALOR', 'Valor Fijo de Descuento ($ COP)'),
        ('REGALO', 'Artículo de Regalo ($0 COP)'),
    )
    id_accion = models.BigAutoField(primary_key=True)
    promocion = models.ForeignKey(PrPromocion, on_delete=models.CASCADE, related_name='acciones')
    tipo_accion = models.CharField(max_length=30, choices=TIPO_ACCION_CHOICES)
    valor_accion = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0'))
    id_articulo_regalo = models.CharField(max_length=20, null=True, blank=True)

    def __str__(self):
        return f"Acción {self.tipo_accion}: {self.valor_accion}"


class PosPuntosCliente(models.Model):
    # PK = id_tercero; con tenant se guarda como '<hash8>~<id_tercero>' (ver pos.views._clave_tenant).
    id_tercero = models.CharField(max_length=40, primary_key=True)
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    puntos_saldo = models.IntegerField(default=0)
    puntos_acumulados = models.IntegerField(default=0)
    puntos_redimidos = models.IntegerField(default=0)
    fch_actualizacion = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Puntos Cliente {self.id_tercero}: {self.puntos_saldo} pts"


# ==========================================
# DEVOLUCIONES POS, NOTAS CRÉDITO Y BONOS (SPEC-016 v2.0)
# ==========================================

class PosDevolucionHeader(models.Model):
    devolucion_id = models.CharField(max_length=160, primary_key=True)
    numero_devolucion = models.CharField(max_length=60, db_index=True)
    sin_factura = models.BooleanField(default=False)
    ticket_origen = models.ForeignKey(
        PosTicketHeader,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='devoluciones',
    )
    turno = models.ForeignKey(
        PosTurno,
        on_delete=models.PROTECT,
        related_name='devoluciones',
    )
    caja_id = models.CharField(max_length=20)
    id_sistema = models.CharField(max_length=30, default='1')
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    fecha_devolucion = models.DateTimeField()
    cajero_username = models.CharField(max_length=100, blank=True, default='')
    supervisor_username = models.CharField(max_length=100)
    id_tercero_cliente = models.CharField(max_length=40, blank=True, default='')
    causal_codigo = models.CharField(max_length=30)
    destino_inventario = models.CharField(max_length=20)
    modo_liquidacion = models.CharField(max_length=20)
    observacion = models.TextField()
    tot_mercancia = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    tot_iva = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    tot_impoconsumo = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    tot_devolucion = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    monto_efectivo_entregado = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    monto_bono_generado = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    consolidado_cierre = models.BooleanField(default=False, db_index=True)
    fecha_consolidacion = models.DateTimeField(null=True, blank=True)
    id_documento_cierre_nc = models.CharField(max_length=60, blank=True, default='')

    def save(self, *args, **kwargs):
        if not self.devolucion_id and self.numero_devolucion:
            self.devolucion_id = _clave_tenant(self.token_empresa, self.numero_devolucion)
        elif self.devolucion_id and self.token_empresa:
            self.devolucion_id = _clave_tenant(self.token_empresa, self.devolucion_id)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Devolución {self.numero_devolucion} (${self.tot_devolucion})"


class PosDevolucionDetail(models.Model):
    devolucion = models.ForeignKey(
        PosDevolucionHeader,
        on_delete=models.CASCADE,
        related_name='detalles',
    )
    ticket_detail_origen = models.ForeignKey(
        PosTicketDetail,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='devoluciones_detalle',
    )
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    id_sistema = models.CharField(max_length=30, default='1')
    id_articulo = models.CharField(max_length=60)
    cod_articulo = models.CharField(max_length=60)
    descripcion = models.CharField(max_length=255)
    unidad_medida = models.CharField(max_length=30, blank=True, default='')
    cantidad_devuelta = models.DecimalField(max_digits=12, decimal_places=3)
    precio_unitario_neto = models.DecimalField(max_digits=14, decimal_places=2)
    porcentaje_iva = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0'))
    vlr_iva = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    vlr_impoconsumo = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'))
    subtotal_neto = models.DecimalField(max_digits=14, decimal_places=2)
    total_linea = models.DecimalField(max_digits=14, decimal_places=2)

    def __str__(self):
        return f"Dev {self.devolucion_id}: {self.id_articulo} x {self.cantidad_devuelta}"


class PosBonoCliente(models.Model):
    bono_id = models.CharField(max_length=160, primary_key=True)
    codigo_bono = models.CharField(max_length=60, db_index=True)
    codigo_seguridad = models.CharField(max_length=16, blank=True, default='')
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    id_sistema = models.CharField(max_length=30, default='1')
    devolucion_origen = models.OneToOneField(
        PosDevolucionHeader,
        on_delete=models.PROTECT,
        related_name='bono_generado',
    )
    id_tercero = models.CharField(max_length=40, blank=True, default='')
    valor_inicial = models.DecimalField(max_digits=14, decimal_places=2)
    saldo_disponible = models.DecimalField(max_digits=14, decimal_places=2)
    estado = models.CharField(max_length=20, default='ACTIVO', db_index=True)
    fecha_emision = models.DateTimeField()
    fecha_vencimiento = models.DateField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['token_empresa', 'codigo_bono'],
                name='uq_pos_bono_tenant_codigo',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.bono_id and self.codigo_bono:
            self.bono_id = _clave_tenant(self.token_empresa, self.codigo_bono)
        elif self.bono_id and self.token_empresa:
            self.bono_id = _clave_tenant(self.token_empresa, self.bono_id)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Bono {self.codigo_bono} ({self.estado}) - Saldo: ${self.saldo_disponible}"


class PosBonoRedencion(models.Model):
    bono = models.ForeignKey(
        PosBonoCliente,
        on_delete=models.PROTECT,
        related_name='redenciones',
    )
    ticket_destino = models.ForeignKey(
        PosTicketHeader,
        on_delete=models.PROTECT,
        related_name='bonos_redimidos',
    )
    token_empresa = models.CharField(max_length=100, default='', db_index=True)
    id_sistema = models.CharField(max_length=30, default='1')
    valor_redimido = models.DecimalField(max_digits=14, decimal_places=2)
    fecha_redencion = models.DateTimeField()

    def __str__(self):
        return f"Redención {self.bono_id} -> {self.ticket_destino_id}: ${self.valor_redimido}"


class TsCaja(models.Model):
    ESTADOS = (('A', 'Activa'), ('I', 'Inactiva'))

    id_caja = models.CharField(max_length=8, primary_key=True, db_column='ID_CAJA')
    cod_caja = models.CharField(max_length=20, db_column='COD_CAJA')
    descripcion = models.CharField(max_length=100, db_column='DESCRIPCION')
    id_bodega = models.CharField(max_length=10, db_column='ID_BODEGA')
    id_centro_costo = models.CharField(max_length=10, db_column='ID_CENTRO_COSTO')
    id_tipo_documento = models.CharField(max_length=10, db_column='ID_TIPO_DOCUMENTO')
    id_doc_consecutivo = models.CharField(max_length=20, db_column='ID_DOC_CONSECUTIVO')
    estado = models.CharField(max_length=1, default='A', choices=ESTADOS, db_column='ESTADO')

    # Resolución DIAN y control de consecutivo por caja (offline-first).
    num_resolucion = models.CharField(max_length=50, null=True, blank=True, db_column='NUM_RESOLUCION')
    fch_expedicion = models.DateField(null=True, blank=True, db_column='FCH_EXPEDICION')
    fch_vencimiento = models.DateField(null=True, blank=True, db_column='FCH_VENCIMIENTO')
    prefijo = models.CharField(max_length=15, null=True, blank=True, db_column='PREFIJO')
    rango_inicial = models.BigIntegerField(null=True, blank=True, default=1, db_column='RANGO_INICIAL')
    rango_final = models.BigIntegerField(null=True, blank=True, default=0, db_column='RANGO_FINAL')
    consecutivo_actual = models.BigIntegerField(null=True, blank=True, default=0, db_column='CONSECUTIVO_ACTUAL')
    clave_tecnica = models.CharField(max_length=100, null=True, blank=True, db_column='CLAVE_TECNICA')

    class Meta:
        managed = False
        db_table = 'TS_CAJAS'
        ordering = ['id_caja']

    def save(self, *args, **kwargs):
        if self._state.adding:
            kwargs.setdefault('force_insert', True)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.cod_caja} - {self.descripcion}"
