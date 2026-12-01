"""
Cotización de referencia para órdenes que quedan en revisión MANUAL.

Customer Service cotiza y genera a mano las guías de las órdenes que la
automatización no pudo resolver (filtro de negocio, validación de Odoo, error de
conexión, etc.). Para decidir si aceptan la guía, la generan a mano o la mandan a
reproceso necesitan un costo de referencia, aunque la orden no haya llegado a
cotizarse en el flujo automático (p. ej. la rechazó el pricing o Odoo).

Este módulo SOLO cotiza y da formato. No genera guías ni toca reglas de negocio.
Cada script lo llama justo cuando va a escribir la fila manual y pone el texto en
la columna `Cotizaciones_CS` de su hoja.

Formato de la celda (una opción por línea, las 3 más baratas):

    1) FedEx | eship | Express Saver | $215.40 c/IVA
    2) Estafeta | directo | Terrestre | $231.10 c/IVA
    3) PaqueteExpress | eship | Estándar | $240.00 c/IVA (2 cajas)
    Cotizado: 30/11/2026 14:05

Si no hay precio posible, la celda nunca queda vacía:

    SIN_COTIZACION: SIN_COBERTURA (la API no devolvió tarifas ...)
    Cotizado: 30/11/2026 14:05

Reglas:
  - Nunca lanza excepción: un fallo al cotizar no debe impedir registrar la orden.
  - Una sola llamada a /live-rates por orden (reintento único si es de red; es una
    lectura, no genera nada).
  - La celda guarda su hora de cotización: el script la reutiliza mientras tenga
    menos de MANUAL_QUOTE_TTL_HOURS y así no recotiza en cada corrida horaria.

Variables de entorno (todas opcionales):
    MANUAL_QUOTE_ENABLED      false apaga la función (default true).
    MANUAL_QUOTE_TOP_N        opciones a mostrar (default 3).
    MANUAL_QUOTE_TTL_HOURS    vigencia de una cotización ya escrita (default 12).
    MANUAL_QUOTE_IVA_FACTOR   multiplica `total_price` de /live-rates (default 1.0).
                              Dejar en 1.0 si el precio YA incluye IVA; usar 1.16 si
                              la API lo devuelve sin IVA.
"""

import logging
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import requests

logger = logging.getLogger()

QUOTE_COLUMN_HEADER = 'Cotizaciones_CS'
NO_QUOTE_PREFIX = 'SIN_COTIZACION'

# Motivos por los que no se pudo dar un precio (se escriben tal cual en la celda).
REASON_NO_COVERAGE = 'SIN_COBERTURA'
REASON_NO_COMMON_SERVICE = 'SIN_SERVICIO_COMUN'
REASON_CONNECTION = 'ERROR_CONEXION_API'
REASON_UNEXPECTED = 'ERROR_INESPERADO'
REASON_NO_SKUS = 'ORDEN_SIN_SKUS'
REASON_NO_ADDRESS = 'DIRECCION_INCOMPLETA'
REASON_BAD_ORDER_DATA = 'DATOS_ORDEN_INVALIDOS'

_REASON_TEXT = {
    REASON_NO_COVERAGE: "la API no devolvió tarifas (sin cobertura o SKU sin medidas)",
    REASON_NO_COMMON_SERVICE: "ningún servicio cubre todas las cajas de la orden",
    REASON_CONNECTION: "falla de red con la API de cotización",
    REASON_UNEXPECTED: "error inesperado al cotizar",
    REASON_NO_SKUS: "la orden no trae SKUs que cotizar",
    REASON_NO_ADDRESS: "la dirección no trae código postal",
    REASON_BAD_ORDER_DATA: "no se pudieron leer los datos de la orden",
}

_TS_FORMAT = '%d/%m/%Y %H:%M'
_TS_PATTERN = re.compile(r'Cotizado:\s*(\d{2}/\d{2}/\d{4} \d{2}:\d{2})')


# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------
def _flag(name: str, default: str = 'true') -> bool:
    return os.getenv(name, default).strip().lower() in ('1', 'true', 'yes', 'y')


def _number(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def is_enabled() -> bool:
    return _flag('MANUAL_QUOTE_ENABLED', 'true')


def top_n() -> int:
    return max(1, int(_number('MANUAL_QUOTE_TOP_N', 3)))


def ttl_hours() -> float:
    return _number('MANUAL_QUOTE_TTL_HOURS', 12)


def iva_factor() -> float:
    return _number('MANUAL_QUOTE_IVA_FACTOR', 1.0)


def _now_cdmx() -> datetime:
    # México ya no usa horario de verano: UTC-6 fijo.
    return datetime.now(timezone(timedelta(hours=-6))).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Opciones: de la respuesta de /live-rates a las N más baratas
# ---------------------------------------------------------------------------
def _price(rate: dict):
    """`total_price` en centavos como float, o None si no es un número válido."""
    try:
        return float(rate['total_price'])
    except (KeyError, TypeError, ValueError):
        return None


def infer_source(rate: dict) -> str:
    """
    Origen de la tarifa: 'eship' o 'directo' (API propia de la paquetería).

    /live-rates NO devuelve un campo de fuente; se infiere del `service_code`:
    los de eShip empiezan con 'ESHIP' (ESHIP_G/G, ESHIP_5/V) y el resto son
    directos (FEDEX_DIRECTO_..., DHL_5, PAQUETEEXPRESS_ST). Si algún día la API
    agrega un campo `source` / `platform`, ese valor tiene prioridad.
    """
    explicit = rate.get('source') or rate.get('platform') or rate.get('provider_source')
    if explicit:
        return str(explicit).strip()
    code = str(rate.get('service_code') or '').upper()
    if not code:
        return 'N/D'
    return 'eship' if code.startswith('ESHIP') else 'directo'



def rank_options(all_rates, n: int = 3, factor: float = 1.0):
    """
    Convierte la lista de tarifas de /live-rates en las `n` opciones más baratas.

    Una opción es un servicio que cubre TODAS las cajas de la orden (igual que la
    selección automática); su costo es la suma de sus cajas.

    Devuelve (opciones, motivo): `motivo` es None si hay opciones.
    Cada opción: {carrier, source, service, cost, boxes}.
    """
    if not isinstance(all_rates, list) or not all_rates:
        return [], REASON_NO_COVERAGE

    rates_by_box = {}
    for rate in all_rates:
        if not isinstance(rate, dict):
            continue
        box_id = rate.get('package_id')
        if not box_id or not rate.get('service_code'):
            continue
        rates_by_box.setdefault(box_id, []).append(rate)
    if not rates_by_box:
        return [], REASON_NO_COVERAGE

    # Por caja: la tarifa MÁS BARATA de cada service_code. /live-rates puede traer el
    # mismo service_code más de una vez con distinto rate_id y precio (p. ej. ESHIP_N/N).
    cheapest_by_box = []
    for rates in rates_by_box.values():
        cheapest = {}
        for rate in rates:
            price = _price(rate)
            if price is None:
                continue
            code = rate['service_code']
            if code not in cheapest or price < cheapest[code][0]:
                cheapest[code] = (price, rate)
        cheapest_by_box.append(cheapest)

    options = []
    for service_code in cheapest_by_box[0]:
        if any(service_code not in box for box in cheapest_by_box):
            continue  # el servicio no cubre todas las cajas
        cents = sum(box[service_code][0] for box in cheapest_by_box)
        first = cheapest_by_box[0][service_code][1]
        full_name = str(first.get('service_name') or service_code)
        carrier, _, service = full_name.partition(' - ')
        options.append({
            'carrier': carrier.strip() or 'N/D',
            'source': infer_source(first),
            'service': service.strip() or full_name,
            'cost': cents / 100.0 * factor,
            'boxes': len(cheapest_by_box),
        })

    if not options:
        return [], REASON_NO_COMMON_SERVICE
    options.sort(key=lambda o: o['cost'])
    return options[:n], None


def fetch_top_quotes(payload: dict, url: str, auth=None, timeout: int = 30):
    """
    Cotiza `payload` en /live-rates y devuelve (opciones, motivo). Nunca lanza.
    Reintenta UNA vez ante falla de red (es una lectura).
    """
    for attempt in (1, 2):
        try:
            response = requests.post(url, json=payload, auth=auth, timeout=timeout)
            response.raise_for_status()
            return rank_options(response.json(), top_n(), iva_factor())
        except requests.exceptions.RequestException as e:
            logger.warning(f"Cotización manual: falla de red ({attempt}/2): {e}")
            if attempt == 1:
                time.sleep(2)
        except ValueError as e:
            logger.warning(f"Cotización manual: respuesta no JSON: {e}")
            return [], REASON_NO_COVERAGE
        except Exception as e:
            logger.error(f"Cotización manual: error inesperado: {e}")
            return [], REASON_UNEXPECTED
    return [], REASON_CONNECTION


# ---------------------------------------------------------------------------
# Texto de la celda
# ---------------------------------------------------------------------------
def format_quote_cell(options, reason=None) -> str:
    """Arma el texto de la celda. Con `options` vacío escribe SIN_COTIZACION."""
    stamp = f"Cotizado: {_now_cdmx().strftime(_TS_FORMAT)}"
    if not options:
        reason = reason or REASON_UNEXPECTED
        detail = _REASON_TEXT.get(reason)
        head = f"{NO_QUOTE_PREFIX}: {reason}" + (f" ({detail})" if detail else "")
        return f"{head}\n{stamp}"

    lines = []
    for position, opt in enumerate(options, start=1):
        boxes = f" ({opt['boxes']} cajas)" if opt['boxes'] > 1 else ""
        lines.append(
            f"{position}) {opt['carrier']} | {opt['source']} | {opt['service']} | "
            f"${opt['cost']:.2f} c/IVA{boxes}"
        )
    lines.append(stamp)
    return "\n".join(lines)


def no_quote_cell(reason: str) -> str:
    """Celda para cuando ya se sabe que no hay precio (sin llamar a la API)."""
    return format_quote_cell([], reason)


def build_quote_cell(payload: dict, url: str, auth=None, timeout: int = 30) -> str:
    """Cotiza y devuelve el texto listo para la celda. Nunca lanza."""
    try:
        options, reason = fetch_top_quotes(payload, url, auth, timeout)
        return format_quote_cell(options, reason)
    except Exception as e:  # defensa final: la orden se registra de todas formas
        logger.error(f"Cotización manual: fallo al armar la celda: {e}")
        return no_quote_cell(REASON_UNEXPECTED)


def is_reusable(cell, ttl: float = None) -> bool:
    """
    True si la celda trae una cotización vigente (menos de `ttl` horas) y no fue
    un fallo de red/inesperado (esos se reintentan en la siguiente corrida).
    """
    if not cell or not str(cell).strip():
        return False
    text = str(cell)
    first_line = text.splitlines()[0]
    if first_line.startswith(NO_QUOTE_PREFIX) and (
            REASON_CONNECTION in first_line or REASON_UNEXPECTED in first_line):
        return False
    match = _TS_PATTERN.search(text)
    if not match:
        return False
    try:
        quoted_at = datetime.strptime(match.group(1), _TS_FORMAT)
    except ValueError:
        return False
    limit = ttl_hours() if ttl is None else ttl
    return _now_cdmx() - quoted_at < timedelta(hours=limit)


# ---------------------------------------------------------------------------
# Columna en el Google Sheet
# ---------------------------------------------------------------------------
def _norm(text) -> str:
    plain = unicodedata.normalize('NFKD', str(text)).encode('ascii', 'ignore').decode()
    return plain.strip().lower().replace(' ', '_')


def ensure_quote_header(worksheet, expected_col: int = None, min_col: int = 1):
    """
    Devuelve el nº de columna (1-based) de `Cotizaciones_CS` en la pestaña. Si no
    existe la crea en `expected_col`, o en la primera columna libre tras el último
    encabezado (nunca antes de `min_col`).

    Devuelve None, SIN escribir, si la columna esperada ya está ocupada por otro
    encabezado o si el encabezado existe en otra posición: en ese caso es mejor
    no cotizar que escribir sobre datos de otra columna.
    """
    try:
        header = worksheet.row_values(1)
        normalized = [_norm(h) for h in header]
        target = _norm(QUOTE_COLUMN_HEADER)

        if target in normalized:
            col = normalized.index(target) + 1
            if expected_col and col != expected_col:
                logger.error(
                    f"Cotización manual: '{QUOTE_COLUMN_HEADER}' está en la columna {col} de "
                    f"'{worksheet.title}', se esperaba la {expected_col}. No se cotiza en esa pestaña."
                )
                return None
            return col

        col = expected_col or max(len(header) + 1, min_col)
        if len(header) >= col and str(header[col - 1]).strip():
            logger.error(
                f"Cotización manual: la columna {col} de '{worksheet.title}' ya tiene "
                f"el encabezado '{header[col - 1]}'. No se cotiza en esa pestaña."
            )
            return None
        if col > worksheet.col_count:
            worksheet.add_cols(col - worksheet.col_count)
        worksheet.update_cell(1, col, QUOTE_COLUMN_HEADER)
        logger.info(f"Cotización manual: encabezado '{QUOTE_COLUMN_HEADER}' creado en la columna {col} de '{worksheet.title}'.")
        return col
    except Exception as e:
        logger.error(f"Cotización manual: no se pudo preparar la columna en '{getattr(worksheet, 'title', '?')}': {e}")
        return None


def pad_row_to_column(row: list, col: int, value):
    """
    Devuelve `row` rellenada con '' hasta la columna `col` (1-based) y `value` en
    ella. Si la fila ya ocupa esa columna devuelve None: no se pisa nada.
    """
    if len(row) >= col:
        return None
    return list(row) + [''] * (col - 1 - len(row)) + [value]
