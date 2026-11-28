import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from django import forms
from django.contrib import messages
from django.http import Http404, JsonResponse
from core.tenant import get_oracle_connection
from django.urls import reverse_lazy
from django.views.generic import CreateView, ListView, UpdateView

from core.models import CoCentroCosto, CoTipoDocumento, InBodega
from pos.models import TsCaja

logger = logging.getLogger(__name__)

MODULO_TIPO_DOC = 'CT_VENTAS_CONTADO'

TW_INPUT = (
    'w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900 '
    'shadow-sm focus:border-purple-500 focus:outline-none focus:ring-2 focus:ring-purple-200 '
    'disabled:bg-gray-100 disabled:text-gray-500'
)


def _txt(val: Any) -> str:
    return str(val).strip() if val is not None else ''


def _columnas_tabla_oracle(tabla: str) -> Set[str]:
    """
    Retorna el conjunto de columnas (en mayúsculas) existentes en `tabla` dentro del esquema Oracle activo
    consultando USER_TAB_COLUMNS (con alias de múltiples letras utc). Nunca lanza excepciones.
    """
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(
                "SELECT utc.COLUMN_NAME FROM USER_TAB_COLUMNS utc WHERE utc.TABLE_NAME = %s",
                [tabla.upper().strip()],
            )
            return {_txt(r[0]).upper() for r in cursor.fetchall()}
    except Exception as exc:
        logger.warning("No se pudo consultar USER_TAB_COLUMNS para %s: %s", tabla, exc)
        return set()


def _esquema_ts_cajas_extra() -> Dict[str, bool]:
    """Verifica dinámicamente si TS_CAJAS ya posee ID_BODEGA_AVERIAS e ID_VENDEDOR."""
    cols = _columnas_tabla_oracle('TS_CAJAS')
    return {
        'tiene_bodega_averias': 'ID_BODEGA_AVERIAS' in cols,
        'tiene_vendedor': 'ID_VENDEDOR' in cols,
    }


def _sql_join_vendedor_persona(cols_ven: Set[str]) -> Tuple[str, str]:
    """
    Construye el fragmento LEFT JOIN hacia SG_PERSONAS (alias per) y la expresión SQL del nombre
    del vendedor para CT_VENDEDORES (alias ven), verificando USER_TAB_COLUMNS.
    Retorna (join_per_sql, sel_nom_sql).
    """
    cols_per = _columnas_tabla_oracle('SG_PERSONAS')
    col_nom_per = next(
        (c for c in ('NOM_PERSONA', 'NOMBRE', 'RAZON_SOCIAL') if c in cols_per),
        'NOM_PERSONA' if not cols_per else None,
    )
    col_nom_ven = next(
        (c for c in ('NOM_VENDEDOR', 'VENDEDOR_NOMBRE', 'NOMBRE', 'DESCRIPCION') if c in cols_ven),
        None,
    )

    join_per = ""
    if col_nom_per and ('ID_PERSONA' in cols_per or not cols_per):
        if 'ID_PERSONA' in cols_ven:
            join_per = "LEFT JOIN SG_PERSONAS per ON TRIM(per.ID_PERSONA) = TRIM(ven.ID_PERSONA) "
        else:
            join_per = "LEFT JOIN SG_PERSONAS per ON TRIM(per.ID_PERSONA) = TRIM(ven.ID_VENDEDOR) "

    if join_per and col_nom_per:
        if col_nom_ven:
            sel_nom = f"TRIM(NVL(per.{col_nom_per}, ven.{col_nom_ven}))"
        else:
            sel_nom = f"TRIM(per.{col_nom_per})"
    elif col_nom_ven:
        sel_nom = f"TRIM(ven.{col_nom_ven})"
    else:
        sel_nom = "NULL"

    return join_per, sel_nom


def _vendedores_activos_oracle() -> List[Dict[str, str]]:
    """
    Retorna la lista de vendedores activos desde CT_VENDEDORES (alias ven) cruzando con SG_PERSONAS (alias per)
    para obtener NOM_PERSONA.
    Cada elemento contiene {'id_vendedor', 'cod_vendedor', 'nom_vendedor', 'label'}.
    """
    cols_ven = _columnas_tabla_oracle('CT_VENDEDORES')
    if not cols_ven:
        return []

    col_est = next(
        (c for c in ('ESTADO', 'ACTIVO_INACTIVO', 'VENDEDOR_ESTADO') if c in cols_ven),
        None,
    )
    join_per, sel_nom = _sql_join_vendedor_persona(cols_ven)

    where_est = f"WHERE NVL(TRIM(ven.{col_est}), 'A') = 'A' " if col_est else ""
    sql = (
        f"SELECT ven.ID_VENDEDOR, ven.COD_VENDEDOR, {sel_nom} AS NOM_VENDEDOR "
        f"FROM CT_VENDEDORES ven {join_per}"
        f"{where_est}"
        f"ORDER BY ven.COD_VENDEDOR"
    )
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(sql)
            vendedores: List[Dict[str, str]] = []
            for r in cursor.fetchall():
                id_v = _txt(r[0])
                cod_v = _txt(r[1]) or id_v
                nom_p = _txt(r[2])
                if nom_p and nom_p.upper() != cod_v.upper():
                    etiqueta = f"{cod_v}-{nom_p}"
                else:
                    etiqueta = f"{cod_v}"
                vendedores.append({
                    'id_vendedor': id_v,
                    'cod_vendedor': cod_v,
                    'nom_vendedor': nom_p,
                    'label': etiqueta,
                })
            return vendedores
    except Exception:
        logger.exception("No fue posible leer CT_VENDEDORES / SG_PERSONAS")
        return []


def _leer_campos_extra_caja(id_caja: str) -> Dict[str, Optional[str]]:
    """Lee ID_BODEGA_AVERIAS e ID_VENDEDOR de una fila de TS_CAJAS si las columnas existen."""
    res: Dict[str, Optional[str]] = {'id_bodega_averias': None, 'id_vendedor': None}
    if not id_caja:
        return res
    esq = _esquema_ts_cajas_extra()
    if not esq['tiene_bodega_averias'] and not esq['tiene_vendedor']:
        return res

    sel_bod_av = "caj.ID_BODEGA_AVERIAS" if esq['tiene_bodega_averias'] else "NULL"
    sel_ven = "caj.ID_VENDEDOR" if esq['tiene_vendedor'] else "NULL"
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(
                f"SELECT {sel_bod_av}, {sel_ven} FROM TS_CAJAS caj WHERE TRIM(caj.ID_CAJA) = %s",
                [_txt(id_caja)],
            )
            row = cursor.fetchone()
            if row:
                res['id_bodega_averias'] = _txt(row[0]) or None
                res['id_vendedor'] = _txt(row[1]) or None
    except Exception as exc:
        logger.warning("No se pudieron leer campos extra de TS_CAJAS (%s): %s", id_caja, exc)
    return res


def _guardar_campos_extra_caja(
    id_caja: str,
    id_bodega_averias: Optional[str],
    id_vendedor: Optional[str],
) -> None:
    """
    Persiste ID_BODEGA_AVERIAS e ID_VENDEDOR en TS_CAJAS condicionado a su existencia en USER_TAB_COLUMNS.
    """
    if not id_caja:
        return
    esq = _esquema_ts_cajas_extra()
    sets: List[str] = []
    params: List[Optional[str]] = []
    if esq['tiene_bodega_averias']:
        sets.append("caj.ID_BODEGA_AVERIAS = %s")
        params.append(_txt(id_bodega_averias) or None)
    if esq['tiene_vendedor']:
        sets.append("caj.ID_VENDEDOR = %s")
        params.append(_txt(id_vendedor) or None)
    if not sets:
        return

    params.append(_txt(id_caja))
    sql = f"UPDATE TS_CAJAS caj SET {', '.join(sets)} WHERE TRIM(caj.ID_CAJA) = %s"
    try:
        conn = get_oracle_connection()
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
        if not conn.get_autocommit() and not conn.in_atomic_block:
            conn.commit()
    except Exception:
        logger.exception("No se pudieron guardar ID_BODEGA_AVERIAS / ID_VENDEDOR en TS_CAJAS (%s)", id_caja)
        raise


def _listar_meta_extra_cajas() -> Dict[str, Dict[str, str]]:
    """
    Consulta todas las cajas de TS_CAJAS (alias caj) haciendo LEFT JOIN contra IN_BODEGAS (alias bod_av),
    CT_VENDEDORES (alias ven) y SG_PERSONAS (alias per) condicionado a USER_TAB_COLUMNS.
    Retorna {id_caja: {'id_bodega_averias', 'nombre_bodega_averias', 'id_vendedor', 'cod_vendedor', 'nombre_vendedor'}}
    con valores limpios sin pre-concatenar IDs duplicados.
    """
    esq = _esquema_ts_cajas_extra()
    if not esq['tiene_bodega_averias'] and not esq['tiene_vendedor']:
        return {}

    cols_ven = _columnas_tabla_oracle('CT_VENDEDORES') if esq['tiene_vendedor'] else set()

    sel_bod_av = "caj.ID_BODEGA_AVERIAS" if esq['tiene_bodega_averias'] else "NULL"
    sel_nom_bod_av = "bod_av.NOM_BODEGA" if esq['tiene_bodega_averias'] else "NULL"
    join_bod_av = (
        "LEFT JOIN IN_BODEGAS bod_av ON TRIM(bod_av.ID_BODEGA) = TRIM(caj.ID_BODEGA_AVERIAS) "
        if esq['tiene_bodega_averias'] else ""
    )

    sel_ven = "caj.ID_VENDEDOR" if esq['tiene_vendedor'] else "NULL"
    sel_cod_ven = "NULL"
    join_ven = ""
    sel_nom_ven = "NULL"
    if esq['tiene_vendedor'] and cols_ven:
        join_ven = "LEFT JOIN CT_VENDEDORES ven ON TRIM(ven.ID_VENDEDOR) = TRIM(caj.ID_VENDEDOR) "
        if 'COD_VENDEDOR' in cols_ven:
            sel_cod_ven = "ven.COD_VENDEDOR"
        join_per, sel_nom_ven = _sql_join_vendedor_persona(cols_ven)
        if join_per:
            join_ven += join_per

    sql = (
        f"SELECT caj.ID_CAJA, {sel_bod_av}, {sel_nom_bod_av}, {sel_ven}, {sel_cod_ven}, {sel_nom_ven} "
        f"FROM TS_CAJAS caj "
        f"{join_bod_av}"
        f"{join_ven}"
    )
    resultado: Dict[str, Dict[str, str]] = {}
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(sql)
            for r in cursor.fetchall():
                id_c = _txt(r[0])
                id_b_av = _txt(r[1])
                nom_b_av = _txt(r[2])
                id_v = _txt(r[3])
                cod_v = _txt(r[4])
                nom_v = _txt(r[5])
                resultado[id_c] = {
                    'id_bodega_averias': id_b_av,
                    'nombre_bodega_averias': nom_b_av,
                    'id_vendedor': id_v,
                    'cod_vendedor': cod_v,
                    'nombre_vendedor': nom_v,
                }
    except Exception as exc:
        logger.warning("No se pudo ejecutar _listar_meta_extra_cajas en TS_CAJAS: %s", exc)
    return resultado


def _consecutivos_oracle():
    """Retorna lista de (id_doc_consecutivo, nom, prefijo) desde CO_DOC_CONSECUTIVOS."""
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(
                "SELECT ID_DOC_CONSECUTIVO, NOM_DOC_CONSECUTIVO, PREFIJO "
                "FROM CO_DOC_CONSECUTIVOS ORDER BY ID_DOC_CONSECUTIVO"
            )
            return [(r[0], r[1] or '', r[2] or '') for r in cursor.fetchall()]
    except Exception:
        logger.exception("No fue posible leer CO_DOC_CONSECUTIVOS")
        return []


def _ano_actual():
    return str(datetime.now().year)


def _consecutivos_por_tipo_documento(id_tipo_documento, ano=None):
    """
    Retorna lista de (id_doc_consecutivo, nom, prefijo) válidos para un tipo de
    documento en el año indicado (por defecto el año actual).
    """
    if not id_tipo_documento:
        return []
    ano = ano or _ano_actual()
    try:
        with get_oracle_connection().cursor() as cursor:
            cursor.execute(
                "SELECT DC.ID_DOC_CONSECUTIVO, DC.NOM_DOC_CONSECUTIVO, DC.PREFIJO "
                "FROM CO_TIPO_DOC_CONSECUTIVOS TDC "
                "JOIN CO_DOC_CONSECUTIVOS DC "
                "  ON DC.ID_DOC_CONSECUTIVO = TDC.ID_DOC_CONSECUTIVO "
                " AND DC.ID_ANO = TDC.ID_ANO "
                "WHERE TDC.ID_TIPO_DOCUMENTO = %s AND TDC.ID_ANO = %s "
                "ORDER BY DC.ID_DOC_CONSECUTIVO",
                [id_tipo_documento, ano],
            )
            return [(r[0], r[1] or '', r[2] or '') for r in cursor.fetchall()]
    except Exception:
        logger.exception("No fue posible leer los consecutivos del tipo de documento %s", id_tipo_documento)
        return []


def _etiqueta_consecutivo(id_, nom, prefijo):
    return f"{id_} - {nom}" + (f" [{prefijo}]" if prefijo else "")


def _prefijos_por_consecutivo():
    return {c[0]: c[2] for c in _consecutivos_oracle()}


class TsCajaForm(forms.ModelForm):
    id_bodega = forms.ChoiceField(label='Bodega de Venta')
    id_bodega_averias = forms.ChoiceField(label='Bodega de Averías (Devoluciones)', required=False)
    id_vendedor = forms.ChoiceField(label='Vendedor Oficial de la Caja', required=False)
    id_centro_costo = forms.ChoiceField(label='Centro de Costo')
    id_tipo_documento = forms.ChoiceField(label='Tipo de Documento')
    id_doc_consecutivo = forms.ChoiceField(label='Consecutivo')

    class Meta:
        model = TsCaja
        fields = [
            'cod_caja', 'descripcion', 'id_bodega', 'id_centro_costo',
            'id_tipo_documento', 'id_doc_consecutivo', 'estado',
            'num_resolucion', 'fch_expedicion', 'fch_vencimiento', 'prefijo',
            'rango_inicial', 'rango_final', 'consecutivo_actual', 'clave_tecnica',
        ]
        labels = {
            'cod_caja': 'Código',
            'descripcion': 'Descripción',
            'estado': 'Estado',
            'num_resolucion': 'N° Resolución DIAN',
            'fch_expedicion': 'Fecha expedición',
            'fch_vencimiento': 'Fecha vencimiento',
            'prefijo': 'Prefijo',
            'rango_inicial': 'Rango inicial',
            'rango_final': 'Rango final',
            'consecutivo_actual': 'Consecutivo actual',
            'clave_tecnica': 'Clave técnica',
        }
        widgets = {
            'cod_caja': forms.TextInput(),
            'descripcion': forms.TextInput(),
            'estado': forms.Select(),
            'num_resolucion': forms.TextInput(),
            'fch_expedicion': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'fch_vencimiento': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'),
            'prefijo': forms.TextInput(attrs={'maxlength': 15}),
            'rango_inicial': forms.NumberInput(attrs={'min': 0}),
            'rango_final': forms.NumberInput(attrs={'min': 0}),
            'consecutivo_actual': forms.NumberInput(attrs={'min': 0}),
            'clave_tecnica': forms.TextInput(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        editando = bool(self.instance and not self.instance._state.adding)
        ano_actual = _ano_actual()
        extra_actual = _leer_campos_extra_caja(self.instance.id_caja) if editando else {
            'id_bodega_averias': None,
            'id_vendedor': None,
        }

        bodegas_list = [
            (_txt(b.id_bodega), f"{_txt(b.id_bodega)}-{_txt(b.nom_bodega)}")
            for b in InBodega.objects.order_by('id_bodega')
        ]
        self.fields['id_bodega'].choices = self._choices(
            bodegas_list,
            _txt(self.instance.id_bodega) if editando else None,
        )
        self.fields['id_bodega_averias'].choices = self._choices(
            bodegas_list,
            _txt(extra_actual.get('id_bodega_averias')) or None,
        )
        if editando and not self.is_bound:
            self.initial['id_bodega_averias'] = extra_actual.get('id_bodega_averias') or ''

        vendedores_list = [(v['id_vendedor'], v['label']) for v in _vendedores_activos_oracle()]
        self.fields['id_vendedor'].choices = self._choices(
            vendedores_list,
            extra_actual.get('id_vendedor'),
        )
        if editando and not self.is_bound:
            self.initial['id_vendedor'] = extra_actual.get('id_vendedor') or ''

        self.fields['id_centro_costo'].choices = self._choices(
            [(c.id_centro_costo, f"{c.cod_centro_costo} - {c.nom_centro_costo}")
             for c in CoCentroCosto.objects.filter(id_ano=ano_actual).order_by('cod_centro_costo')],
            self.instance.id_centro_costo if editando else None,
        )
        self.fields['id_tipo_documento'].choices = self._choices(
            [(t.id_tipo_documento, f"{t.cod_tipo_documento} - {t.nom_tipo_documento}")
             for t in CoTipoDocumento.objects.filter(
                 id_ano=ano_actual, modulo=MODULO_TIPO_DOC
             ).order_by('cod_tipo_documento')],
            self.instance.id_tipo_documento if editando else None,
        )

        # Consecutivos: dependen del tipo de documento (enviado, o el de la instancia al editar).
        if self.is_bound:
            tipo_doc = self.data.get(self.add_prefix('id_tipo_documento'))
        elif editando:
            tipo_doc = self.instance.id_tipo_documento
        else:
            tipo_doc = None
        self.fields['id_doc_consecutivo'].choices = self._choices(
            [(i, _etiqueta_consecutivo(i, nom, pref))
             for i, nom, pref in _consecutivos_por_tipo_documento(tipo_doc, ano_actual)],
            self.instance.id_doc_consecutivo if editando else None,
        )

        for field in self.fields.values():
            existente = field.widget.attrs.get('class', '')
            field.widget.attrs['class'] = f"{existente} {TW_INPUT}".strip()

    @staticmethod
    def _choices(opciones, valor_actual=None):
        choices = [('', '-- Seleccione --')] + list(opciones)
        if valor_actual and valor_actual not in {c[0] for c in choices}:
            choices.append((valor_actual, valor_actual))
        return choices

    def clean_prefijo(self):
        return (self.cleaned_data.get('prefijo') or '').strip().upper() or None

    def clean_num_resolucion(self):
        return (self.cleaned_data.get('num_resolucion') or '').strip() or None

    def clean_clave_tecnica(self):
        return (self.cleaned_data.get('clave_tecnica') or '').strip() or None

    def clean_id_bodega_averias(self):
        return _txt(self.cleaned_data.get('id_bodega_averias')) or None

    def clean_id_vendedor(self):
        return _txt(self.cleaned_data.get('id_vendedor')) or None

    def clean(self):
        cleaned = super().clean()
        editando = bool(self.instance and not self.instance._state.adding)

        # Validación SPEC-016 v2.0: id_bodega_averias no puede ser igual a id_bodega (venta).
        id_bod_venta = _txt(cleaned.get('id_bodega'))
        id_bod_averias = _txt(cleaned.get('id_bodega_averias'))
        if id_bod_averias and id_bod_venta and id_bod_averias == id_bod_venta:
            self.add_error(
                'id_bodega_averias',
                'La bodega de averías debe ser distinta a la bodega principal de venta (o déjela vacía si no aplica).',
            )
        cleaned['id_bodega_averias'] = id_bod_averias or None
        cleaned['id_vendedor'] = _txt(cleaned.get('id_vendedor')) or None

        # Valores por defecto de rangos.
        rango_inicial = cleaned.get('rango_inicial')
        if rango_inicial is None:
            rango_inicial = 1
        rango_final = cleaned.get('rango_final')
        if rango_final is None:
            rango_final = 0
        cleaned['rango_inicial'] = rango_inicial
        cleaned['rango_final'] = rango_final

        for campo, etiqueta in (('rango_inicial', 'El rango inicial'),
                                ('rango_final', 'El rango final'),
                                ('consecutivo_actual', 'El consecutivo actual')):
            valor = cleaned.get(campo)
            if valor is not None and valor < 0:
                self.add_error(campo, f'{etiqueta} no puede ser negativo.')

        # Fechas de la resolución.
        fch_exp = cleaned.get('fch_expedicion')
        fch_ven = cleaned.get('fch_vencimiento')
        if fch_exp and fch_ven and fch_exp > fch_ven:
            self.add_error('fch_vencimiento',
                           'La fecha de vencimiento debe ser mayor o igual a la fecha de expedición.')

        # Rangos.
        if rango_final > 0 and rango_inicial > rango_final:
            self.add_error('rango_inicial', 'El rango inicial no puede ser mayor que el rango final.')

        # Consecutivo actual: al crear se inicializa; al editar se conserva si viene vacío.
        # (Al crear, el valor por defecto del modelo es 0: se trata como vacío.)
        if cleaned.get('consecutivo_actual') is None or (
            not editando and not cleaned.get('consecutivo_actual')
        ):
            original = self.initial.get('consecutivo_actual') if editando else None
            cleaned['consecutivo_actual'] = (
                original if original is not None else max(0, rango_inicial - 1)
            )

        # Regla 1: un prefijo = una caja activa.
        prefijo = cleaned.get('prefijo')
        if cleaned.get('estado') == 'A' and prefijo:
            otras = TsCaja.objects.filter(estado='A', prefijo__iexact=prefijo)
            if editando:
                otras = otras.exclude(id_caja=self.instance.id_caja)
            conflicto = list(otras)  # list() evita .exists()/FETCH FIRST en Oracle 11g.
            if conflicto:
                c = conflicto[0]
                self.add_error(
                    'prefijo',
                    f"El prefijo '{prefijo}' ya está asignado a la caja activa "
                    f"{c.cod_caja} (ID {c.id_caja}). Un prefijo solo puede usarse en una caja activa.",
                )
        return cleaned

    def validate_unique(self):
        # id_caja se genera desde SEC_TS_CAJAS en la vista; además el validate_unique
        # estándar usa .exists() -> FETCH FIRST, incompatible con Oracle 11g.
        pass


class CajaListView(ListView):
    model = TsCaja
    template_name = 'pos/cajas/lista.html'
    context_object_name = 'cajas'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        bodegas_objs = list(InBodega.objects.order_by('id_bodega'))
        bodegas = {_txt(b.id_bodega): _txt(b.nom_bodega) for b in bodegas_objs}
        vendedores_activos = _vendedores_activos_oracle()
        meta_extra = _listar_meta_extra_cajas()
        prefijos = _prefijos_por_consecutivo()
        hoy = datetime.now().date()
        filas = []
        for caja in ctx['cajas']:
            id_c = _txt(caja.id_caja)
            id_bod = _txt(caja.id_bodega)
            nom_bod = bodegas.get(id_bod, '')
            extra = meta_extra.get(id_c, {})
            id_bod_av = _txt(extra.get('id_bodega_averias'))
            nom_bod_av = _txt(extra.get('nombre_bodega_averias')) or bodegas.get(id_bod_av, '')
            id_ven = _txt(extra.get('id_vendedor'))
            cod_ven = _txt(extra.get('cod_vendedor'))
            nom_ven = _txt(extra.get('nombre_vendedor'))
            setattr(caja, 'id_bodega', id_bod)
            setattr(caja, 'nombre_bodega', nom_bod)
            setattr(caja, 'id_bodega_averias', id_bod_av or None)
            setattr(caja, 'nombre_bodega_averias', nom_bod_av)
            setattr(caja, 'id_vendedor', id_ven or None)
            setattr(caja, 'cod_vendedor', cod_ven or None)
            setattr(caja, 'nombre_vendedor', nom_ven)
            filas.append({
                'caja': caja,
                'id_bodega': id_bod,
                'nombre_bodega': nom_bod,
                'bodega': nom_bod,
                'id_bodega_averias': id_bod_av,
                'nombre_bodega_averias': nom_bod_av,
                'id_vendedor': id_ven,
                'cod_vendedor': cod_ven,
                'nombre_vendedor': nom_ven,
                'prefijo': prefijos.get(caja.id_doc_consecutivo, ''),
                'prefijo_caja': caja.prefijo or '',
                'num_resolucion': caja.num_resolucion or '',
                'consecutivo_actual': caja.consecutivo_actual or 0,
                'rango_inicial': caja.rango_inicial if caja.rango_inicial is not None else 1,
                'rango_final': caja.rango_final or 0,
                'fch_vencimiento': caja.fch_vencimiento,
                'vencida': bool(caja.fch_vencimiento and caja.fch_vencimiento < hoy),
            })
        ctx['filas'] = filas
        ctx['bodegas'] = bodegas_objs
        ctx['vendedores'] = vendedores_activos
        ctx['esquema_extra'] = _esquema_ts_cajas_extra()
        return ctx


class CajaCreateView(CreateView):
    model = TsCaja
    form_class = TsCajaForm
    template_name = 'pos/cajas/form.html'
    success_url = reverse_lazy('pos:cajas_lista')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['titulo'] = 'Nueva Caja'
        ctx['bodegas'] = list(InBodega.objects.order_by('id_bodega'))
        ctx['vendedores'] = _vendedores_activos_oracle()
        ctx['esquema_extra'] = _esquema_ts_cajas_extra()
        return ctx

    def form_valid(self, form):
        # El ID se toma de la secuencia de Oracle antes de insertar.
        with get_oracle_connection().cursor() as cursor:
            cursor.execute("SELECT SEC_TS_CAJAS.NEXTVAL FROM DUAL")
            form.instance.id_caja = str(int(cursor.fetchone()[0]))
        response = super().form_valid(form)
        _guardar_campos_extra_caja(
            self.object.id_caja,
            form.cleaned_data.get('id_bodega_averias'),
            form.cleaned_data.get('id_vendedor'),
        )
        messages.success(self.request, 'Caja creada correctamente.')
        return response


class CajaUpdateView(UpdateView):
    model = TsCaja
    form_class = TsCajaForm
    template_name = 'pos/cajas/form.html'
    success_url = reverse_lazy('pos:cajas_lista')

    def get_object(self, queryset=None):
        # .get() aplica slicing (FETCH FIRST) -> ORA-00933 en Oracle 11g.
        resultados = list(TsCaja.objects.filter(pk=self.kwargs['pk']))
        if not resultados:
            raise Http404('Caja no encontrada.')
        obj = resultados[0]
        extra = _leer_campos_extra_caja(obj.id_caja)
        setattr(obj, 'id_bodega_averias', extra.get('id_bodega_averias'))
        setattr(obj, 'id_vendedor', extra.get('id_vendedor'))
        return obj

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['titulo'] = f'Editar Caja {self.object.id_caja}'
        ctx['bodegas'] = list(InBodega.objects.order_by('id_bodega'))
        ctx['vendedores'] = _vendedores_activos_oracle()
        ctx['esquema_extra'] = _esquema_ts_cajas_extra()
        return ctx

    def form_valid(self, form):
        response = super().form_valid(form)
        _guardar_campos_extra_caja(
            self.object.id_caja,
            form.cleaned_data.get('id_bodega_averias'),
            form.cleaned_data.get('id_vendedor'),
        )
        messages.success(self.request, 'Caja actualizada correctamente.')
        return response


def api_consecutivos(request):
    """Retorna los consecutivos válidos (año actual) para un tipo de documento."""
    id_tipo_documento = (request.GET.get('id_tipo_documento') or '').strip()
    consecutivos = [
        {'id': i, 'label': _etiqueta_consecutivo(i, nom, pref)}
        for i, nom, pref in _consecutivos_por_tipo_documento(id_tipo_documento)
    ]
    return JsonResponse({'consecutivos': consecutivos})
