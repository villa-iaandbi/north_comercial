from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Set

from django.db import router
from django.db.models import Q, Sum
from django.views.generic import ListView

from pos.models import PosDevolucionHeader, PosTicketHeader, PosTurno, TsCaja
from pos.views import _token_empresa_sesion

CERO = Decimal('0')
CENT = Decimal('0.01')


def _r2(valor: Any) -> Decimal:
    if valor is None:
        return CERO
    if isinstance(valor, Decimal):
        return valor.quantize(CENT, rounding=ROUND_HALF_UP)
    return Decimal(str(valor)).quantize(CENT, rounding=ROUND_HALF_UP)


class ArqueoCalienteView(ListView):
    """
    Portal de auditoría: tickets POS y devoluciones/Notas Crédito aún no consolidados por el Cierre Z.
    Filtro opcional por caja mediante ?caja=<ID_CAJA>.
    """
    model = PosTicketHeader
    template_name = 'pos/arqueo/lista.html'
    context_object_name = 'tickets'

    def _cajas_activas(self) -> List[TsCaja]:
        # TsCaja vive en Oracle: se materializa en lista (evita FETCH FIRST / ORA-00933).
        return list(TsCaja.objects.filter(estado='A').order_by('id_caja'))

    def _caja_seleccionada(self) -> Optional[TsCaja]:
        caja_id = self.request.GET.get('caja', '').strip()
        if not caja_id:
            return None
        for caja in self._cajas_activas():
            if str(caja.id_caja) == caja_id:
                return caja
        return None

    def _identificadores_caja(self, caja: TsCaja) -> Set[str]:
        identificadores = {str(caja.id_caja).strip()}
        if caja.cod_caja:
            identificadores.add(str(caja.cod_caja).strip())
        return {i for i in identificadores if i}

    def get_queryset(self):
        # PosTurno.caja_id es texto libre (p. ej. 'CAJA-01'): se compara contra
        # id_caja y cod_caja de TsCaja, ya que están en bases de datos distintas.
        sqlite_alias = router.db_for_read(PosTicketHeader)
        token = _token_empresa_sesion(self.request)
        queryset = (
            PosTicketHeader.objects.using(sqlite_alias)
            .filter(consolidado_cierre=False, token_empresa=token)
            .select_related('turno')
            .prefetch_related('items')
            .order_by('-fch_ticket')
        )
        caja = self._caja_seleccionada()
        if caja is not None:
            identificadores = self._identificadores_caja(caja)
            queryset = queryset.filter(turno__caja_id__in=identificadores)
        elif self.request.GET.get('caja', '').strip():
            queryset = queryset.none()
        return queryset

    def _get_devoluciones_pendientes(self, caja: Optional[TsCaja]) -> List[PosDevolucionHeader]:
        sqlite_alias = router.db_for_read(PosDevolucionHeader)
        token = _token_empresa_sesion(self.request)
        qs = (
            PosDevolucionHeader.objects.using(sqlite_alias)
            .filter(consolidado_cierre=False, token_empresa=token)
            .select_related('ticket_origen', 'turno')
            .prefetch_related('detalles')
            .order_by('-fecha_devolucion')
        )
        if caja is not None:
            identificadores = self._identificadores_caja(caja)
            qs = qs.filter(Q(turno__caja_id__in=identificadores) | Q(caja_id__in=identificadores))
        elif self.request.GET.get('caja', '').strip():
            return []
        return list(qs)

    def _get_base_apertura_activa(
        self,
        caja: Optional[TsCaja],
        tickets_list: List[PosTicketHeader],
        devoluciones_list: List[PosDevolucionHeader],
    ) -> Decimal:
        """
        Suma la base_economica de los turnos abiertos (o involucrados en los tickets/devoluciones pendientes)
        del tenant activo para la caja filtrada (o todas las cajas).
        """
        sqlite_alias = router.db_for_read(PosTurno)
        token = _token_empresa_sesion(self.request)
        turnos_ids: Set[int] = set()
        for tk in tickets_list:
            if tk.turno_id:
                turnos_ids.add(int(tk.turno_id))
        for dev in devoluciones_list:
            if dev.turno_id:
                turnos_ids.add(int(dev.turno_id))

        qs_abiertos = PosTurno.objects.using(sqlite_alias).filter(estado='ABIERTO', token_empresa=token)
        if caja is not None:
            identificadores = self._identificadores_caja(caja)
            qs_abiertos = qs_abiertos.filter(caja_id__in=identificadores)
        elif self.request.GET.get('caja', '').strip():
            qs_abiertos = qs_abiertos.none()

        for t_ab in qs_abiertos:
            turnos_ids.add(int(t_ab.id_turno))

        if not turnos_ids:
            return CERO
        turnos = list(PosTurno.objects.using(sqlite_alias).filter(id_turno__in=turnos_ids, token_empresa=token))
        return _r2(sum((_r2(t.base_economica) for t in turnos), CERO))

    def get_context_data(self, **kwargs) -> Dict[str, Any]:
        context = super().get_context_data(**kwargs)
        caja = self._caja_seleccionada()
        tickets_list = list(self.object_list)
        devoluciones_pendientes = self._get_devoluciones_pendientes(caja)

        # Totales de ventas (efectivo neto = pago_efectivo - cambio)
        ventas_efectivo_bruto = _r2(sum((_r2(t.pago_efectivo) for t in tickets_list), CERO))
        ventas_efectivo_netas = _r2(
            sum((max(CERO, _r2(t.pago_efectivo) - _r2(t.cambio)) for t in tickets_list), CERO)
        )
        tot_tarjeta = _r2(sum((_r2(t.pago_tarjeta) for t in tickets_list), CERO))
        tot_transferencia = _r2(sum((_r2(t.pago_transferencia) for t in tickets_list), CERO))
        tot_puntos = _r2(sum((_r2(t.pago_puntos) for t in tickets_list), CERO))
        tot_bonos_redimidos = _r2(sum((_r2(getattr(t, 'pago_bono', CERO)) for t in tickets_list), CERO))
        tot_ventas = _r2(sum((_r2(t.tot_ticket) for t in tickets_list), CERO))

        # Totales de devoluciones pendientes de Cierre Z
        tot_devoluciones = _r2(sum((_r2(d.tot_devolucion) for d in devoluciones_pendientes), CERO))
        tot_devoluciones_efectivo = _r2(
            sum((_r2(d.monto_efectivo_entregado) for d in devoluciones_pendientes), CERO)
        )
        tot_bonos_emitidos = _r2(sum((_r2(d.monto_bono_generado) for d in devoluciones_pendientes), CERO))

        # Fórmula SPEC-016 §7.1: Efectivo Esperado = Base Apertura + Ventas Efectivo Netas - Devoluciones en Efectivo
        base_apertura = self._get_base_apertura_activa(caja, tickets_list, devoluciones_pendientes)
        efectivo_esperado_neto = _r2(base_apertura + ventas_efectivo_netas - tot_devoluciones_efectivo)
        efectivo_neto_gaveta_sin_base = _r2(ventas_efectivo_netas - tot_devoluciones_efectivo)

        totales = {
            'base_apertura': base_apertura,
            'efectivo_bruto': ventas_efectivo_bruto,
            'efectivo_ventas_neto': ventas_efectivo_netas,
            'efectivo': efectivo_neto_gaveta_sin_base,
            'efectivo_esperado': efectivo_esperado_neto,
            'tarjeta': tot_tarjeta,
            'transferencia': tot_transferencia,
            'puntos': tot_puntos,
            'bonos_redimidos': tot_bonos_redimidos,
            'devoluciones': tot_devoluciones,
            'devoluciones_efectivo': tot_devoluciones_efectivo,
            'bonos_emitidos': tot_bonos_emitidos,
            'total': tot_ventas,
        }

        context.update({
            'cajas': self._cajas_activas(),
            'caja_seleccionada': str(caja.id_caja) if caja else '',
            'totales': totales,
            'base_apertura': base_apertura,
            'ventas_efectivo_netas': ventas_efectivo_netas,
            'devoluciones_pendientes': devoluciones_pendientes,
            'tot_devoluciones': tot_devoluciones,
            'tot_devoluciones_efectivo': tot_devoluciones_efectivo,
            'tot_bonos_emitidos': tot_bonos_emitidos,
            'tot_bonos_redimidos': tot_bonos_redimidos,
            'efectivo_esperado_neto': efectivo_esperado_neto,
        })
        return context
