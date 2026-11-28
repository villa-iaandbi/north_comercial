from django.urls import path
from pos import views
from pos import views_arqueo
from pos import views_auth
from pos import views_cajas
from pos import views_promociones
from pos import views_turno

app_name = 'pos'

urlpatterns = [
    # Maestro de Cajas (TS_CAJAS)
    path('cajas/', views_cajas.CajaListView.as_view(), name='cajas_lista'),
    path('cajas/nueva/', views_cajas.CajaCreateView.as_view(), name='cajas_nueva'),
    path('cajas/editar/<str:pk>/', views_cajas.CajaUpdateView.as_view(), name='cajas_editar'),
    path('cajas/api/consecutivos/', views_cajas.api_consecutivos, name='cajas_api_consecutivos'),

    # Login de cajeros (Supabase) y apertura de turno
    path('login/', views_auth.PosLoginView.as_view(), name='login'),
    path('logout/', views_auth.pos_logout, name='logout'),
    path('apertura/', views_turno.AperturaTurnoView.as_view(), name='apertura_turno'),

    # Arqueo en Caliente (tickets no consolidados)
    path('arqueo/', views_arqueo.ArqueoCalienteView.as_view(), name='arqueo_caliente'),

    # Descuentos y Promociones
    path('promociones/', views_promociones.PromocionListView.as_view(), name='promociones_lista'),
    path('promociones/nueva/', views_promociones.promocion_crear, name='promociones_crear'),
    path('promociones/<int:pk>/editar/', views_promociones.promocion_editar, name='promociones_editar'),
    path('promociones/<int:pk>/toggle/', views_promociones.promocion_toggle_activo, name='promociones_toggle'),
    path('promociones/<int:pk>/eliminar/', views_promociones.promocion_eliminar, name='promociones_eliminar'),

    path('', views.pos_home, name='pos_home'),
    path('api/catalog/', views.api_catalog, name='api_catalog'),
    path('api/terceros/', views.api_terceros, name='api_terceros'),
    path('api/shift/open/', views.api_shift_open, name='api_shift_open'),
    path('api/shift/status/', views.api_shift_status, name='api_shift_status'),
    path('api/sync-tickets/', views.api_sync_tickets, name='api_sync_tickets'),
    path('api/cierre-z/', views.api_cierre_z, name='api_cierre_z'),
    
    # Cap 7: Promociones y Fidelización
    path('api/promociones/', views.api_promociones, name='api_promociones'),
    path('api/promociones/catalogos/', views_promociones.api_promociones_catalogos, name='api_promociones_catalogos'),
    path('api/puntos/saldo/', views.api_puntos_saldo, name='api_puntos_saldo'),
    path('api/puntos/redimir/', views.api_puntos_redimir, name='api_puntos_redimir'),

    # SPEC-016 v2.0: Devoluciones POS, Notas Crédito y Bonos de Compra
    path('api/devoluciones/validar-supervisor/', views.api_validar_supervisor_pos, name='api_validar_supervisor_pos'),
    path('api/tickets/detalle/', views.api_ticket_detalle_devolucion, name='api_ticket_detalle_devolucion'),
    path('api/devoluciones/articulo-libre/', views.api_articulo_devolucion_libre, name='api_articulo_devolucion_libre'),
    path('api/devoluciones/crear/', views.api_crear_sincronizar_devolucion, name='api_crear_sincronizar_devolucion'),
    path('api/bonos/validar/', views.api_validar_bono, name='api_validar_bono'),
]
