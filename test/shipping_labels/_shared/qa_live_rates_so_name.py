"""
Prueba manual en QA: cotiza UNA vez en /qa_live-rates mandando so_name con el helper
_shared/so_name.py, para confirmar después en eShip que order_num = "<SO> / <SKU>#BOXn".

- SOLO llama a /qa_live-rates (la URL está fija; no hay opción de producción).
- No genera guías (no llama a /generate-label).
- Credenciales: AUTH_USER / AUTH_PASS del entorno (o de un .env en el directorio actual).
  El script no lee ni modifica ningún archivo de credenciales por su cuenta.

Uso (desde la raíz del repo, con el python del .venv):
  python test/shipping_labels/_shared/qa_live_rates_so_name.py --sku DRESMULTI6-BLA --so SO123456
  python test/shipping_labels/_shared/qa_live_rates_so_name.py --sku DRESMULTI6-BLA          # sin SO
"""
import argparse
import os
import sys

import requests

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..')
sys.path.insert(0, os.path.join(REPO, 'processes', 'wonderbrands', 'shipping_labels', '_shared'))
from so_name import add_so_name  # noqa: E402

try:
    import dotenv
    dotenv.load_dotenv()
except ImportError:
    pass

API_URL_QA = "https://wonder-site.duckdns.org/qa_live-rates"


def main():
    ap = argparse.ArgumentParser(description="Cotiza en /qa_live-rates con so_name (sin generar guías).")
    ap.add_argument('--sku', required=True, help="SKU del pedido de prueba")
    ap.add_argument('--so', default=None, help="SO de Odoo, ej. SO123456 (omitir para probar el caso sin SO)")
    ap.add_argument('--qty', type=int, default=1)
    ap.add_argument('--price', type=float, default=500.0)
    ap.add_argument('--origin-zip', required=True)
    ap.add_argument('--dest-zip', required=True)
    ap.add_argument('--dest-state', required=True, help="Estado destino, igual que lo manda el script")
    ap.add_argument('--dest-city', required=True)
    args = ap.parse_args()

    auth = (os.getenv('AUTH_USER'), os.getenv('AUTH_PASS'))
    if not all(auth):
        sys.exit("Faltan AUTH_USER / AUTH_PASS en el entorno.")

    payload = {
        "origin": {"zip": args.origin_zip, "country": "MX"},
        "destination": {
            "name": "Prueba QA", "company": "", "email": "qa@example.com", "phone": "0000000000",
            "street1": "Calle de prueba 1", "street2": "", "city": args.dest_city,
            "state": args.dest_state, "country": "MX", "zip": args.dest_zip,
        },
        "items": [{"sku": args.sku, "quantity": args.qty, "price": args.price,
                   "name": f"Producto QA {args.sku}"}],
    }
    add_so_name(payload, args.so)
    print(f"POST {API_URL_QA}")
    print(f"so_name enviado: {payload.get('so_name', '(no se envía el campo)')}")

    resp = requests.post(API_URL_QA, json=payload, auth=auth, timeout=60)
    print(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    rates = resp.json()
    if not isinstance(rates, list) or not rates:
        sys.exit(f"Respuesta sin tarifas: {str(rates)[:300]}")
    print(f"Tarifas recibidas: {len(rates)}")
    for r in rates[:10]:
        print(f"  - package_id={r.get('package_id')} {r.get('service_name')} total_price={r.get('total_price')}")
    esperado = f"{payload['so_name']} / <sku_child>#BOXn" if 'so_name' in payload else "LIVE-ESHIP-<sku_child>"
    print(f"\nEn eShip debe verse order_num = {esperado}")


if __name__ == '__main__':
    main()
