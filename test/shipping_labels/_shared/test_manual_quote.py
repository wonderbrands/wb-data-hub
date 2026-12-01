"""
Pruebas de manual_quote.py con tarifas SIMULADAS (no llama a /live-rates ni a Google).

Uso:  python test_manual_quote.py
"""
import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import manual_quote as mq


def rate(box, code, name, cents, source=None):
    r = {'package_id': box, 'service_code': code, 'service_name': name, 'total_price': cents}
    if source:
        r['source'] = source
    return r


class FakeSheet:
    """Hoja mínima para probar ensure_quote_header sin Google."""
    title = 'Fake'

    def __init__(self, header, col_count=20):
        self.header, self.col_count, self.updates = list(header), col_count, []

    def row_values(self, n):
        return list(self.header)

    def update_cell(self, row, col, value):
        self.updates.append((row, col, value))

    def add_cols(self, n):
        self.col_count += n


def main():
    # 1) Una caja: ordena por costo y corta en 3
    rates = [
        rate('P1', 'a', 'FedEx - Express', 30000, 'eship'),
        rate('P1', 'b', 'Estafeta - Terrestre', 21550),
        rate('P1', 'c', 'DHL - Estandar', 25000, 'directo'),
        rate('P1', 'd', 'PaqueteExpress - Eco', 41000),
    ]
    options, reason = mq.rank_options(rates, 3)
    assert reason is None and [o['service'] for o in options] == ['Terrestre', 'Estandar', 'Express'], options
    assert options[0]['source'] == 'directo' and options[1]['source'] == 'directo'   # sin campo: se infiere
    assert options[2]['source'] == 'eship'                                            # el campo explícito gana
    assert abs(options[0]['cost'] - 215.50) < 1e-9

    # 1b) Respuesta REAL de /live-rates (1 caja, 36 kg, CP 54010 -> 44100), sin campo `source`
    # y con service_code repetidos (ESHIP_N/N con dos precios; el más barato debe ganar).
    real = [rate('P', c, n, p) for c, n, p in [
        ('PAQUETEEXPRESS_ST', 'PAQUETEEXPRESS - Standard - (2 DÍAS HÁBILES)', 132374),
        ('FEDEX_DIRECTO_FEDEX_2_DAY_FREIGHT', 'FEDEX - FedEx Embarques Pesados Económica - (2 DÍAS HÁBILES)', 283951),
        ('DHL_5', 'DHL - GROUND SELECT - (2 DÍAS HÁBILES)', 361803),
        ('ESHIP_G/G', 'DHL - ECONOMY SELECT DOMESTIC - DÍA SIGUIENTE', 364999),
        ('ESHIP_N/N', 'DHL - EXPRESS DOMESTIC - DÍA SIGUIENTE', 433692),   # más caro, listado primero
        ('ESHIP_N/N', 'DHL - EXPRESS DOMESTIC - DÍA SIGUIENTE', 373114),
        ('DHL_N', 'DHL - EXPRESS DOMESTIC - DÍA SIGUIENTE', 764066),
    ]]
    options, reason = mq.rank_options(real, 10)
    assert reason is None and len(options) == 6      # ESHIP_N/N colapsa en una sola opción
    assert [o['cost'] for o in options] == [1323.74, 2839.51, 3618.03, 3649.99, 3731.14, 7640.66]
    assert [o['source'] for o in options] == ['directo', 'directo', 'directo', 'eship', 'eship', 'directo']
    assert options[0]['carrier'] == 'PAQUETEEXPRESS' and options[0]['service'] == 'Standard - (2 DÍAS HÁBILES)'
    cell = mq.format_quote_cell(options[:3])
    assert cell.splitlines()[0] == '1) PAQUETEEXPRESS | directo | Standard - (2 DÍAS HÁBILES) | $1323.74 c/IVA', cell

    # 2) Dos cajas: solo cuentan servicios que cubren AMBAS, el costo se suma
    rates = [
        rate('P1', 'a', 'FedEx - Express', 10000), rate('P2', 'a', 'FedEx - Express', 12000),
        rate('P1', 'b', 'DHL - Std', 5000),  # DHL no cubre P2
    ]
    options, reason = mq.rank_options(rates, 3)
    assert reason is None and len(options) == 1 and options[0]['boxes'] == 2
    assert abs(options[0]['cost'] - 220.0) < 1e-9

    # 3) Sin cobertura / sin servicio común / basura
    assert mq.rank_options([], 3) == ([], mq.REASON_NO_COVERAGE)
    assert mq.rank_options(None, 3) == ([], mq.REASON_NO_COVERAGE)
    assert mq.rank_options(['x'], 3) == ([], mq.REASON_NO_COVERAGE)
    assert mq.rank_options([rate('P1', 'a', 'A - x', 100), rate('P2', 'b', 'B - y', 100)], 3) == (
        [], mq.REASON_NO_COMMON_SERVICE)

    # 4) Factor de IVA
    options, _ = mq.rank_options([rate('P1', 'a', 'A - x', 10000)], 3, factor=1.16)
    assert abs(options[0]['cost'] - 116.0) < 1e-9

    # 5) Texto de la celda
    cell = mq.format_quote_cell(*mq.rank_options(rates, 3))
    lines = cell.splitlines()
    assert lines[0].startswith('1) FedEx | directo | Express | $220.00 c/IVA (2 cajas)'), lines
    assert lines[-1].startswith('Cotizado: ')
    no_quote = mq.no_quote_cell(mq.REASON_NO_COVERAGE)
    assert no_quote.startswith('SIN_COTIZACION: SIN_COBERTURA') and 'Cotizado:' in no_quote

    # 6) Reutilización por vigencia (los fallos de red/inesperados nunca se reutilizan)
    assert mq.is_reusable(cell, ttl=12)
    assert not mq.is_reusable(cell, ttl=0)
    assert not mq.is_reusable('', ttl=12) and not mq.is_reusable('sin hora', ttl=12)
    assert mq.is_reusable(no_quote, ttl=12)
    assert not mq.is_reusable(mq.no_quote_cell(mq.REASON_CONNECTION), ttl=12)
    assert not mq.is_reusable(mq.no_quote_cell(mq.REASON_UNEXPECTED), ttl=12)
    old = (mq._now_cdmx() - timedelta(hours=13)).strftime(mq._TS_FORMAT)
    assert not mq.is_reusable(f"1) A | B | C | $1.00 c/IVA\nCotizado: {old}", ttl=12)

    # 7) Relleno de la fila: no pisa columnas ni datos
    assert mq.pad_row_to_column(['a', 'b'], 5, 'Q') == ['a', 'b', '', '', 'Q']
    assert mq.pad_row_to_column(['a', 'b'], 3, 'Q') == ['a', 'b', 'Q']
    assert mq.pad_row_to_column(['a', 'b', 'c'], 3, 'Q') is None

    # 8) Encabezado: se crea al final / en la posición esperada / respeta mínimo / no pisa
    s = FakeSheet(['Fecha_Log', 'Fecha', 'Orden'])
    assert mq.ensure_quote_header(s) == 4 and s.updates == [(1, 4, 'Cotizaciones_CS')]
    s = FakeSheet(['a'] * 8)                      # Costo_guia_excesivo sin 'Estado': mínimo col 10
    assert mq.ensure_quote_header(s, min_col=10) == 10
    s = FakeSheet(['a'] * 13)
    assert mq.ensure_quote_header(s, expected_col=14) == 14
    s = FakeSheet(['a'] * 13 + ['Cotizaciones_CS'])  # ya existe en su lugar
    assert mq.ensure_quote_header(s, expected_col=14) == 14 and s.updates == []
    s = FakeSheet(['Cotizaciones_CS'] + ['a'] * 5)   # existe en otra posición
    assert mq.ensure_quote_header(s, expected_col=14) is None and s.updates == []
    s = FakeSheet(['a'] * 14)                        # columna esperada ocupada
    assert mq.ensure_quote_header(s, expected_col=14) is None and s.updates == []
    s = FakeSheet(['a'] * 13, col_count=13)          # hay que agregar columna
    assert mq.ensure_quote_header(s, expected_col=14) == 14 and s.col_count == 14

    print("OK: manual_quote (tarifas simuladas)")


if __name__ == '__main__':
    main()
