import os
import sys
import json
import time
import urllib.request
import urllib.error
import urllib.parse
import MySQLdb

try:
    from dotenv import load_dotenv
    load_dotenv()  # solo para correr en local con el .env del repo; en Kestra las variables las pone el flujo
except ImportError:
    pass

# Sube a Shopify los links y precios de somos_reyes.sku_links_marketplace como metafields NUEVOS de la VARIANTE
# de UNA tienda (la que indiquen SHOP_URL y su Client ID/Secret; el flujo lo corre una vez por tienda: somosreyes,
# Rumbo, ColorDreams, Kingshouse). Cada variante se empata con la tabla leyendo los SKUs de la propia tienda por API; los
# SKUs de la tabla que esa tienda no tiene se omiten, y si un SKU está en varias variantes todas lo reciben.
# El empate es por FAMILIA de SKU, no por SKU literal: Catálogo publica el mismo producto con sufijos por
# marketplace (CLASSH1, CLASSH1-DPT...; lista en SUFIJOS). Familia = SKU base + sus SKUs con sufijo. La variante de
# Shopify recibe los links de TODA su familia, sea cual sea el SKU que use Shopify. Por marketplace se concatenan
# las publicaciones de los miembros (base primero, luego por SKU), sin repetir URL, conservando la alineación
# link/precio/tachado.
# (namespace marketplace_links, lectura pública en Storefront API). Por cada marketplace (meli, amazon,
# walmart, coppel, tiktok) son 3 metafields, todos listas con el mismo orden: la posición N de las tres
# es la misma publicación.
#   <mkp>                    list.url              links de las publicaciones activas
#   precio_<mkp>             list.number_decimal   precio de venta de cada publicación
#   precio_tachado_<mkp>     list.number_decimal   precio antes del descuento (igual al precio si no hay descuento)
# Solo toca ese namespace: no modifica ningún dato existente de productos.
# Compara contra lo que Shopify ya tiene y solo escribe la diferencia: reejecutar no cambia nada.
# NUNCA borra por defecto: un metafield que deja de aplicar queda como "obsoleto" y solo se reporta.
#
# Variables: DB_HOST, DB_USER, DB_PASSWORD, SHOP_URL, CLIENT_ID_SHOPIFY, CLIENT_SECRET_SHOPIFY (de la tienda),
#            SHOPIFY_API_VERSION (opcional). El token de Shopify se pide en cada corrida (dura 24 h).
#   DRY_RUN=1            solo lee e imprime el plan, no escribe nada en Shopify
#   ONLY_SKUS=A,B,C      limita la corrida a esos SKUs (para la primera prueba real)
#   ALLOW_DELETE=1       además borra los metafields obsoletos (con freno si son más del 30 %)

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
SHOP_URL = os.getenv("SHOP_URL")
CLIENT_ID = os.getenv("CLIENT_ID_SHOPIFY")
CLIENT_SECRET = os.getenv("CLIENT_SECRET_SHOPIFY")
API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2026-10")
TOKEN = None  # se llena en obtener_token()
DRY_RUN = os.getenv("DRY_RUN") == "1"
ONLY_SKUS = [s.strip() for s in os.getenv("ONLY_SKUS", "").split(",") if s.strip()]
ALLOW_DELETE = os.getenv("ALLOW_DELETE") == "1"

NAMESPACE = "marketplace_links"
MARKETPLACES = {"meli": "MercadoLibre", "amazon": "Amazon", "walmart": "Walmart", "coppel": "Coppel", "tiktok": "TikTok"}
# key del metafield: (columna de la tabla, tipo de Shopify, nombre visible en Shopify)
CAMPOS = {}
for _mkp, _nombre in MARKETPLACES.items():
    CAMPOS[_mkp] = (f"link_{_mkp}", "list.url", f"Link {_nombre}")
    CAMPOS[f"precio_{_mkp}"] = (f"precio_{_mkp}", "list.number_decimal", f"Precio {_nombre}")
    CAMPOS[f"precio_tachado_{_mkp}"] = (f"precio_tachado_{_mkp}", "list.number_decimal", f"Precio tachado {_nombre}")
# Sufijos de Catálogo que marcan un duplicado del mismo producto (tabla de Catálogo, dic-2026). Se quitan SOLO si
# van tras el último '-' y es un sufijo exacto de esta lista: -BLA, -MAD, -INTEX, -2... son variantes reales.
# Se incluyen también los que no se conservan en 2027 (existen hoy). DPM, DP, CAT, CATEGORY, SMR2 y FBM aún no
# aparecen en la tabla, pero ya quedan cubiertos.
SUFIJOS = {"CAT", "CATEGORY", "DP", "DPM", "SMR", "SMR1", "SMR2", "DPT", "DPT1", "AMZ", "DPA", "FBM", "PRM"}
LOTE = 25             # tope de metafields por llamada de metafieldsSet / metafieldsDelete
PAGINA = 50             # variantes por página al leer: con 15 metafields por variante, 100 pasaría el tope de costo (1000)
MAX_BORRADO_PCT = 30    # si el plan borra más de este % de lo que hay en Shopify, se aborta


def obtener_token():
    # App del Dev Dashboard: el token se pide con Client ID y Secret (client credentials) y dura 24 h.
    global TOKEN
    cuerpo = urllib.parse.urlencode({"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
                                     "grant_type": "client_credentials"}).encode()
    req = urllib.request.Request(f"https://{SHOP_URL}/admin/oauth/access_token", data=cuerpo,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            TOKEN = json.loads(r.read())["access_token"]
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR pidiendo el token de Shopify (HTTP {e.code}): revisa que la app esté instalada "
                 "en la tienda y que Client ID y Secret sean los de esa app.")


def gql(query, variables=None):
    # Se reintenta por throttle, 429 y 5xx. Es seguro también en escrituras: metafieldsSet fija un valor,
    # repetirlo deja lo mismo.
    url = f"https://{SHOP_URL}/admin/api/{API_VERSION}/graphql.json"
    cuerpo = json.dumps({"query": query, "variables": variables or {}}).encode()
    headers = {"X-Shopify-Access-Token": TOKEN, "Content-Type": "application/json"}
    for intento in range(1, 5):
        try:
            req = urllib.request.Request(url, data=cuerpo, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as r:
                resp = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and intento < 4:
                time.sleep(2 * intento)
                continue
            raise RuntimeError(f"Shopify HTTP {e.code}: {e.read().decode()[:300]}")
        except (urllib.error.URLError, TimeoutError):
            if intento < 4:
                time.sleep(2 * intento)
                continue
            raise
        if resp.get("errors"):
            if "THROTTLED" in json.dumps(resp["errors"]) and intento < 4:
                time.sleep(2 * intento)
                continue
            raise RuntimeError(f"Shopify GraphQL: {json.dumps(resp['errors'])[:300]}")
        cubeta = resp.get("extensions", {}).get("cost", {}).get("throttleStatus", {})
        if cubeta and cubeta["currentlyAvailable"] < 200:
            time.sleep(1)
        return resp["data"]


def validar_permiso():
    data = gql("{ currentAppInstallation { accessScopes { handle } } }")
    scopes = [s["handle"] for s in data["currentAppInstallation"]["accessScopes"]]
    if "write_products" in scopes:
        return
    msg = "El token no tiene el permiso write_products (hace falta para crear y escribir metafields)."
    if DRY_RUN:
        print("AVISO:", msg)
    else:
        sys.exit("ERROR: " + msg)


def crear_definiciones():
    # Sin definición el metafield no se puede leer desde la Storefront API. Si ya existe (TAKEN) no pasa nada.
    q = """mutation($d: MetafieldDefinitionInput!) {
      metafieldDefinitionCreate(definition: $d) {
        createdDefinition { id }
        userErrors { code message }
      }
    }"""
    for key, (_, tipo, nombre) in CAMPOS.items():
        d = {"name": nombre, "namespace": NAMESPACE, "key": key, "type": tipo,
             "ownerType": "PRODUCTVARIANT", "access": {"storefront": "PUBLIC_READ"}}
        res = gql(q, {"d": d})["metafieldDefinitionCreate"]
        errores = [e for e in res["userErrors"] if e["code"] != "TAKEN"]
        if errores:
            sys.exit(f"ERROR creando la definición {NAMESPACE}.{key}: {errores}")
        print(f"definición {NAMESPACE}.{key}:", "creada" if res["createdDefinition"] else "ya existía")


def leer_tabla():
    db = MySQLdb.connect(host=DB_HOST, user=DB_USER, password=DB_PASSWORD,
                         database="somos_reyes", charset="utf8mb4")
    cursor = db.cursor()
    columnas = ", ".join("l." + col for col, _, _ in CAMPOS.values())
    cursor.execute(f"SELECT l.sku, {columnas} FROM somos_reyes.sku_links_marketplace l")
    filas = cursor.fetchall()
    db.close()
    return filas


def partir(celda):
    return [x.strip() for x in celda.split("|")] if celda else []


def normalizar(tipo, valores):
    # Shopify devuelve los decimales a su manera ("749.0"): se comparan siempre con dos decimales.
    if tipo == "list.number_decimal":
        return [f"{float(v):.2f}" for v in valores]
    return list(valores)


def sku_base(sku):
    # CLASSH1-DPT -> CLASSH1. Solo quita UN sufijo de la lista SUFIJOS y solo si queda algo antes del '-'.
    sku = sku.strip()
    cabeza, guion, cola = sku.rpartition("-")
    if guion and cabeza and cola.upper() in SUFIJOS:
        return cabeza
    return sku


def publicaciones(sku, mkp, valor, urls_invalidas, desalineados):
    # Publicaciones [(link, precio, tachado)] de UN SKU de la tabla en un marketplace. Los links, precios y precios
    # tachados van en el mismo orden (lo fija la tabla con un ORDER BY común): la posición N es la misma publicación.
    # Si las tres listas no cuadran, ese marketplace se omite para ese SKU y se reporta.
    links = partir(valor[mkp])
    precios = partir(valor[f"precio_{mkp}"])
    tachados = partir(valor[f"precio_tachado_{mkp}"])
    if not links:
        return []
    try:
        if not (len(links) == len(precios) == len(tachados)):
            raise ValueError("listas de distinto largo")
        precios = [float(p) for p in precios]
        if any(p <= 0 for p in precios):
            raise ValueError("precio <= 0")
        # sin precio tachado o menor al precio: se usa el precio (no hay descuento que mostrar)
        tachados = [max(float(t), p) if t else p for t, p in zip(tachados, precios)]
    except ValueError as e:
        desalineados.append((sku, mkp, str(e)))
        return []
    urls_invalidas += [(sku, mkp, u) for u in links if not u.startswith(("http://", "https://"))]
    return [(u, p, t) for u, p, t in zip(links, precios, tachados) if u.startswith(("http://", "https://"))]


def armar_deseado(filas, variantes_por_sku):
    # {variante_gid: {key: [valores]}}. Se agrupa la tabla por familia (SKU base) y cada variante de Shopify recibe
    # lo de toda su familia. Devuelve además familias con más de un SKU en la tabla y los casos en que dos miembros
    # aportan al mismo marketplace (para revisar que sean publicaciones distintas y no un duplicado).
    familias = {}
    for fila in filas:
        familias.setdefault(sku_base(fila[0]), []).append(fila)

    deseado, urls_invalidas, desalineados, solapes = {}, [], [], []
    bases_con_variante = set()
    for sku_shopify, variantes in variantes_por_sku.items():
        base = sku_base(sku_shopify)
        miembros = familias.get(base)
        if not miembros:
            continue
        if ONLY_SKUS and sku_shopify not in ONLY_SKUS:
            continue
        bases_con_variante.add(base)
        por_key = {}
        for mkp in MARKETPLACES:
            vistas, aportan = {}, []
            # base primero, luego por SKU: el orden es estable entre corridas (no reescribe sin motivo)
            for sku, *celdas in sorted(miembros, key=lambda f: (f[0].strip() != base, f[0])):
                pubs = publicaciones(sku, mkp, dict(zip(CAMPOS, celdas)), urls_invalidas, desalineados)
                nuevas = [p for p in pubs if p[0] not in vistas]
                for p in nuevas:
                    vistas[p[0]] = p
                if nuevas:
                    aportan.append(sku)
            if len(aportan) > 1:
                solapes.append((base, mkp, aportan))
            if vistas:
                por_key[mkp] = list(vistas)
                por_key[f"precio_{mkp}"] = normalizar("list.number_decimal", [p[1] for p in vistas.values()])
                por_key[f"precio_tachado_{mkp}"] = normalizar("list.number_decimal", [p[2] for p in vistas.values()])
        for gid in variantes:
            deseado[gid] = por_key
    solapes = sorted({(b, m, tuple(a)) for b, m, a in solapes})  # una familia puede tener varias variantes en Shopify
    # SKUs de la tabla cuya familia esta tienda no tiene (son de otra tienda)
    sin_variante = [f[0] for base, fs in familias.items() if base not in bases_con_variante for f in fs]
    familias_fusionadas = {b: [f[0] for f in fs] for b, fs in familias.items() if len(fs) > 1 and b in bases_con_variante}
    return deseado, sin_variante, urls_invalidas, desalineados, familias_fusionadas, solapes


def leer_shopify():
    # Devuelve ({sku: [variantes con ese SKU]} de toda la tienda, {variante_gid: {key: [valores]}} de lo que ya tienen).
    campos = " ".join(f'{k}: metafield(namespace: "{NAMESPACE}", key: "{k}") {{ value }}' for k in CAMPOS)
    q = """query($after: String) {
      productVariants(first: """ + str(PAGINA) + """, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { id sku """ + campos + """ }
      }
    }"""
    por_sku, actual, after = {}, {}, None
    while True:
        pagina = gql(q, {"after": after})["productVariants"]
        for v in pagina["nodes"]:
            if v["sku"] and v["sku"].strip():
                por_sku.setdefault(v["sku"].strip(), []).append(v["id"])
            for key, (_, tipo, _) in CAMPOS.items():
                if v.get(key):
                    actual.setdefault(v["id"], {})[key] = normalizar(tipo, json.loads(v[key]["value"]))
        if not pagina["pageInfo"]["hasNextPage"]:
            return por_sku, actual
        after = pagina["pageInfo"]["endCursor"]


def mutar(query, campo, lote):
    return gql(query, {"m": lote})[campo]["userErrors"]


def aplicar(query, campo, items):
    # Si un lote trae error se reintenta uno por uno para aislar al malo (el lote puede ser atómico).
    errores = []
    for i in range(0, len(items), LOTE):
        lote = items[i:i + LOTE]
        if not mutar(query, campo, lote):
            continue
        for item in lote:
            errs = mutar(query, campo, [item])
            if errs:
                errores.append((item["ownerId"], item["key"], errs[0]["message"]))
    return errores


Q_SET = """mutation($m: [MetafieldsSetInput!]!) {
  metafieldsSet(metafields: $m) { userErrors { field message } }
}"""
Q_DEL = """mutation($m: [MetafieldIdentifierInput!]!) {
  metafieldsDelete(metafields: $m) { userErrors { field message } }
}"""


def main():
    faltan = [n for n in ("DB_HOST", "DB_USER", "DB_PASSWORD", "SHOP_URL", "CLIENT_ID_SHOPIFY", "CLIENT_SECRET_SHOPIFY") if not os.getenv(n)]
    if faltan:
        sys.exit("ERROR: faltan variables de entorno: " + ", ".join(faltan))
    print(f"Shopify {SHOP_URL} | API {API_VERSION} | DRY_RUN={DRY_RUN} | ONLY_SKUS={ONLY_SKUS or 'todos'}")
    obtener_token()

    filas = leer_tabla()
    if not filas:
        sys.exit("ERROR: sku_links_marketplace está vacía; no se toca Shopify.")

    validar_permiso()
    variantes_por_sku, actual = leer_shopify()
    deseado, sin_variante, urls_invalidas, desalineados, fusionadas, solapes = armar_deseado(filas, variantes_por_sku)

    gids = set(deseado) if ONLY_SKUS else set(deseado) | set(actual)
    a_escribir, obsoletos, sin_cambio = [], [], 0
    for gid in gids:
        quiere, tiene = deseado.get(gid, {}), actual.get(gid, {})
        for key, (_, tipo, _) in CAMPOS.items():
            if key in quiere:
                if tiene.get(key) == quiere[key]:
                    sin_cambio += 1
                else:
                    a_escribir.append({"ownerId": gid, "namespace": NAMESPACE, "key": key,
                                       "type": tipo, "value": json.dumps(quiere[key])})
            elif key in tiene:
                obsoletos.append({"ownerId": gid, "namespace": NAMESPACE, "key": key})

    total_en_shopify = sum(len(v) for v in actual.values())
    print(f"Tabla: {len(filas)} SKUs | SKUs de la tienda: {len(variantes_por_sku)} | "
          f"variantes con datos: {len(deseado)} | metafields hoy en Shopify: {total_en_shopify}")
    print(f"Plan: escribir {len(a_escribir)} | sin cambio {sin_cambio} | "
          f"obsoletos {len(obsoletos)} ({'se borran' if ALLOW_DELETE else 'no se tocan'})")
    print(f"Omitidos: {len(sin_variante)} SKUs de la tabla que esta tienda no tiene")
    print(f"Familias de SKU fusionadas (base + sufijos): {len(fusionadas)}, ej. {list(fusionadas.items())[:3]}")
    if solapes:
        print(f"AVISO: {len(solapes)} familia/marketplace donde dos SKUs aportan publicaciones (revisar que no sean "
              f"duplicados), ej. {solapes[:3]}")
    if urls_invalidas:
        print(f"URLs descartadas por no ser http(s): {len(urls_invalidas)}, ej. {urls_invalidas[:3]}")
    if desalineados:
        print(f"AVISO: {len(desalineados)} SKU/marketplace omitidos por links y precios que no cuadran, ej. {desalineados[:3]}")

    if ALLOW_DELETE and len(obsoletos) > 20 and len(obsoletos) * 100 > total_en_shopify * MAX_BORRADO_PCT:
        sys.exit(f"ERROR: el plan borra {len(obsoletos)} de {total_en_shopify} metafields (> {MAX_BORRADO_PCT}%). "
                 "Revisa la tabla de origen antes de borrar.")

    if DRY_RUN:
        for m in a_escribir[:5]:
            print("  escribiría:", m["ownerId"], m["key"], m["value"][:100])
        for m in obsoletos[:5]:
            print("  obsoleto:", m["ownerId"], m["key"])
        print("DRY_RUN: no se escribió nada.")
        return

    crear_definiciones()
    errores = aplicar(Q_SET, "metafieldsSet", a_escribir)
    borrados = 0
    if ALLOW_DELETE:
        errores += aplicar(Q_DEL, "metafieldsDelete", obsoletos)
        borrados = len(obsoletos)
    print(f"Resultado: {len(a_escribir)} enviados, {borrados} borrados, {len(errores)} con error")
    for e in errores[:20]:
        print("  ERROR:", e)
    if errores:
        sys.exit(1)


if __name__ == "__main__":
    main()
