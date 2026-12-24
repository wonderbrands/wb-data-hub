"""
Pruebas locales (sin red, sin Odoo) del helper _shared/so_name.py y de que cada
script de guías lo use antes de cotizar en /live-rates.

Correr desde la raíz del repo:  python test/shipping_labels/_shared/test_so_name.py -v
"""
import os
import re
import sys
import unittest

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..')
LABELS = os.path.join(REPO, 'processes', 'wonderbrands', 'shipping_labels')
sys.path.insert(0, os.path.join(LABELS, '_shared'))

from so_name import add_so_name, clean_so_name  # noqa: E402


def _payload():
    return {"origin": {"zip": "01000", "country": "MX"}, "destination": {"zip": "02000"},
            "items": [{"sku": "ABC", "quantity": 1}]}


class TestCleanSoName(unittest.TestCase):
    def test_con_valor(self):
        self.assertEqual(clean_so_name("SO123456"), "SO123456")

    def test_strip(self):
        self.assertEqual(clean_so_name("  SO123456 \n"), "SO123456")

    def test_sin_valor(self):
        for v in (None, "", "   ", False, 0, 123, ["SO1"]):
            self.assertIsNone(clean_so_name(v), repr(v))


class TestAddSoName(unittest.TestCase):
    def test_con_so_incluye_so_name(self):
        p = add_so_name(_payload(), " SO123456 ")
        self.assertEqual(p["so_name"], "SO123456")

    def test_sin_so_no_incluye_el_campo(self):
        for v in (None, "", "  "):
            p = add_so_name(_payload(), v)
            self.assertNotIn("so_name", p, repr(v))

    def test_no_toca_el_resto_del_body(self):
        base = _payload()
        p = add_so_name(_payload(), "SO1")
        p.pop("so_name")
        self.assertEqual(p, base)

    def test_devuelve_el_mismo_dict(self):
        p = _payload()
        self.assertIs(add_so_name(p, "SO1"), p)


class TestScriptsUsanElHelper(unittest.TestCase):
    """Cada script de guías debe armar su body con add_so_name(..., so_name) antes de cotizar."""
    SCRIPTS = {
        'amazon': os.path.join(LABELS, 'amazon', '_01_amz_selfship_labels.py'),
        'coppel_flex': os.path.join(LABELS, 'coppel', '_02_coppel_labels_flex.py'),
        'tiktok_bulky': os.path.join(LABELS, 'tiktok', 'tiktok_bulky_fulfillment.py'),
    }

    def test_importan_y_llaman_antes_de_cotizar(self):
        for name, path in self.SCRIPTS.items():
            with open(path, encoding='utf-8') as f:
                src = f.read()
            self.assertIn('from so_name import add_so_name', src, name)
            m = re.search(r'add_so_name\((\w+),\s*so_name\)', src)
            self.assertIsNotNone(m, name)
            call_pos = m.start()
            quote_pos = src.index(f'get_best_rates_per_box({m.group(1)})', call_pos)
            self.assertLess(call_pos, quote_pos, name)


if __name__ == '__main__':
    unittest.main()
