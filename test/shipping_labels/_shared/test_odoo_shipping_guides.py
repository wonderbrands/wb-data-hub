"""
Prueba de _03_odoo_shipping_guides.

1. Unitaria (sin red): reparto de costos, conversión del JSON de
   tools.shipping_labels y costo sin IVA.
2. Integración contra Odoo STAGING (solo si GUIDES_IT_ORDERS trae órdenes):
   por cada orden toma sus cajas de tools.shipping_labels, llama
   `sync_shipping_guides` dos veces (la 2a debe dar ALREADY_EXISTS) y revisa
   lo que calculó Odoo (IVA por guía y totales de la SO).

    GUIDES_IT_ORDERS=Amazon:702-...,Coppel:315934241-A  python test_odoo_shipping_guides.py

Con el prefijo `offer:` (Coppel:offer:315934241-A) las cajas se pasan con la
llave `offer_sku` en vez de `sku_parent`, como las arma el script de Coppel.
"""

import os
import sys
import xmlrpc.client
from decimal import Decimal

import dotenv
import mysql.connector

current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.append(current_dir)

import _03_odoo_shipping_guides as g

dotenv.load_dotenv()


def unit_tests():
    assert g.cost_without_iva(205.32) == 177.0
    assert g.cost_without_iva(100.01) == 86.22
    assert g.cost_without_iva('434.99') == 374.99

    # Reparto igual con el centavo sobrante en la última caja.
    labels = g.fill_missing_costs([{}, {}, {}], '100.00')
    assert [l['shipping_label_cost'] for l in labels] == [33.33, 33.33, 33.34]
    # Si todas traen costo, se respeta.
    labels = g.fill_missing_costs([{'shipping_label_cost': 1.5}, {'shipping_label_cost': 2}], 999)
    assert [l['shipping_label_cost'] for l in labels] == [1.5, 2]

    plain = g.labels_from_tracking_json('["A1", "A2"]', 'SKU1', '176.32')
    assert [(l['tracking_number'], l['shipping_label_cost'], l['sku_parent']) for l in plain] == \
        [('A1', 88.16, 'SKU1'), ('A2', 88.16, 'SKU1')]
    objs = g.labels_from_tracking_json(
        '[{"tracking_number": 123, "sku_child": "X#BOX1", "shipping_label_cost": 205.32}]', 'X', '205.32')
    assert objs == [{'tracking_number': '123', 'sku_parent': 'X', 'sku_child': 'X#BOX1', 'shipping_label_cost': 205.32}]

    vals = g.build_guide_vals(7, plain + objs, {'SKU1': 11}, {'A1'})
    assert [(v['tracking_number'], v['sequence'], v['guide_cost'], v.get('product_id')) for v in vals] == \
        [('A2', 2, 76.0, 11), ('123', 3, 177.0, None)]
    print("Unitarias OK")


def integration_tests(spec):
    url, db = os.getenv('ODOO_TEST_URL'), os.getenv('ODOO_TEST_DB')
    if not url or '.dev.odoo.com' not in url:
        raise SystemExit(f"La integración solo corre contra staging (.dev.odoo.com): {url}")
    user, pwd = os.getenv('odoo_user_dataV18'), os.getenv('odoo_password_dataV18')
    uid = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/common').authenticate(db, user, pwd, {})
    models = xmlrpc.client.ServerProxy(f'{url}/xmlrpc/2/object', allow_none=True)
    conn = mysql.connector.connect(host=os.getenv('DB_HOST'), user=os.getenv('DB_USER'),
                                   password=os.getenv('DB_PASSWORD'))
    cursor = conn.cursor(dictionary=True)
    failures = 0

    for item in [s.strip() for s in spec.split(',') if s.strip()]:
        marketplace, rest = item.split(':', 1)
        as_offer = rest.startswith('offer:')
        order_id = rest[len('offer:'):] if as_offer else rest
        cursor.execute("""SELECT sku, tracking_number, shipping_cost FROM tools.shipping_labels
                          WHERE label_generated = 1 AND marketplace = %s AND marketplace_id = %s""",
                       (marketplace, order_id))
        labels = []
        for row in cursor.fetchall():
            labels.extend(g.labels_from_tracking_json(row['tracking_number'], row['sku'], row['shipping_cost']))
        if as_offer:
            for l in labels:
                l['offer_sku'] = l.pop('sku_parent')

        so = models.execute_kw(db, uid, pwd, 'sale.order', 'search_read',
                               [['|', ('channel_order_reference', '=', order_id), ('channel_order_id', '=', order_id),
                                 ('state', '!=', 'cancel')]],
                               {'fields': ['id', 'name']})
        if len(so) != 1:
            print(f"[{marketplace} {order_id}] SO vigentes en staging: {so}. Se omite.")
            failures += 1
            continue
        so_id, so_name = so[0]['id'], so[0]['name']

        first = g.sync_shipping_guides(models, db, uid, pwd, so_id, labels)
        second = g.sync_shipping_guides(models, db, uid, pwd, so_id, labels)

        guides = models.execute_kw(db, uid, pwd, g.GUIDE_MODEL, 'search_read', [[('order_id', '=', so_id)]],
                                   {'fields': ['tracking_number', 'box_label', 'product_id', 'sequence',
                                               'guide_cost', 'guide_tax', 'guide_total']})
        totals = g.read_order_totals(models, db, uid, pwd, so_id)
        expected_with_iva = {l['tracking_number']: g._money(l['shipping_label_cost']) for l in labels}

        print(f"\n[{marketplace} {order_id}] {so_name}: 1a={first['status']} ({first.get('created')}), 2a={second['status']}")
        problems = []
        if first['status'] not in ('CREATED', 'ALREADY_EXISTS') or second['status'] != 'ALREADY_EXISTS':
            problems.append('estados')
        if sorted(x['tracking_number'] for x in guides) != sorted(expected_with_iva):
            problems.append('trackings')
        for x in guides:
            cost = Decimal(str(x['guide_cost']))
            tax_ok = g._money(cost * Decimal('0.16')) == g._money(x['guide_tax'])
            diff = g._money(x['guide_total']) - expected_with_iva.get(x['tracking_number'], Decimal('0'))
            print(f"   #{x['sequence']} {x['tracking_number']} caja={x['box_label']} prod={x['product_id']} "
                  f"sin_iva={x['guide_cost']} iva={x['guide_tax']} total={x['guide_total']} "
                  f"api={expected_with_iva.get(x['tracking_number'])} dif={diff} iva_16={'ok' if tax_ok else 'NO'}")
            if not tax_ok or abs(diff) > Decimal('0.01'):
                problems.append(f"importes {x['tracking_number']}")
        sums = (sum(Decimal(str(x['guide_cost'])) for x in guides),
                sum(Decimal(str(x['guide_tax'])) for x in guides),
                sum(Decimal(str(x['guide_total'])) for x in guides))
        so_tot = tuple(g._money(totals[k]) for k in ('guide_subtotal', 'guide_tax_total', 'guide_grand_total'))
        print(f"   SO: subtotal={so_tot[0]} iva={so_tot[1]} total={so_tot[2]} | suma guías={tuple(map(g._money, sums))}")
        if so_tot != tuple(map(g._money, sums)):
            problems.append('totales SO')
        print(f"   -> {'OK' if not problems else 'FALLA: ' + ', '.join(problems)}")
        failures += bool(problems)

    conn.close()
    if failures:
        raise SystemExit(f"{failures} orden(es) con fallas")
    print("\nIntegración OK")


if __name__ == '__main__':
    unit_tests()
    if os.getenv('GUIDES_IT_ORDERS'):
        integration_tests(os.getenv('GUIDES_IT_ORDERS'))
