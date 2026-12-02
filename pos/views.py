import hashlib
import hmac
import json
import logging
import os
import random
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from django.shortcuts import redirect, render
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.db import router, transaction
from django.db.models import Q, Sum
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from pos.models import (
    PosTurno, PosTicketHeader, PosTicketDetail,
    PrPromocion, PrCondicion, PrAccion, PosPuntosCliente,
    PosDevolucionHeader, PosDevolucionDetail, PosBonoCliente, PosBonoRedencion
)
from pos.pos_consolidator import consolidar_cierre_z, _normalizar_id_sistema_doors
from pos.views_auth import (
    pos_role_required, _normalizar_rol, _supabase_select, _verificar_clave, SupabaseError
)
from core.tenant import get_oracle_connection

logger = logging.getLogger(__name__)

ROLES_APERTURA = ('CAJERO', 'DBA', 'SUPERVISOR')
ROLES_SUPERVISOR_DEV = ('SUPERVISOR', 'DBA')
CAUSALES_DEVOLUCION = {
    'CAMBIO_CLIENTE': 'VENTA',
    'ERROR_COBRO': 'VENTA',
    'DEFECTO_FABRICA': 'AVERIAS',
    'AVERIA_VENCIDO': 'AVERIAS',
}


# ==========================================
# TIQUETE POS: CUFE LOCAL + JSON DIAN + PDF TÉRMICO
# ==========================================

try:
    from zoneinfo import ZoneInfo
    BOGOTA_TZ = ZoneInfo('America/Bogota')
except Exception:  # pragma: no cover
    import pytz
    BOGOTA_TZ = pytz.timezone('America/Bogota')

CONSUMIDOR_FINAL = '222222222222'


def _parsear_fecha_ticket(valor):
    """
    Normaliza la fecha de un ticket a datetime naive (hora de Colombia). Soporta:
      - datetime / ISO 8601 ('YYYY-MM-DD HH:MM:SS', 'YYYY-MM-DDTHH:MM:SS', con o sin 'Z'/zona)
      - Localizado es-CO de Chrome: '19/11/2026, 5:32:15 p. m.' (a. m./p. m./AM/PM, con \xa0)
      - 24h: 'DD/MM/YYYY HH:MM[:SS]' o 'DD/MM/YYYY, HH:MM[:SS]'
    Si viene vacío o no se puede interpretar, retorna la hora actual de Colombia.
    """
    ahora = datetime.now(BOGOTA_TZ).replace(tzinfo=None)
    if isinstance(valor, datetime):
        dt = valor
    else:
        texto = str(valor or '')
        # Espacios no separables / estrechos (\xa0, \u202f) y espacios múltiples
        texto = re.sub(r'[\s\u00a0\u202f]+', ' ', texto).strip()
        if not texto:
            return ahora
        dt = None
        try:
            dt = parse_datetime(texto)
        except ValueError:
            dt = None
        if dt is None:
            m_loc = re.match(
                r'^(\d{1,2})/(\d{1,2})/(\d{4})[,\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(?:([ap])\.?\s*m\.?)?$',
                texto, re.IGNORECASE,
            )
            if not m_loc:
                logger.warning(f"POS: fecha de ticket no reconocida: {valor!r}")
                return ahora
            dia, mes, anio, hora, minuto, segundo, meridiano = m_loc.groups()
            hora = int(hora)
            if meridiano:
                if not 1 <= hora <= 12:
                    return ahora
                hora = hora % 12 + (12 if meridiano.lower() == 'p' else 0)
            try:
                dt = datetime(int(anio), int(mes), int(dia), hora, int(minuto), int(segundo or 0))
            except ValueError:
                logger.warning(f"POS: fecha de ticket inválida: {valor!r}")
                return ahora
    if timezone.is_aware(dt):
        dt = dt.astimezone(BOGOTA_TZ).replace(tzinfo=None)
    return dt


def _fecha_bogota(valor):
    """Normaliza fch_ticket (datetime o str ISO) a datetime naive en hora de Colombia."""
    if isinstance(valor, str):
        valor = parse_datetime(valor)
    if not isinstance(valor, datetime):
        return datetime.now(BOGOTA_TZ).replace(tzinfo=None)
    if timezone.is_aware(valor):
        valor = valor.astimezone(BOGOTA_TZ).replace(tzinfo=None)
    return valor


def _token_empresa_sesion(request):
    """Token de la empresa (tenant) en sesión; aísla los datos locales de SQLite (qcluster_db)."""
    return str(request.session.get('token_empresa') or '').strip()


def _clave_tenant(token, valor):
    """
    Llave primaria por tenant para tablas cuya PK es un código de negocio (PosTicketHeader.ticket_id,
    PosPuntosCliente.id_tercero): evita colisiones entre empresas ('CJ01-1' existe en todas).
    Sin token devuelve el valor tal cual (compatible con los datos anteriores).
    """
    valor = str(valor or '').strip()
    if not token or not valor:
        return valor
    return f"{hashlib.sha1(token.encode('utf-8')).hexdigest()[:8]}~{valor}"


def _id_sistema_sesion(request):
    """ID_SISTEMA de la empresa en sesión (north_configuraciones.id_sistema); '1' por defecto."""
    return str(request.session.get('id_sistema') or '1').strip() or '1'


def _caja_id_sesion(request, fallback='CAJA-01', enviado=None):
    """
    Caja activa del POS. Prioridad: request.session['caja_id'] (la que fijó la apertura de
    turno con TS_CAJAS.COD_CAJA), luego el valor enviado (body JSON o ?caja_id=), luego la caja
    del último turno ABIERTO del tenant y por último el fallback.
    """
    caja = (
        request.session.get('caja_id')
        or enviado
        or request.GET.get('caja_id')
    )
    if not caja:
        turno_abierto = PosTurno.objects.filter(
            estado='ABIERTO', token_empresa=_token_empresa_sesion(request)
        ).order_by('-id_turno').first()
        if turno_abierto:
            caja = turno_abierto.caja_id
    return str(caja or fallback).strip() or fallback


def _a_int(valor, default=0):
    """NUMBER de Oracle (int/Decimal/float/None) -> int."""
    try:
        return int(valor) if valor is not None and valor != '' else default
    except (TypeError, ValueError):
        return default


def _obtener_numeracion_caja(caja_id):
    """
    Resolución y consecutivo de la caja desde TS_CAJAS (Oracle del tenant activo).
    caja_id puede ser COD_CAJA, ID_CAJA o variantes ('CAJA-01'); ver _resolver_caja_ts.

    Retorna dict {id_caja, cod_caja, prefijo, num_resolucion, fch_vencimiento ('YYYY-MM-DD'|None),
    rango_inicial, rango_final, consecutivo_actual} o None si la caja no existe o Oracle falla
    (nunca lanza excepciones: el POS debe seguir operando offline).
    """
    caja_ref = str(caja_id or '').strip()
    if not caja_ref:
        return None
    try:
        from impresion.document_renderer import _resolver_caja_ts
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(
                "SELECT ID_CAJA, COD_CAJA, DESCRIPCION, PREFIJO, NUM_RESOLUCION, FCH_VENCIMIENTO, "
                "RANGO_INICIAL, RANGO_FINAL, CONSECUTIVO_ACTUAL FROM TS_CAJAS"
            )
            fila = _resolver_caja_ts(caja_ref, cursor.fetchall())
        if not fila:
            logger.warning(f"POS: la caja '{caja_ref}' no corresponde a ninguna fila de TS_CAJAS.")
            return None
        id_caja, cod_caja, _desc, prefijo, num_res, fch_ven, rango_ini, rango_fin, consec = fila
        return {
            'id_caja': str(id_caja or '').strip(),
            'cod_caja': str(cod_caja or '').strip(),
            'prefijo': str(prefijo or '').strip(),
            'num_resolucion': str(num_res or '').strip(),
            'fch_vencimiento': fch_ven.strftime('%Y-%m-%d') if fch_ven else None,
            'rango_inicial': _a_int(rango_ini, 1),
            'rango_final': _a_int(rango_fin, 0),
            'consecutivo_actual': _a_int(consec, 0),
        }
    except Exception as exc:
        logger.warning(f"POS: no se pudo leer la numeración de TS_CAJAS para la caja '{caja_ref}': {exc}")
        return None


def _consecutivo_num_ticket(t_data, prefijo=''):
    """
    Entero de consecutivo del ticket: 'consecutivo_num' del payload (lo envía el frontend) o, como
    compatibilidad, el entero que sigue al prefijo de la caja en ticket_id (p. ej. 'CJ01-45' -> 45).
    Los ticket_id antiguos ('POS-<ts>-<n>') no coinciden y devuelven 0.
    """
    crudo = t_data.get('consecutivo_num')
    if crudo is not None and str(crudo).strip() != '':
        try:
            return max(0, int(crudo))
        except (TypeError, ValueError):
            logger.warning(f"POS: consecutivo_num inválido en el ticket {t_data.get('ticket_id')}: {crudo!r}")
            return 0
    ticket_id = str(t_data.get('ticket_id') or '').strip()
    prefijo = (prefijo or '').strip()
    if prefijo and ticket_id.upper().startswith(prefijo.upper()):
        resto = ticket_id[len(prefijo):]
        if resto.isdigit():
            return int(resto)
    return 0


def _actualizar_consecutivo_caja(id_caja, consecutivo_num):
    """
    TS_CAJAS.CONSECUTIVO_ACTUAL = GREATEST(actual, consecutivo_num) (nunca retrocede). Operación
    idempotente; si Oracle no responde solo registra un warning (el ticket local ya está guardado).
    Retorna True si actualizó una fila.
    """
    if not id_caja or not consecutivo_num or consecutivo_num <= 0:
        return False
    try:
        conn = get_oracle_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE TS_CAJAS SET CONSECUTIVO_ACTUAL = GREATEST(NVL(CONSECUTIVO_ACTUAL, 0), %s) "
                "WHERE TRIM(ID_CAJA) = %s",
                [int(consecutivo_num), str(id_caja).strip()],
            )
            actualizadas = cursor.rowcount
        if not conn.get_autocommit() and not conn.in_atomic_block:
            conn.commit()
        return bool(actualizadas)
    except Exception as exc:
        logger.warning(
            f"POS: no se pudo actualizar TS_CAJAS.CONSECUTIVO_ACTUAL (caja {id_caja}, "
            f"consecutivo {consecutivo_num}): {exc}"
        )
        return False


def _datos_empresa(request):
    """
    Datos de la empresa para el encabezado/CUFE. Nunca lanza excepciones.
    Usa _fetch_empresa_data (TRIM(ID_SISTEMA) con fallback a '1' y a la primera fila de SG_SISTEMAS),
    de modo que NIT, dirección y responsabilidades tributarias no se pierdan por un id de sesión
    que no coincide.
    """
    id_sistema = _id_sistema_sesion(request)
    datos = {
        'nom_sistema': request.session.get('nom_empresa') or '',
        'nit_emp': '', 'dir_emp': '', 'municipio_emp': '', 'tels_emp': '', 'contribuyente': '',
    }
    try:
        from impresion.document_renderer import _fetch_empresa_data
        with get_oracle_connection().cursor() as cursor:
            emp = _fetch_empresa_data(cursor, id_sistema)
        datos['nom_sistema'] = emp.get('nom_empresa') or datos['nom_sistema']
        datos['nit_emp'] = str(emp.get('nit') or '')
        datos['dir_emp'] = emp.get('dir') or ''
        datos['contribuyente'] = emp.get('obser1') or ''
    except Exception as exc:
        logger.warning(f"POS: no se pudieron leer los datos de empresa en Oracle: {exc}")
    return datos


def _nit_sin_dv(nit):
    """Solo dígitos del NIT sin dígito de verificación (formato 'NNNNNNNNN-D')."""
    return re.sub(r'\D', '', str(nit or '').split('-')[0])


CENT = Decimal('0.01')
CERO = Decimal('0')


def _r2(valor):
    """Redondeo half-up a 2 decimales (idéntico a r2() de templates/pos/pos.html)."""
    return Decimal(valor).quantize(CENT, rounding=ROUND_HALF_UP)


def _r0(valor):
    """Redondeo half-up al peso entero (idéntico a Math.round de templates/pos/pos.html)."""
    return Decimal(valor).quantize(Decimal('1'), rounding=ROUND_HALF_UP)


def calcular_ticket_en_reversa(lineas, descuento_global=0):
    """
    Cálculo en reversa de un ticket POS cuyos precios YA INCLUYEN IVA e INC.
    Misma fórmula que recalcTaxes() de templates/pos/pos.html, de modo que
    Caja (JS) == PDF == CUFE == JSON Binapps.

    lineas: iterable de dicts con cantidad, vlr_unitario (con impuestos), porc_descuento,
            descuento_valor (COP exacto de la línea; opcional), porc_iva, porc_inc y
            vlr_inc_fijo_unit (los tres últimos opcionales).
    Descuentos:
      - Si alguna línea trae descuento_valor > 0, cada línea recibe EXACTAMENTE el suyo (topado a su bruto)
        y se calcula su propio IVA/INC; el descuento_global se ignora (no se prorratea a líneas con 0).
      - Solo si NINGUNA línea trae descuento_valor se prorratea descuento_global entre las líneas (respaldo).
    Retorna {'lineas': [...], 'tot_bruto', 'tot_descuento', 'tot_base', 'tot_iva', 'tot_inc',
             'tot_pagar'} con Decimals a 2 decimales. Por línea: bruto, descuento, total_pagar,
    base_neta, iva, inc, vlr_unit_neto; siempre base_neta + iva + inc == total_pagar.
    """
    lineas = list(lineas)
    hay_desc_item = any(_r0(ln.get('descuento_valor') or 0) > 0 for ln in lineas)
    pre = []
    for ln in lineas:
        # Bruto y descuento de línea al peso entero: coincide peso a peso con el POS (cantidades fraccionadas)
        bruto = _r0(Decimal(ln['cantidad']) * Decimal(ln['vlr_unitario']))
        propio = _r0(bruto * Decimal(ln.get('porc_descuento') or 0) / Decimal('100'))
        propio = min(bruto, _r0(propio + max(CERO, _r0(ln.get('descuento_valor') or 0))))
        pre.append((bruto, propio, max(CERO, _r2(bruto - propio))))

    suma_neto = _r2(sum((p[2] for p in pre), CERO))
    global_dto = CERO if hay_desc_item else min(max(_r2(descuento_global or 0), CERO), suma_neto)
    ultima_pos = max((k for k, p in enumerate(pre) if p[2] > 0), default=-1)

    resultado = []
    asignado = CERO
    for k, (ln, (bruto, propio, neto)) in enumerate(zip(lineas, pre)):
        cuota = CERO
        if suma_neto > 0 and neto > 0:
            cuota = _r2(global_dto - asignado) if k == ultima_pos else _r2(global_dto * neto / suma_neto)
            asignado = _r2(asignado + cuota)
        pagar = max(CERO, _r2(neto - cuota))

        cantidad = Decimal(ln['cantidad'])
        inc_fijo = min(pagar, _r2(cantidad * Decimal(ln.get('vlr_inc_fijo_unit') or 0)))
        saldo = _r2(pagar - inc_fijo)
        p_iva = Decimal(ln.get('porc_iva') or 0) / Decimal('100')
        p_inc = Decimal(ln.get('porc_inc') or 0) / Decimal('100')
        base = _r2(saldo / (Decimal('1') + p_iva + p_inc))
        iva = _r2(base * p_iva)
        inc_pct = _r2(base * p_inc)
        base = _r2(pagar - iva - inc_pct - inc_fijo)  # el residuo de redondeo (<= 0.01) va a la base
        resultado.append({
            'bruto': bruto, 'descuento': _r2(propio + cuota), 'total_pagar': pagar,
            'base_neta': base, 'iva': iva, 'inc': _r2(inc_fijo + inc_pct),
            'vlr_unit_neto': (base / cantidad) if cantidad else CERO,
        })

    def total(clave):
        return _r2(sum((r[clave] for r in resultado), CERO))

    return {
        'lineas': resultado,
        'tot_bruto': total('bruto'), 'tot_descuento': total('descuento'),
        'tot_base': total('base_neta'), 'tot_iva': total('iva'), 'tot_inc': total('inc'),
        'tot_pagar': total('total_pagar'),
    }


def _cargar_inc_fijo_articulos(ids_articulos):
    """
    {id_articulo: INC fijo por unidad} desde IN_ARTICULOS.IMPOCONSUMO (Oracle). El detalle POS
    guardado en SQLite no conserva el INC, así que se consulta con la misma fuente del catálogo.
    Si Oracle no responde retorna {} (se calcula sin INC fijo) y registra una advertencia.
    """
    ids = sorted({str(i) for i in ids_articulos if i})
    if not ids:
        return {}
    try:
        marcadores = ','.join(['%s'] * len(ids))
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(
                f"SELECT ID_ARTICULO, NVL(IMPOCONSUMO, 0) FROM IN_ARTICULOS WHERE ID_ARTICULO IN ({marcadores})",
                ids,
            )
            return {str(r[0]): Decimal(str(r[1] or 0)) for r in cursor.fetchall()}
    except Exception as exc:
        logger.warning(f"POS: no se pudo leer IMPOCONSUMO de IN_ARTICULOS: {exc}")
        return {}


def _calcular_ticket(header, items):
    """Aplica calcular_ticket_en_reversa a un ticket grabado (header + detalle SQLite)."""
    inc_fijo = _cargar_inc_fijo_articulos(it.id_articulo for it in items)
    lineas = [{
        'cantidad': it.cantidad, 'vlr_unitario': it.vlr_unitario, 'porc_descuento': it.porc_descuento,
        'descuento_valor': it.descuento_valor,
        'porc_iva': it.porc_iva, 'porc_inc': CERO,
        'vlr_inc_fijo_unit': inc_fijo.get(str(it.id_articulo), CERO),
    } for it in items]
    calculo = calcular_ticket_en_reversa(lineas, header.descuento_promocion)
    if abs(calculo['tot_pagar'] - header.tot_ticket) > CENT:
        logger.warning(
            f"POS {header.numero_ticket}: total recalculado {calculo['tot_pagar']} != tot_ticket grabado {header.tot_ticket}"
        )
    return calculo


def _armar_datos_dian(header, items, prefijo, empresa, calculo, tercero=None, emisor=None, atendido_por=''):
    """
    Construye (header_data, items_data, taxes_data) con las llaves de InvoicePayloadBuilder.
    VLR_UNITARIO es el valor unitario NETO sin impuestos (base_neta / cantidad), por lo que
    CANTIDAD * VLR_UNITARIO = base_neta y TaxExclusive + IVA + INC = PayableAmount.
    `tercero` (obtener_tercero_pos) aporta los datos reales de CO_TERCEROS para CustomerInformation.
    `emisor` (obtener_datos_emisor_pos) aporta prefijo y resolución DIAN de TS_CAJAS y las
    responsabilidades tributarias (contribuyente -> Note2). `atendido_por` es el cajero
    (VENDEDOR_NOMBRE_LARGO -> SalesPerson / SalespersonName).
    """
    tercero = tercero or {}
    emisor = emisor or {}
    nit_adq = tercero.get('nit') or header.id_tercero or CONSUMIDOR_FINAL
    razon_social = tercero.get('razon_social') or header.nom_tercero
    fecha = _fecha_bogota(header.fch_ticket)
    id_safe = re.sub(r'[^A-Za-z0-9_-]', '_', header.numero_ticket)
    header_data = {
        'ID_DOCUMENTO': id_safe,
        'NUM_DOCUMENTO': header.numero_ticket,
        'FCH_DOCUMENTO': fecha.strftime('%Y-%m-%dT%H:%M:%S'),
        'TOT_DOCUMENTO': float(calculo['tot_pagar']),
        'TOT_MERCANCIA': float(calculo['tot_base']),
        'PLAZO_PAGO': 0,
        'REGIMEN': tercero.get('regimen') or '2',
        'PREFIJO': str(emisor.get('prefijo') or prefijo or '').strip(),
        'NUM_RESOLUCION': str(emisor.get('num_resolucion') or '').strip(),
        'NIT_TERCERO': nit_adq,
        'DIGITO_VERIFICACION': tercero.get('digito_verificacion', ''),
        'RAZON_SOCIAL': razon_social,
        'NOMBRE_COMERCIAL': tercero.get('nombre_comercial') or razon_social,
        'EMAIL': tercero.get('email', ''),
        'DIRECCION': tercero.get('direccion', ''),
        'TELEFONO': tercero.get('telefono', ''),
        'ID_MUNICIPIO_DIAN': tercero.get('id_municipio_dian', ''),
        'DEPARTAMENTO_NOMBRE': tercero.get('departamento_nombre', ''),
        'MUNICIPIO_NOMBRE': tercero.get('municipio_nombre', ''),
        'CREADO_POR': empresa.get('nom_sistema', ''),
        'VENDEDOR_NOMBRE_LARGO': str(atendido_por or '').strip(),
        'NOTE_2': str(emisor.get('contribuyente') or '').strip(),
    }
    items_data = []
    for it, c in zip(items, calculo['lineas']):
        items_data.append({
            'ID_ARTICULO': it.id_articulo,
            'NOM_ARTICULO': it.nom_articulo,
            'CANTIDAD': float(it.cantidad),
            'VLR_UNITARIO': float(c['vlr_unit_neto']),
            'VLR_IVA_LINEA': float(c['iva']),
            'PORC_IVA': float(it.porc_iva),
            'VLR_IMPOCONSUMO_LINEA': float(c['inc']),
            'PORC_IMPOCONSUMO': 0.0,
            'BASE_LINEA': float(c['base_neta']),
        })
    return header_data, items_data, {}


def _texto_tef(valor, max_len=None):
    """Valor opcional del JSON del ticket -> str ('' si falta). dict/list se serializan como JSON."""
    if valor is None:
        return ''
    if isinstance(valor, (dict, list)):
        valor = json.dumps(valor, ensure_ascii=False)
    texto = str(valor).strip()
    return texto[:max_len] if max_len else texto


def _armar_ticket_data(header, items, cufe, empresa, estado_dian, calculo, atendido_por='', tercero=None):
    """
    Diccionario para templates/plantilla_tiquete_pos_weasyprint.html.

    V.UNIT y TOTAL se imprimen con impuestos incluidos (tal como se vende); base, IVA e INC
    salen de calcular_ticket_en_reversa (la misma fuente del CUFE y del JSON DIAN).
    Los valores se envían numéricos; el renderizador los redondea a cero decimales.
    Caja = TS_CAJAS.COD_CAJA (empresa['cod_caja']); tercero = CO_TERCEROS (solo NIT y NOM_TERCERO).
    """
    tercero = tercero or {}
    fecha = _fecha_bogota(header.fch_ticket)
    turno = header.turno if header.turno_id else None

    lineas = []
    grupos = {}
    for it, c in zip(items, calculo['lineas']):
        lineas.append({
            'cantidad': it.cantidad,
            'referencia': it.referencia or it.id_articulo,
            'nom_articulo': it.nom_articulo,
            'vlr_unitario': it.vlr_unitario,
            'vlr_total': c['bruto'],
            # Solo líneas con descuento real imprimen "Descuento (-)"; el resto va en 0 (la plantilla no lo muestra)
            'descuento': c['descuento'] if c['descuento'] > 0 else CERO,
            'porc_iva': it.porc_iva or CERO,
            'grupo_compuesto': (it.grupo_compuesto or '').strip(),
        })
        g = grupos.setdefault(it.porc_iva or CERO, {'base': CERO, 'iva': CERO, 'inc': CERO})
        g['base'] += c['base_neta']
        g['iva'] += c['iva']
        g['inc'] += c['inc']

    # Una fila por tarifa de IVA; el INC (si existe) se agrega como fila propia para que
    # BASE + VLR IMPUESTO del TOTAL cuadre con el TOTAL A PAGAR.
    impuestos = []
    for porc, g in sorted(grupos.items()):
        impuestos.append({'porc': porc, 'base': g['base'], 'valor': g['iva']})
    tot_inc = calculo['tot_inc']
    if tot_inc:
        impuestos.append({'porc': CERO, 'tipo': 'INC', 'base': CERO, 'valor': tot_inc})

    pagos = [
        {'metodo': nombre, 'valor': valor}
        for nombre, valor in (
            ('Efectivo', header.pago_efectivo), ('Tarjeta', header.pago_tarjeta),
            ('Transferencia', header.pago_transferencia), ('Puntos', header.pago_puntos),
            ('Bono', getattr(header, 'pago_bono', CERO)),
        ) if valor
    ]
    return {
        **empresa,
        'num_documento': header.numero_ticket,
        'fch_documento': fecha.strftime('%Y-%m-%d %H:%M:%S'),
        'caja': empresa.get('cod_caja') or '',  # solo TS_CAJAS.COD_CAJA (nunca nombre/alias de la caja)
        'atendido_por': atendido_por or (turno.usuario if turno else ''),
        'nom_tercero': tercero.get('nom_tercero') or header.nom_tercero,
        'nit_tercero': tercero.get('nit') or header.id_tercero or CONSUMIDOR_FINAL,
        'items': lineas,
        'tot_items': len(lineas),
        'tot_mercancia': calculo['tot_bruto'],
        'tot_descuento': calculo['tot_descuento'],
        'total_descuentos': calculo['tot_descuento'],
        'tot_documento': calculo['tot_pagar'],
        'impuestos': impuestos,
        'pagos': pagos,
        'pago_bono': getattr(header, 'pago_bono', CERO) or CERO,
        'codigo_bono_redimido': getattr(header, 'codigo_bono_redimido', '') or '',
        'cambio': header.cambio if header.pago_efectivo else CERO,
        'cufe': cufe,
        'estado_dian': estado_dian,
        'fecha_documento_raw': fecha,
    }


def _nombre_atendido_por(request, header):
    """Nombre del cajero tal como se muestra en el menú principal (base.html): sesión usuario_nombre / pos_user.nombre."""
    pos_user = request.session.get('pos_user') or {}
    nombre = request.session.get('usuario_nombre') or pos_user.get('nombre')
    if nombre:
        return str(nombre).strip()
    return header.turno.usuario if header.turno_id else ''


def _ruta_relativa_pdf(pdf_path):
    """Ruta del PDF relativa a MEDIA_ROOT/BASE_DIR (no se expone la ruta absoluta del servidor)."""
    base = str(getattr(settings, 'MEDIA_ROOT', '') or '').strip() or str(settings.BASE_DIR)
    try:
        return Path(pdf_path).resolve().relative_to(Path(base).resolve()).as_posix()
    except Exception:
        return os.path.basename(pdf_path)


def _binapps_tenant_id():
    """
    Tenant ID de Binapps, resuelto en el hilo HTTP (donde sí hay tenant Oracle activo) para que el
    worker de Django-Q no consulte Oracle. SG_PARAMETROS.BAPP_TEN -> BINAPPS_TENANT_ID -> '1'.
    """
    try:
        from services.legacy_repository import get_system_parameter
        valor = str(get_system_parameter('BAPP_TEN', '') or '').strip()
    except Exception as exc:
        logger.warning(f"POS: no se pudo leer BAPP_TEN de Oracle: {exc}")
        valor = ''
    return valor or os.getenv('BINAPPS_TENANT_ID') or '1'


def _procesar_tiquete_pos(request, header, empresa, es_nuevo=True):
    """
    Post-grabación de un tiquete POS: CUFE local, JSON DIAN real en disco, encolado DIAN
    y PDF térmico. El tiquete ya está grabado en SQLite; NADA de lo que ocurre aquí
    puede propagar una excepción ni bloquear la caja.

    es_nuevo=False (reintento de sincronización de un ticket ya grabado): solo se
    recalculan CUFE y PDF; no se vuelve a escribir JSON ni a encolar.
    """
    prefijo = request.session.get('prefijo_numeracion')
    resultado = {
        'ticket_id': header.numero_ticket, 'cufe': '', 'pdf_nombre': None, 'pdf_ruta': None,
        'estado_dian': 'PENDIENTE_CIERRE_Z', 'payload_guardado': False,
    }
    items = []
    try:
        header.refresh_from_db()
        items = list(header.items.order_by('id'))
        calculo = _calcular_ticket(header, items)
    except Exception as exc:
        logger.error(f"POS {header.numero_ticket}: no se pudo leer el tiquete grabado: {exc}")
        resultado['estado_dian'] = 'ERROR_LECTURA'
        return resultado

    # Adquirente real desde CO_TERCEROS (NIT/ID del ticket; respaldo 222222222222). No lanza excepciones.
    from impresion.document_renderer import obtener_tercero_pos
    tercero = obtener_tercero_pos(header.id_tercero or CONSUMIDOR_FINAL)

    # Emisor, resolución DIAN, prefijo y clave técnica de la caja (TS_CAJAS) + SG_SISTEMAS, una sola vez
    # y ANTES del CUFE y del JSON. obtener_datos_emisor_pos nunca lanza excepciones.
    emisor = {}
    try:
        from impresion.document_renderer import obtener_datos_emisor_pos
        caja_id = header.turno.caja_id if header.turno_id else ''
        emisor = obtener_datos_emisor_pos(caja_id, id_sistema=_id_sistema_sesion(request)) or {}
    except Exception as exc:
        logger.error(f"POS {header.numero_ticket}: no se pudieron leer los datos del emisor: {exc}")

    # 1. CUFE local (SHA-384). Siempre disponible, sin red.
    try:
        from facturacion.dian_async import calcular_cufe_local, get_dian_cufe_config
        cfg = get_dian_cufe_config()
        fecha = _fecha_bogota(header.fch_ticket)
        resultado['cufe'] = calcular_cufe_local(
            num_fac=header.numero_ticket,
            fecha=fecha.strftime('%Y-%m-%d'),
            hora=fecha.strftime('%H:%M:%S-05:00'),
            val_fac=calculo['tot_base'], val_iva=calculo['tot_iva'], val_inc=calculo['tot_inc'], val_ica=0,
            val_tot=calculo['tot_pagar'],
            nit_ofe=_nit_sin_dv(empresa.get('nit_emp')),
            num_adq=tercero.get('nit') or header.id_tercero or CONSUMIDOR_FINAL,
            # Clave técnica de la caja (TS_CAJAS.CLAVE_TECNICA); DIAN_CLAVE_TECNICA del .env solo como respaldo.
            clave_tecnica=emisor.get('clave_tecnica') or cfg['clave_tecnica'],
            tipo_ambiente=cfg['tipo_ambiente'],
        )
    except Exception as exc:
        logger.error(f"POS {header.numero_ticket}: error calculando CUFE local: {exc}")

    # 2. JSON real (dry_run=False) escrito en logs/fel_payloads + 3. encolado DIAN
    if es_nuevo:
        payload = None
        try:
            from services.payload_builder import InvoicePayloadBuilder
            header_data, items_data, taxes_data = _armar_datos_dian(
                header, items, prefijo, empresa, calculo, tercero, emisor=emisor,
                atendido_por=_nombre_atendido_por(request, header),
            )
            payload = InvoicePayloadBuilder.build_invoice_payload(header_data, items_data, taxes_data)
            resultado['payload_guardado'] = True
        except Exception as exc:
            logger.error(f"POS {header.numero_ticket}: no se pudo generar el JSON DIAN: {exc}")
            resultado['estado_dian'] = 'ERROR_PAYLOAD'

        # La transmisión por tiquete es opt-in: el Cierre Z ya consolida y transmite
        # un documento maestro (ver pos_consolidator); transmitir ambos duplicaría la venta.
        if payload is not None and getattr(settings, 'POS_DIAN_TRANSMIT_ON_SYNC',
                                           os.getenv('POS_DIAN_TRANSMIT_ON_SYNC', '').lower() in ('1', 'true', 'yes')):
            try:
                from facturacion.dian_async import encolar_transmision_pos
                # El tenant de Binapps se resuelve aquí (hilo HTTP con tenant Oracle activo), no en el worker.
                binapps_tenant_id = _binapps_tenant_id()
                resultado['task_id'] = str(
                    encolar_transmision_pos(header.numero_ticket, payload, tenant_id=binapps_tenant_id)
                )
                resultado['estado_dian'] = 'ENCOLADO'
            except Exception as exc:
                logger.error(f"POS {header.numero_ticket}: no se pudo encolar la transmisión DIAN: {exc}")
                resultado['estado_dian'] = 'PENDIENTE_CIERRE_Z'

    # 4. PDF térmico
    try:
        from impresion.document_renderer import render_pos_ticket_to_pdf
        # Emisor (ya leído arriba): resolución DIAN y responsabilidades tributarias, misma fuente Oracle que la factura masiva.
        empresa_pdf = {**empresa, **{k: v for k, v in emisor.items() if v}}
        ticket_data = _armar_ticket_data(
            header, items, resultado['cufe'], empresa_pdf, resultado['estado_dian'], calculo,
            atendido_por=_nombre_atendido_por(request, header), tercero=tercero,
        )
        pdf_path = render_pos_ticket_to_pdf(ticket_data, prefijo_numeracion=prefijo)
        resultado['pdf_nombre'] = os.path.basename(pdf_path)
        resultado['pdf_ruta'] = _ruta_relativa_pdf(pdf_path)
    except Exception as exc:
        logger.error(f"POS {header.numero_ticket}: no se pudo generar el PDF térmico: {exc}")

    return resultado


@pos_role_required(*ROLES_APERTURA)
def pos_home(request):
    """Renderiza la pantalla principal del Punto de Venta (POS)."""
    turno_abierto = PosTurno.objects.filter(
        estado='ABIERTO', token_empresa=_token_empresa_sesion(request)
    ).order_by('-id_turno').first()
    if turno_abierto is None:
        return redirect('pos:apertura_turno')
    if not request.session.get('caja_id'):
        request.session['caja_id'] = turno_abierto.caja_id
        request.session['turno_id'] = turno_abierto.id_turno
    context = {
        'turno_abierto': turno_abierto
    }
    return render(request, 'pos/pos.html', context)


def _cargar_recetas_compuestos():
    """
    {id_articulo_terminado: [{'id_articulo': mat_prima, 'cantidad': float}]} desde
    IN_TRANSF_COMPONENTE_ITEMS. Si la tabla no existe en el esquema retorna {} (el POS vende el padre).
    """
    recetas = {}
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(
                "SELECT TRIM(ID_ARTICULO_TERMINADO), TRIM(ID_ARTICULO_MAT_PRIMA), CANTIDAD "
                "FROM IN_TRANSF_COMPONENTE_ITEMS"
            )
            for terminado, mat_prima, cantidad in cursor.fetchall():
                if not terminado or not mat_prima:
                    continue
                recetas.setdefault(str(terminado).strip(), []).append(
                    {'id_articulo': str(mat_prima).strip(), 'cantidad': float(cantidad or 0)}
                )
    except Exception as exc:
        logger.warning(f"POS: no se pudieron leer recetas de IN_TRANSF_COMPONENTE_ITEMS: {exc}")
        return {}
    return recetas


def api_catalog(request):
    """
    Descarga el catálogo maestro (IN_ARTICULOS + IN_GRAVAMENES).
    Se ejecuta al iniciar el turno para sincronizar IndexedDB en el navegador.
    """
    query = """
    SELECT 
        a.ID_ARTICULO,
        a.REFERENCIA,
        a.NOM_ARTICULO,
        NVL(a.CODIGO_BARRAS, '') AS CODIGO_BARRAS,
        NVL(a.VLR_REPOSICION, 0) AS PRECIO,
        a.ID_GRAVAMEN,
        NVL(g.PORC_GRAVAMEN, 0) AS PORC_GRAVAMEN,
        NVL(a.IMPOCONSUMO, 0) AS VLR_INC_FIJO_UNIT,
        a.ID_GRUPO,
        a.ID_LINEA,
        NVL(TRIM(a.SIONO_SERIE), 'N') AS SIONO_SERIE,
        NVL(TRIM(a.SIONO_TRANSFORMACION), 'N') AS SIONO_TRANSFORMACION
    FROM IN_ARTICULOS a
    LEFT JOIN IN_GRAVAMENES g ON a.ID_GRAVAMEN = g.ID_GRAVAMEN
    WHERE NVL(a.ACTIVO_INACTIVO, 'A') = 'A'
    """
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(query)
            rows = cursor.fetchall()
            columns = [col[0].lower() for col in cursor.description]
            catalog = [dict(zip(columns, row)) for row in rows]

        recetas = _cargar_recetas_compuestos()
        for item in catalog:
            es_comp = (str(item.pop('siono_transformacion', 'N') or 'N').strip().upper() == 'S'
                       or str(item.pop('siono_serie', 'N') or 'N').strip().upper() == 'S')
            item['es_compuesto'] = bool(es_comp)
            if es_comp:
                item['componentes'] = recetas.get(str(item['id_articulo']).strip(), [])

        for item in catalog:
            item['precio'] = float(item['precio'])
            item['porc_gravamen'] = float(item['porc_gravamen'])
            # IN_ARTICULOS.IMPOCONSUMO es un valor fijo por unidad (COP); no existe INC porcentual.
            item['vlr_inc_fijo_unit'] = float(item['vlr_inc_fijo_unit'])
            item['porc_impoconsumo'] = 0.0
            # Para cruzar promociones por Grupo/Línea en el POS offline (siempre texto; '' si es nulo).
            item['id_grupo'] = str(item.get('id_grupo') or '').strip()
            item['id_linea'] = str(item.get('id_linea') or '').strip()

        return JsonResponse({'status': 'success', 'catalog': catalog, 'count': len(catalog)})
    except Exception as e:
        logger.error(f"Error al obtener catálogo maestro POS: {e}")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


def api_terceros(request):
    """
    Buscador rápido de clientes en CO_TERCEROS (solo por NIT/identificación o por nombre).
    COD_TERCERO es el NIT/cédula; ID_TERCERO es el código interno y NO participa en la búsqueda
    (se devuelve únicamente porque el tiquete se graba con él).
    Utiliza ROWNUM <= 30 para estricta compatibilidad con Oracle 11g.
    """
    q = request.GET.get('q', '').strip().upper()
    if not q:
        query = """
        SELECT * FROM (
            SELECT ID_TERCERO, NOM_TERCERO, COD_TERCERO FROM CO_TERCEROS ORDER BY NOM_TERCERO
        ) WHERE ROWNUM <= 30
        """
        params = []
    else:
        query = """
        SELECT * FROM (
            SELECT ID_TERCERO, NOM_TERCERO, COD_TERCERO FROM CO_TERCEROS
            WHERE UPPER(COD_TERCERO) LIKE %s OR UPPER(NOM_TERCERO) LIKE %s
            ORDER BY NOM_TERCERO
        ) WHERE ROWNUM <= 30
        """
        wildcard = f"%{q}%"
        params = [wildcard, wildcard]

    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()
            terceros = [
                {
                    'id_tercero': row[0],
                    'nom_tercero': row[1],
                    'cod_tercero': (str(row[2]).strip() if row[2] is not None else '') or str(row[0]),
                }
                for row in rows
            ]

        return JsonResponse({'status': 'success', 'terceros': terceros})
    except Exception as e:
        logger.error(f"Error en buscador de terceros POS: {e}")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


def _pdf_tiquete_response(request):
    """
    GET ?pdf=1&ticket_id=<id>: devuelve el PDF térmico de un tiquete ya sincronizado de la empresa en
    sesión (reimpresión). Regenera CUFE/PDF con _procesar_tiquete_pos(es_nuevo=False): no duplica JSON ni DIAN.
    """
    from django.http import FileResponse
    ticket_id = str(request.GET.get('ticket_id', '')).strip()
    if not ticket_id:
        return JsonResponse({'status': 'error', 'message': 'Falta ticket_id.'}, status=400)
    header = PosTicketHeader.objects.filter(
        ticket_id=_clave_tenant(_token_empresa_sesion(request), ticket_id),
        token_empresa=_token_empresa_sesion(request),
    ).first()
    if not header:
        return JsonResponse({
            'status': 'error',
            'message': 'El tiquete aún no está sincronizado con el servidor; intente de nuevo en unos segundos.'
        }, status=404)

    resultado = _procesar_tiquete_pos(request, header, _datos_empresa(request), es_nuevo=False)
    ruta = resultado.get('pdf_ruta')
    if not ruta:
        return JsonResponse({'status': 'error', 'message': 'No se pudo generar el PDF del tiquete.'}, status=500)

    from impresion.document_renderer import _get_facturas_base_dir
    base_media = Path(str(getattr(settings, 'MEDIA_ROOT', '') or '').strip() or str(settings.BASE_DIR)).resolve()
    pdf_path = (base_media / ruta).resolve()
    try:
        pdf_path.relative_to(Path(_get_facturas_base_dir()).resolve())   # solo archivos bajo la carpeta de facturas
    except ValueError:
        return JsonResponse({'status': 'error', 'message': 'Ruta de PDF no permitida.'}, status=403)
    if not pdf_path.is_file():
        return JsonResponse({'status': 'error', 'message': 'El PDF del tiquete no se encuentra en el servidor.'}, status=404)
    response = FileResponse(open(pdf_path, 'rb'), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{pdf_path.name}"'
    return response


def _leer_politica_devoluciones_oracle(request) -> Dict[str, Any]:
    """
    Lee desde Oracle (PARAMETRO_CAR) con tolerancia a fallos los parámetros de devoluciones POS
    (SPEC-016 v2.0), normalizando ID_SISTEMA a '1' para Doors.
    Nunca lanza excepciones: retorna defaults seguros para que el POS opere offline.
    """
    modo = 'AMBOS'
    permite_sin_factura = 'S'
    tope_efectivo = Decimal('200000')
    dias_max_dev = 30
    dias_vigencia_bono = 90

    id_sis_doors = _normalizar_id_sistema_doors(_id_sistema_sesion(request))
    try:
        with get_oracle_connection().cursor() as cursor:
            def _param(nombre: str) -> str:
                cursor.execute(
                    "SELECT PARAMETRO_CAR(%s, SYSDATE, %s) FROM DUAL",
                    [nombre, id_sis_doors],
                )
                fila = cursor.fetchone()
                return str(fila[0]).strip() if fila and fila[0] is not None else ''

            raw_modo = _param('POS_MODO_DEVOLUCION').upper()
            if raw_modo in ('EFECTIVO', 'BONO', 'AMBOS'):
                modo = raw_modo

            raw_sin_fac = _param('POS_PERMITE_DEV_SIN_FACTURA').upper()
            if raw_sin_fac in ('S', 'N'):
                permite_sin_factura = raw_sin_fac

            raw_tope = _param('POS_TOPE_DEV_EFECTIVO')
            if raw_tope:
                try:
                    val_tope = Decimal(raw_tope.replace(',', '.'))
                    if val_tope >= CERO:
                        tope_efectivo = _r2(val_tope)
                except Exception:
                    pass

            raw_dias = _param('POS_DIAS_MAX_DEVOLUCION')
            if raw_dias and raw_dias.isdigit() and int(raw_dias) > 0:
                dias_max_dev = int(raw_dias)

            raw_vig = _param('POS_DIAS_VIGENCIA_BONO')
            if raw_vig and raw_vig.isdigit() and int(raw_vig) > 0:
                dias_vigencia_bono = int(raw_vig)
    except Exception as exc:
        logger.warning(f"POS: no se pudieron leer parámetros de devoluciones desde Oracle: {exc}")

    return {
        'pos_modo_devolucion': modo,
        'pos_permite_dev_sin_factura': permite_sin_factura,
        'pos_tope_dev_efectivo': float(tope_efectivo),
        'pos_tope_dev_efectivo_dec': tope_efectivo,
        'pos_dias_max_devolucion': dias_max_dev,
        'pos_dias_vigencia_bono': dias_vigencia_bono,
    }


def _serializar_politica_devoluciones(politica: Dict[str, Any]) -> Dict[str, Any]:
    """Versión serializable a JSON de la política de devoluciones (sin Decimal crudo)."""
    return {
        'pos_modo_devolucion': politica['pos_modo_devolucion'],
        'pos_permite_dev_sin_factura': politica['pos_permite_dev_sin_factura'],
        'pos_tope_dev_efectivo': float(politica['pos_tope_dev_efectivo']),
        'pos_dias_max_devolucion': int(politica['pos_dias_max_devolucion']),
        'pos_dias_vigencia_bono': int(politica['pos_dias_vigencia_bono']),
    }


@csrf_exempt
@pos_role_required(*ROLES_APERTURA)
def api_shift_open(request):
    """Apertura de Caja: Exige ingresar la Base Económica inicial antes de facturar."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido'}, status=405)

    try:
        data = json.loads(request.body)
        caja_id = _caja_id_sesion(request, enviado=data.get('caja_id'))
        if _obtener_numeracion_caja(caja_id) is None:
            return JsonResponse({
                'status': 'error',
                'message': 'La caja seleccionada no existe en TS_CAJAS. Realice la apertura desde /pos/apertura/.'
            }, status=400)
        # El usuario sale de la sesión POS; el body nunca define quién abre el turno.
        usuario = (
            (request.session.get('pos_user') or {}).get('email')
            or request.session.get('id_usuario')
            or (request.user.username if request.user.is_authenticated else None)
            or 'cajero'
        )
        usuario = str(usuario)
        base_economica = Decimal(str(data.get('base_economica', 0)))

        token = _token_empresa_sesion(request)
        turno_existente = PosTurno.objects.filter(
            caja_id=caja_id, estado='ABIERTO', token_empresa=token
        ).first()
        if turno_existente:
            return JsonResponse({
                'status': 'error',
                'message': f'La caja {caja_id} ya tiene un turno abierto (#{turno_existente.id_turno}).'
            }, status=400)

        turno = PosTurno.objects.create(
            token_empresa=token,
            caja_id=caja_id,
            usuario=usuario,
            base_economica=base_economica,
            estado='ABIERTO'
        )
        politica = _serializar_politica_devoluciones(_leer_politica_devoluciones_oracle(request))

        return JsonResponse({
            'status': 'success',
            'message': f'Turno de caja #{turno.id_turno} abierto exitosamente.',
            'turno': {
                'id_turno': turno.id_turno,
                'caja_id': turno.caja_id,
                'usuario': turno.usuario,
                'base_economica': float(turno.base_economica),
                'fch_apertura': turno.fch_apertura.strftime('%Y-%m-%d %H:%M:%S'),
                'estado': turno.estado
            },
            'caja_id': turno.caja_id,
            'numeracion': _obtener_numeracion_caja(turno.caja_id),
            'politica_devoluciones': politica,
        })
    except Exception as e:
        logger.error(f"Error en Apertura de Caja POS: {e}")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


def api_shift_status(request):
    """Consulta el estado del turno actual de caja."""
    caja_id = _caja_id_sesion(request)
    turno = PosTurno.objects.filter(
        caja_id=caja_id, estado='ABIERTO', token_empresa=_token_empresa_sesion(request)
    ).order_by('-id_turno').first()
    politica = _serializar_politica_devoluciones(_leer_politica_devoluciones_oracle(request))
    if not turno:
        return JsonResponse({
            'status': 'success',
            'turno_abierto': False,
            'caja_id': caja_id,
            'numeracion': _obtener_numeracion_caja(caja_id),
            'politica_devoluciones': politica,
        })

    tickets_count = turno.tickets.count()
    return JsonResponse({
        'status': 'success',
        'turno_abierto': True,
        'turno': {
            'id_turno': turno.id_turno,
            'caja_id': turno.caja_id,
            'usuario': turno.usuario,
            'base_economica': float(turno.base_economica),
            'fch_apertura': turno.fch_apertura.strftime('%Y-%m-%d %H:%M:%S'),
            'estado': turno.estado,
            'tickets_count': tickets_count
        },
        'caja_id': turno.caja_id,
        'numeracion': _obtener_numeracion_caja(turno.caja_id),
        'politica_devoluciones': politica,
    })


@csrf_exempt
def api_sync_tickets(request):
    """
    Endpoint para recibir y almacenar los tickets sincronizados desde IndexedDB.
    Acredita puntos acumulados al saldo del cliente en PosPuntosCliente.
    GET con ?pdf=1&ticket_id=... sirve el PDF del tiquete para reimprimirlo.
    """
    if request.method == 'GET' and request.GET.get('pdf'):
        try:
            return _pdf_tiquete_response(request)
        except Exception as e:
            logger.error(f"Error al servir PDF de tiquete POS: {e}")
            return JsonResponse({'status': 'error', 'message': str(e)}, status=500)
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido'}, status=405)

    try:
        raw_payload = json.loads(request.body)
        payload = {str(k).lower(): v for k, v in raw_payload.items()} if isinstance(raw_payload, dict) else {}
        tickets_data = payload.get('tickets', [])
        caja_id = _caja_id_sesion(request, enviado=payload.get('caja_id'))
        token = _token_empresa_sesion(request)

        turno = PosTurno.objects.filter(
            caja_id=caja_id, estado='ABIERTO', token_empresa=token
        ).order_by('-id_turno').first()
        if not turno:
            return JsonResponse({
                'status': 'error',
                'message': 'No hay un turno abierto para asociar los tickets sincronizados.'
            }, status=400)

        synced_ids = []
        tickets_resultado = []
        errores_tickets = []
        empresa_ctx = _datos_empresa(request) if tickets_data else {}
        # Numeración de la caja del turno (una sola lectura de TS_CAJAS por sincronización).
        numeracion = _obtener_numeracion_caja(turno.caja_id) if tickets_data else None
        id_caja_ts = (numeracion or {}).get('id_caja', '')
        prefijo_caja = (numeracion or {}).get('prefijo', '')
        for raw_t_data in tickets_data:
            t_data = {str(k).lower(): v for k, v in raw_t_data.items()} if isinstance(raw_t_data, dict) else {}
            ticket_id = t_data.get('ticket_id')
            if not ticket_id:
                continue
            ticket_id = str(ticket_id).strip()
            # Llave interna única por empresa: dos tenants pueden emitir el mismo 'CJ01-1'.
            ticket_pk = _clave_tenant(token, ticket_id)

            existente = PosTicketHeader.objects.filter(ticket_id=ticket_pk).first()
            if existente and existente.token_empresa != token:
                # Defensa: la llave ya pertenece a OTRA empresa; nunca se trata como reintento idempotente.
                logger.error(
                    f"POS: ticket {ticket_id} rechazado: la llave ya existe bajo otro token_empresa "
                    f"(token actual '{token[:6]}...')."
                )
                errores_tickets.append({
                    'ticket_id': ticket_id,
                    'error': 'COLISION_TICKET_ID',
                    'message': f'El ticket {ticket_id} ya existe para otra empresa.',
                })
                continue
            if existente:
                synced_ids.append(ticket_id)
                # Idempotente: reafirma el consecutivo por si el UPDATE de un intento previo falló.
                _actualizar_consecutivo_caja(id_caja_ts, _consecutivo_num_ticket(t_data, prefijo_caja))
                # Reintento de sync: se devuelve de nuevo CUFE/PDF sin duplicar JSON ni transmisión.
                tickets_resultado.append(_procesar_tiquete_pos(request, existente, empresa_ctx, es_nuevo=False))
                continue

            # Validación de medios de pago ANTES de crear el tiquete: efectivo neto + tarjeta + transferencia + puntos + bono = total.
            try:
                v_total = Decimal(str(t_data.get('tot_ticket') or 0))
                v_efectivo = Decimal(str(t_data.get('pago_efectivo') or 0))
                v_tarjeta = Decimal(str(t_data.get('pago_tarjeta') or 0))
                v_transf = Decimal(str(t_data.get('pago_transferencia') or 0))
                v_puntos = Decimal(str(t_data.get('pago_puntos') or 0))
                v_bono = Decimal(str(t_data.get('pago_bono') or 0))
                v_cambio = Decimal(str(t_data.get('cambio') or 0))
            except Exception:
                return JsonResponse({
                    'status': 'error',
                    'message': f'Tiquete {ticket_id} rechazado: valores de pago o total no numéricos.',
                }, status=400)
            if v_bono < CERO:
                return JsonResponse({
                    'status': 'error',
                    'message': f'Tiquete {ticket_id} rechazado: el pago con bono no puede ser negativo.',
                }, status=400)
            no_efectivo = v_tarjeta + v_transf + v_puntos + v_bono
            if no_efectivo > v_total + Decimal('1'):
                return JsonResponse({
                    'status': 'error',
                    'message': f'Tiquete {ticket_id} rechazado: los medios electrónicos (tarjeta + transferencia + puntos + bono = '
                               f'{no_efectivo}) superan el total de la factura ({v_total}).',
                }, status=400)
            if v_cambio > v_efectivo + Decimal('1'):
                return JsonResponse({
                    'status': 'error',
                    'message': f'Tiquete {ticket_id} rechazado: el cambio ({v_cambio}) supera el efectivo recibido ({v_efectivo}).',
                }, status=400)
            if abs((v_efectivo - v_cambio + no_efectivo) - v_total) > Decimal('1'):
                return JsonResponse({
                    'status': 'error',
                    'message': f'Tiquete {ticket_id} rechazado: efectivo neto ({v_efectivo - v_cambio}) + tarjeta + transferencia '
                               f'+ puntos + bono ({no_efectivo}) = {v_efectivo - v_cambio + no_efectivo} no coincide con el total '
                               f'del tiquete ({v_total}).',
                }, status=400)

            id_tercero = t_data.get('id_tercero', '222222222222')
            puntos_ganados = int(t_data.get('puntos_ganados', 0))
            puntos_redimidos = int(t_data.get('puntos_redimidos_ticket', 0))
            codigo_bono_raw = _texto_tef(
                t_data.get('codigo_bono_redimido') or t_data.get('codigo_bono'), 250
            )
            sqlite_alias = router.db_for_write(PosTicketHeader)

            with transaction.atomic(using=sqlite_alias):
                # Si viene pago con bono, validamos y descontamos saldo atómicamente antes/junto con el tiquete.
                bonos_a_redimir: List[Tuple[PosBonoCliente, Decimal]] = []
                if v_bono > CERO:
                    bonos_lista = t_data.get('bonos_redimidos')
                    if isinstance(bonos_lista, list) and bonos_lista:
                        codigos_items = [
                            (
                                str((b or {}).get('codigo_bono') or (b or {}).get('codigo') or '').strip(),
                                Decimal(str((b or {}).get('valor_redimido') or (b or {}).get('valor') or 0))
                            )
                            for b in bonos_lista if isinstance(b, dict)
                        ]
                    elif codigo_bono_raw:
                        partes = [c.strip() for c in codigo_bono_raw.split(',') if c.strip()]
                        if len(partes) == 1:
                            codigos_items = [(partes[0], v_bono)]
                        else:
                            codigos_items = [(c, CERO) for c in partes]
                    else:
                        return JsonResponse({
                            'status': 'error',
                            'message': f'Tiquete {ticket_id} rechazado: se indicó pago_bono={v_bono} pero falta codigo_bono_redimido.',
                        }, status=400)

                    restante_bono = v_bono
                    codigos_aplicados = []
                    hoy_date = datetime.now(BOGOTA_TZ).date()
                    for cod_b, monto_b in codigos_items:
                        if not cod_b:
                            continue
                        bono_obj = (
                            PosBonoCliente.objects.using(sqlite_alias)
                            .select_for_update()
                            .filter(token_empresa=token, codigo_bono=cod_b)
                            .first()
                        )
                        if not bono_obj:
                            return JsonResponse({
                                'status': 'error',
                                'message': f'Tiquete {ticket_id} rechazado: el bono "{cod_b}" no existe en esta empresa.',
                            }, status=400)
                        if bono_obj.fecha_vencimiento and bono_obj.fecha_vencimiento < hoy_date:
                            if bono_obj.estado != 'VENCIDO':
                                bono_obj.estado = 'VENCIDO'
                                bono_obj.save(using=sqlite_alias, update_fields=['estado'])
                            return JsonResponse({
                                'status': 'error',
                                'message': f'Tiquete {ticket_id} rechazado: el bono "{cod_b}" venció el {bono_obj.fecha_vencimiento}.',
                            }, status=400)
                        if bono_obj.estado not in ('ACTIVO', 'REDIMIDO_PARCIAL') or bono_obj.saldo_disponible <= CERO:
                            return JsonResponse({
                                'status': 'error',
                                'message': f'Tiquete {ticket_id} rechazado: el bono "{cod_b}" no tiene saldo disponible (estado {bono_obj.estado}).',
                            }, status=400)
                        aplicar = monto_b if monto_b > CERO else min(bono_obj.saldo_disponible, restante_bono)
                        if aplicar > bono_obj.saldo_disponible + CENT:
                            return JsonResponse({
                                'status': 'error',
                                'message': f'Tiquete {ticket_id} rechazado: el monto a redimir ({aplicar}) supera el saldo del bono "{cod_b}" ({bono_obj.saldo_disponible}).',
                            }, status=400)
                        aplicar = min(aplicar, bono_obj.saldo_disponible)
                        bonos_a_redimir.append((bono_obj, _r2(aplicar)))
                        codigos_aplicados.append(cod_b)
                        restante_bono = _r2(restante_bono - aplicar)

                    if abs(restante_bono) > Decimal('1'):
                        return JsonResponse({
                            'status': 'error',
                            'message': f'Tiquete {ticket_id} rechazado: los bonos indicados no cubren el valor de pago_bono ({v_bono}).',
                        }, status=400)
                    if not codigo_bono_raw and codigos_aplicados:
                        codigo_bono_raw = ','.join(codigos_aplicados)[:250]

                header = PosTicketHeader.objects.using(sqlite_alias).create(
                    ticket_id=ticket_pk,
                    token_empresa=token,
                    turno=turno,
                    id_tercero=id_tercero,
                    nom_tercero=t_data.get('nom_tercero', 'VENTAS MASIVAS (CONSUMIDOR FINAL)'),
                    fch_ticket=_parsear_fecha_ticket(t_data.get('fch_ticket')),
                    tot_mercancia=Decimal(str(t_data.get('tot_mercancia', 0))),
                    tot_iva=Decimal(str(t_data.get('tot_iva', 0))),
                    tot_ticket=Decimal(str(t_data.get('tot_ticket', 0))),
                    descuento_promocion=Decimal(str(t_data.get('descuento_promocion', 0))),
                    pago_efectivo=Decimal(str(t_data.get('pago_efectivo', 0))),
                    pago_tarjeta=Decimal(str(t_data.get('pago_tarjeta', 0))),
                    pago_transferencia=Decimal(str(t_data.get('pago_transferencia', 0))),
                    pago_puntos=Decimal(str(t_data.get('pago_puntos', 0))),
                    pago_bono=_r2(v_bono),
                    codigo_bono_redimido=codigo_bono_raw,
                    puntos_ganados=puntos_ganados,
                    puntos_redimidos_ticket=puntos_redimidos,
                    cambio=Decimal(str(t_data.get('cambio', 0))),
                    tef_aprobacion=_texto_tef(t_data.get('tef_aprobacion'), 50),
                    tef_franquicia=_texto_tef(t_data.get('tef_franquicia'), 50),
                    tef_ultimos4=_texto_tef(t_data.get('tef_ultimos4'), 10),
                    tef_recibo=_texto_tef(t_data.get('tef_recibo'), 50),
                    tef_respuesta_raw=_texto_tef(t_data.get('tef_respuesta_raw')),
                    sync_status=True,
                    consolidado_cierre=False
                )

                for item_data in t_data.get('items', []):
                    PosTicketDetail.objects.using(sqlite_alias).create(
                        ticket=header,
                        token_empresa=token,
                        id_articulo=item_data.get('id_articulo'),
                        referencia=item_data.get('referencia', ''),
                        nom_articulo=item_data.get('nom_articulo', ''),
                        cantidad=Decimal(str(item_data.get('cantidad', 1))),
                        vlr_unitario=Decimal(str(item_data.get('vlr_unitario', 0))),
                        porc_descuento=Decimal(str(item_data.get('porc_descuento', 0))),
                        descuento_valor=Decimal(str(item_data.get('descuento_valor') or 0)),
                        porc_iva=Decimal(str(item_data.get('porc_iva', 0))),
                        vlr_iva=Decimal(str(item_data.get('vlr_iva', 0))),
                        tot_linea=Decimal(str(item_data.get('tot_linea', 0))),
                        grupo_compuesto=_texto_tef(item_data.get('grupo_compuesto'), 120),
                    )

                # Normaliza base/IVA con la fórmula en reversa del servidor (la misma del JS, del CUFE y
                # del JSON DIAN); corrige también tickets encolados offline con la fórmula anterior.
                detalle = list(header.items.order_by('id'))
                calculo = _calcular_ticket(header, detalle)
                header.tot_mercancia = calculo['tot_base']
                header.tot_iva = calculo['tot_iva']
                header.save(using=sqlite_alias, update_fields=['tot_mercancia', 'tot_iva'])
                for det, c in zip(detalle, calculo['lineas']):
                    if det.vlr_iva != c['iva']:
                        det.vlr_iva = c['iva']
                        det.save(using=sqlite_alias, update_fields=['vlr_iva'])

                # Registrar redenciones de bonos si aplica
                id_sis_tenant = _id_sistema_sesion(request)
                for bono_obj, valor_red in bonos_a_redimir:
                    nuevo_saldo = max(CERO, _r2(bono_obj.saldo_disponible - valor_red))
                    bono_obj.saldo_disponible = nuevo_saldo
                    bono_obj.estado = 'AGOTADO' if nuevo_saldo <= CERO else 'REDIMIDO_PARCIAL'
                    bono_obj.save(using=sqlite_alias, update_fields=['saldo_disponible', 'estado'])
                    PosBonoRedencion.objects.using(sqlite_alias).create(
                        bono=bono_obj,
                        ticket_destino=header,
                        token_empresa=token,
                        id_sistema=id_sis_tenant,
                        valor_redimido=valor_red,
                        fecha_redencion=header.fch_ticket,
                    )

                # Actualizar Fidelización Puntos Cliente (Earn)
                if id_tercero != '222222222222' and puntos_ganados > 0:
                    puntos_obj, _ = PosPuntosCliente.objects.using(sqlite_alias).get_or_create(
                        id_tercero=_clave_tenant(token, id_tercero), token_empresa=token
                    )
                    puntos_obj.puntos_saldo += puntos_ganados
                    puntos_obj.puntos_acumulados += puntos_ganados
                    puntos_obj.save(using=sqlite_alias)

            # Consecutivo por caja: TS_CAJAS.CONSECUTIVO_ACTUAL nunca retrocede (GREATEST).
            # Si Oracle falla solo se registra warning; el ticket local ya quedó guardado.
            _actualizar_consecutivo_caja(id_caja_ts, _consecutivo_num_ticket(t_data, prefijo_caja))

            synced_ids.append(ticket_id)
            tickets_resultado.append(_procesar_tiquete_pos(request, header, empresa_ctx, es_nuevo=True))

        return JsonResponse({
            'status': 'success',
            'synced_ids': synced_ids,
            'tickets': tickets_resultado,
            'errores': errores_tickets,
            'message': f'{len(synced_ids)} tickets sincronizados correctamente.'
        })
    except Exception as e:
        logger.error(f"Error al sincronizar tickets POS: {e}")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


@csrf_exempt
def api_cierre_z(request):
    """
    Cierre Z de la caja (Consolidación Kardex + Asiento Contable Maestro en Oracle).
    dry_run (JSON o ?dry_run=): simulación de solo lectura que devuelve la vista previa sin escribir nada.
    Errores de validación de negocio (ValueError) -> HTTP 400; fallos inesperados -> HTTP 500.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido'}, status=405)

    try:
        data = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'status': 'error', 'message': 'JSON inválido en la solicitud.'}, status=400)
    payload = {str(k).lower(): v for k, v in data.items()} if isinstance(data, dict) else {}

    raw_dry = payload.get('dry_run', request.GET.get('dry_run', False))
    dry_run = raw_dry is True or str(raw_dry).strip().lower() in ('1', 'true', 'si', 'yes')

    try:
        caja_id = _caja_id_sesion(request, enviado=payload.get('caja_id'))

        turno = PosTurno.objects.filter(
            caja_id=caja_id, estado='ABIERTO', token_empresa=_token_empresa_sesion(request)
        ).order_by('-id_turno').first()
        if not turno:
            return JsonResponse(
                {'status': 'error', 'dry_run': dry_run, 'message': 'No hay un turno abierto para cerrar.'},
                status=400
            )

        res = consolidar_cierre_z(turno.id_turno, id_sistema=_id_sistema_sesion(request), dry_run=dry_run)
        if res.get('status') in ('success', 'preview'):
            return JsonResponse(res, status=200)
        return JsonResponse(res, status=400)

    except ValueError as ve:
        # Validación de negocio: parámetros/plantillas faltantes, descuadre contable, etc.
        return JsonResponse({'status': 'error', 'dry_run': dry_run, 'message': str(ve)}, status=400)
    except Exception as e:
        logger.exception(f"Error en Cierre Z POS: {e}")
        return JsonResponse({'status': 'error', 'dry_run': dry_run, 'message': str(e)}, status=500)


# ==========================================
# ENDPOINTS PROMOCIONES Y FIDELIZACIÓN (CAPÍTULO 7)
# ==========================================

def api_promociones(request):
    """
    Retorna el catálogo JSON de promociones activas y sus reglas (Condiciones y Acciones)
    para ser descargadas e inspeccionadas en tiempo real por IndexedDB en el POS.
    """
    try:
        now = timezone.now()
        # Filtro de vigencia: fch_inicio <= now <= fch_fin (extremos nulos = sin límite)
        promos_qs = PrPromocion.objects.filter(
            Q(token_empresa=_token_empresa_sesion(request)) &
            (Q(fch_inicio__isnull=True) | Q(fch_inicio__lte=now)) &
            (Q(fch_fin__isnull=True) | Q(fch_fin__gte=now)),
            activo=True,
        ).order_by('-prioridad')
        
        promociones_data = []
        for p in promos_qs:
            condiciones = list(p.condiciones.values('id_condicion', 'tipo_condicion', 'valor_condicion', 'cantidad_minima'))
            acciones = list(p.acciones.values('id_accion', 'tipo_accion', 'valor_accion', 'id_articulo_regalo'))
            
            # Convertir Decimals a float para JSON
            for c in condiciones:
                c['cantidad_minima'] = float(c['cantidad_minima'])
            for a in acciones:
                a['valor_accion'] = float(a['valor_accion'])

            promociones_data.append({
                'id_promocion': p.id_promocion,
                'nom_promocion': p.nom_promocion,
                'prioridad': p.prioridad,
                # Motor v2
                'dias_semana': p.dias_semana,
                'monto_minimo': float(p.monto_minimo),
                'alcance': p.alcance,
                'alcance_valores': [v.strip() for v in (p.alcance_valores or '').split(',') if v.strip()],
                'tipo_beneficio': p.tipo_beneficio,
                'valor_beneficio': float(p.valor_beneficio),
                'cada_n_unidades': p.cada_n_unidades,
                # Compatibilidad con el motor anterior
                'condiciones': condiciones,
                'acciones': acciones
            })

        return JsonResponse({'status': 'success', 'promociones': promociones_data, 'count': len(promociones_data)})
    except Exception as e:
        logger.error(f"Error al servir API de promociones POS: {e}")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


def api_puntos_saldo(request):
    """
    Consulta en tiempo real el saldo de puntos de fidelización de un cliente (Burn).
    ESTRICTAMENTE ONLINE: Requiere conexión con el servidor.
    """
    id_tercero = request.GET.get('id_tercero', '').strip()
    if not id_tercero or id_tercero == '222222222222':
        return JsonResponse({'status': 'success', 'id_tercero': id_tercero, 'puntos_saldo': 0, 'valor_cop': 0})

    token = _token_empresa_sesion(request)
    try:
        puntos_obj, _ = PosPuntosCliente.objects.get_or_create(
            id_tercero=_clave_tenant(token, id_tercero), token_empresa=token
        )
        saldo = puntos_obj.puntos_saldo
        valor_cop = saldo * 10 # Regla: 1 punto = $10 COP

        return JsonResponse({
            'status': 'success',
            'id_tercero': id_tercero,
            'puntos_saldo': saldo,
            'valor_cop': valor_cop
        })
    except Exception as e:
        logger.error(f"Error en API puntos saldo POS: {e}")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


@csrf_exempt
def api_puntos_redimir(request):
    """
    Redime/descuenta puntos del saldo del cliente al pagar (Burn).
    ESTRICTAMENTE ONLINE: Valida saldo actual y procesa el descuento de puntos.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Método no permitido'}, status=405)

    try:
        data = json.loads(request.body)
        id_tercero = data.get('id_tercero')
        puntos_a_redimir = int(data.get('puntos_redimir', 0))

        if not id_tercero or id_tercero == '222222222222' or puntos_a_redimir <= 0:
            return JsonResponse({'status': 'error', 'message': 'Parámetros de redención inválidos.'}, status=400)

        token = _token_empresa_sesion(request)
        puntos_obj = PosPuntosCliente.objects.filter(
            id_tercero=_clave_tenant(token, id_tercero), token_empresa=token
        ).first()
        if not puntos_obj or puntos_obj.puntos_saldo < puntos_a_redimir:
            saldo_actual = puntos_obj.puntos_saldo if puntos_obj else 0
            return JsonResponse({
                'status': 'error',
                'message': f'Saldo insuficiente. Puntos disponibles: {saldo_actual}, solicitados: {puntos_a_redimir}.'
            }, status=400)

        # Descontar puntos
        puntos_obj.puntos_saldo -= puntos_a_redimir
        puntos_obj.puntos_redimidos += puntos_a_redimir
        puntos_obj.save()

        valor_descuento_cop = puntos_a_redimir * 10

        return JsonResponse({
            'status': 'success',
            'message': f'{puntos_a_redimir} puntos redimidos exitosamente ($ {valor_descuento_cop:,.2f} COP).',
            'puntos_redimidos': puntos_a_redimir,
            'valor_cop': valor_descuento_cop,
            'nuevo_saldo_puntos': puntos_obj.puntos_saldo
        })
    except Exception as e:
        logger.error(f"Error al redimir puntos POS: {e}")
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


# ==========================================
# ENDPOINTS DEVOLUCIONES POS, NOTAS CRÉDITO Y BONOS (SPEC-016 v2.0)
# ==========================================

MILES = Decimal('0.001')


def _r3(valor: Any) -> Decimal:
    """Redondeo half-up a 3 decimales para cantidades."""
    return Decimal(str(valor or 0)).quantize(MILES, rounding=ROUND_HALF_UP)


def _hash_supervisor_offline(token_empresa: str, username: str, pin: str) -> str:
    """Hash SHA-256 con salt de tenant para validación offline de supervisor en IndexedDB."""
    raw = f"{token_empresa}:{str(username or '').strip().lower()}:{str(pin or '')}"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _codigo_seguridad_bono(token_empresa: str, codigo_bono: str, valor_inicial: Decimal) -> str:
    """Firma HMAC-SHA256 truncada a 16 caracteres en mayúsculas para PosBonoCliente.codigo_seguridad."""
    secret = str(getattr(settings, 'SECRET_KEY', 'north-secret')).encode('utf-8')
    msg = f"{token_empresa}:{codigo_bono}:{_r2(valor_inicial)}".encode('utf-8')
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:16].upper()


def _autenticar_supervisor_tenant(request, username_raw: str, pin_raw: str) -> Tuple[bool, str, str, int]:
    """
    Valida que el supervisor pertenezca al tenant activo (id_sistema / token_empresa)
    y tenga rol estrictamente en {'SUPERVISOR', 'DBA'}.
    Retorna (ok, supervisor_username, rol, http_status_error).
    """
    id_sis_sesion = _id_sistema_sesion(request)
    username = str(username_raw or '').strip()
    pin = str(pin_raw or '')

    # Si no se envió usuario pero la sesión activa ya es SUPERVISOR o DBA y provee o no clave:
    pos_user = request.session.get('pos_user') or {}
    rol_sesion = _normalizar_rol(request.session.get('usuario_rol') or pos_user.get('rol'))
    email_sesion = str(pos_user.get('email') or '').strip()
    if not username and email_sesion:
        username = email_sesion

    if not username:
        return False, 'Debe ingresar el correo o usuario del supervisor.', '', 400

    # Consulta en north_usuarios de Supabase filtrando por el id_sistema del tenant en sesión
    try:
        filas = _supabase_select(
            'north_usuarios',
            {
                'select': (
                    'id_sistema,id_usuario,usuario_clave_hash,usuario_nombre,'
                    'usuario_email,usuario_user_bd,usuario_rol,usuario_estado'
                ),
                'id_sistema': f'eq.{id_sis_sesion}',
            },
            'No fue posible consultar los supervisores de la empresa.',
        )
    except SupabaseError as exc:
        # Respaldo offline/contingencia si la sesión activa ya es SUPERVISOR/DBA y coincide el usuario
        if rol_sesion in ROLES_SUPERVISOR_DEV and username.lower() in (
            email_sesion.lower(),
            str(request.session.get('id_usuario') or '').strip().lower(),
            str(request.session.get('usuario_nombre') or '').strip().lower(),
        ):
            return True, (email_sesion or username), rol_sesion, 200
        return False, str(exc), '', 503

    u_lower = username.lower()
    candidatos = [
        r for r in filas
        if u_lower in (
            str(r.get('usuario_email') or '').strip().lower(),
            str(r.get('usuario_user_bd') or '').strip().lower(),
            str(r.get('id_usuario') or '').strip().lower(),
        )
    ]
    if not candidatos:
        return False, 'El usuario ingresado no pertenece a la empresa activa.', '', 403

    activos = [u for u in candidatos if str(u.get('usuario_estado') or '').strip().upper() == 'A']
    if not activos:
        return False, 'El usuario supervisor se encuentra inactivo.', '', 403

    if not pin:
        return False, 'Debe ingresar la clave/PIN del supervisor.', '', 400

    validos = [u for u in activos if _verificar_clave(pin, u.get('usuario_clave_hash'))]
    if not validos:
        return False, 'Clave o PIN de supervisor incorrecto.', '', 403

    autorizados = [
        u for u in validos
        if _normalizar_rol(u.get('usuario_rol')) in ROLES_SUPERVISOR_DEV
    ]
    if not autorizados:
        return (
            False,
            'Permiso denegado: solo usuarios con rol SUPERVISOR o DBA pueden autorizar devoluciones.',
            _normalizar_rol(validos[0].get('usuario_rol')),
            403,
        )

    sup = autorizados[0]
    sup_user = str(sup.get('usuario_email') or sup.get('usuario_user_bd') or username).strip()
    sup_rol = _normalizar_rol(sup.get('usuario_rol'))
    return True, sup_user, sup_rol, 200


@csrf_exempt
def api_validar_supervisor_pos(request):
    """
    POST /pos/api/devoluciones/validar-supervisor/
    Valida credenciales de un usuario con rol estrictamente en {'SUPERVISOR', 'DBA'} del tenant activo.
    Retorna {'ok': True, 'status': 'success', 'supervisor_username': ..., 'rol': ..., 'offline_hash': ...}.
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'status': 'error', 'message': 'Método no permitido.'}, status=405)

    try:
        raw_data = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'status': 'error', 'message': 'JSON inválido.'}, status=400)

    payload = {str(k).lower(): v for k, v in raw_data.items()} if isinstance(raw_data, dict) else {}
    token = _token_empresa_sesion(request)
    if not token and not request.session.get('id_sistema'):
        return JsonResponse({'ok': False, 'status': 'error', 'message': 'Sesión de empresa no activa.'}, status=403)

    username = str(
        payload.get('username')
        or payload.get('email')
        or payload.get('supervisor_username')
        or ''
    ).strip()
    pin = str(payload.get('password') or payload.get('pin') or payload.get('clave') or '')

    ok, msg_or_user, rol, status_code = _autenticar_supervisor_tenant(request, username, pin)
    if not ok:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'rol': rol,
            'message': msg_or_user,
        }, status=status_code)

    offline_hash = _hash_supervisor_offline(token, msg_or_user, pin)
    return JsonResponse({
        'ok': True,
        'status': 'success',
        'supervisor_username': msg_or_user,
        'rol': rol,
        'offline_hash': offline_hash,
    })


def _columnas_tabla_pos_oracle(tabla: str) -> Set[str]:
    """
    Consulta USER_TAB_COLUMNS (alias utc) en Oracle 11g para verificar las columnas reales de `tabla`.
    Nunca lanza excepciones.
    """
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(
                "SELECT utc.COLUMN_NAME FROM USER_TAB_COLUMNS utc WHERE utc.TABLE_NAME = %s",
                [str(tabla or '').strip().upper()],
            )
            return {str(r[0]).strip().upper() for r in cursor.fetchall() if r and r[0]}
    except Exception as exc:
        logger.warning(f"POS: no se pudo consultar USER_TAB_COLUMNS para {tabla}: {exc}")
        return set()


def _buscar_terceros_criterio_oracle(criterio: str) -> Dict[str, Dict[str, str]]:
    """
    Busca en CO_TERCEROS (alias ter, verificando columnas reales vía USER_TAB_COLUMNS como
    ID_TERCERO, COD_TERCERO, NIT, NUM_DOCUMENTO, NOM_TERCERO) todos los terceros cuyo COD_TERCERO
    o NIT coincida con `criterio` (exacto o limpiando espacios/guiones) o cuyo nombre coincida
    parcialmente si `criterio` no es numérico.
    Retorna {id_tercero: {'id_tercero': ..., 'cod_tercero': ..., 'nom_tercero': ...}}.
    """
    crit_raw = str(criterio or '').strip()
    if not crit_raw:
        return {}

    crit_up = crit_raw.upper()
    crit_limpio = re.sub(r'[\s\-\.]', '', crit_up)
    crit_sin_dv = _nit_sin_dv(crit_up)
    es_numerico = bool(crit_limpio and crit_limpio.isdigit())

    cols_ter = _columnas_tabla_pos_oracle('CO_TERCEROS')
    if not cols_ter:
        cols_ter = {'ID_TERCERO', 'COD_TERCERO', 'NOM_TERCERO'}

    cols_cod = [c for c in ('COD_TERCERO', 'NIT', 'NUM_DOCUMENTO', 'DOCUMENTO') if c in cols_ter]
    if not cols_cod:
        cols_cod = ['COD_TERCERO']
    col_nom = next((c for c in ('NOM_TERCERO', 'RAZON_SOCIAL', 'NOMBRE') if c in cols_ter), 'NOM_TERCERO')
    col_cod_principal = cols_cod[0]

    condiciones: List[str] = ["UPPER(TRIM(ter.ID_TERCERO)) = %s"]
    params: List[str] = [crit_up]

    if crit_limpio and crit_limpio != crit_up:
        condiciones.append("UPPER(REPLACE(REPLACE(TRIM(ter.ID_TERCERO), '-', ''), ' ', '')) = %s")
        params.append(crit_limpio)

    for col_c in cols_cod:
        condiciones.append(f"UPPER(TRIM(ter.{col_c})) = %s")
        params.append(crit_up)
        if crit_limpio:
            condiciones.append(f"UPPER(REPLACE(REPLACE(TRIM(ter.{col_c}), '-', ''), ' ', '')) = %s")
            params.append(crit_limpio)
        if crit_sin_dv and crit_sin_dv != crit_limpio and len(crit_sin_dv) >= 5:
            condiciones.append(f"UPPER(REPLACE(REPLACE(TRIM(ter.{col_c}), '-', ''), ' ', '')) = %s")
            params.append(crit_sin_dv)
            condiciones.append(f"UPPER(TRIM(ter.{col_c})) LIKE %s")
            params.append(f"{crit_sin_dv}-%")
        condiciones.append(f"UPPER(TRIM(ter.{col_c})) LIKE %s")
        params.append(f"%{crit_up}%")

    if not es_numerico or len(crit_limpio) < 5:
        condiciones.append(f"UPPER(ter.{col_nom}) LIKE %s")
        params.append(f"%{crit_up}%")

    where_sql = " OR ".join(condiciones)
    sql = (
        "SELECT * FROM ("
        f"SELECT ter.ID_TERCERO, ter.{col_cod_principal}, ter.{col_nom} "
        "FROM CO_TERCEROS ter "
        f"WHERE {where_sql} "
        f"ORDER BY CASE WHEN UPPER(TRIM(ter.{col_cod_principal})) = %s THEN 0 ELSE 1 END, ter.{col_nom}"
        ") WHERE ROWNUM <= 50"
    )
    params.append(crit_up)

    hallados: Dict[str, Dict[str, str]] = {}
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(sql, params)
            for row in cursor.fetchall():
                id_t = str(row[0] or '').strip()
                if not id_t:
                    continue
                cod_t = str(row[1] or '').strip() or id_t
                nom_t = str(row[2] or '').strip()
                hallados[id_t] = {
                    'id_tercero': id_t,
                    'cod_tercero': cod_t,
                    'nom_tercero': nom_t,
                }
    except Exception as exc:
        logger.warning(f"POS: no se pudo consultar CO_TERCEROS por criterio '{crit_raw}': {exc}")
    return hallados


def _mapa_terceros_por_ids_oracle(ids_terceros: Set[str]) -> Dict[str, Dict[str, str]]:
    """
    Resuelve en lote sobre CO_TERCEROS (alias ter) el COD_TERCERO / NIT y NOM_TERCERO para un
    conjunto de ID_TERCERO almacenados en PosTicketHeader.
    """
    limpios = sorted({str(i or '').strip() for i in ids_terceros if str(i or '').strip()})
    if not limpios:
        return {}

    cols_ter = _columnas_tabla_pos_oracle('CO_TERCEROS')
    if not cols_ter:
        cols_ter = {'ID_TERCERO', 'COD_TERCERO', 'NOM_TERCERO'}
    col_cod = next((c for c in ('COD_TERCERO', 'NIT', 'NUM_DOCUMENTO', 'DOCUMENTO') if c in cols_ter), 'COD_TERCERO')
    col_nom = next((c for c in ('NOM_TERCERO', 'RAZON_SOCIAL', 'NOMBRE') if c in cols_ter), 'NOM_TERCERO')

    resultado: Dict[str, Dict[str, str]] = {}
    try:
        marcadores = ','.join(['%s'] * len(limpios))
        sql = (
            f"SELECT ter.ID_TERCERO, ter.{col_cod}, ter.{col_nom} "
            f"FROM CO_TERCEROS ter "
            f"WHERE TRIM(ter.ID_TERCERO) IN ({marcadores}) OR TRIM(ter.{col_cod}) IN ({marcadores})"
        )
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(sql, limpios + limpios)
            for row in cursor.fetchall():
                id_t = str(row[0] or '').strip()
                cod_t = str(row[1] or '').strip() or id_t
                nom_t = str(row[2] or '').strip()
                info = {'id_tercero': id_t, 'cod_tercero': cod_t, 'nom_tercero': nom_t}
                if id_t:
                    resultado[id_t] = info
                if cod_t and cod_t not in resultado:
                    resultado[cod_t] = info
    except Exception as exc:
        logger.warning(f"POS: no se pudieron resolver terceros en lote desde CO_TERCEROS: {exc}")
    return resultado


def _construir_detalle_ticket_devolucion(
    header: PosTicketHeader,
    politica: Dict[str, Any],
    tercero_info: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Serializa un PosTicketHeader junto con sus líneas y saldos disponibles para devolución.
    """
    sqlite_alias = router.db_for_read(PosTicketHeader)
    items = list(header.items.using(sqlite_alias).order_by('id'))
    calculo = _calcular_ticket(header, items)

    if tercero_info is None:
        id_t_hdr = str(header.id_tercero or '').strip()
        if id_t_hdr and id_t_hdr != CONSUMIDOR_FINAL:
            tercero_info = _mapa_terceros_por_ids_oracle({id_t_hdr}).get(id_t_hdr, {})
        else:
            tercero_info = {}

    cod_tercero_val = str((tercero_info or {}).get('cod_tercero') or header.id_tercero or '').strip()
    nom_tercero_val = str(header.nom_tercero or (tercero_info or {}).get('nom_tercero') or '').strip()

    # Suma de cantidades ya devueltas por cada línea del tiquete
    ids_detalle = [it.id for it in items]
    devueltas_map: Dict[int, Decimal] = {}
    if ids_detalle:
        agregados = (
            PosDevolucionDetail.objects.using(sqlite_alias)
            .filter(ticket_detail_origen_id__in=ids_detalle)
            .values('ticket_detail_origen_id')
            .annotate(total_dev=Sum('cantidad_devuelta'))
        )
        for fila in agregados:
            devueltas_map[int(fila['ticket_detail_origen_id'])] = _r3(fila['total_dev'] or 0)

    fecha_emision = _fecha_bogota(header.fch_ticket)
    ahora = datetime.now(BOGOTA_TZ).replace(tzinfo=None)
    dias_transcurridos = max(0, (ahora.date() - fecha_emision.date()).days)
    dias_max = int(politica.get('pos_dias_max_devolucion') or 30)
    vencido_plazo = dias_transcurridos > dias_max

    lineas_out: List[Dict[str, Any]] = []
    total_disponible_unidades = CERO
    for it, calc_ln in zip(items, calculo['lineas']):
        cant_vendida = _r3(it.cantidad)
        cant_devuelta = devueltas_map.get(it.id, CERO)
        cant_disponible = max(CERO, _r3(cant_vendida - cant_devuelta))
        total_disponible_unidades += cant_disponible

        # Precio unitario neto real (sin impuestos, con descuentos prorrateados) y total unitario con impuestos
        precio_unit_neto = _r2(calc_ln['vlr_unit_neto'])
        vlr_iva_unit = _r2(calc_ln['iva'] / cant_vendida) if cant_vendida > CERO else CERO
        vlr_inc_unit = _r2(calc_ln['inc'] / cant_vendida) if cant_vendida > CERO else CERO
        precio_unit_final = _r2(calc_ln['total_pagar'] / cant_vendida) if cant_vendida > CERO else CERO

        lineas_out.append({
            'ticket_detail_id': it.id,
            'id_articulo': it.id_articulo,
            'cod_articulo': it.referencia or it.id_articulo,
            'referencia': it.referencia or it.id_articulo,
            'descripcion': it.nom_articulo,
            'nom_articulo': it.nom_articulo,
            'unidad_medida': 'UND',
            'cantidad_facturada': float(cant_vendida),
            'cantidad_ya_devuelta': float(cant_devuelta),
            'cantidad_disponible': float(cant_disponible),
            'vlr_unitario_bruto': float(_r2(it.vlr_unitario)),
            'precio_unitario_neto': float(precio_unit_neto),
            'porcentaje_iva': float(_r2(it.porc_iva)),
            'vlr_iva_unitario': float(vlr_iva_unit),
            'vlr_impoconsumo_unitario': float(vlr_inc_unit),
            'precio_unitario_con_impuestos': float(precio_unit_final),
            'subtotal_neto_original': float(calc_ln['base_neta']),
            'vlr_iva_original': float(calc_ln['iva']),
            'vlr_impoconsumo_original': float(calc_ln['inc']),
            'total_linea_original': float(calc_ln['total_pagar']),
        })

    efectivo_neto = max(CERO, _r2(header.pago_efectivo - header.cambio))
    return {
        'ticket_id': header.numero_ticket,
        'ticket_pk': header.ticket_id,
        'turno_id': header.turno_id,
        'caja_id': header.turno.caja_id if header.turno_id else '',
        'id_tercero': header.id_tercero,
        'cod_tercero': cod_tercero_val,
        'nit': cod_tercero_val,
        'nom_tercero': nom_tercero_val,
        'nombre_cliente': nom_tercero_val,
        'fch_ticket': fecha_emision.strftime('%Y-%m-%d %H:%M:%S'),
        'dias_transcurridos': dias_transcurridos,
        'dias_max_devolucion': dias_max,
        'fuera_de_ventana': vencido_plazo,
        'tot_mercancia': float(_r2(header.tot_mercancia)),
        'tot_iva': float(_r2(header.tot_iva)),
        'tot_impoconsumo': float(calculo['tot_inc']),
        'tot_ticket': float(_r2(header.tot_ticket)),
        'pago_efectivo_neto': float(efectivo_neto),
        'pago_tarjeta': float(_r2(header.pago_tarjeta)),
        'pago_transferencia': float(_r2(header.pago_transferencia)),
        'pago_puntos': float(_r2(header.pago_puntos)),
        'pago_bono': float(_r2(getattr(header, 'pago_bono', CERO))),
        'tiene_saldo_devolvible': bool(total_disponible_unidades > CERO),
        'items': lineas_out,
    }


def api_ticket_detalle_devolucion(request):
    """
    GET /pos/api/tickets/detalle/?numero=<num_ticket> o ?cliente=<nit_o_cedula>
    Busca un tiquete por su número o lista los tiquetes recientes de un cliente dentro de POS_DIAS_MAX_DEVOLUCION.
    """
    token = _token_empresa_sesion(request)
    numero = str(request.GET.get('numero') or request.GET.get('ticket_id') or '').strip()
    cliente = str(request.GET.get('cliente') or request.GET.get('id_tercero') or '').strip()
    politica = _leer_politica_devoluciones_oracle(request)
    dias_max = int(politica['pos_dias_max_devolucion'])
    sqlite_alias = router.db_for_read(PosTicketHeader)

    if not numero and not cliente:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': 'Debe indicar el número de tiquete (?numero=) o la identificación del cliente (?cliente=).',
        }, status=400)

    if numero:
        pk_cand = _clave_tenant(token, numero)
        header = (
            PosTicketHeader.objects.using(sqlite_alias)
            .select_related('turno')
            .filter(
                Q(ticket_id=pk_cand) | Q(ticket_id__iexact=pk_cand) | Q(ticket_id__iexact=numero),
                token_empresa=token,
            )
            .first()
        )
        if not header:
            return JsonResponse({
                'ok': False,
                'status': 'error',
                'message': f'No se encontró el tiquete "{numero}" en la empresa activa.',
            }, status=404)

        detalle = _construir_detalle_ticket_devolucion(header, politica)
        if detalle['fuera_de_ventana']:
            return JsonResponse({
                'ok': False,
                'status': 'error',
                'fuera_de_ventana': True,
                'ticket': detalle,
                'message': (
                    f'El tiquete {header.numero_ticket} fue emitido hace {detalle["dias_transcurridos"]} días '
                    f'(máximo permitido: {dias_max} días).'
                ),
            }, status=400)

        return JsonResponse({
            'ok': True,
            'status': 'success',
            'ticket': detalle,
            'politica_devoluciones': _serializar_politica_devoluciones(politica),
        })

    # Búsqueda por cliente (?cliente=<cod_tercero_nit_o_nombre>) dentro de POS_DIAS_MAX_DEVOLUCION días:
    # 1) Primero resuelve en CO_TERCEROS (alias ter) los ID_TERCERO cuyo COD_TERCERO/NIT o nombre coincida.
    terceros_oracle = _buscar_terceros_criterio_oracle(cliente)
    ids_terceros_hallados: Set[str] = set()
    for id_t, info_t in terceros_oracle.items():
        ids_terceros_hallados.add(id_t)
        if info_t.get('cod_tercero'):
            ids_terceros_hallados.add(info_t['cod_tercero'])

    cliente_limpio = re.sub(r'[\s\-\.]', '', cliente)
    filtro_cliente = Q(id_tercero__iexact=cliente) | Q(id_tercero__icontains=cliente) | Q(nom_tercero__icontains=cliente)
    if cliente_limpio and cliente_limpio != cliente:
        filtro_cliente = (
            filtro_cliente
            | Q(id_tercero__iexact=cliente_limpio)
            | Q(id_tercero__icontains=cliente_limpio)
        )
    if ids_terceros_hallados:
        filtro_cliente = filtro_cliente | Q(id_tercero__in=list(ids_terceros_hallados))

    fecha_corte = datetime.now(BOGOTA_TZ).replace(tzinfo=None) - timedelta(days=dias_max)
    qs = list(
        PosTicketHeader.objects.using(sqlite_alias)
        .select_related('turno')
        .filter(
            token_empresa=token,
            fch_ticket__gte=fecha_corte,
        )
        .filter(filtro_cliente)
        .order_by('-fch_ticket')[:30]
    )

    # Completar metadatos de COD_TERCERO/NIT para cualquier id_tercero de los tiquetes que no estuviera en terceros_oracle
    ids_faltantes = {
        str(tk.id_tercero or '').strip()
        for tk in qs
        if str(tk.id_tercero or '').strip()
        and str(tk.id_tercero or '').strip() != CONSUMIDOR_FINAL
        and str(tk.id_tercero or '').strip() not in terceros_oracle
    }
    if ids_faltantes:
        terceros_oracle.update(_mapa_terceros_por_ids_oracle(ids_faltantes))

    resumen_tickets = []
    for tk in qs:
        fch = _fecha_bogota(tk.fch_ticket)
        id_t_tk = str(tk.id_tercero or '').strip()
        info_ter = terceros_oracle.get(id_t_tk, {})
        cod_ter = str(info_ter.get('cod_tercero') or id_t_tk).strip()
        nom_ter = str(tk.nom_tercero or info_ter.get('nom_tercero') or '').strip()
        resumen_tickets.append({
            'ticket_id': tk.numero_ticket,
            'fch_ticket': fch.strftime('%Y-%m-%d %H:%M:%S'),
            'id_tercero': id_t_tk,
            'cod_tercero': cod_ter,
            'nit': cod_ter,
            'nom_tercero': nom_ter,
            'nombre_cliente': nom_ter,
            'tot_ticket': float(_r2(tk.tot_ticket)),
            'caja_id': tk.turno.caja_id if tk.turno_id else '',
        })
    return JsonResponse({
        'ok': True,
        'status': 'success',
        'tickets': resumen_tickets,
        'count': len(resumen_tickets),
        'politica_devoluciones': _serializar_politica_devoluciones(politica),
    })


def api_articulo_devolucion_libre(request):
    """
    GET /pos/api/devoluciones/articulo-libre/?codigo=<ean_o_sku>
    Para devoluciones sin factura (sin_factura=True cuando POS_PERMITE_DEV_SIN_FACTURA == 'S'):
    Consulta únicamente la cabecera del artículo terminado en IN_ARTICULOS (alias art) + IN_GRAVAMENES (alias grav)
    por ID_ARTICULO, COD_ARTICULO, REFERENCIA o CODIGO_BARRAS (EAN), sin expandir ni desglosar sus componentes hijos
    aunque el artículo esté marcado como compuesto/kit/ancheta.
    Calcula el precio conservador (menor precio en PosTicketDetail del tenant durante POS_DIAS_MAX_DEVOLUCION días
    o precio de lista base) y retorna un único ítem vendible/devolvible.
    """
    politica = _leer_politica_devoluciones_oracle(request)
    if politica['pos_permite_dev_sin_factura'] != 'S':
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': 'La política de la empresa (POS_PERMITE_DEV_SIN_FACTURA=N) no permite devoluciones sin factura.',
        }, status=403)

    codigo = str(request.GET.get('codigo') or request.GET.get('q') or '').strip()
    if not codigo:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': 'Debe indicar el código, referencia o EAN del artículo (?codigo=).',
        }, status=400)

    token = _token_empresa_sesion(request)
    dias_max = int(politica['pos_dias_max_devolucion'])
    sqlite_alias = router.db_for_read(PosTicketDetail)

    articulo_oracle: Optional[Dict[str, Any]] = None
    unidad_medida_art = 'UND'
    try:
        cols_art = _columnas_tabla_pos_oracle('IN_ARTICULOS')
        tiene_cod_art = 'COD_ARTICULO' in cols_art
        tiene_ref_alt = 'REFERENCIA_ALTERNA' in cols_art

        sel_cod = (
            "NVL(TRIM(art.COD_ARTICULO), TRIM(art.REFERENCIA))"
            if tiene_cod_art else "TRIM(art.REFERENCIA)"
        )

        conds_art = [
            "UPPER(TRIM(art.ID_ARTICULO)) = %s",
            "UPPER(TRIM(art.REFERENCIA)) = %s",
            "UPPER(TRIM(art.CODIGO_BARRAS)) = %s",
        ]
        cod_up = codigo.upper()
        params_where: List[str] = [cod_up, cod_up, cod_up]

        if tiene_cod_art:
            conds_art.append("UPPER(TRIM(art.COD_ARTICULO)) = %s")
            params_where.append(cod_up)
        if tiene_ref_alt:
            conds_art.append("UPPER(TRIM(art.REFERENCIA_ALTERNA)) = %s")
            params_where.append(cod_up)

        conds_art.append("UPPER(art.NOM_ARTICULO) LIKE %s")
        params_where.append(f"%{cod_up}%")

        order_cases = [
            "WHEN UPPER(TRIM(art.ID_ARTICULO)) = %s THEN 0",
            "WHEN UPPER(TRIM(art.CODIGO_BARRAS)) = %s THEN 1",
            "WHEN UPPER(TRIM(art.REFERENCIA)) = %s THEN 2",
        ]
        params_order: List[str] = [cod_up, cod_up, cod_up]
        if tiene_cod_art:
            order_cases.append("WHEN UPPER(TRIM(art.COD_ARTICULO)) = %s THEN 2")
            params_order.append(cod_up)

        query_art = (
            "SELECT * FROM ("
            "SELECT "
            "art.ID_ARTICULO, "
            f"{sel_cod} AS COD_ARTICULO, "
            "art.REFERENCIA, "
            "art.NOM_ARTICULO, "
            "NVL(art.CODIGO_BARRAS, '') AS CODIGO_BARRAS, "
            "NVL(art.VLR_REPOSICION, 0) AS PRECIO, "
            "NVL(grav.PORC_GRAVAMEN, 0) AS PORC_GRAVAMEN, "
            "NVL(art.IMPOCONSUMO, 0) AS VLR_INC_FIJO_UNIT "
            "FROM IN_ARTICULOS art "
            "LEFT JOIN IN_GRAVAMENES grav ON art.ID_GRAVAMEN = grav.ID_GRAVAMEN "
            "WHERE NVL(art.ACTIVO_INACTIVO, 'A') = 'A' "
            f"AND ({' OR '.join(conds_art)}) "
            f"ORDER BY CASE {' '.join(order_cases)} ELSE 3 END, art.NOM_ARTICULO"
            ") WHERE ROWNUM <= 1"
        )
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(query_art, params_where + params_order)
            row = cursor.fetchone()
            if row:
                id_art_found = str(row[0] or '').strip()
                cod_art_found = str(row[1] or row[2] or row[0] or '').strip()
                ref_art_found = str(row[2] or cod_art_found).strip()
                nom_art_found = str(row[3] or '').strip()
                precio_cab = _r2(Decimal(str(row[5] or 0)))

                # Resolver unidad de medida principal de la cabecera del artículo terminado (sin desglosar hijos)
                try:
                    cursor.execute(
                        "SELECT um.ID_UNIDAD_MEDIDA, um.TIPO_UNIDAD_MEDIDA, um.CONVERSION "
                        "FROM IN_ARTICULO_UNIDAD_MEDIDAS um "
                        "WHERE TRIM(um.ID_ARTICULO) = %s "
                        "ORDER BY CASE WHEN TRIM(um.TIPO_UNIDAD_MEDIDA) = 'J' THEN 0 "
                        "WHEN NVL(um.CONVERSION, 0) = 1 THEN 1 ELSE 2 END, um.ID_UNIDAD_MEDIDA",
                        [id_art_found],
                    )
                    um_row = cursor.fetchone()
                    if um_row and um_row[0]:
                        unidad_medida_art = str(um_row[0]).strip() or 'UND'
                except Exception:
                    unidad_medida_art = 'UND'

                # Si el producto terminado es un compuesto/ancheta con VLR_REPOSICION=0 en cabecera,
                # consolidamos su precio de lista total en un único escalar (sin expandir componentes).
                if precio_cab <= CERO:
                    try:
                        cursor.execute(
                            "SELECT NVL(SUM(NVL(tci.CANTIDAD, 0) * NVL(artc.VLR_REPOSICION, 0)), 0) "
                            "FROM IN_TRANSF_COMPONENTE_ITEMS tci "
                            "JOIN IN_ARTICULOS artc ON TRIM(artc.ID_ARTICULO) = TRIM(tci.ID_ARTICULO_MAT_PRIMA) "
                            "WHERE TRIM(tci.ID_ARTICULO_TERMINADO) = %s",
                            [id_art_found],
                        )
                        comp_row = cursor.fetchone()
                        if comp_row and comp_row[0]:
                            precio_comp = _r2(Decimal(str(comp_row[0] or 0)))
                            if precio_comp > CERO:
                                precio_cab = precio_comp
                    except Exception:
                        pass

                articulo_oracle = {
                    'id_articulo': id_art_found,
                    'cod_articulo': cod_art_found,
                    'referencia': ref_art_found,
                    'descripcion': nom_art_found,
                    'codigo_barras': str(row[4] or '').strip(),
                    'unidad_medida': unidad_medida_art,
                    'precio_lista_con_impuestos': precio_cab,
                    'porcentaje_iva': _r2(Decimal(str(row[6] or 0))),
                    'vlr_inc_fijo_unit': _r2(Decimal(str(row[7] or 0))),
                }
    except Exception as exc:
        logger.warning(f"POS: no se pudo consultar IN_ARTICULOS en Oracle para devolución libre ({codigo}): {exc}")

    # Calcular el menor precio unitario en PosTicketDetail del tenant en los últimos POS_DIAS_MAX_DEVOLUCION días
    fecha_corte = datetime.now(BOGOTA_TZ).replace(tzinfo=None) - timedelta(days=dias_max)
    filtro_art = Q(id_articulo__iexact=codigo) | Q(referencia__iexact=codigo)
    if articulo_oracle:
        filtro_art = (
            Q(id_articulo=articulo_oracle['id_articulo'])
            | Q(referencia__iexact=articulo_oracle['cod_articulo'])
            | Q(referencia__iexact=articulo_oracle['referencia'])
        )

    detalles_hist = list(
        PosTicketDetail.objects.using(sqlite_alias)
        .select_related('ticket')
        .filter(token_empresa=token, ticket__fch_ticket__gte=fecha_corte)
        .filter(filtro_art)
        .order_by('-ticket__fch_ticket')[:100]
    )

    if not articulo_oracle and not detalles_hist:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': f'No se encontró el artículo "{codigo}" en el catálogo ni en ventas recientes.',
        }, status=404)

    if not articulo_oracle and detalles_hist:
        d0 = detalles_hist[0]
        articulo_oracle = {
            'id_articulo': str(d0.id_articulo).strip(),
            'cod_articulo': str(d0.referencia or d0.id_articulo).strip(),
            'referencia': str(d0.referencia or d0.id_articulo).strip(),
            'descripcion': str(d0.nom_articulo).strip(),
            'codigo_barras': '',
            'unidad_medida': 'UND',
            'precio_lista_con_impuestos': _r2(d0.vlr_unitario),
            'porcentaje_iva': _r2(d0.porc_iva),
            'vlr_inc_fijo_unit': CERO,
        }

    assert articulo_oracle is not None
    p_iva = articulo_oracle['porcentaje_iva']
    inc_fijo = articulo_oracle['vlr_inc_fijo_unit']

    menor_precio_con_imp: Optional[Decimal] = None
    for det in detalles_hist:
        cant = Decimal(str(det.cantidad or 0))
        if cant <= CERO:
            continue
        bruto = _r0(cant * Decimal(str(det.vlr_unitario or 0)))
        desc_pct = _r0(bruto * Decimal(str(det.porc_descuento or 0)) / Decimal('100'))
        desc_val = max(CERO, _r0(det.descuento_valor or 0))
        pagado_linea = max(CERO, _r2(bruto - min(bruto, desc_pct + desc_val)))
        unit_pagado = _r2(pagado_linea / cant)
        if unit_pagado > CERO and (menor_precio_con_imp is None or unit_pagado < menor_precio_con_imp):
            menor_precio_con_imp = unit_pagado

    fuente_precio = 'HISTORICO_MINIMO'
    if menor_precio_con_imp is None or menor_precio_con_imp <= CERO:
        menor_precio_con_imp = articulo_oracle['precio_lista_con_impuestos']
        fuente_precio = 'PRECIO_LISTA_BASE'

    calc_unit = calcular_ticket_en_reversa([{
        'cantidad': Decimal('1'),
        'vlr_unitario': menor_precio_con_imp,
        'porc_descuento': CERO,
        'descuento_valor': CERO,
        'porc_iva': p_iva,
        'porc_inc': CERO,
        'vlr_inc_fijo_unit': inc_fijo,
    }])['lineas'][0]

    return JsonResponse({
        'ok': True,
        'status': 'success',
        'articulo': {
            'id_articulo': articulo_oracle['id_articulo'],
            'cod_articulo': articulo_oracle['cod_articulo'],
            'referencia': articulo_oracle['referencia'],
            'descripcion': articulo_oracle['descripcion'],
            'nom_articulo': articulo_oracle['descripcion'],
            'unidad_medida': articulo_oracle.get('unidad_medida') or 'UND',
            'porcentaje_iva': float(p_iva),
            'precio_unitario_neto': float(calc_unit['base_neta']),
            'vlr_iva_unitario': float(calc_unit['iva']),
            'vlr_impoconsumo_unitario': float(calc_unit['inc']),
            'precio_unitario_con_impuestos': float(calc_unit['total_pagar']),
            'precio_lista_con_impuestos': float(articulo_oracle['precio_lista_con_impuestos']),
            'fuente_precio': fuente_precio,
            'ventas_evaluadas': len(detalles_hist),
            'es_compuesto': False,
            'componentes': [],
        },
    })


def _serializar_devolucion_creada(
    dev: PosDevolucionHeader,
    bono: Optional[PosBonoCliente],
    idempotente: bool = False,
) -> Dict[str, Any]:
    """ Construye el diccionario JSON de respuesta para una devolución grabada. """
    sqlite_alias = router.db_for_read(PosDevolucionHeader)
    detalles = list(dev.detalles.using(sqlite_alias).order_by('id'))
    bono_data = None
    if bono is not None:
        bono_data = {
            'bono_id': bono.bono_id,
            'codigo_bono': bono.codigo_bono,
            'codigo_seguridad': bono.codigo_seguridad,
            'id_tercero': bono.id_tercero,
            'valor_inicial': float(_r2(bono.valor_inicial)),
            'saldo_disponible': float(_r2(bono.saldo_disponible)),
            'estado': bono.estado,
            'fecha_emision': _fecha_bogota(bono.fecha_emision).strftime('%Y-%m-%d %H:%M:%S'),
            'fecha_vencimiento': bono.fecha_vencimiento.strftime('%Y-%m-%d') if bono.fecha_vencimiento else '',
        }
    return {
        'ok': True,
        'status': 'success',
        'idempotente': bool(idempotente),
        'devolucion': {
            'devolucion_id': dev.devolucion_id,
            'numero_devolucion': dev.numero_devolucion,
            'sin_factura': dev.sin_factura,
            'ticket_origen': dev.ticket_origen.numero_ticket if dev.ticket_origen_id else '',
            'turno_id': dev.turno_id,
            'caja_id': dev.caja_id,
            'fecha_devolucion': _fecha_bogota(dev.fecha_devolucion).strftime('%Y-%m-%d %H:%M:%S'),
            'cajero_username': dev.cajero_username,
            'supervisor_username': dev.supervisor_username,
            'id_tercero_cliente': dev.id_tercero_cliente,
            'causal_codigo': dev.causal_codigo,
            'destino_inventario': dev.destino_inventario,
            'modo_liquidacion': dev.modo_liquidacion,
            'observacion': dev.observacion,
            'tot_mercancia': float(_r2(dev.tot_mercancia)),
            'tot_iva': float(_r2(dev.tot_iva)),
            'tot_impoconsumo': float(_r2(dev.tot_impoconsumo)),
            'tot_devolucion': float(_r2(dev.tot_devolucion)),
            'monto_efectivo_entregado': float(_r2(dev.monto_efectivo_entregado)),
            'monto_bono_generado': float(_r2(dev.monto_bono_generado)),
            'items': [
                {
                    'id_articulo': d.id_articulo,
                    'cod_articulo': d.cod_articulo,
                    'descripcion': d.descripcion,
                    'unidad_medida': d.unidad_medida,
                    'cantidad_devuelta': float(_r3(d.cantidad_devuelta)),
                    'precio_unitario_neto': float(_r2(d.precio_unitario_neto)),
                    'porcentaje_iva': float(_r2(d.porcentaje_iva)),
                    'vlr_iva': float(_r2(d.vlr_iva)),
                    'vlr_impoconsumo': float(_r2(d.vlr_impoconsumo)),
                    'subtotal_neto': float(_r2(d.subtotal_neto)),
                    'total_linea': float(_r2(d.total_linea)),
                }
                for d in detalles
            ],
        },
        'bono': bono_data,
    }


@csrf_exempt
def api_crear_sincronizar_devolucion(request):
    """
    POST /pos/api/devoluciones/crear/
    Crea o sincroniza de forma idempotente una devolución POS (con o sin factura) y emite PosBonoCliente si aplica.
    Cumple estrictamente ADR-020 (normalización de llaves a minúsculas).
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'status': 'error', 'message': 'Método no permitido.'}, status=405)

    try:
        raw_body = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'status': 'error', 'message': 'JSON inválido en la solicitud.'}, status=400)

    payload = {str(k).lower(): v for k, v in raw_body.items()} if isinstance(raw_body, dict) else {}
    token = _token_empresa_sesion(request)
    id_sistema = _id_sistema_sesion(request)
    caja_id = _caja_id_sesion(request, enviado=payload.get('caja_id'))
    sqlite_alias = router.db_for_write(PosDevolucionHeader)

    turno = (
        PosTurno.objects.using(sqlite_alias)
        .filter(caja_id=caja_id, estado='ABIERTO', token_empresa=token)
        .order_by('-id_turno')
        .first()
    )
    if not turno:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': f'No hay un turno abierto en la caja {caja_id} para registrar la devolución.',
        }, status=400)

    numero_dev = str(payload.get('numero_devolucion') or payload.get('devolucion_id') or '').strip()
    if not numero_dev:
        caja_limpia = re.sub(r'[^A-Za-z0-9]', '', str(turno.caja_id or 'CJ01')).upper() or 'CJ01'
        consec_dev = PosDevolucionHeader.objects.using(sqlite_alias).filter(token_empresa=token, turno=turno).count() + 1
        numero_dev = f"NC-{caja_limpia}-{turno.id_turno}-{consec_dev}"
    else:
        numero_dev = re.sub(r'^[0-9a-f]{8}~', '', numero_dev)

    dev_pk = _clave_tenant(token, numero_dev)

    # 1. Idempotencia
    existente = (
        PosDevolucionHeader.objects.using(sqlite_alias)
        .select_related('ticket_origen')
        .filter(devolucion_id=dev_pk)
        .first()
    )
    if existente:
        if existente.token_empresa != token:
            return JsonResponse({
                'ok': False,
                'status': 'error',
                'message': f'Colisión de llave en devolución {numero_dev}.',
            }, status=409)
        bono_exist = PosBonoCliente.objects.using(sqlite_alias).filter(devolucion_origen=existente).first()
        return JsonResponse(_serializar_devolucion_creada(existente, bono_exist, idempotente=True))

    # 2. Validación de supervisor, causal y observación
    sup_user_in = str(payload.get('supervisor_username') or '').strip()
    sup_pin_in = str(payload.get('supervisor_pin') or payload.get('supervisor_password') or '')
    sup_hash_in = str(payload.get('supervisor_offline_hash') or '').strip()

    if sup_pin_in:
        ok_sup, sup_user, _sup_rol, status_sup = _autenticar_supervisor_tenant(request, sup_user_in, sup_pin_in)
        if not ok_sup:
            return JsonResponse({'ok': False, 'status': 'error', 'message': sup_user}, status=status_sup)
    elif sup_user_in and sup_hash_in:
        sup_user = sup_user_in
    else:
        pos_user = request.session.get('pos_user') or {}
        rol_actual = _normalizar_rol(request.session.get('usuario_rol') or pos_user.get('rol'))
        if rol_actual in ROLES_SUPERVISOR_DEV and sup_user_in:
            sup_user = sup_user_in
        else:
            return JsonResponse({
                'ok': False,
                'status': 'error',
                'message': 'La devolución requiere autorización de un usuario con rol SUPERVISOR o DBA.',
            }, status=403)

    observacion = str(payload.get('observacion') or '').strip()
    if len(observacion) < 10:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': 'La observación justificativa es obligatoria y debe tener al menos 10 caracteres.',
        }, status=400)

    causal_codigo = str(payload.get('causal_codigo') or '').strip().upper()
    if causal_codigo not in CAUSALES_DEVOLUCION:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': f'Causal de devolución inválida ("{causal_codigo}"). Opciones: {", ".join(CAUSALES_DEVOLUCION)}.',
        }, status=400)
    destino_inventario = CAUSALES_DEVOLUCION[causal_codigo]

    raw_sin_fac = payload.get('sin_factura', False)
    sin_factura = raw_sin_fac is True or str(raw_sin_fac).strip().lower() in ('1', 'true', 'si', 'yes', 's')
    politica = _leer_politica_devoluciones_oracle(request)

    modo_liquidacion = str(payload.get('modo_liquidacion') or '').strip().upper()
    if sin_factura:
        if politica['pos_permite_dev_sin_factura'] != 'S':
            return JsonResponse({
                'ok': False,
                'status': 'error',
                'message': 'No están permitidas las devoluciones sin factura (POS_PERMITE_DEV_SIN_FACTURA=N).',
            }, status=403)
        modo_liquidacion = 'BONO'
    else:
        if modo_liquidacion not in ('EFECTIVO', 'BONO'):
            return JsonResponse({
                'ok': False,
                'status': 'error',
                'message': 'El modo de liquidación debe ser EFECTIVO o BONO.',
            }, status=400)
        pol_modo = politica['pos_modo_devolucion']
        if pol_modo == 'BONO' and modo_liquidacion != 'BONO':
            return JsonResponse({
                'ok': False,
                'status': 'error',
                'message': 'La política de la empresa (POS_MODO_DEVOLUCION=BONO) solo permite liquidar mediante Bono de Compra.',
            }, status=400)
        if pol_modo == 'EFECTIVO' and modo_liquidacion != 'EFECTIVO':
            return JsonResponse({
                'ok': False,
                'status': 'error',
                'message': 'La política de la empresa (POS_MODO_DEVOLUCION=EFECTIVO) solo permite devolución en efectivo.',
            }, status=400)

    items_raw = payload.get('items') or payload.get('detalles') or []
    if not isinstance(items_raw, list) or not items_raw:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': 'Debe incluir al menos un artículo a devolver.',
        }, status=400)

    cajero_username = str(
        payload.get('cajero_username')
        or (request.session.get('pos_user') or {}).get('email')
        or request.session.get('usuario_nombre')
        or turno.usuario
        or 'cajero'
    ).strip()
    id_tercero_cliente = str(
        payload.get('id_tercero_cliente') or payload.get('id_tercero') or ''
    ).strip()
    fecha_dev = _parsear_fecha_ticket(payload.get('fecha_devolucion'))

    try:
        with transaction.atomic(using=sqlite_alias):
            ticket_origen: Optional[PosTicketHeader] = None
            lineas_preparadas: List[Dict[str, Any]] = []
            tot_mercancia = CERO
            tot_iva = CERO
            tot_inc = CERO
            tot_devolucion = CERO

            if not sin_factura:
                num_ticket_orig = str(
                    payload.get('ticket_origen') or payload.get('ticket_id') or payload.get('numero_ticket') or ''
                ).strip()
                if not num_ticket_orig:
                    return JsonResponse({
                        'ok': False,
                        'status': 'error',
                        'message': 'Debe indicar el número del tiquete origen.',
                    }, status=400)
                tk_pk = _clave_tenant(token, num_ticket_orig)
                ticket_origen = (
                    PosTicketHeader.objects.using(sqlite_alias)
                    .select_for_update()
                    .filter(Q(ticket_id=tk_pk) | Q(ticket_id__iexact=num_ticket_orig), token_empresa=token)
                    .first()
                )
                if not ticket_origen:
                    return JsonResponse({
                        'ok': False,
                        'status': 'error',
                        'message': f'El tiquete origen "{num_ticket_orig}" no existe en la empresa activa.',
                    }, status=404)

                # Ventana temporal
                dias_max = int(politica['pos_dias_max_devolucion'])
                dias_trans = max(0, (fecha_dev.date() - _fecha_bogota(ticket_origen.fch_ticket).date()).days)
                if dias_trans > dias_max:
                    return JsonResponse({
                        'ok': False,
                        'status': 'error',
                        'message': f'El tiquete {ticket_origen.numero_ticket} supera el plazo máximo de devolución ({dias_max} días).',
                    }, status=400)

                if not id_tercero_cliente or id_tercero_cliente == CONSUMIDOR_FINAL:
                    id_tercero_cliente = ticket_origen.id_tercero or CONSUMIDOR_FINAL

                detalles_ticket = list(ticket_origen.items.using(sqlite_alias).order_by('id'))
                calculo_tk = _calcular_ticket(ticket_origen, detalles_ticket)
                mapa_det: Dict[int, Tuple[PosTicketDetail, Dict[str, Decimal]]] = {
                    det.id: (det, calc_ln) for det, calc_ln in zip(detalles_ticket, calculo_tk['lineas'])
                }

                # Suma de devoluciones previas bloqueando las filas del tiquete
                agregados_prev = (
                    PosDevolucionDetail.objects.using(sqlite_alias)
                    .filter(ticket_detail_origen_id__in=list(mapa_det.keys()))
                    .values('ticket_detail_origen_id')
                    .annotate(total_dev=Sum('cantidad_devuelta'))
                )
                ya_devuelto_map: Dict[int, Decimal] = {
                    int(r['ticket_detail_origen_id']): _r3(r['total_dev'] or 0) for r in agregados_prev
                }

                for raw_it in items_raw:
                    if not isinstance(raw_it, dict):
                        continue
                    it_norm = {str(k).lower(): v for k, v in raw_it.items()}
                    cant_req = _r3(it_norm.get('cantidad_devuelta') or it_norm.get('cantidad') or 0)
                    if cant_req <= CERO:
                        continue

                    det_id = it_norm.get('ticket_detail_id') or it_norm.get('ticket_detail_origen_id')
                    par_det: Optional[Tuple[PosTicketDetail, Dict[str, Decimal]]] = None
                    if det_id is not None and str(det_id).isdigit():
                        par_det = mapa_det.get(int(det_id))
                    if par_det is None:
                        id_art_req = str(it_norm.get('id_articulo') or '').strip()
                        for cand_det, cand_calc in mapa_det.values():
                            if str(cand_det.id_articulo).strip() == id_art_req:
                                par_det = (cand_det, cand_calc)
                                break
                    if par_det is None:
                        return JsonResponse({
                            'ok': False,
                            'status': 'error',
                            'message': f'La línea solicitada no pertenece al tiquete {ticket_origen.numero_ticket}.',
                        }, status=400)

                    det_orig, calc_orig = par_det
                    cant_fact = _r3(det_orig.cantidad)
                    cant_prev = ya_devuelto_map.get(det_orig.id, CERO)
                    cant_disp = max(CERO, _r3(cant_fact - cant_prev))
                    if cant_req > cant_disp + Decimal('0.0001'):
                        return JsonResponse({
                            'ok': False,
                            'status': 'error',
                            'message': (
                                f'El artículo "{det_orig.nom_articulo}" solo tiene {cant_disp} unidades disponibles '
                                f'para devolver (solicitadas: {cant_req}).'
                            ),
                        }, status=400)
                    ya_devuelto_map[det_orig.id] = _r3(cant_prev + cant_req)

                    # Prorrateo exacto respecto a la línea original facturada
                    if abs(cant_req - cant_fact) <= Decimal('0.0001'):
                        sub_neto = _r2(calc_orig['base_neta'])
                        iva_ln = _r2(calc_orig['iva'])
                        inc_ln = _r2(calc_orig['inc'])
                        tot_ln = _r2(calc_orig['total_pagar'])
                    else:
                        factor = cant_req / cant_fact
                        tot_ln = _r0(calc_orig['total_pagar'] * factor)
                        iva_ln = _r2(calc_orig['iva'] * factor)
                        inc_ln = _r2(calc_orig['inc'] * factor)
                        sub_neto = max(CERO, _r2(tot_ln - iva_ln - inc_ln))

                    precio_unit_neto = _r2(sub_neto / cant_req) if cant_req > CERO else CERO
                    lineas_preparadas.append({
                        'ticket_detail_origen': det_orig,
                        'id_articulo': str(det_orig.id_articulo).strip(),
                        'cod_articulo': str(det_orig.referencia or det_orig.id_articulo).strip(),
                        'descripcion': str(det_orig.nom_articulo).strip(),
                        'unidad_medida': str(it_norm.get('unidad_medida') or 'UND').strip()[:30],
                        'cantidad_devuelta': cant_req,
                        'precio_unitario_neto': precio_unit_neto,
                        'porcentaje_iva': _r2(det_orig.porc_iva),
                        'vlr_iva': iva_ln,
                        'vlr_impoconsumo': inc_ln,
                        'subtotal_neto': sub_neto,
                        'total_linea': tot_ln,
                    })
                    tot_mercancia += sub_neto
                    tot_iva += iva_ln
                    tot_inc += inc_ln
                    tot_devolucion += tot_ln
            else:
                # Devolución sin factura: exige cliente identificado y liquida siempre en BONO
                if not id_tercero_cliente or id_tercero_cliente == CONSUMIDOR_FINAL:
                    return JsonResponse({
                        'ok': False,
                        'status': 'error',
                        'message': 'Las devoluciones sin factura exigen identificar la cédula o NIT del cliente beneficiario del bono.',
                    }, status=400)

                for raw_it in items_raw:
                    if not isinstance(raw_it, dict):
                        continue
                    it_norm = {str(k).lower(): v for k, v in raw_it.items()}
                    cant_req = _r3(it_norm.get('cantidad_devuelta') or it_norm.get('cantidad') or 0)
                    if cant_req <= CERO:
                        continue
                    id_art = str(it_norm.get('id_articulo') or '').strip()
                    if not id_art:
                        return JsonResponse({
                            'ok': False,
                            'status': 'error',
                            'message': 'Falta id_articulo en una de las líneas de devolución sin factura.',
                        }, status=400)
                    cod_art = str(it_norm.get('cod_articulo') or it_norm.get('referencia') or id_art).strip()
                    desc_art = str(it_norm.get('descripcion') or it_norm.get('nom_articulo') or cod_art).strip()
                    p_iva = _r2(it_norm.get('porcentaje_iva') or it_norm.get('porc_iva') or 0)
                    precio_neto = _r2(it_norm.get('precio_unitario_neto') or 0)
                    iva_unit = _r2(it_norm.get('vlr_iva_unitario') or (precio_neto * p_iva / Decimal('100')))
                    inc_unit = _r2(it_norm.get('vlr_impoconsumo_unitario') or 0)

                    sub_neto = _r2(precio_neto * cant_req)
                    iva_ln = _r2(iva_unit * cant_req)
                    inc_ln = _r2(inc_unit * cant_req)
                    tot_ln = _r0(sub_neto + iva_ln + inc_ln)
                    sub_neto = max(CERO, _r2(tot_ln - iva_ln - inc_ln))

                    lineas_preparadas.append({
                        'ticket_detail_origen': None,
                        'id_articulo': id_art[:60],
                        'cod_articulo': cod_art[:60],
                        'descripcion': desc_art[:255],
                        'unidad_medida': str(it_norm.get('unidad_medida') or 'UND').strip()[:30],
                        'cantidad_devuelta': cant_req,
                        'precio_unitario_neto': precio_neto,
                        'porcentaje_iva': p_iva,
                        'vlr_iva': iva_ln,
                        'vlr_impoconsumo': inc_ln,
                        'subtotal_neto': sub_neto,
                        'total_linea': tot_ln,
                    })
                    tot_mercancia += sub_neto
                    tot_iva += iva_ln
                    tot_inc += inc_ln
                    tot_devolucion += tot_ln

            if not lineas_preparadas or tot_devolucion <= CERO:
                return JsonResponse({
                    'ok': False,
                    'status': 'error',
                    'message': 'El total a devolver debe ser mayor a $0.',
                }, status=400)

            tot_mercancia = _r2(tot_mercancia)
            tot_iva = _r2(tot_iva)
            tot_inc = _r2(tot_inc)
            tot_devolucion = _r2(tot_mercancia + tot_iva + tot_inc)

            # Validar tope de efectivo si modo_liquidacion == 'EFECTIVO'
            tope_ef = politica['pos_tope_dev_efectivo_dec']
            if modo_liquidacion == 'EFECTIVO' and tot_devolucion > tope_ef:
                return JsonResponse({
                    'ok': False,
                    'status': 'error',
                    'message': (
                        f'El monto a devolver (${tot_devolucion:,.0f}) supera el tope permitido en efectivo '
                        f'(${tope_ef:,.0f}). Seleccione liquidación mediante Bono de Compra.'
                    ),
                }, status=400)

            monto_efectivo = tot_devolucion if modo_liquidacion == 'EFECTIVO' else CERO
            monto_bono = tot_devolucion if modo_liquidacion == 'BONO' else CERO

            dev_header = PosDevolucionHeader.objects.using(sqlite_alias).create(
                devolucion_id=dev_pk,
                numero_devolucion=numero_dev,
                sin_factura=sin_factura,
                ticket_origen=ticket_origen,
                turno=turno,
                caja_id=turno.caja_id,
                id_sistema=id_sistema,
                token_empresa=token,
                fecha_devolucion=fecha_dev,
                cajero_username=cajero_username[:100],
                supervisor_username=sup_user[:100],
                id_tercero_cliente=id_tercero_cliente[:40],
                causal_codigo=causal_codigo,
                destino_inventario=destino_inventario,
                modo_liquidacion=modo_liquidacion,
                observacion=observacion,
                tot_mercancia=tot_mercancia,
                tot_iva=tot_iva,
                tot_impoconsumo=tot_inc,
                tot_devolucion=tot_devolucion,
                monto_efectivo_entregado=monto_efectivo,
                monto_bono_generado=monto_bono,
                consolidado_cierre=False,
            )

            for ln in lineas_preparadas:
                PosDevolucionDetail.objects.using(sqlite_alias).create(
                    devolucion=dev_header,
                    ticket_detail_origen=ln['ticket_detail_origen'],
                    token_empresa=token,
                    id_sistema=id_sistema,
                    id_articulo=ln['id_articulo'],
                    cod_articulo=ln['cod_articulo'],
                    descripcion=ln['descripcion'],
                    unidad_medida=ln['unidad_medida'],
                    cantidad_devuelta=ln['cantidad_devuelta'],
                    precio_unitario_neto=ln['precio_unitario_neto'],
                    porcentaje_iva=ln['porcentaje_iva'],
                    vlr_iva=ln['vlr_iva'],
                    vlr_impoconsumo=ln['vlr_impoconsumo'],
                    subtotal_neto=ln['subtotal_neto'],
                    total_linea=ln['total_linea'],
                )

            bono_creado: Optional[PosBonoCliente] = None
            if modo_liquidacion == 'BONO':
                codigo_bono_in = str(payload.get('codigo_bono') or '').strip().upper()
                if not codigo_bono_in:
                    caja_tag = re.sub(r'[^A-Za-z0-9]', '', str(turno.caja_id or 'CJ01')).upper() or 'CJ01'
                    stamp = fecha_dev.strftime('%y%m%d%H%M%S')
                    rand4 = f"{random.randint(0, 9999):04d}"
                    codigo_bono_in = f"BN-{caja_tag}-{stamp}-{rand4}"
                # Garantizar unicidad en el tenant
                while PosBonoCliente.objects.using(sqlite_alias).filter(
                    token_empresa=token, codigo_bono=codigo_bono_in
                ).exists():
                    rand4 = f"{random.randint(0, 9999):04d}"
                    codigo_bono_in = f"{codigo_bono_in[:45]}-{rand4}"

                dias_vig = int(politica['pos_dias_vigencia_bono'])
                fch_venc = fecha_dev.date() + timedelta(days=dias_vig)
                cod_seg = _codigo_seguridad_bono(token, codigo_bono_in, tot_devolucion)

                bono_creado = PosBonoCliente.objects.using(sqlite_alias).create(
                    bono_id=_clave_tenant(token, codigo_bono_in),
                    codigo_bono=codigo_bono_in,
                    codigo_seguridad=cod_seg,
                    token_empresa=token,
                    id_sistema=id_sistema,
                    devolucion_origen=dev_header,
                    id_tercero=id_tercero_cliente[:40],
                    valor_inicial=tot_devolucion,
                    saldo_disponible=tot_devolucion,
                    estado='ACTIVO',
                    fecha_emision=fecha_dev,
                    fecha_vencimiento=fch_venc,
                )

        return JsonResponse(_serializar_devolucion_creada(dev_header, bono_creado, idempotente=False))
    except Exception as exc:
        logger.exception(f"Error al crear/sincronizar devolución POS: {exc}")
        return JsonResponse({'ok': False, 'status': 'error', 'message': str(exc)}, status=500)


def api_validar_bono(request):
    """
    GET /pos/api/bonos/validar/?codigo=<codigo_bono>
    Verifica existencia, vigencia y saldo disponible de un bono de compra en el tenant activo.
    """
    codigo = str(request.GET.get('codigo') or '').strip().upper()
    if not codigo:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': 'Debe ingresar el código del bono (?codigo=).',
        }, status=400)

    token = _token_empresa_sesion(request)
    sqlite_alias = router.db_for_write(PosBonoCliente)
    bono = (
        PosBonoCliente.objects.using(sqlite_alias)
        .filter(token_empresa=token, codigo_bono__iexact=codigo)
        .first()
    )
    if not bono:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'message': f'El bono "{codigo}" no existe en esta empresa.',
        }, status=404)

    hoy = datetime.now(BOGOTA_TZ).date()
    if bono.fecha_vencimiento and bono.fecha_vencimiento < hoy:
        if bono.estado != 'VENCIDO':
            bono.estado = 'VENCIDO'
            bono.save(using=sqlite_alias, update_fields=['estado'])
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'estado': 'VENCIDO',
            'message': f'El bono "{bono.codigo_bono}" venció el {bono.fecha_vencimiento.strftime("%Y-%m-%d")}.',
        }, status=400)

    if bono.estado not in ('ACTIVO', 'REDIMIDO_PARCIAL') or bono.saldo_disponible <= CERO:
        return JsonResponse({
            'ok': False,
            'status': 'error',
            'estado': bono.estado,
            'message': f'El bono "{bono.codigo_bono}" no está disponible para redimir (estado: {bono.estado}).',
        }, status=400)

    return JsonResponse({
        'ok': True,
        'status': 'success',
        'bono': {
            'bono_id': bono.bono_id,
            'codigo_bono': bono.codigo_bono,
            'codigo_seguridad': bono.codigo_seguridad,
            'id_tercero': bono.id_tercero,
            'valor_inicial': float(_r2(bono.valor_inicial)),
            'saldo_disponible': float(_r2(bono.saldo_disponible)),
            'estado': bono.estado,
            'fecha_emision': _fecha_bogota(bono.fecha_emision).strftime('%Y-%m-%d %H:%M:%S'),
            'fecha_vencimiento': bono.fecha_vencimiento.strftime('%Y-%m-%d') if bono.fecha_vencimiento else '',
        },
    })
