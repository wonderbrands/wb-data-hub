"""
_mkp_api.py
-----------
Consulta EN VIVO del estado de una orden en el marketplace, justo antes de
facturar una orden que no tiene salida en Odoo (Finanzas, 9-dic, punto 1:
INV/2026/305004 y 305009 salieron con el estado de la carga del dia anterior).

Solo lectura. Si no hay credenciales o la API falla, devuelve None y el
loader decide con la regla de las tablas (estado leido despues del plazo).
Nunca se factura POR lo que diga la API: solo sirve para NO facturar.

  TikTok: GET /order/202309/orders?ids=... con la firma HMAC de TikTok Shop,
          el mismo mecanismo de shipping_labels/tiktok. Credenciales por
          tienda en variables TIKTOK_<TIENDA>_{SELLER_NAME,APP_KEY,APP_SECRET,
          SHOP_CIPHER} (los secrets que ya usa el flujo de guias). El token
          se lee de somos_reyes.tiktok_shop_tokens; no se refresca aqui (lo
          renuevan el ETL y las guias).
  Coppel: GET https://coppel-prod.mirakl.net/api/orders?order_ids=... con
          API_KEY_MIRAKL (la misma de las guias de Coppel).

Respuesta: {'estado', 'cancelada', 'reembolso', 'enviada', 'fuente'}.
"""
import os
import re
import json
import time
import hmac
import hashlib
import logging
from urllib.parse import urlparse
import requests

log = logging.getLogger(__name__)

TIKTOK_BASE_URL = os.getenv('TIKTOK_BASE_URL', 'https://open-api.tiktokglobalshop.com')
MIRAKL_BASE_URL = os.getenv('MIRAKL_API_BASE_URL', 'https://coppel-prod.mirakl.net/api')
TIMEOUT = (10, 30)

TIKTOK_CANCELADA = ('CANCELLED', 'UNPAID')
TIKTOK_ENVIADA = ('IN_TRANSIT', 'DELIVERED', 'COMPLETED')
COPPEL_CANCELADA = ('CANCELED', 'REFUSED')
COPPEL_ENVIADA = ('SHIPPED', 'RECEIVED', 'CLOSED')
REEMBOLSO_DECIDIDO = ('REFUNDED', 'WAITING_REFUND_PAYMENT')


# =============================================================================
# TIKTOK
# =============================================================================
def _tiendas_tiktok():
    """{seller_name: {app_key, app_secret, shop_cipher}} de las variables de entorno."""
    tiendas = {}
    for k, v in os.environ.items():
        m = re.fullmatch(r'TIKTOK_([A-Z0-9]+)_SELLER_NAME', k)
        if not m:
            continue
        slug = m.group(1)
        creds = {c: os.getenv(f'TIKTOK_{slug}_{c.upper()}') for c in ('app_key', 'app_secret', 'shop_cipher')}
        if all(creds.values()):
            tiendas[v.strip()] = creds
    return tiendas


TIENDAS_TIKTOK = _tiendas_tiktok()


def _firma(app_secret, url, params, body):
    filtrados = {k: v for k, v in params.items() if k not in ('access_token', 'sign')}
    cadena = urlparse(url).path + ''.join(f"{k}{filtrados[k]}" for k in sorted(filtrados))
    if body is not None:
        cadena += json.dumps(body, separators=(',', ':'), ensure_ascii=False)
    return hmac.new(app_secret.encode(), f"{app_secret}{cadena}{app_secret}".encode(),
                    hashlib.sha256).hexdigest()


def _token_tiktok(db_conn, seller_name):
    cur = db_conn.cursor()
    cur.execute("SELECT access_token, access_token_expire_in FROM somos_reyes.tiktok_shop_tokens "
                "WHERE seller_name = %s", (seller_name,))
    fila = cur.fetchone()
    cur.close()
    if not fila or not fila[0] or int(fila[1] or 0) <= int(time.time()) + 300:
        return None
    return str(fila[0])


def estado_tiktok(db_conn, seller_name, order_id):
    tienda = TIENDAS_TIKTOK.get((seller_name or '').strip())
    if not tienda:
        return None
    token = _token_tiktok(db_conn, seller_name)
    if not token:
        log.warning(f"TikTok {seller_name}: sin token vigente; no hay consulta en vivo.")
        return None
    path = '/order/202309/orders'
    url = f"{TIKTOK_BASE_URL}{path}"
    params = {'app_key': tienda['app_key'], 'shop_cipher': tienda['shop_cipher'],
              'timestamp': str(int(time.time())), 'ids': str(order_id)}
    params['sign'] = _firma(tienda['app_secret'], url, params, None)
    try:
        r = requests.get(url, params=params, timeout=TIMEOUT,
                         headers={'x-tts-access-token': token, 'content-type': 'application/json'})
        payload = r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning(f"TikTok {order_id}: consulta en vivo fallo: {e}")
        return None
    ordenes = (payload.get('data') or {}).get('orders') or []
    if r.status_code >= 400 or payload.get('code') not in (None, 0) or not ordenes:
        log.warning(f"TikTok {order_id}: consulta en vivo sin respuesta util "
                    f"(HTTP {r.status_code}, code {payload.get('code')}: {payload.get('message')}).")
        return None
    estado = ordenes[0].get('status')
    return {'estado': estado, 'cancelada': estado in TIKTOK_CANCELADA, 'reembolso': False,
            'enviada': estado in TIKTOK_ENVIADA, 'fuente': 'API TikTok'}


# =============================================================================
# COPPEL (MIRAKL)
# =============================================================================
def estado_coppel(order_id):
    clave = os.getenv('API_KEY_MIRAKL')
    if not clave:
        return None
    try:
        r = requests.get(f"{MIRAKL_BASE_URL}/orders", params={'order_ids': order_id}, timeout=TIMEOUT,
                         headers={'Authorization': clave, 'Accept': 'application/json'})
        payload = r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning(f"Coppel {order_id}: consulta en vivo fallo: {e}")
        return None
    ordenes = payload.get('orders') or []
    if r.status_code >= 400 or not ordenes:
        log.warning(f"Coppel {order_id}: consulta en vivo sin respuesta util (HTTP {r.status_code}).")
        return None
    o = ordenes[0]
    lineas = o.get('order_lines') or []
    estados = [l.get('order_line_state') for l in lineas]

    def reembolsada(l):
        decidido = sum(float(x.get('amount') or 0) for x in l.get('refunds') or []
                       if x.get('state') in REEMBOLSO_DECIDIDO)
        return l.get('order_line_state') == 'REFUNDED' or decidido >= float(l.get('total_price') or 0) - 1.0

    vivas = [l for l in lineas if l.get('order_line_state') not in COPPEL_CANCELADA]
    return {'estado': f"{o.get('order_state')} ({'/'.join(sorted(set(filter(None, estados))))})",
            'cancelada': o.get('order_state') in COPPEL_CANCELADA or not vivas,
            'reembolso': bool(vivas) and all(reembolsada(l) for l in vivas),
            'enviada': any(e in COPPEL_ENVIADA for e in estados),
            'fuente': 'API Mirakl'}


def estado_en_vivo(marketplace, db_conn, order_id, seller_name=None):
    """None si no hay forma de consultarlo (sin credenciales o API caida)."""
    try:
        if marketplace == 'TIKTOK':
            return estado_tiktok(db_conn, seller_name, order_id)
        if marketplace == 'COPPEL':
            return estado_coppel(order_id)
    except Exception as e:
        log.warning(f"{marketplace} {order_id}: consulta en vivo fallo: {e}")
    return None
