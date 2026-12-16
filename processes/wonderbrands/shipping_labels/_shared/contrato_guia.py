"""
"Contrato de guía" (origen de la guía) de la tarifa usada: eShip, Fedex directo,
DHL directo, Paquetexpress.

/live-rates NO devuelve un campo de fuente; se infiere del `service_code` (prefijo
ESHIP_, FEDEX_, DHL_, PAQUETEEXPRESS_) y, de respaldo, del `service_name`.

Destino en Odoo:
  - Siempre: sufijo en el mensaje del chatter ("... // Contrato de guía: X").
  - Cuando exista el campo Char en sale.order: también se escribe ahí. El nombre
    técnico va en la env ODOO_CAMPO_CONTRATO_GUIA (vacía = el campo aún no existe).

Detección del campo (sin bandera obligatoria en Kestra):
  1. Una sola lectura fields_get por corrida confirma que el campo existe y es char.
  2. El write va en try/except: si falla, se degrada a chatter y no se insiste.
  3. CONTRATO_GUIA_MODO=chatter fuerza solo chatter (rollback sin tocar código).

Las escrituras no se reintentan: un error no dice si Odoo hizo commit.
"""
import logging
import os

logger = logging.getLogger(__name__)

# Nombre técnico del campo Char en sale.order. Vacío = aún no existe.
CAMPO_ODOO = os.getenv('ODOO_CAMPO_CONTRATO_GUIA', '').strip()
# auto = campo si existe, si no chatter | chatter = nunca escribe el campo
MODO = os.getenv('CONTRATO_GUIA_MODO', 'auto').strip().lower()

# (prefijo, valor canónico). El primero que coincida gana. Ampliar aquí.
_PREFIJOS = [
    ('ESHIP', 'eShip'),
    ('FEDEX', 'Fedex directo'),
    ('DHL', 'DHL directo'),
    ('PAQUETEEXPRESS', 'Paquetexpress'),
]
SIN_DATO = 'N/D'

_cache_campo = {}


def resolve_contrato_guia(service_code, service_name='') -> str:
    """Valor canónico del contrato de guía, o 'N/D' si no se reconoce."""
    code = str(service_code or '').strip().upper()
    for prefijo, valor in _PREFIJOS:
        if code.startswith(prefijo):
            return valor
    name = str(service_name or '').strip().upper()
    for prefijo, valor in _PREFIJOS:
        if name.startswith(prefijo):
            return valor
    return SIN_DATO


def contrato_de_labels(labels) -> str:
    """Contrato de la orden: una orden usa un solo carrier, se toma la primera guía."""
    if not labels:
        return SIN_DATO
    first = labels[0]
    return resolve_contrato_guia(first.get('service_code'),
                                 first.get('service_level') or first.get('service_name'))


def sufijo_chatter(contrato: str) -> str:
    return f' // Contrato de guía: {contrato}'


def campo_disponible(models, db, uid, password) -> bool:
    """True si el campo existe y es char. fields_get una sola vez por corrida; nunca lanza."""
    if not CAMPO_ODOO or MODO == 'chatter':
        return False
    if CAMPO_ODOO not in _cache_campo:
        try:
            fields = models.execute_kw(db, uid, password, 'sale.order', 'fields_get',
                                       [[CAMPO_ODOO]], {'attributes': ['type']})
            _cache_campo[CAMPO_ODOO] = fields.get(CAMPO_ODOO, {}).get('type') == 'char'
            if not _cache_campo[CAMPO_ODOO]:
                logger.warning(f"Odoo: el campo {CAMPO_ODOO} no existe en sale.order "
                               f"(o no es char). Contrato de guía solo en chatter.")
        except Exception as e:
            logger.warning(f"Odoo: fields_get de {CAMPO_ODOO} falló, solo chatter: {e}")
            _cache_campo[CAMPO_ODOO] = False
    return _cache_campo[CAMPO_ODOO]


def escribir_contrato(models, db, uid, password, so_id, contrato: str) -> bool:
    """Escribe el contrato en el campo si existe. Nunca lanza ni reintenta."""
    if not campo_disponible(models, db, uid, password):
        return False
    try:
        models.execute_kw(db, uid, password, 'sale.order', 'write',
                          [[so_id], {CAMPO_ODOO: contrato}])
        return True
    except Exception as e:
        logger.warning(f"Odoo: no se pudo escribir {CAMPO_ODOO} en la SO {so_id}: {e}")
        _cache_campo[CAMPO_ODOO] = False  # no insistir en el resto de la corrida
        return False
