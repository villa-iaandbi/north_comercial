"""
Django settings for north_comercial project.
"""

from pathlib import Path
import os
import oracledb
from dotenv import load_dotenv

# FORZAR MODO THICK NATIVO DE ORACLE Y ALIAS PARA DJANGO (Obligatorio para 11g)
import sys
try:
    os.environ['NLS_LANG'] = '.UTF8'
    oracledb.init_oracle_client(lib_dir=r"C:\oracle\instantclient_19_23")
except Exception as e:
    pass

oracledb.version = "8.3.0"
sys.modules["cx_Oracle"] = oracledb

# PARCHE DE COMPATIBILIDAD PYTHON 3.8 / HASHLIB PARA REPORTLAB
import hashlib
try:
    hashlib.md5(b"", usedforsecurity=False)
except TypeError:
    _orig_md5 = hashlib.md5
    def _safe_md5(string=b"", **kwargs):
        kwargs.pop('usedforsecurity', None)
        return _orig_md5(string, **kwargs)
    hashlib.md5 = _safe_md5

# Carga .env para las configuraciones locales
load_dotenv(override=True)

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Quick-start development settings - unsuitable for production
SECRET_KEY = 'django-insecure--9ykgp*2uyape@gl43fp5ub)3ddo1_8(!xajj)vay4^i1_k+9s'
DEBUG = True
ALLOWED_HOSTS = ['*']

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'core',
    'facturacion',
    'recibos',
    'impresion',
    'pos',
    'logistica',
    'reportes',
    'django_q',
    'django.contrib.humanize',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'core.tenant.TenantMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

# Login global multi-tenant (ver core.tenant.TenantMiddleware)
LOGIN_URL = '/login/'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

# Database
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.oracle',
        'NAME': os.getenv('ORACLE_DSN', ''),
        'USER': os.getenv('ORACLE_USER', ''),
        'PASSWORD': os.getenv('ORACLE_PASSWORD', ''),
        'HOST': '',
        'PORT': '',
    },
    # Placeholder del tenant: las credenciales reales se inyectan por hilo en
    # core.tenant.activate_dynamic_connection() a partir de la sesión del cajero.
    'dynamic_oracle': {
        'ENGINE': 'django.db.backends.oracle',
        'NAME': '',
        'USER': '',
        'PASSWORD': '',
        'HOST': '',
        'PORT': '',
    },
    'qcluster_db': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'sqlite_db' / 'qcluster.sqlite3',
    }
}

DATABASE_ROUTERS = [
    'core.routers.TenantDatabaseRouter',
    'core.routers.DjangoQRouter',
]

# ----------------------------------------------------------------------
# SUPABASE REST (login de cajeros y configuración multi-tenant)
# ----------------------------------------------------------------------
SUPABASE_URL = os.getenv('SUPABASE_URL', '').rstrip('/')
SUPABASE_ANON_KEY = os.getenv('SUPABASE_ANON_KEY', '')

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'es-co'
TIME_ZONE = 'America/Bogota'
USE_I18N = True
USE_TZ = False

STATIC_URL = 'static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
WHITENOISE_USE_FINDERS = True
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
SILENCED_SYSTEM_CHECKS = ['fields.W342']


# ----------------------------------------------------------------------
# FIX PARA ORACLE 11G: BYPASS DE VERSIÓN SOPORTADA EN DJANGO
# Django 5+ lanza "NotSupportedError: Oracle 19 or later is required".
# Como estamos usando Thick Mode en 11g y queries estándar, lo saltamos.
# ----------------------------------------------------------------------
from django.db.backends.oracle.base import DatabaseWrapper
DatabaseWrapper.check_database_version_supported = lambda self: True

# ----------------------------------------------------------------------
# DJANGO-Q2 CLUSTER CONFIGURATION (BACKGROUND TASKS)
# Usando el ORM de Django como broker para evitar dependencias externas
# ----------------------------------------------------------------------
Q_CLUSTER = {
    'name': 'NorthComercialCluster',
    'workers': 4,
    'recycle': 500,
    'timeout': 300,        # 5 minutos de timeout por cada tarea
    'retry': 360,          # Deber ser mayor que timeout
    'compress': True,
    'save_limit': 250,     # Límite de tareas exitosas a conservar en la BD
    'queue_limit': 50,
    'cpu_affinity': 1,
    'label': 'Django Q',
    'orm': 'qcluster_db'       # Aislamiento total en SQLite para evitar colapso en Oracle 11g
}
