"""
Prueba manual en QA: cotiza UNA vez en /qa_live-rates mandando so_name con el helper
_shared/so_name.py, para confirmar después en eShip que order_num = "<SO> / <SKU>#BOXn".

- SOLO llama a /qa_live-rates (la URL está fija; no hay opción de producción).
- Por defecto NO genera guías. Con --generate llama SOLO a /qa_generate-label (URL fija de QA,
  nunca a producción) para que la guía aparezca en eShip con el order_num heredado de la cotización.
- Credenciales: AUTH_USER / AUTH_PASS del entorno (o de un .env en el directorio actual).
  El script no lee ni modifica ningún archivo de credenciales por su cuenta.

Uso (desde la raíz del repo, con el python del .venv):
  python test/shipping_labels/_shared/qa_live_rates_so_name.py --sku DRESMULTI6-BLA --so SO123456
  python test/shipping_labels/_shared/qa_live_rates_so_name.py --sku DRESMULTI6-BLA          # sin SO
  ... --generate --service "FedEx Nacional Económico"   # además genera la guía en QA (una por caja)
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
API_URL_QA_GENERATE = "https://wonder-site.duckdns.org/qa_generate-label"

# Remitente de la empresa (mismo que usan los scripts de guías); el CP se alinea con --origin-zip.
SHIPPER_DATA = {
    "name": "Equipo Somos Reyes", "company": "SOMOS REYES", "email": "info@somos-reyes.com",
    "phone": "5568309828", "street1": "BENITO JUAREZ 11/B6", "street2": "SAN PEDRO BARRIENTOS",
    "city": "Tlalnepantla de Baz", "state": "MEX", "country": "MX", "zip": "54010",
}


def generate_qa(rates, payload, service_filter, auth, service_code=None):
    """Genera una guía en /qa_generate-label por caja, con el mismo service_code (solo QA)."""
    candidates = [r for r in rates if not service_filter
                  or service_filter.lower() in str(r.get('service_name', '')).lower()]
    if service_code:
        candidates = [r for r in candidates if r.get('service_code') == service_code]
    if not candidates:
        sys.exit(f"Ninguna tarifa coincide con --service {service_filter!r} / --service-code {service_code!r}")
    chosen_code = min(candidates, key=lambda r: r.get('total_price', 0))['service_code']
    to_generate = [r for r in candidates if r.get('service_code') == chosen_code]
    shipper = dict(SHIPPER_DATA, zip=payload["origin"]["zip"])
    print(f"\nGenerando en QA ({API_URL_QA_GENERATE}) con service_code={chosen_code}")
    seen = set()
    for r in to_generate:
        if r.get('package_id') in seen:
            continue
        seen.add(r.get('package_id'))
        body = {
            "service_code": r['service_code'], "rate_id": r['rate_id'],
            "shipper": shipper, "recipient": payload["destination"], "sku": r.get('sku_child'),
            "data_sat": {"bienesTransp": "50161815", "valorMercancia": 100.0},
        }
        resp = requests.post(API_URL_QA_GENERATE, json=body, auth=auth, timeout=60)
        print(f"  sku_child={r.get('sku_child')} -> HTTP {resp.status_code}")
        if resp.status_code != 200:
            print(f"  error: {resp.text[:300]}")
            continue
        data = resp.json()
        print(f"  tracking_number={data.get('tracking_number')} pdf_url={data.get('pdf_url')}")


def main():
    ap = argparse.ArgumentParser(description="Cotiza en /qa_live-rates con so_name (guías solo con --generate).")
    ap.add_argument('--sku', required=True, help="SKU del pedido de prueba")
    ap.add_argument('--so', default=None, help="SO de Odoo, ej. SO123456 (omitir para probar el caso sin SO)")
    ap.add_argument('--qty', type=int, default=1)
    ap.add_argument('--price', type=float, default=500.0)
    ap.add_argument('--origin-zip', required=True)
    ap.add_argument('--dest-zip', required=True)
    ap.add_argument('--dest-state', required=True, help="Estado destino, igual que lo manda el script")
    ap.add_argument('--dest-city', required=True)
    ap.add_argument('--generate', action='store_true',
                    help="Genera la guía en QA (/qa_generate-label) con la tarifa elegida")
    ap.add_argument('--service', default=None,
                    help="Texto del service_name a usar al generar (ej. 'FedEx Nacional Económico'); "
                         "por defecto, el servicio más barato de la cotización")
    ap.add_argument('--service-code', default=None,
                    help="service_code exacto (ver la lista impresa); úsalo para elegir uno de eShip")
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
    for r in rates:
        print(f"  - {r.get('service_code')} | {r.get('service_name')} | sku_child={r.get('sku_child')} "
              f"total_price={r.get('total_price')}")
    if args.generate:
        generate_qa(rates, payload, args.service, auth, args.service_code)

    esperado = f"{payload['so_name']} / <sku_child>#BOXn" if 'so_name' in payload else "LIVE-ESHIP-<sku_child>"
    print(f"\nEn eShip debe verse order_num = {esperado}")


if __name__ == '__main__':
    main()
