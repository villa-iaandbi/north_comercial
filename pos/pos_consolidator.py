import logging
import re
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from django.db import router, transaction
from django.utils import timezone

from core.tenant import get_oracle_connection
from pos.models import PosTurno, PosTicketHeader
from services.legacy_repository import get_system_parameter  # noqa: F401  (se conserva: los tests parchean este nombre)

logger = logging.getLogger(__name__)

CERO = Decimal('0')
CENT = Decimal('0.01')
PESO = Decimal('1')
CIEN = Decimal('100')
TOLERANCIA_AJUSTE = Decimal('10')
TERCERO_POS = '222222222222'
ESTADO_DOC_GRABADO = 'GRABADO'
TERMINAL_POS = 'NORTH-LOCAL'
GRAVAMENES_PLANTILLA = ('1', '2', '3', '4', '5')


# ----------------------------------------------------------------------
# Utilidades numéricas / serialización
# ----------------------------------------------------------------------
def _dec(valor):
    """Decimal seguro desde int/float/str/Decimal/None."""
    if valor is None:
        return CERO
    if isinstance(valor, Decimal):
        return valor
    return Decimal(str(valor))


def _r0(valor):
    """Redondeo half-up al peso entero."""
    return _dec(valor).quantize(PESO, rounding=ROUND_HALF_UP)


def _r2(valor):
    """Redondeo half-up a 2 decimales."""
    return _dec(valor).quantize(CENT, rounding=ROUND_HALF_UP)


def _txt(valor):
    """Texto limpio (Oracle CHAR rellena con espacios); '' si es None."""
    return str(valor).strip() if valor is not None else ''


def _fmt_cop(valor):
    """Pesos colombianos para mensajes: $700.859 (miles con punto, sin decimales)."""
    entero = int(_r0(valor))
    signo = '-' if entero < 0 else ''
    return signo + '$' + '{:,}'.format(abs(entero)).replace(',', '.')


def _chunks(secuencia, tamano=900):
    """Trozos de a 900 (Oracle 11g limita las listas IN a 1000 elementos)."""
    secuencia = list(secuencia)
    for pos in range(0, len(secuencia), tamano):
        yield secuencia[pos:pos + tamano]


def _json_safe(obj):
    """Convierte recursivamente Decimal -> float y fechas -> ISO para JsonResponse."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


# ----------------------------------------------------------------------
# Lecturas Oracle (solo lectura)
# ----------------------------------------------------------------------
def _normalizar_id_sistema_doors(id_sistema):
    """
    Normaliza el id_sistema recibido de la sesión multi-tenant al código de sistema de Oracle Doors.
    Si viene vacío o con un NIT (ej. '828.000.810-3' de north_configuraciones) retorna '1'.
    """
    val = str(id_sistema or '').strip()
    if not val or len(val) > 4 or '.' in val or '-' in val:
        return '1'
    return val


def _leer_parametro_car(oracle, parametro, id_sistema):
    """PARAMETRO_CAR(parametro, SYSDATE, id_sistema) de Oracle; '' si no está configurado."""
    with oracle.cursor() as cursor:
        cursor.execute("SELECT PARAMETRO_CAR(%s, SYSDATE, %s) FROM DUAL", [parametro, id_sistema])
        row = cursor.fetchone()
    return str(row[0]).strip() if row and row[0] is not None else ''


def _preparar_tipo_doc_tef(oracle, id_sistema, id_ano):
    """
    Resuelve (solo lectura) el tipo de documento y la plantilla contable de los vouchers TEF.
    COD_POS_TEF -> CO_TIPO_DOCUMENTOS (cod_tipo_documento -> id_tipo_documento) -> CO_PLANTILLAS -> CO_PLANTILLA_ITEMS.
    Lanza ValueError (antes de escribir nada) si falta algún eslabón.
    """
    cod_tef = _leer_parametro_car(oracle, 'COD_POS_TEF', id_sistema)
    if not cod_tef:
        raise ValueError(
            "Cierre Z abortado: el parámetro COD_POS_TEF no está configurado (vacío) en SG_PARAMETROS. "
            "Hay ventas con tarjeta (TEF) y no se puede generar su documento contable."
        )

    with oracle.cursor() as cursor:
        cursor.execute(
            "SELECT td.ID_TIPO_DOCUMENTO FROM CO_TIPO_DOCUMENTOS td "
            "WHERE td.COD_TIPO_DOCUMENTO = %s AND td.ID_SISTEMA = %s AND td.ID_ANO = %s",
            [cod_tef, id_sistema, id_ano]
        )
        row = cursor.fetchone()
        # Igual que facturación masiva: si no hay equivalencia por código se usa el valor como ID.
        id_tipo_doc = _txt(row[0]) if row else cod_tef

        cursor.execute(
            "SELECT pl.ID_PLANTILLA, pl.ID_DOC_CONSECUTIVO FROM CO_PLANTILLAS pl "
            "WHERE pl.ID_TIPO_DOCUMENTO = %s ORDER BY pl.ID_PLANTILLA",
            [id_tipo_doc]
        )
        plantilla = cursor.fetchone()
        if not plantilla:
            raise ValueError(
                f"Cierre Z abortado: no hay plantilla en CO_PLANTILLAS para el tipo de documento TEF "
                f"'{id_tipo_doc}' (COD_POS_TEF='{cod_tef}')."
            )
        id_plantilla = _txt(plantilla[0])
        id_doc_consec_plantilla = _txt(plantilla[1]) or None

        cursor.execute(
            "SELECT pli.DEBE_HABER, pli.ID_CENTRO_COSTO, pli.ID_CUENTA, pli.CAMPO FROM CO_PLANTILLA_ITEMS pli "
            "WHERE pli.ID_PLANTILLA = %s ORDER BY pli.ORDEN, pli.ID_ITEM",
            [id_plantilla]
        )
        items = [
            {'debe_haber': r[0], 'id_centro_costo': r[1], 'id_cuenta': r[2], 'campo': r[3]}
            for r in cursor.fetchall()
        ]

    if not any(i['debe_haber'] == 'D' for i in items) or not any(i['debe_haber'] == 'H' for i in items):
        raise ValueError(
            f"Cierre Z abortado: la plantilla {id_plantilla} del tipo TEF '{id_tipo_doc}' debe tener "
            f"al menos una línea Débito y una Crédito (Datáfonos en Tránsito POS vs Caja POS)."
        )
    if any(i['debe_haber'] not in ('D', 'H') or not i['id_cuenta'] for i in items):
        raise ValueError(
            f"Cierre Z abortado: la plantilla {id_plantilla} contiene líneas sin DEBE_HABER o sin cuenta."
        )
    if sum(1 for i in items if i['debe_haber'] == 'D') != sum(1 for i in items if i['debe_haber'] == 'H'):
        raise ValueError(
            f"Cierre Z abortado: la plantilla {id_plantilla} del tipo TEF '{id_tipo_doc}' no balancea "
            f"(distinto número de líneas Débito y Crédito); el voucher TEF lleva el mismo valor en cada línea."
        )
    return {
        'cod': cod_tef, 'id_tipo_documento': id_tipo_doc, 'id_plantilla': id_plantilla,
        'id_doc_consecutivo': id_doc_consec_plantilla, 'items': items,
    }


def _consecutivo_tipo_doc(oracle, id_tipo_doc, id_doc_consecutivo=None):
    """
    Número de documento vía PL/SQL CONSECUTIVO_TIPO_DOC (mismo mecanismo de facturación masiva),
    en la conexión/transacción del tenant. Retorna (num_documento, id_doc_consecutivo).
    """
    oracle.ensure_connection()
    raw_cursor = oracle.connection.cursor()
    try:
        out_val = raw_cursor.var(str, 50)
        raw_cursor.callproc('CONSECUTIVO_TIPO_DOC', [id_tipo_doc, id_doc_consecutivo, out_val])
        numero = out_val.getvalue()
        id_consec = id_doc_consecutivo
        if not id_consec:
            raw_cursor.execute(
                "SELECT tdc.ID_DOC_CONSECUTIVO FROM CO_TIPO_DOC_CONSECUTIVOS tdc "
                "WHERE tdc.ID_TIPO_DOCUMENTO = :1 AND ROWNUM = 1", [id_tipo_doc]
            )
            row = raw_cursor.fetchone()
            id_consec = row[0] if row else None
    finally:
        raw_cursor.close()
    if not numero:
        raise ValueError(
            f"Cierre Z abortado: CONSECUTIVO_TIPO_DOC no devolvió número para el tipo '{id_tipo_doc}'. "
            f"Verifique que el tipo de documento tenga un consecutivo asociado."
        )
    return str(numero), id_consec


def _buscar_cierre_existente(oracle, turno, id_sistema):
    """Documento Z ya grabado en Oracle para este turno (idempotencia): (id_documento, num_documento) o None."""
    with oracle.cursor() as cursor:
        cursor.execute(
            "SELECT doc.ID_DOCUMENTO, doc.NUM_DOCUMENTO FROM CO_DOCUMENTOS doc "
            "WHERE doc.ESTADO_DOC = %s AND doc.ID_SISTEMA = %s AND doc.OBSER LIKE %s AND ROWNUM = 1",
            [ESTADO_DOC_GRABADO, id_sistema, f"CIERRE Z TURNO #{turno.id_turno} %"]
        )
        row = cursor.fetchone()
    return (_txt(row[0]), _txt(row[1])) if row else None


def _leer_caja(oracle, caja_id):
    """
    TS_CAJAS de la caja del turno. Resuelve por ID_CAJA o COD_CAJA exactos (con TRIM) y también el formato
    heredado 'CAJA-01' (se prueba además sin el prefijo 'CAJA-').
    """
    raw = _txt(caja_id)
    sin_prefijo = re.sub(r'^CAJA[-_\s]*', '', raw, flags=re.IGNORECASE).strip()
    with oracle.cursor() as cursor:
        cursor.execute(
            "SELECT caja.ID_CAJA, caja.COD_CAJA, caja.ID_BODEGA, caja.ID_CENTRO_COSTO, caja.ID_TIPO_DOCUMENTO, "
            "caja.ID_DOC_CONSECUTIVO FROM TS_CAJAS caja "
            "WHERE TRIM(caja.ID_CAJA) IN (%s, %s) OR TRIM(caja.COD_CAJA) IN (%s, %s) "
            "ORDER BY CASE WHEN TRIM(caja.ID_CAJA) = %s THEN 0 ELSE 1 END, "
            "CASE WHEN TRIM(caja.COD_CAJA) = %s THEN 0 ELSE 1 END, "
            "CASE WHEN TRIM(caja.COD_CAJA) = %s THEN 0 ELSE 1 END, "
            "CASE WHEN caja.ESTADO = 'A' THEN 0 ELSE 1 END",
            [raw, sin_prefijo, raw, sin_prefijo, raw, raw, sin_prefijo]
        )
        row = cursor.fetchone()
    if not row:
        raise ValueError(
            f"Cierre Z abortado: la caja '{caja_id}' del turno no existe en TS_CAJAS (ID_CAJA / COD_CAJA)."
        )
    return {
        'id_caja': _txt(row[0]), 'cod_caja': _txt(row[1]), 'id_bodega': _txt(row[2]), 'id_centro_costo': _txt(row[3]),
        'id_tipo_documento': _txt(row[4]), 'id_doc_consecutivo': _txt(row[5]),
    }


def _resolver_tipo_doc_z(oracle, valor_tipo, id_sistema, id_ano, por_codigo=True):
    """
    CO_TIPO_DOCUMENTOS (ID_SISTEMA + ID_ANO) del tipo Z. ValueError si no existe.
    por_codigo=True : valor_tipo es COD_TIPO_DOCUMENTO (parámetro COD_POS).
    por_codigo=False: valor_tipo es ID_TIPO_DOCUMENTO (TS_CAJAS.ID_TIPO_DOCUMENTO).
    """
    if por_codigo:
        sql = (
            "SELECT td.ID_TIPO_DOCUMENTO, td.COD_TIPO_DOCUMENTO FROM CO_TIPO_DOCUMENTOS td "
            "WHERE td.ID_SISTEMA = %s AND td.ID_ANO = %s AND TRIM(td.COD_TIPO_DOCUMENTO) = %s"
        )
    else:
        sql = (
            "SELECT td.ID_TIPO_DOCUMENTO, td.COD_TIPO_DOCUMENTO FROM CO_TIPO_DOCUMENTOS td "
            "WHERE td.ID_SISTEMA = %s AND td.ID_ANO = %s AND TRIM(td.ID_TIPO_DOCUMENTO) = %s"
        )
    with oracle.cursor() as cursor:
        cursor.execute(sql, [id_sistema, id_ano, str(valor_tipo).strip()])
        row = cursor.fetchone()
    if not row:
        if por_codigo:
            raise ValueError(
                f"Cierre Z abortado: no existe un tipo de documento con COD_TIPO_DOCUMENTO='{valor_tipo}' "
                f"(parámetro COD_POS) en CO_TIPO_DOCUMENTOS para ID_SISTEMA={id_sistema} e ID_ANO={id_ano}."
            )
        raise ValueError(
            f"Cierre Z abortado: no existe el ID_TIPO_DOCUMENTO='{valor_tipo}' (TS_CAJAS.ID_TIPO_DOCUMENTO) "
            f"en CO_TIPO_DOCUMENTOS para ID_SISTEMA={id_sistema} e ID_ANO={id_ano}."
        )
    return _txt(row[0]), _txt(row[1])


def _leer_plantilla(oracle, id_tipo_doc):
    """Plantilla contable del tipo de documento (o None si el tipo no tiene)."""
    with oracle.cursor() as cursor:
        cursor.execute(
            "SELECT pl.ID_PLANTILLA, pl.ID_DOC_CONSECUTIVO FROM CO_PLANTILLAS pl "
            "WHERE pl.ID_TIPO_DOCUMENTO = %s ORDER BY pl.ID_PLANTILLA",
            [id_tipo_doc]
        )
        pl_row = cursor.fetchone()
        if not pl_row:
            return None
        id_plantilla = _txt(pl_row[0])
        cursor.execute(
            "SELECT pli.DEBE_HABER, pli.ID_CENTRO_COSTO, pli.ID_CUENTA, pli.CAMPO FROM CO_PLANTILLA_ITEMS pli "
            "WHERE pli.ID_PLANTILLA = %s ORDER BY pli.ORDEN, pli.ID_ITEM",
            [id_plantilla]
        )
        items = [
            {'debe_haber': _txt(r[0]).upper(), 'id_centro_costo': _txt(r[1]), 'id_cuenta': _txt(r[2]),
             'campo': _txt(r[3]).upper()}
            for r in cursor.fetchall()
        ]
    if not items:
        return None
    return {'id_plantilla': id_plantilla, 'id_doc_consecutivo': _txt(pl_row[1]), 'items': items}


def _resolver_consecutivo_z(oracle, id_tipo_doc, cod_tipo, caja, plantilla):
    """
    ID_DOC_CONSECUTIVO del tipo Z, o '' si el tipo no tiene consecutivo configurado (entonces
    NUM_DOCUMENTO = ID_DOCUMENTO). Orden: TS_CAJAS (si es del mismo tipo), plantilla, CO_TIPO_DOC_CONSECUTIVOS.
    Solo lectura.
    """
    if caja['id_doc_consecutivo'] and caja['id_tipo_documento'] in (id_tipo_doc, cod_tipo):
        return caja['id_doc_consecutivo']
    if plantilla and plantilla['id_doc_consecutivo']:
        return plantilla['id_doc_consecutivo']
    with oracle.cursor() as cursor:
        cursor.execute(
            "SELECT tdc.ID_DOC_CONSECUTIVO FROM CO_TIPO_DOC_CONSECUTIVOS tdc "
            "WHERE tdc.ID_TIPO_DOCUMENTO = %s AND ROWNUM = 1",
            [id_tipo_doc]
        )
        row = cursor.fetchone()
    return _txt(row[0]) if row else ''


def _resolver_vendedor_caja(oracle, caja):
    """
    Vendedor del Cierre Z derivado de la caja (formato CJ01..CJ99 en COD_CAJA / ID_CAJA) y validado en
    CT_VENDEDORES. Retorna (id_vendedor, cod_vendedor). Solo lectura.
    """
    base = _txt(caja.get('cod_caja')) or _txt(caja.get('id_caja'))
    if base.isdigit():
        cod_vend = f"CJ{int(base):02d}"
    elif base.upper().startswith('CJ') and base[2:].strip().isdigit():
        cod_vend = f"CJ{int(base[2:].strip()):02d}"
    else:
        cod_vend = base.upper()
    with oracle.cursor() as cursor:
        cursor.execute(
            "SELECT vend.ID_VENDEDOR, vend.COD_VENDEDOR FROM CT_VENDEDORES vend "
            "WHERE TRIM(vend.COD_VENDEDOR) = %s OR TRIM(vend.ID_VENDEDOR) = %s "
            "ORDER BY CASE WHEN TRIM(vend.COD_VENDEDOR) = %s THEN 0 ELSE 1 END",
            [cod_vend, cod_vend, cod_vend]
        )
        row = cursor.fetchone()
    if not row:
        raise ValueError(f"Cierre Z abortado: no existe el vendedor '{cod_vend}' en CT_VENDEDORES para la caja '{base}'.")
    return _txt(row[0]), cod_vend


def _cargar_configuracion(oracle, turno, id_sistema, id_ano, totales):
    """
    Configuración estricta del Cierre Z (solo lectura): TS_CAJAS + PARAMETRO_CAR + tipo de documento + plantilla.
    Acumula TODOS los faltantes y lanza un único ValueError antes de escribir nada.
    """
    caja = _leer_caja(oracle, turno.caja_id)
    faltantes = []

    def param(nombre):
        try:
            return _leer_parametro_car(oracle, nombre, id_sistema)
        except Exception as exc:
            raise ValueError(f"Cierre Z abortado: no se pudo leer el parámetro {nombre} (PARAMETRO_CAR): {exc}")

    cod_pos_param = param('COD_POS')
    valor_tipo, por_codigo = '', True
    if cod_pos_param:
        valor_tipo, por_codigo = cod_pos_param, True
    elif caja['id_tipo_documento']:
        valor_tipo, por_codigo = caja['id_tipo_documento'], False
    else:
        faltantes.append("COD_POS (y TS_CAJAS.ID_TIPO_DOCUMENTO vacío)")

    id_bodega = caja['id_bodega']
    if not id_bodega:
        faltantes.append('TS_CAJAS.ID_BODEGA')
    id_centro_costo = caja['id_centro_costo']
    if not id_centro_costo:
        faltantes.append('TS_CAJAS.ID_CENTRO_COSTO')

    cuentas = {
        'caja': param('POS_CTA_CAJA'), 'ventas': param('POS_CTA_VENTAS'), 'iva': param('POS_CTA_IVA'),
        'inc': param('POS_CTA_INC'), 'ajuste': param('POS_CTA_AJUSTE'),
    }

    if faltantes:
        raise ValueError("Cierre Z abortado: configuración incompleta en TS_CAJAS / SG_PARAMETROS: " + ', '.join(faltantes))

    id_vendedor, cod_vendedor = _resolver_vendedor_caja(oracle, caja)
    id_tipo_doc, cod_tipo_doc = _resolver_tipo_doc_z(oracle, valor_tipo, id_sistema, id_ano, por_codigo=por_codigo)
    plantilla = _leer_plantilla(oracle, id_tipo_doc)

    if plantilla is None:
        # Asiento por defecto: las cuentas POS_CTA_* son obligatorias según lo que se va a contabilizar.
        if not cuentas['caja']:
            faltantes.append('POS_CTA_CAJA')
        if not cuentas['ventas']:
            faltantes.append('POS_CTA_VENTAS')
        if totales['iva_red'] > CERO and not cuentas['iva']:
            faltantes.append('POS_CTA_IVA (hay IVA en las ventas)')
        if totales['inc_red'] > CERO and not cuentas['inc']:
            faltantes.append('POS_CTA_INC (hay impoconsumo en las ventas)')
    elif not cuentas['caja'] and not any(pi['campo'] in ('CAJA', 'CXC') and pi['id_cuenta'] for pi in plantilla['items']):
        faltantes.append('POS_CTA_CAJA (la plantilla tampoco trae cuenta para CAJA/CXC)')
    if faltantes:
        raise ValueError(
            f"Cierre Z abortado: parámetros obligatorios no configurados en SG_PARAMETROS: {', '.join(faltantes)}."
        )

    id_doc_consecutivo = _resolver_consecutivo_z(oracle, id_tipo_doc, cod_tipo_doc, caja, plantilla)
    return {
        'caja': caja, 'cod_tipo_doc': cod_tipo_doc, 'id_tipo_documento': id_tipo_doc, 'plantilla': plantilla,
        'id_vendedor': id_vendedor, 'cod_vendedor': cod_vendedor, 'id_bodega': id_bodega, 'id_centro_costo': id_centro_costo,
        'cuentas': cuentas, 'id_doc_consecutivo': id_doc_consecutivo, 'usa_consecutivo': bool(id_doc_consecutivo),
    }


def _columnas_tabla(oracle, tabla):
    """Columnas (en mayúsculas) de una tabla del esquema actual según USER_TAB_COLUMNS; set vacío si falla."""
    try:
        with oracle.cursor() as cursor:
            cursor.execute("SELECT utc.COLUMN_NAME FROM USER_TAB_COLUMNS utc WHERE utc.TABLE_NAME = %s", [tabla.upper()])
            return {_txt(r[0]).upper() for r in cursor.fetchall()}
    except Exception as exc:
        logger.warning(f"Cierre Z: no se pudo leer USER_TAB_COLUMNS de {tabla}: {exc}")
        return set()


def _cargar_maestros(oracle, ids_articulos):
    """
    Precarga en lote (sin N+1) IN_ARTICULOS, IN_ARTICULO_UNIDAD_MEDIDAS e IN_GRAVAMENES.
    Retorna (articulos, unidades, gravamenes).

    - 'referencia' del maestro: IN_ARTICULOS.REFERENCIA o COD_ARTICULO si existe la columna (USER_TAB_COLUMNS); '' si no.
    - Unidad: prioriza TRIM(TIPO_UNIDAD_MEDIDA) = 'J' (unidad base), luego CONVERSION = 1 y por último la primera.
    """
    articulos = {}
    unidad_base = {}
    unidad_conv1 = {}
    unidad_primera = {}
    gravamenes = {}
    ids = sorted(set(ids_articulos))

    cols_art = _columnas_tabla(oracle, 'IN_ARTICULOS')
    col_ref = next((c for c in ('REFERENCIA', 'COD_ARTICULO') if c in cols_art), None)
    sel_ref = f", art.{col_ref}" if col_ref else ''

    with oracle.cursor() as cursor:
        for lote in _chunks(ids):
            marcadores = ','.join(['%s'] * len(lote))
            cursor.execute(
                "SELECT art.ID_ARTICULO, art.NOM_ARTICULO, art.ID_GRAVAMEN, art.VLR_PROMEDIO, "
                f"art.VLR_REPOSICION, art.EXISTENCIA, art.IMPOCONSUMO{sel_ref} "
                f"FROM IN_ARTICULOS art WHERE art.ID_ARTICULO IN ({marcadores})",
                lote
            )
            for r in cursor.fetchall():
                articulos[_txt(r[0])] = {
                    'nom_articulo': _txt(r[1]), 'id_gravamen': _txt(r[2]), 'vlr_promedio': _dec(r[3]),
                    'vlr_reposicion': _dec(r[4]), 'existencia': _dec(r[5]), 'impoconsumo': _dec(r[6]),
                    'referencia': _txt(r[7]) if col_ref else '',
                }
            cursor.execute(
                "SELECT um.ID_ARTICULO, um.ID_UNIDAD_MEDIDA, um.TIPO_UNIDAD_MEDIDA, um.CONVERSION "
                f"FROM IN_ARTICULO_UNIDAD_MEDIDAS um WHERE um.ID_ARTICULO IN ({marcadores}) "
                "ORDER BY um.ID_ARTICULO, um.ID_UNIDAD_MEDIDA",
                lote
            )
            for r in cursor.fetchall():
                id_art, id_um, tipo = _txt(r[0]), _txt(r[1]), _txt(r[2]).upper()
                unidad_primera.setdefault(id_art, id_um)
                if tipo == 'J':
                    unidad_base.setdefault(id_art, id_um)
                if r[3] is not None and _dec(r[3]) == Decimal('1'):
                    unidad_conv1.setdefault(id_art, id_um)

        cursor.execute("SELECT grav.ID_GRAVAMEN, grav.PORC_GRAVAMEN FROM IN_GRAVAMENES grav")
        for r in cursor.fetchall():
            gravamenes[_txt(r[0])] = _dec(r[1])

    unidades = {
        id_art: unidad_base.get(id_art) or unidad_conv1.get(id_art) or unidad_primera.get(id_art)
        for id_art in unidad_primera
    }
    return articulos, unidades, gravamenes


def _cargar_catalogos_contables(oracle, ids_cuentas, ids_centros_costo):
    """
    Mapeos de visualización para el asiento: ID_CUENTA -> {'cod', 'nom'} (CO_CUENTAS) e
    ID_CENTRO_COSTO -> {'cod', 'nom'} (CO_CENTRO_COSTOS). Las columnas de código/nombre se verifican en
    USER_TAB_COLUMNS (COD_CUENTA / NOM_CUENTA, COD_CENTRO_COSTO / NOM_CENTRO_COSTO). Solo lectura, por lotes.
    """
    def cargar(tabla, col_id, col_cod, col_nom, ids):
        mapa = {}
        ids = sorted({_txt(i) for i in ids if _txt(i)})
        if not ids:
            return mapa
        cols = _columnas_tabla(oracle, tabla)
        sel_cod = f"tb.{col_cod}" if col_cod in cols else "NULL"
        sel_nom = f"tb.{col_nom}" if col_nom in cols else "NULL"
        with oracle.cursor() as cursor:
            for lote in _chunks(ids):
                marcadores = ','.join(['%s'] * len(lote))
                cursor.execute(
                    f"SELECT tb.{col_id}, {sel_cod}, {sel_nom} FROM {tabla} tb WHERE tb.{col_id} IN ({marcadores})",
                    lote
                )
                for r in cursor.fetchall():
                    mapa.setdefault(_txt(r[0]), {'cod': _txt(r[1]), 'nom': _txt(r[2])})
        return mapa

    cuentas = cargar('CO_CUENTAS', 'ID_CUENTA', 'COD_CUENTA', 'NOM_CUENTA', ids_cuentas)
    centros = cargar('CO_CENTRO_COSTOS', 'ID_CENTRO_COSTO', 'COD_CENTRO_COSTO', 'NOM_CENTRO_COSTO', ids_centros_costo)
    return cuentas, centros


# ----------------------------------------------------------------------
# Cálculos en memoria
# ----------------------------------------------------------------------
def _descuento_ticket(tk):
    """Descuento total del tiquete (COP): líneas (valor + %) o, si ninguna lo trae, descuento_promocion global."""
    items = list(tk.items.all())
    desc_lineas = CERO
    hay_valor = False
    for it in items:
        bruto = _r0(_dec(it.cantidad) * _dec(it.vlr_unitario))
        valor = max(CERO, _r0(it.descuento_valor or 0))
        if valor > CERO:
            hay_valor = True
        pct = _r0(bruto * _dec(it.porc_descuento) / CIEN)
        desc_lineas += min(bruto, pct + valor)
    if hay_valor:
        return desc_lineas
    return desc_lineas + max(CERO, _dec(tk.descuento_promocion))


def _totalizar_tickets(tickets):
    """Totales de cabecera del Cierre Z a partir de los tiquetes congelados (sin tocar Oracle)."""
    tot = {k: CERO for k in (
        'tot_general', 'tot_mercancia', 'tot_iva', 'tot_inc', 'tot_descuento',
        'efectivo', 'tarjeta', 'transferencia', 'puntos',
    )}
    tot['tickets_descuadre_pago'] = []
    for tk in tickets:
        tot['tot_general'] += _dec(tk.tot_ticket)
        tot['tot_mercancia'] += _dec(tk.tot_mercancia)
        tot['tot_iva'] += _dec(tk.tot_iva)
        # El tiquete solo guarda base + IVA + total: el impoconsumo es lo que sobra (total - base - IVA).
        tot['tot_inc'] += _dec(tk.tot_ticket) - _dec(tk.tot_mercancia) - _dec(tk.tot_iva)
        tot['tot_descuento'] += _descuento_ticket(tk)
        # Efectivo neto en caja: lo recibido menos el cambio devuelto al cliente.
        efectivo_neto = max(CERO, _dec(tk.pago_efectivo) - _dec(tk.cambio))
        tot['efectivo'] += efectivo_neto
        tot['tarjeta'] += _dec(tk.pago_tarjeta)
        tot['transferencia'] += _dec(tk.pago_transferencia)
        tot['puntos'] += _dec(tk.pago_puntos)
        suma_medios = efectivo_neto + _dec(tk.pago_tarjeta) + _dec(tk.pago_transferencia) + _dec(tk.pago_puntos)
        if abs(suma_medios - _dec(tk.tot_ticket)) > PESO:
            tot['tickets_descuadre_pago'].append(str(tk.numero_ticket))
    tot['general_red'] = _r0(tot['tot_general'])
    tot['mercancia_red'] = _r0(tot['tot_mercancia'])
    tot['iva_red'] = _r0(tot['tot_iva'])
    tot['inc_red'] = max(CERO, _r0(tot['tot_inc']))
    tot['descuento_red'] = _r0(tot['tot_descuento'])
    return tot


def _armar_inventario(tickets, maestros, config, turno, advertencias):
    """
    Agrupa los ítems por (id_centro_costo, id_bodega, id_articulo) y valora cada grupo con los maestros.
    subtotal_neto = valor pagado de la línea - descuento - IVA - impoconsumo (base sin impuestos).
    """
    articulos, unidades, gravamenes = maestros
    cc, bodega = config['id_centro_costo'], config['id_bodega']
    grupos = {}
    faltan = set()

    for tk in tickets:
        items = [it for it in tk.items.all() if _dec(it.cantidad) > CERO]
        hay_valor = any(max(CERO, _r0(it.descuento_valor or 0)) > CERO for it in items)
        netos = []
        for it in items:
            bruto = _r0(_dec(it.cantidad) * _dec(it.vlr_unitario))
            pct = _r0(bruto * _dec(it.porc_descuento) / CIEN)
            valor = max(CERO, _r0(it.descuento_valor or 0))
            netos.append((bruto, min(bruto, pct + valor)))
        # Descuento global del tiquete (solo si ninguna línea trae descuento propio): prorrateo por línea.
        glob = CERO
        suma_neto = sum((b - d for b, d in netos), CERO)
        if not hay_valor and _dec(tk.descuento_promocion) > CERO and suma_neto > CERO:
            glob = min(_dec(tk.descuento_promocion), suma_neto)
        asignado = CERO
        ultimo = max((k for k, (b, d) in enumerate(netos) if b - d > CERO), default=-1)

        for k, it in enumerate(items):
            bruto, desc = netos[k]
            neto = bruto - desc
            cuota = CERO
            if glob > CERO and neto > CERO:
                cuota = (glob - asignado) if k == ultimo else _r2(glob * neto / suma_neto)
                asignado += cuota
            pagado = max(CERO, neto - cuota)

            id_art = _txt(it.id_articulo)
            maestro = articulos.get(id_art)
            if maestro is None:
                faltan.add(id_art)
                continue
            cant = _dec(it.cantidad)
            impo = _r2(cant * maestro['impoconsumo'])
            iva = _r2(it.vlr_iva or 0)
            base = max(CERO, _r2(pagado - iva - impo))

            clave = (cc, bodega, id_art)
            g = grupos.get(clave)
            if g is None:
                g = grupos[clave] = {
                    'id_centro_costo': cc, 'id_bodega': bodega, 'id_articulo': id_art,
                    'cantidad': CERO, 'subtotal_neto': CERO, 'vlr_iva': CERO, 'impoconsumo': CERO,
                    'descuento': CERO,
                }
            g['cantidad'] += cant
            g['subtotal_neto'] += base
            g['vlr_iva'] += iva
            g['impoconsumo'] += impo
            g['descuento'] += desc + cuota

    if faltan:
        raise ValueError(
            "Cierre Z abortado: artículos vendidos que no existen en IN_ARTICULOS: " + ', '.join(sorted(faltan)) + "."
        )

    lineas = []
    costo_total = CERO
    for clave in sorted(grupos, key=lambda c: (c[0], c[1], c[2])):
        g = grupos[clave]
        maestro = articulos[g['id_articulo']]
        cant = g['cantidad']
        unitario = (g['subtotal_neto'] / cant).quantize(CENT, rounding=ROUND_HALF_UP) if cant > CERO else CERO
        existencia = maestro['existencia'] - cant
        unidad = unidades.get(g['id_articulo'])
        if not unidad:
            advertencias.append(f"Artículo {g['id_articulo']} sin unidad de medida en IN_ARTICULO_UNIDAD_MEDIDAS: ID_UNIDAD_MEDIDA irá NULL.")
        costo_total += cant * maestro['vlr_promedio']
        lineas.append({
            'id_articulo': g['id_articulo'], 'referencia': maestro.get('referencia', ''),
            'nom_articulo': maestro['nom_articulo'],
            'id_centro_costo': g['id_centro_costo'], 'id_bodega': g['id_bodega'],
            'cantidad': _r2(cant), 'subtotal_neto': _r2(g['subtotal_neto']), 'vlr_unitario': unitario,
            'vlr_iva': _r2(g['vlr_iva']), 'impoconsumo': _r2(g['impoconsumo']), 'descuento': _r2(g['descuento']),
            'vlr_promedio': maestro['vlr_promedio'], 'vlr_reposicion': maestro['vlr_reposicion'],
            'existencia_maestro': maestro['existencia'], 'existencia': existencia,
            'id_unidad_medida': unidad, 'id_gravamen': maestro['id_gravamen'],
            'porc_gravamen': gravamenes.get(maestro['id_gravamen']),
            'obser': f"CIERRE Z TURNO #{turno.id_turno} - {maestro['nom_articulo']}"[:100],
        })
    return {'lineas': lineas, 'costo_total': _r0(costo_total)}


def _repartir_por_gravamen(lineas, campo, total_red):
    """
    Distribuye `campo` (subtotal_neto / vlr_iva) por ID_GRAVAMEN '1'..'5' en pesos enteros y cuadra contra el
    total de cabecera: la diferencia de redondeo se lleva al bucket más grande.
    """
    buckets = {g: CERO for g in GRAVAMENES_PLANTILLA}
    for ln in lineas:
        grav = ln['id_gravamen'] if ln['id_gravamen'] in buckets else '1'
        buckets[grav] += ln[campo]
    buckets = {g: _r0(v) for g, v in buckets.items()}
    diferencia = total_red - sum(buckets.values(), CERO)
    if diferencia != CERO:
        mayor = max(buckets, key=lambda g: buckets[g])
        buckets[mayor] += diferencia
    return buckets


ORDEN_ASIENTO = {
    'MCIA1': 1, 'MCIA2': 2, 'TOT_IVA2': 3, 'MCIA3': 4, 'TOT_IVA3': 5, 'MCIA4': 6, 'TOT_IVA4': 7,
    'MCIA5': 8, 'TOT_IVA5': 9, 'IMPOCONSUMO': 10, 'TOT_IMPOCONSUMO': 10, 'OTROS': 11, 'CAJA': 12,
    'COSTO_VENTA-1': 13, 'COSTO_VENTA-2': 14, 'COSTO_VENTA': 13,
}


def _orden_campo_asiento(campo):
    """Posición del campo en el asiento (99 = cualquier otro). Tolera el sufijo '-N' de campos repetidos."""
    nombre = _txt(campo).upper()
    if nombre in ORDEN_ASIENTO:
        return ORDEN_ASIENTO[nombre]
    base = re.sub(r'-\d+$', '', nombre)
    return ORDEN_ASIENTO.get(base, 99) if base != 'COSTO_VENTA' else 99


def _armar_asiento(config, totales, inventario, advertencias):
    """
    Asiento contable del Doc 1 con valores enteros (ROUND_HALF_UP), ajuste de redondeo (<= $10) y validación
    bloqueante D == H > 0. Retorna {'lineas', 'sum_debito', 'sum_credito', 'ajuste', ...}.
    """
    caja_red, merc_red = totales['general_red'], totales['mercancia_red']
    iva_red, inc_red = totales['iva_red'], totales['inc_red']
    cuentas, cc_def = config['cuentas'], config['id_centro_costo']
    plantilla = config['plantilla']
    lineas = []

    def agregar(dh, cuenta, cc, campo, valor):
        lineas.append({
            'id_item': str(len(lineas) + 1), 'debe_haber': dh, 'id_cuenta': cuenta,
            'id_centro_costo': cc or cc_def, 'campo': campo, 'valor': valor,
            'cod_cuenta': cuenta, 'nom_cuenta': '', 'cod_centro_costo': cc or cc_def,
        })

    if plantilla:
        mcia = _repartir_por_gravamen(inventario['lineas'], 'subtotal_neto', merc_red)
        iva = _repartir_por_gravamen(inventario['lineas'], 'vlr_iva', iva_red)
        costo_red = inventario['costo_total']
        valores = {'CAJA': caja_red, 'CXC': caja_red, 'MCIA': merc_red, 'IVA': iva_red, 'TOT_IVA': iva_red,
                   'TOT_IMPOCONSUMO': inc_red, 'COSTO_VENTA': costo_red, 'RECUPERACION_COSTO': costo_red,
                   'TOT_DOCUMENTO': caja_red, 'VLR_VENTA': caja_red, 'TOTAL': caja_red,
                   'VENTAS': merc_red, 'SUBTOTAL': merc_red, 'BASE': merc_red}
        for g in GRAVAMENES_PLANTILLA:
            valores['MCIA' + g] = mcia[g]
            if g != '1':
                valores['TOT_IVA' + g] = iva[g]
        frecuencia, uso = {}, {}
        for pi in plantilla['items']:
            frecuencia[pi['campo']] = frecuencia.get(pi['campo'], 0) + 1
        for pi in plantilla['items']:
            campo = pi['campo']
            uso[campo] = uso.get(campo, 0) + 1
            if campo not in valores and campo != 'OTROS':
                advertencias.append(f"Campo de plantilla '{campo}' sin mapeo en el Cierre Z: línea omitida.")
                continue
            valor = valores.get(campo, CERO)
            if valor <= CERO:
                continue
            if campo in ('CAJA', 'CXC'):
                cuenta = cuentas['caja'] or pi['id_cuenta']
            elif campo.startswith('MCIA'):
                cuenta = pi['id_cuenta'] or cuentas['ventas']
            elif campo in ('IVA', 'TOT_IVA') or campo.startswith('TOT_IVA'):
                cuenta = pi['id_cuenta'] or cuentas['iva']
            elif campo == 'TOT_IMPOCONSUMO':
                cuenta = pi['id_cuenta'] or cuentas['inc']
            else:
                cuenta = pi['id_cuenta']
            if not cuenta:
                raise ValueError(f"Cierre Z abortado: la plantilla {plantilla['id_plantilla']} no tiene cuenta para el campo '{campo}'.")
            nombre = f"{campo}-{uso[campo]}" if frecuencia[campo] > 1 else campo
            agregar(pi['debe_haber'], cuenta, pi['id_centro_costo'], nombre[:20], valor)
    else:
        agregar('D', cuentas['caja'], None, 'CAJA', caja_red)
        agregar('H', cuentas['ventas'], None, 'MCIA', merc_red)
        if iva_red > CERO:
            agregar('H', cuentas['iva'], None, 'IVA', iva_red)
        if inc_red > CERO:
            agregar('H', cuentas['inc'], None, 'TOT_IMPOCONSUMO', inc_red)
        if inventario['costo_total'] > CERO:
            advertencias.append("El tipo de documento Z no tiene plantilla: no se genera asiento de costo de ventas / inventario.")

    sum_d = sum((ln['valor'] for ln in lineas if ln['debe_haber'] == 'D'), CERO)
    sum_h = sum((ln['valor'] for ln in lineas if ln['debe_haber'] == 'H'), CERO)
    ajuste = CERO
    diferencia = sum_d - sum_h
    if diferencia != CERO and abs(diferencia) <= TOLERANCIA_AJUSTE:
        item_otros = next((pi for pi in (plantilla['items'] if plantilla else []) if pi['campo'] == 'OTROS' and pi['id_cuenta']), None)
        cuenta_aj = item_otros['id_cuenta'] if item_otros else cuentas['ajuste']
        if not cuenta_aj:
            raise ValueError(
                f"Cierre Z abortado: descuadre de redondeo de {diferencia} (Débito {sum_d} / Crédito {sum_h}) y no hay "
                f"cuenta de ajuste: configure POS_CTA_AJUSTE o el campo OTROS en la plantilla."
            )
        dh_aj = 'H' if diferencia > CERO else 'D'
        ajuste = abs(diferencia)
        agregar(dh_aj, cuenta_aj, item_otros['id_centro_costo'] if item_otros else None, 'OTROS' if item_otros else 'AJUSTE', ajuste)
        if dh_aj == 'D':
            sum_d += ajuste
        else:
            sum_h += ajuste
        advertencias.append(f"Se agregó línea de ajuste por redondeo de {ajuste} ({dh_aj}).")

    if not (sum_d == sum_h and sum_d > CERO):
        raise ValueError(
            f"Cierre Z abortado: el asiento contable no cuadra. Débito={sum_d}, Crédito={sum_h}, "
            f"Mercancía={merc_red}, IVA={iva_red}, INC={inc_red}, Descuentos={totales['descuento_red']}."
        )
    # Orden contable fijo por campo (estable) y renumeración secuencial de id_item (1..N).
    lineas = sorted(lineas, key=lambda ln: _orden_campo_asiento(ln['campo']))
    for pos, ln in enumerate(lineas, start=1):
        ln['id_item'] = str(pos)
    return {'lineas': lineas, 'sum_debito': sum_d, 'sum_credito': sum_h, 'ajuste': ajuste}


def _armar_docs_tef(tickets_tef, tef_cfg):
    """Detalle (sin escribir) de los vouchers TEF: un documento por tiquete con pago_tarjeta > 0."""
    docs = []
    for tk in tickets_tef:
        docs.append({
            'num_ticket': tk.numero_ticket, 'valor': _r2(tk.pago_tarjeta),
            'aprobacion': _txt(tk.tef_aprobacion) or None, 'franquicia': _txt(tk.tef_franquicia) or None,
            'lineas': [
                {'debe_haber': pi['debe_haber'], 'id_cuenta': pi['id_cuenta'], 'campo': pi['campo'],
                 'valor': _r2(tk.pago_tarjeta)} for pi in tef_cfg['items']
            ],
        })
    return docs


def _armar_asiento_tef(tef_cfg, tef_total, cc_def):
    """
    Asiento consolidado (solo lectura) de los vouchers TEF (Doc 2): cada voucher repite las líneas de la plantilla
    COD_POS_TEF con el valor de la tarjeta, así que el consolidado lleva una línea por ítem de plantilla con el
    total TEF. Misma nomenclatura de campo (CAMPO-n si se repite) que la grabación.
    """
    valor = _r2(tef_total)
    lineas = []
    for n, pi in enumerate(tef_cfg['items'], start=1):
        campo = str(pi['campo'] or '')[:17]
        if sum(1 for x in tef_cfg['items'] if x['campo'] == pi['campo']) > 1:
            campo = f"{campo}-{n}"
        cc = pi['id_centro_costo'] or cc_def
        lineas.append({
            'id_item': str(n), 'debe_haber': pi['debe_haber'], 'id_cuenta': pi['id_cuenta'],
            'id_centro_costo': cc, 'campo': campo[:20], 'valor': valor,
            'cod_cuenta': _txt(pi['id_cuenta']), 'nom_cuenta': '', 'cod_centro_costo': _txt(cc),
        })
    sum_d = sum((ln['valor'] for ln in lineas if ln['debe_haber'] == 'D'), CERO)
    sum_h = sum((ln['valor'] for ln in lineas if ln['debe_haber'] == 'H'), CERO)
    return {'lineas': lineas, 'sum_debito': sum_d, 'sum_credito': sum_h, 'cuadrado': sum_d == sum_h and sum_d > CERO}


def _resumen_turno(turno):
    return {
        'id_turno': turno.id_turno, 'caja_id': turno.caja_id, 'usuario': turno.usuario, 'estado': turno.estado,
        'fch_apertura': turno.fch_apertura, 'base_economica': turno.base_economica,
    }


# ----------------------------------------------------------------------
# Proceso principal
# ----------------------------------------------------------------------
def consolidar_cierre_z(turno_id, id_sistema='1', dry_run=False):
    """
    Cierre Z de un turno de caja.

    dry_run=True : simulación completa de SOLO LECTURA (no consume secuencias ni consecutivos, no escribe en
                   Oracle ni en SQLite). Retorna {'status': 'preview', ...} con todo lo que se grabaría.
    dry_run=False: ejecución atómica en Oracle (Doc 1 resumen de ventas + inventario + asiento + Docs TEF y
                   TS_RECAUDOS_TEF) y, después del commit, cierre del turno y de los tiquetes congelados en SQLite.
    La transmisión DIAN se hace ticket a ticket al sincronizar (pos.views); aquí solo se consolida el ERP.
    """
    id_sistema = _normalizar_id_sistema_doors(id_sistema)
    turno = PosTurno.objects.get(pk=turno_id)

    # 1. Validación de turno e idempotencia (antes de tocar secuencias o tablas)
    if turno.estado == 'CERRADO' or bool(turno.id_documento_cierre):
        return {'status': 'error', 'dry_run': bool(dry_run),
                'message': f'El turno #{turno_id} ya se encuentra cerrado'
                           + (f' (documento Z {turno.id_documento_cierre}).' if turno.id_documento_cierre else '.')}

    oracle = get_oracle_connection()
    existente = _buscar_cierre_existente(oracle, turno, id_sistema)
    if existente:
        id_doc_prev, num_doc_prev = existente
        if not dry_run:
            turno.estado = 'CERRADO'
            turno.id_documento_cierre = id_doc_prev
            if not turno.fch_cierre:
                turno.fch_cierre = timezone.now()
            turno.save()
            logger.warning(f"Cierre Z: turno #{turno_id} ya tenía el documento {id_doc_prev} en Oracle; se cerró localmente.")
        return {'status': 'error', 'dry_run': bool(dry_run), 'id_documento': id_doc_prev, 'num_documento': num_doc_prev,
                'message': f'El turno #{turno_id} ya fue consolidado en Oracle (documento {id_doc_prev}); '
                           + ('no se duplicó el cierre.' if dry_run else 'se sincronizó el estado local sin duplicar el cierre.')}

    # Congela la lista de tiquetes: lo que se totaliza es EXACTAMENTE lo que luego se marca como consolidado.
    tickets_pendientes = list(
        turno.tickets.filter(consolidado_cierre=False).prefetch_related('items').order_by('fch_ticket', 'ticket_id')
    )
    ticket_ids_congelados = [tk.ticket_id for tk in tickets_pendientes]

    if not tickets_pendientes:
        if dry_run:
            return _json_safe({
                'status': 'preview', 'dry_run': True, 'turno': _resumen_turno(turno), 'parametros': {},
                'resumen_ventas': {'tickets_count': 0}, 'inventario': {'lineas': []}, 'contabilidad_doc1': {},
                'documentos_tef': {'count': 0, 'total': 0, 'documentos': []},
                'advertencias': ['El turno no tiene tiquetes pendientes: el cierre solo cambiará el estado del turno.'],
            })
        turno.estado = 'CERRADO'
        turno.fch_cierre = timezone.now()
        turno.save()
        return {'status': 'success', 'dry_run': False, 'message': f'Turno #{turno_id} cerrado sin ventas registradas.',
                'id_documento': None}

    advertencias = []
    now_dt = timezone.now()
    if timezone.is_aware(now_dt):
        now_dt = timezone.localtime(now_dt)
    now_naive = now_dt.replace(tzinfo=None)
    id_ano = str(now_naive.year)

    # 2. Totales, configuración estricta, inventario y asiento (todo solo lectura, antes de escribir)
    totales = _totalizar_tickets(tickets_pendientes)
    if totales.get('tickets_descuadre_pago'):
        advertencias.append(
            f"Tiquetes donde la suma de medios de pago netos difiere del total del tiquete (revisar antes de confirmar): "
            f"{', '.join(totales['tickets_descuadre_pago'])}."
        )
    config = _cargar_configuracion(oracle, turno, id_sistema, id_ano, totales)

    ids_articulos = {_txt(it.id_articulo) for tk in tickets_pendientes for it in tk.items.all()}
    maestros = _cargar_maestros(oracle, ids_articulos)
    inventario = _armar_inventario(tickets_pendientes, maestros, config, turno, advertencias)

    inc_inventario = sum((ln['impoconsumo'] for ln in inventario['lineas']), CERO)
    if abs(inc_inventario - totales['tot_inc']) > Decimal('1'):
        advertencias.append(
            f"El impoconsumo de cabecera ({_r2(totales['tot_inc'])}) difiere del calculado con IN_ARTICULOS.IMPOCONSUMO ({_r2(inc_inventario)})."
        )
    base_inventario = sum((ln['subtotal_neto'] for ln in inventario['lineas']), CERO)
    if abs(base_inventario - totales['tot_mercancia']) > Decimal('5'):
        advertencias.append(
            f"La base de inventario ({_r2(base_inventario)}) difiere de la mercancía de los tiquetes ({_r2(totales['tot_mercancia'])})."
        )
    if not config['usa_consecutivo']:
        advertencias.append("El tipo de documento Z no tiene consecutivo: NUM_DOCUMENTO = ID_DOCUMENTO.")

    costo_total = inventario['costo_total']
    tot_mercancia = totales['mercancia_red']
    if costo_total > tot_mercancia:
        advertencias.append(
            f"El costo de venta ({_fmt_cop(costo_total)}) supera la base de venta ({_fmt_cop(tot_mercancia)}); "
            f"revise precios de venta vs. VLR_PROMEDIO."
        )

    asiento = _armar_asiento(config, totales, inventario, advertencias)
    try:
        map_cuentas, map_centros = _cargar_catalogos_contables(
            oracle, {ln['id_cuenta'] for ln in asiento['lineas']}, {ln['id_centro_costo'] for ln in asiento['lineas']}
        )
    except Exception as exc:
        logger.warning(f"Cierre Z: no se pudieron cargar códigos de cuentas/centros de costo: {exc}")
        map_cuentas, map_centros = {}, {}
    for ln in asiento['lineas']:
        cta = map_cuentas.get(_txt(ln['id_cuenta']), {})
        cc_info = map_centros.get(_txt(ln['id_centro_costo']), {})
        ln['cod_cuenta'] = cta.get('cod') or _txt(ln['id_cuenta'])
        ln['nom_cuenta'] = cta.get('nom') or ''
        ln['cod_centro_costo'] = cc_info.get('cod') or _txt(ln['id_centro_costo'])

    tickets_tef = [tk for tk in tickets_pendientes if _dec(tk.pago_tarjeta) > CERO]
    tef_cfg = _preparar_tipo_doc_tef(oracle, id_sistema, id_ano) if tickets_tef else None
    docs_tef = _armar_docs_tef(tickets_tef, tef_cfg) if tef_cfg else []
    tef_total = sum((_dec(tk.pago_tarjeta) for tk in tickets_tef), CERO)

    resumen_ventas = {
        'tickets_count': len(tickets_pendientes), 'tot_general': totales['general_red'],
        'tot_mercancia': totales['mercancia_red'], 'tot_iva': totales['iva_red'],
        'tot_impoconsumo': totales['inc_red'], 'tot_descuento': totales['descuento_red'],
        'pago_efectivo': _r2(totales['efectivo']), 'pago_tarjeta': _r2(totales['tarjeta']),
        'pago_transferencia': _r2(totales['transferencia']), 'pago_puntos': _r2(totales['puntos']),
    }
    ct_ventas = {
        'TOT_MERCANCIA': totales['mercancia_red'], 'TOT_IVA': totales['iva_red'], 'TOT_OTR_IMPUESTOS': totales['inc_red'],
        'TOT_DESCUENTO': totales['descuento_red'], 'VLR_VENTA': totales['general_red'], 'PLAZO_PAGO': 0,
        'ID_CLIENTE_CONTADO': TERCERO_POS,
    }
    parametros = {
        'id_sistema': id_sistema, 'id_ano': id_ano, 'caja': config['caja'], 'tipo_documento_cod': config['cod_tipo_doc'],
        'id_tipo_documento': config['id_tipo_documento'],
        'id_plantilla': config['plantilla']['id_plantilla'] if config['plantilla'] else None,
        'id_vendedor': config['id_vendedor'], 'cod_vendedor': config['cod_vendedor'], 'id_bodega': config['id_bodega'], 'id_centro_costo': config['id_centro_costo'],
        'id_tercero': TERCERO_POS, 'cuentas': config['cuentas'], 'id_doc_consecutivo': config['id_doc_consecutivo'] or None,
        'cod_pos_tef': tef_cfg['cod'] if tef_cfg else None,
        'id_tipo_documento_tef': tef_cfg['id_tipo_documento'] if tef_cfg else None,
    }
    contabilidad = {
        'lineas': asiento['lineas'], 'sum_debito': asiento['sum_debito'], 'sum_credito': asiento['sum_credito'],
        'ajuste': asiento['ajuste'], 'cuadra': True, 'ct_ventas': ct_ventas,
    }
    inventario_out = {
        'lineas': inventario['lineas'], 'items_count': len(inventario['lineas']), 'costo_total': inventario['costo_total'],
        'ENTRA_SALE': 'S',
    }
    documentos_tef = {'count': len(docs_tef), 'total': _r2(tef_total), 'documentos': docs_tef}
    if tef_cfg:
        contab_tef = _armar_asiento_tef(tef_cfg, tef_total, config['id_centro_costo'])
        try:
            cuentas_tef, centros_tef = _cargar_catalogos_contables(
                oracle, {ln['id_cuenta'] for ln in contab_tef['lineas']},
                {ln['id_centro_costo'] for ln in contab_tef['lineas']}
            )
        except Exception as exc:
            logger.warning(f"Cierre Z: no se pudieron cargar códigos de cuentas/centros de costo (TEF): {exc}")
            cuentas_tef, centros_tef = {}, {}
        for ln in contab_tef['lineas']:
            cta = cuentas_tef.get(_txt(ln['id_cuenta']), {})
            cc_info = centros_tef.get(_txt(ln['id_centro_costo']), {})
            ln['cod_cuenta'] = cta.get('cod') or _txt(ln['id_cuenta'])
            ln['nom_cuenta'] = cta.get('nom') or ''
            ln['cod_centro_costo'] = cc_info.get('cod') or _txt(ln['id_centro_costo'])
        documentos_tef['contabilidad'] = contab_tef

    # 3. DRY RUN: nada se escribe ni se consume (sin SEC_DOCUMENTO.NEXTVAL, sin CONSECUTIVO_TIPO_DOC).
    if dry_run:
        return _json_safe({
            'status': 'preview', 'dry_run': True, 'turno': _resumen_turno(turno), 'parametros': parametros,
            'resumen_ventas': resumen_ventas, 'inventario': inventario_out, 'contabilidad_doc1': contabilidad,
            'documentos_tef': documentos_tef, 'advertencias': advertencias,
        })

    # 4. EJECUCIÓN REAL: bloque Oracle atómico (cualquier excepción deshace todo Oracle)
    cc, bodega = config['id_centro_costo'], config['id_bodega']
    tipo_z = config['id_tipo_documento']
    docs_tef_creados = []
    caja_ref = (config['caja'].get('cod_caja') or config['caja'].get('id_caja') or str(turno.caja_id or ''))[:20]

    with transaction.atomic(using=oracle.alias):
        with oracle.cursor() as cursor:
            cursor.execute("SELECT SEC_DOCUMENTO.NEXTVAL FROM DUAL")
            row = cursor.fetchone()
            if not row:
                raise ValueError("No se pudo obtener SEC_DOCUMENTO.NEXTVAL de Oracle.")
            vID_DOC = str(row[0])

        num_documento, id_consec_z = vID_DOC, None
        if config['usa_consecutivo']:
            num_documento, id_consec_z = _consecutivo_tipo_doc(oracle, tipo_z, config['id_doc_consecutivo'])

        with oracle.cursor() as cursor:
            cursor.execute(
                "INSERT INTO co_documentos ("
                "ID_DOCUMENTO, ID_TIPO_DOCUMENTO, NUM_DOCUMENTO, FCH_DOCUMENTO, ID_TERCERO, ID_VENDEDOR, "
                "ID_RESPONSABLE, TOT_DOCUMENTO, OBSER, ESTADO_DOC, FCH_REGISTRO, TERMINAL, ID_SISTEMA, ID_ANO"
                ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [vID_DOC, tipo_z, num_documento, now_naive, TERCERO_POS, config['id_vendedor'], config['id_vendedor'],
                 float(totales['general_red']), f"CIERRE Z TURNO #{turno.id_turno} CAJA {turno.caja_id}",
                 ESTADO_DOC_GRABADO, now_naive, TERMINAL_POS, id_sistema, id_ano]
            )
            if id_consec_z:
                # Bypass ORA-04091 (trigger de consecutivos): se asigna tras el INSERT, como en facturación.
                cursor.execute(
                    "UPDATE co_documentos doc SET doc.ID_DOC_CONSECUTIVO = %s WHERE doc.ID_DOCUMENTO = %s",
                    [str(id_consec_z), vID_DOC]
                )

            cursor.execute(
                "INSERT INTO ct_ventas ("
                "ID_DOCUMENTO, TOT_MERCANCIA, TOT_IVA, TOT_RETEFUENTE, VLR_RETENCION_IVA, TOT_OTR_IMPUESTOS, "
                "TOT_DESCUENTO, VLR_VENTA, PLAZO_PAGO, ID_CLIENTE_CONTADO"
                ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [vID_DOC, float(ct_ventas['TOT_MERCANCIA']), float(ct_ventas['TOT_IVA']), 0.00, 0.00,
                 float(ct_ventas['TOT_OTR_IMPUESTOS']), float(ct_ventas['TOT_DESCUENTO']),
                 float(ct_ventas['VLR_VENTA']), 0, TERCERO_POS]
            )

            sql_in_mov = (
                "INSERT INTO in_mov_inventarios ("
                "ID_ITEM, ID_DOCUMENTO, ID_ARTICULO, FCH_DOCUMENTO, ENTRA_SALE, CANTIDAD, VLR_UNITARIO, "
                "PORC_DESCUENTO_1, VLR_IVA, IMPOCONSUMO, VLR_PROMEDIO_INI, VLR_PROMEDIO_FIN, VLR_REPOSICION, "
                "EXISTENCIA, SALDO, ID_CENTRO_COSTO, ID_BODEGA, ID_UNIDAD_MEDIDA, ID_GRAVAMEN, ID_SISTEMA, OBSER"
                ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            )
            for seq, ln in enumerate(inventario['lineas'], start=1):
                cursor.execute(sql_in_mov, [
                    str(seq), vID_DOC, ln['id_articulo'], now_naive, 'S', float(ln['cantidad']), float(ln['vlr_unitario']),
                    0.00, float(ln['vlr_iva']), float(ln['impoconsumo']), float(ln['vlr_promedio']),
                    float(ln['vlr_promedio']), float(ln['vlr_reposicion']), float(ln['existencia']),
                    float(ln['cantidad']), ln['id_centro_costo'], ln['id_bodega'], ln['id_unidad_medida'],
                    ln['id_gravamen'] or None, id_sistema, ln['obser']
                ])

            sql_co_item = (
                "INSERT INTO co_documento_items ("
                "ID_DOCUMENTO, ID_ITEM, ID_TERCERO, FCH_DOCUMENTO, ID_CENTRO_COSTO, DEBE_HABER, ID_CUENTA, CAMPO, VALOR"
                ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
            )
            for ln in asiento['lineas']:
                cursor.execute(sql_co_item, [
                    vID_DOC, ln['id_item'], TERCERO_POS, now_naive, ln['id_centro_costo'], ln['debe_haber'],
                    ln['id_cuenta'], ln['campo'], float(ln['valor'])
                ])

        # Docs 2: un voucher TEF (COD_POS_TEF) + un registro TS_RECAUDOS_TEF por tiquete con tarjeta.
        if tef_cfg:
            sql_tef_doc = (
                "INSERT INTO co_documentos ("
                "ID_DOCUMENTO, ID_TIPO_DOCUMENTO, NUM_DOCUMENTO, FCH_DOCUMENTO, ID_TERCERO, ID_VENDEDOR, "
                "ID_RESPONSABLE, TOT_DOCUMENTO, OBSER, DOCTO_ALTERNO, ESTADO_DOC, FCH_REGISTRO, TERMINAL, "
                "ID_SISTEMA, ID_ANO) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            )
            sql_tef_recaudo = (
                "INSERT INTO ts_recaudos_tef ("
                "ID_DOCUMENTO, ID_DOCUMENTO_VENTA, CAJA_ID, NUM_TICKET, CANAL, NUM_APROBACION, FRANQUICIA, "
                "TIPO_TARJETA, ULTIMOS4, NUM_RECIBO, VLR_BRUTO, ESTADO, OBSER"
                ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            )
            for tk in tickets_tef:
                valor_tarjeta = _dec(tk.pago_tarjeta)
                num_ticket = tk.numero_ticket
                aprob = _txt(tk.tef_aprobacion)
                franq = _txt(tk.tef_franquicia)

                with oracle.cursor() as cursor:
                    cursor.execute("SELECT SEC_DOCUMENTO.NEXTVAL FROM DUAL")
                    row = cursor.fetchone()
                    if not row:
                        raise ValueError("No se pudo obtener SEC_DOCUMENTO.NEXTVAL de Oracle (documento TEF).")
                    id_doc_tef = str(row[0])

                num_doc_tef, id_consec_tef = _consecutivo_tipo_doc(
                    oracle, tef_cfg['id_tipo_documento'], tef_cfg['id_doc_consecutivo']
                )

                with oracle.cursor() as cursor:
                    cursor.execute(sql_tef_doc, [
                        id_doc_tef, tef_cfg['id_tipo_documento'], num_doc_tef, now_naive, TERCERO_POS,
                        config['id_vendedor'], config['id_vendedor'], float(valor_tarjeta),
                        f"TEF POS {num_ticket} APROB:{aprob or 'N/A'} {franq}".strip()[:250],
                        aprob[:15] or None, ESTADO_DOC_GRABADO, now_naive, TERMINAL_POS, id_sistema, id_ano
                    ])
                    if id_consec_tef:
                        cursor.execute(
                            "UPDATE co_documentos doc SET doc.ID_DOC_CONSECUTIVO = %s WHERE doc.ID_DOCUMENTO = %s",
                            [str(id_consec_tef), id_doc_tef]
                        )
                    for n, pi in enumerate(tef_cfg['items'], start=1):
                        campo = str(pi['campo'] or '')[:17]
                        if sum(1 for x in tef_cfg['items'] if x['campo'] == pi['campo']) > 1:
                            campo = f"{campo}-{n}"
                        cursor.execute(sql_co_item, [
                            id_doc_tef, str(n), TERCERO_POS, now_naive, pi['id_centro_costo'] or cc,
                            pi['debe_haber'], pi['id_cuenta'], campo[:20] or None, float(valor_tarjeta)
                        ])
                    cursor.execute(sql_tef_recaudo, [
                        id_doc_tef, vID_DOC, caja_ref, str(num_ticket or '')[:40], 'TEF',
                        (aprob if aprob else f"SIN-APROB-{num_ticket}")[:50], franq[:50] or None, None,
                        _txt(tk.tef_ultimos4)[:10] or None, _txt(tk.tef_recibo)[:50] or None,
                        float(valor_tarjeta), 'PENDIENTE', _txt(tk.tef_respuesta_raw)[:250] or None
                    ])
                docs_tef_creados.append({
                    'id_documento': id_doc_tef, 'num_documento': num_doc_tef,
                    'num_ticket': num_ticket, 'valor': _r2(valor_tarjeta),
                })

    # 5. Oracle ya confirmó: cierre local atómico SOLO de los tiquetes congelados
    sqlite_alias = router.db_for_write(PosTicketHeader)
    try:
        with transaction.atomic(using=sqlite_alias):
            for lote in _chunks(ticket_ids_congelados, 500):
                PosTicketHeader.objects.filter(ticket_id__in=lote).update(consolidado_cierre=True)
            turno.estado = 'CERRADO'
            turno.fch_cierre = timezone.now()
            turno.tot_ventas_efectivo = totales['efectivo']
            turno.tot_ventas_tarjeta = totales['tarjeta']
            turno.tot_ventas_transferencia = totales['transferencia']
            turno.id_documento_cierre = vID_DOC
            turno.save()
    except Exception as exc:
        logger.critical(
            f"Cierre Z: Oracle confirmó el documento {vID_DOC} pero falló el cierre local del turno #{turno_id}: {exc}"
        )
        raise RuntimeError(
            f"El documento Z {vID_DOC} quedó grabado en Oracle pero no se pudo cerrar el turno local ({exc}). "
            f"Reintente el Cierre Z: se detectará el documento existente y solo se sincronizará el estado local."
        )

    logger.info(f"Cierre Z exitoso. Turno #{turno_id} -> Doc Oracle: {vID_DOC} (Nº {num_documento})")
    return _json_safe({
        'status': 'success', 'dry_run': False,
        'message': f'Cierre Z procesado exitosamente. Documento maestro: {num_documento}. Consolidado en ERP.',
        'id_documento': vID_DOC, 'num_documento': num_documento, 'dian_task_id': None,
        'tot_general': totales['general_red'], 'tot_mercancia': totales['mercancia_red'], 'tot_iva': totales['iva_red'],
        'tot_impoconsumo': totales['inc_red'], 'tot_descuento': totales['descuento_red'],
        'items_count': len(inventario['lineas']), 'tef_docs_count': len(docs_tef_creados), 'tef_total': tef_total,
        'detalle': {
            'turno': _resumen_turno(turno), 'tickets_count': len(ticket_ids_congelados), 'resumen_ventas': resumen_ventas,
            'asiento': asiento['lineas'], 'sum_debito': asiento['sum_debito'], 'sum_credito': asiento['sum_credito'],
            'ajuste': asiento['ajuste'], 'documentos_tef': docs_tef_creados, 'advertencias': advertencias,
        },
    })
