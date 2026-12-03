"""Prueba que juego de credenciales de Odoo PROD autentica. Solo hace login; no lee ni escribe nada.

Imprime nombres de variables y OK/FALLA, nunca valores.

Uso (desde esta carpeta):
    & "$env:LOCALAPPDATA\\Programs\\Python\\Python313\\python.exe" probar_credenciales_odoo.py
"""
import os
import xmlrpc.client

from dotenv import find_dotenv, load_dotenv

ruta_env = find_dotenv(usecwd=False)
load_dotenv(ruta_env)
print('.env cargado :', ruta_env or '(ninguno)')

URL = os.getenv('ODOO_URL') or os.getenv('odoo_urlV18')
DB = os.getenv('ODOO_DB') or os.getenv('odoo_dbV18')
print('Odoo         :', URL, '|', DB)

# (etiqueta, variable de usuario, variable de contrasena)
JUEGOS = [
    ('ODOO_USER / ODOO_PASSWORD (el que usa el script primero)', 'ODOO_USER', 'ODOO_PASSWORD'),
    ('odoo_user_dataV18 / odoo_password_dataV18 (el de Kestra)', 'odoo_user_dataV18', 'odoo_password_dataV18'),
]

common = xmlrpc.client.ServerProxy(f'{URL}/xmlrpc/2/common', allow_none=True)
for etiqueta, var_user, var_pwd in JUEGOS:
    user, pwd = os.getenv(var_user), os.getenv(var_pwd)
    if not user or not pwd:
        print(f'  [NO DEFINIDO] {etiqueta}')
        continue
    try:
        uid = common.authenticate(DB, user, pwd, {})
    except Exception as e:
        print(f'  [ERROR DE RED] {etiqueta}: {type(e).__name__}')
        continue
    print(f'  [{"OK, uid " + str(uid) if uid else "RECHAZADO"}] {etiqueta}')
