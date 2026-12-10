"""
Registra en Odoo el desglose de guías por caja en el modelo
`sale.order.shipping.guide` (una fila por caja/tracking, ligada a la SO).

Campos que se escriben (fields_get en staging, 8-dic-2026):
    order_id         many2one sale.order (obligatorio)
    tracking_number  char
    guide_cost       monetary -> costo SIN IVA (costo con IVA / 1.16)
    box_label        char     -> caja / componente (sku_child, p. ej. DNGEXT6-MAD#BOX2)
    product_id       many2one product.product -> SKU padre de la caja
    sequence         integer

Odoo calcula (readonly): guide_tax (16 %), guide_total y, en la SO,
guide_subtotal, guide_tax_total y guide_grand_total. No se escriben.

El costo que entrega la API de guías (`shipping_label_cost`) YA incluye IVA.
Como Odoo recalcula el IVA desde el costo sin IVA, en ~14 % de los importes
el total de Odoo puede diferir 1 centavo del costo con IVA de la API.

Lo usan:
  - Los scripts de guías (Amazon Self-Ship, Coppel Flex, TikTok Bulky) justo
    después de escribir el tracking en la SO: `sync_shipping_guides(...)`.
  - El backfill del histórico de tools.shipping_labels
    (`_04_backfill_shipping_guides.py`), con las funciones por lote.

Idempotencia: una guía es única por (SO, tracking_number). Antes de crear se
leen las guías que ya tiene la SO y solo se crean las que faltan.
Solo se reintentan lecturas: si un `create` falla, no se reintenta; se vuelve
a leer la SO para saber qué quedó creado.
"""

import json
import logging
import time
from decimal import Decimal, ROUND_HALF_UP

logger = logging.getLogger()

GUIDE_MODEL = 'sale.order.shipping.guide'
IVA_FACTOR = Decimal('1.16')
READ_RETRIES = 3
CREATE_BATCH = 200  # guías por llamada a `create`


# ==========================================================================
# IMPORTES
# ==========================================================================
def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def cost_without_iva(cost_with_iva) -> float:
    """Costo con IVA de la API -> costo sin IVA para `guide_cost`."""
    return float(_money(Decimal(str(cost_with_iva)) / IVA_FACTOR))


def fill_missing_costs(labels: list, total_cost=None) -> list:
    """
    Garantiza `shipping_label_cost` (con IVA) en cada caja.

    Si TODAS las cajas traen costo, se respetan. Si falta alguno y se conoce el
    total (`total_cost`, con IVA), el total se reparte en partes iguales y el
    centavo sobrante va a la última caja. Sin total, las cajas sin costo
    quedan en None (se crean sin costo).
    """
    if not labels:
        return labels
    if all(l.get('shipping_label_cost') is not None for l in labels):
        return labels
    if total_cost in (None, ''):
        return labels

    total = _money(total_cost)
    share = _money(total / len(labels))
    for label in labels[:-1]:
        label['shipping_label_cost'] = float(share)
    labels[-1]['shipping_label_cost'] = float(total - share * (len(labels) - 1))
    return labels


def labels_from_tracking_json(tracking_json, sku_parent, shipping_cost=None) -> list:
    """
    Convierte el `tracking_number` (JSON) de una fila de tools.shipping_labels
    en la lista de cajas que entiende este módulo.

    Acepta los dos formatos de la tabla:
      - ["875174846877", ...]                         (sin costo por caja)
      - [{"tracking_number": ..., "sku_child": ...,
          "shipping_label_cost": ...}, ...]            (con costo por caja)
    """
    if tracking_json in (None, ''):
        return []
    data = json.loads(tracking_json) if isinstance(tracking_json, str) else tracking_json
    if isinstance(data, dict):
        data = [data]

    labels = []
    for item in data:
        if isinstance(item, dict):
            tracking = item.get('tracking_number')
            labels.append({
                'tracking_number': str(tracking) if tracking else None,
                'sku_parent': sku_parent,
                'sku_child': item.get('sku_child'),
                'shipping_label_cost': item.get('shipping_label_cost'),
            })
        elif item not in (None, ''):
            labels.append({
                'tracking_number': str(item),
                'sku_parent': sku_parent,
                'sku_child': None,
                'shipping_label_cost': None,
            })
    labels = [l for l in labels if l['tracking_number']]
    return fill_missing_costs(labels, shipping_cost)


def _sku_parent(label: dict):
    # Amazon/TikTok traen `sku_parent`; Coppel trae `offer_sku`.
    return label.get('sku_parent') or label.get('offer_sku')


# ==========================================================================
# LECTURAS (se reintentan)
# ==========================================================================
def odoo_read(models, db, uid, password, model, method, args, kwargs=None):
    """execute_kw de LECTURA con reintentos. Nunca usar para escrituras."""
    last_error = None
    for attempt in range(1, READ_RETRIES + 1):
        try:
            return models.execute_kw(db, uid, password, model, method, args, kwargs or {})
        except Exception as e:
            last_error = e
            logger.warning(f"Odoo: lectura {model}.{method} falló (intento {attempt}/{READ_RETRIES}): {e}")
            time.sleep(2 * attempt)
    raise last_error


def fetch_existing_trackings(models, db, uid, password, so_ids) -> dict:
    """{so_id: {tracking, ...}} con las guías que ya existen en esas SO."""
    existing = {so_id: set() for so_id in so_ids}
    if not so_ids:
        return existing
    rows = odoo_read(models, db, uid, password, GUIDE_MODEL, 'search_read',
                     [[('order_id', 'in', list(so_ids))]],
                     {'fields': ['order_id', 'tracking_number']})
    for row in rows:
        so_id = row['order_id'][0] if row.get('order_id') else None
        if so_id in existing and row.get('tracking_number'):
            existing[so_id].add(row['tracking_number'])
    return existing


def fetch_product_ids(models, db, uid, password, skus) -> dict:
    """{default_code: product.product id}. Incluye productos archivados."""
    skus = sorted({s for s in skus if s})
    if not skus:
        return {}
    rows = odoo_read(models, db, uid, password, 'product.product', 'search_read',
                     [[('default_code', 'in', skus)]],
                     {'fields': ['id', 'default_code'], 'context': {'active_test': False}})
    products = {}
    for row in rows:
        products.setdefault(row['default_code'], row['id'])
    return products


def read_order_totals(models, db, uid, password, so_id) -> dict:
    rows = odoo_read(models, db, uid, password, 'sale.order', 'read',
                     [[so_id]],
                     {'fields': ['name', 'guide_subtotal', 'guide_tax_total', 'guide_grand_total']})
    return rows[0] if rows else {}


# ==========================================================================
# ESCRITURA
# ==========================================================================
def build_guide_vals(so_id, labels: list, product_ids: dict, existing_trackings: set) -> list:
    """Valores de `create` para las cajas cuyo tracking aún no existe en la SO."""
    vals_list = []
    seen = set(existing_trackings)
    sequence = len(existing_trackings)
    for label in labels:
        tracking = label.get('tracking_number')
        if not tracking or tracking in seen:
            continue
        seen.add(tracking)
        sequence += 1
        vals = {
            'order_id': so_id,
            'tracking_number': tracking,
            'sequence': sequence,
            'box_label': label.get('sku_child') or _sku_parent(label) or False,
        }
        if label.get('shipping_label_cost') is not None:
            vals['guide_cost'] = cost_without_iva(label['shipping_label_cost'])
        product_id = product_ids.get(_sku_parent(label))
        if product_id:
            vals['product_id'] = product_id
        vals_list.append(vals)
    return vals_list


def create_guides(models, db, uid, password, vals_list: list) -> dict:
    """
    Crea las guías en lotes. Si un `create` falla, NO se reintenta: se releen
    las SO del lote y se cuentan como creadas las que sí aparecen.

    Devuelve {'created': [(so_id, tracking)], 'failed': [(so_id, tracking, error)]}.
    """
    result = {'created': [], 'failed': []}
    for start in range(0, len(vals_list), CREATE_BATCH):
        batch = vals_list[start:start + CREATE_BATCH]
        keys = [(v['order_id'], v['tracking_number']) for v in batch]
        try:
            models.execute_kw(db, uid, password, GUIDE_MODEL, 'create', [batch])
            result['created'].extend(keys)
        except Exception as e:
            logger.error(f"Odoo: create de {len(batch)} guía(s) falló; se reconcilia leyendo: {e}")
            try:
                existing = fetch_existing_trackings(models, db, uid, password, {k[0] for k in keys})
            except Exception as read_error:
                for key in keys:
                    result['failed'].append((*key, f"create incierto y relectura fallida: {read_error}"))
                continue
            for so_id, tracking in keys:
                if tracking in existing.get(so_id, set()):
                    result['created'].append((so_id, tracking))
                else:
                    result['failed'].append((so_id, tracking, str(e)))
    return result


def sync_shipping_guides(models, db, uid, password, so_id, labels: list, total_cost=None) -> dict:
    """
    Para los scripts de guías: registra en `sale.order.shipping.guide` las cajas
    recién generadas de UNA SO. No lanza excepciones (la guía ya existe en la
    paquetería; un fallo aquí lo recupera el backfill).

    `labels`: lista de dicts con `tracking_number`, `shipping_label_cost`
    (con IVA), `sku_child` y `sku_parent` u `offer_sku`.

    Devuelve {'status': 'CREATED'|'ALREADY_EXISTS'|'NO_LABELS'|'ERROR', ...}.
    """
    if not so_id or not labels:
        return {'status': 'NO_LABELS', 'created': 0}
    try:
        labels = fill_missing_costs([dict(l) for l in labels], total_cost)
        existing = fetch_existing_trackings(models, db, uid, password, [so_id])[so_id]
        products = fetch_product_ids(models, db, uid, password, [_sku_parent(l) for l in labels])
        vals_list = build_guide_vals(so_id, labels, products, existing)
        if not vals_list:
            logger.info(f"Odoo: la SO {so_id} ya tiene sus {len(existing)} guía(s) en {GUIDE_MODEL}.")
            return {'status': 'ALREADY_EXISTS', 'created': 0}

        result = create_guides(models, db, uid, password, vals_list)
        if result['failed']:
            logger.error(f"Odoo: {len(result['failed'])} guía(s) no se registraron en la SO {so_id}: {result['failed']}")
            return {'status': 'ERROR', 'created': len(result['created']), 'failed': result['failed']}

        totals = read_order_totals(models, db, uid, password, so_id)
        logger.info(
            f"Odoo: {len(result['created'])} guía(s) registradas en {totals.get('name', so_id)} "
            f"(subtotal {totals.get('guide_subtotal')}, IVA {totals.get('guide_tax_total')}, "
            f"total {totals.get('guide_grand_total')})."
        )
        return {'status': 'CREATED', 'created': len(result['created']), 'totals': totals}
    except Exception as e:
        logger.error(f"Odoo: error registrando guías por caja en la SO {so_id}: {e}")
        return {'status': 'ERROR', 'created': 0, 'error': str(e)}
