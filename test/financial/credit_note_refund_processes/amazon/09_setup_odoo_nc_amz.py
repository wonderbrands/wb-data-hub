"""
09_setup_odoo_nc_amz.py
-----------------------
CONFIGURACION DE ODOO PARA LAS NOTAS DE CREDITO DE AMAZON (una sola vez)

Deja en Odoo lo que 07_loader_amz_credit_notes.py necesita y no crea solo.
Ambas cosas las aprobo Finanzas (correo de Jero, 25-nov-2026):

  1. Posicion fiscal "AMZ NC Devolucion (tipo B)", igual a la de MeLi: mapea
     205.06.003 Mercancias facturadas - no enviadas -> 107.06.001 Devoluciones
     en transito. Con ella el costo de la NC tipo B nace en la 107.06.001.
  2. Diario de ventas AMZB "Facturas Amazon Business (CFDI de Amazon)", aparte
     de DEV: Odoo continua la numeracion de un diario desde su ultimo
     documento, asi que un NCAB-56 dentro de DEV haria que la siguiente NC
     regular saliera como NCAB-57. Toma la configuracion del diario INV.

Es idempotente: lo que ya existe no se toca, solo se informa. En produccion
se corre de acuerdo con Finanzas.

VARIABLES
  AMZ_SETUP_APPLY   true = crea lo que falte. Por default solo dice que haria.
  AMZ_NC_FP_TIPO_B  nombre de la posicion fiscal (el mismo que lee 07)
  AMZ_B2B_JOURNAL   codigo del diario de Business (el mismo que lee 07)
"""

import os
import sys
import logging

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s | %(levelname)s | %(message)s',
                    handlers=[logging.StreamHandler(sys.stdout)])
log = logging.getLogger(__name__)

_dir = os.path.dirname(os.path.abspath(__file__))
for _p in (_dir, os.path.normpath(os.path.join(_dir, '..', '..', 'billing_processes', 'amazon'))):
    if os.path.exists(os.path.join(_p, '_amz_common.py')):
        if _p not in sys.path:
            sys.path.append(_p)
        break

from _amz_common import (
    ENTORNO, ACCOUNT_DEV_TRANSITO, ACCOUNT_MERC_NO_ENVIADA,
    validar_entorno, banner, OdooModelProxy, get_account_id,
)

APPLY = os.getenv('AMZ_SETUP_APPLY', 'false').lower().strip() in ('1', 'true', 'si')
POSICION_FISCAL_B = os.getenv('AMZ_NC_FP_TIPO_B', 'AMZ NC Devolución (tipo B)').strip()
DIARIO_B2B = os.getenv('AMZ_B2B_JOURNAL', 'AMZB').strip()
NOMBRE_DIARIO_B2B = 'Facturas Amazon Business (CFDI de Amazon)'
DIARIO_MODELO = 'INV'


def posicion_fiscal(odoo):
    origen = get_account_id(odoo, ACCOUNT_MERC_NO_ENVIADA)
    destino = get_account_id(odoo, ACCOUNT_DEV_TRANSITO)
    fp = odoo.execute_kw('account.fiscal.position', 'search_read',
                         [[('name', '=', POSICION_FISCAL_B)]], {'fields': ['id'], 'limit': 1})
    if fp:
        mapea = odoo.execute_kw('account.fiscal.position.account', 'search_count', [[
            ('position_id', '=', fp[0]['id']), ('account_src_id', '=', origen),
            ('account_dest_id', '=', destino)]])
        if mapea:
            log.info(f"Posicion fiscal '{POSICION_FISCAL_B}' (id {fp[0]['id']}): ya existe y mapea "
                     f"{ACCOUNT_MERC_NO_ENVIADA} -> {ACCOUNT_DEV_TRANSITO}.")
        else:
            log.error(f"Posicion fiscal '{POSICION_FISCAL_B}' (id {fp[0]['id']}) existe pero NO mapea "
                      f"{ACCOUNT_MERC_NO_ENVIADA} -> {ACCOUNT_DEV_TRANSITO}. Corregirla a mano en Odoo.")
        return
    if not APPLY:
        log.info(f"CREARIA la posicion fiscal '{POSICION_FISCAL_B}' "
                 f"({ACCOUNT_MERC_NO_ENVIADA} -> {ACCOUNT_DEV_TRANSITO}).")
        return
    fp_id = odoo.execute_kw('account.fiscal.position', 'create', [{
        'name': POSICION_FISCAL_B,
        'auto_apply': False,
        'account_ids': [(0, 0, {'account_src_id': origen, 'account_dest_id': destino})],
    }])
    log.info(f"Creada la posicion fiscal '{POSICION_FISCAL_B}' (id {fp_id}).")


def diario_business(odoo):
    existe = odoo.execute_kw('account.journal', 'search_read', [[('code', '=', DIARIO_B2B)]],
                             {'fields': ['id', 'name', 'type'], 'limit': 1})
    if existe:
        nivel = log.info if existe[0]['type'] == 'sale' else log.error
        nivel(f"Diario {DIARIO_B2B} (id {existe[0]['id']}, {existe[0]['name']}): ya existe, "
              f"tipo {existe[0]['type']}.")
        return
    modelo = odoo.execute_kw('account.journal', 'search_read',
                             [[('code', '=', DIARIO_MODELO), ('type', '=', 'sale')]],
                             {'fields': ['default_account_id'], 'limit': 1})
    if not modelo:
        raise Exception(f"No existe el diario de ventas {DIARIO_MODELO} para copiar su cuenta.")
    if not APPLY:
        log.info(f"CREARIA el diario de ventas {DIARIO_B2B} '{NOMBRE_DIARIO_B2B}' "
                 f"(cuenta por defecto la de {DIARIO_MODELO}).")
        return
    j_id = odoo.execute_kw('account.journal', 'create', [{
        'name': NOMBRE_DIARIO_B2B,
        'code': DIARIO_B2B,
        'type': 'sale',
        'refund_sequence': True,
        'default_account_id': modelo[0]['default_account_id'][0],
    }])
    log.info(f"Creado el diario {DIARIO_B2B} (id {j_id}).")


def run():
    validar_entorno()
    log.info(f"Entorno {ENTORNO}{'' if APPLY else ' | solo lectura (AMZ_SETUP_APPLY=true para crear)'}")
    odoo = OdooModelProxy()
    posicion_fiscal(odoo)
    diario_business(odoo)


if __name__ == '__main__':
    banner('CONFIGURACION DE ODOO PARA NC -- AMAZON')
    try:
        run()
    except Exception as e:
        log.error(f'Fallo critico en la configuracion: {e}')
        sys.exit(1)
