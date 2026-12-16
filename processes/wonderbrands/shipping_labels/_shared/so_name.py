"""
Nombre de la Orden de Venta (SO) de Odoo para el body de /live-rates.

La API de envíos acepta el campo opcional `so_name` (ej. "SO123456") y eShip
lo recibe como order_info.order_num = "<so_name> / <sku_child>". La guía de eShip
hereda el order_num de la COTIZACIÓN, por eso el SO debe viajar en /live-rates
(mandarlo solo en /generate-label no sirve).

Sin SO el campo NO se manda (ni vacío): la API usa "LIVE-ESHIP-<sku_child>".
"""


def clean_so_name(so_name):
    """Devuelve el SO sin espacios, o None si no hay (None, vacío o no es texto)."""
    if not isinstance(so_name, str):
        return None
    cleaned = so_name.strip()
    return cleaned or None


def add_so_name(payload: dict, so_name) -> dict:
    """Agrega `so_name` al body de /live-rates solo si hay valor. Devuelve el mismo dict."""
    cleaned = clean_so_name(so_name)
    if cleaned:
        payload["so_name"] = cleaned
    return payload
