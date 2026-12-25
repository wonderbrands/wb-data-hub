"""Una petición a Odoo se envía UNA sola vez, aunque el servidor corte la conexión sin responder.

xmlrpc.client repite la petición por su cuenta en ese caso: un create podría quedar dos veces en Odoo.
Prueba con un servidor local, sin red ni credenciales, la clase de conexión de cada flujo financiero.

    .venv/Scripts/python.exe test/financial/billing_processes/test_conexion_odoo.py
"""
import ast
import http.client
import http.server
import os
import threading
import time
import unittest
import xmlrpc.client

os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..'))   # rutas cortas: Windows corta en 260
B, C = 'financial/billing_processes/', 'financial/credit_note_refund_processes/'
ARCHIVOS = [B + 'amazon/_amz_common.py', B + 'marketplaces/_mkp_common.py', B + 'walmart/_wm_common.py',
            B + 'mercadolibre/02_loader_ml_billing.py', B + 'mercadolibre/04_loader_ml_payments.py',
            B + 'mercadolibre/07_envio_acordado_ml.py', B + 'odoo/facturacion_automatica_1a1.py',
            C + 'mercadolibre/06_loader_ml_credit_notes.py', C + 'mercadolibre/traslado_diarios_terceros.py']
RECIBIDAS = []
CORTAR = {'si': False}


class Odoo(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        RECIBIDAS.append(self.path)
        if CORTAR['si']:
            self.close_connection = True      # Odoo pudo guardar, pero la respuesta se pierde
            return
        cuerpo = xmlrpc.client.dumps((7,), methodresponse=True).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml')
        self.send_header('Content-Length', str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)
        self.close_connection = CORTAR.get('inactiva', False)   # cierra después de responder, sin avisar

    def log_message(self, *a):
        pass


def clase_de(ruta):
    """La clase de conexión del archivo, sin ejecutar lo demás (los scripts se conectan al importarse)."""
    arbol = ast.parse(open(os.path.join('processes', 'wonderbrands', ruta), encoding='utf-8').read())
    nodo = [n for n in arbol.body if isinstance(n, ast.ClassDef) and n.name in ('TimeoutTransport', 'UnaSolaPeticion')]
    assert len(nodo) == 1, ruta
    ns = {'xmlrpc': xmlrpc, 'time': time, 'tm': time, 'ODOO_TIMEOUT': 5}
    exec(compile(ast.Module(nodo, []), ruta, 'exec'), ns)
    return ns[nodo[0].name]


class Conexion(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Odoo)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        RECIBIDAS.clear()
        CORTAR.update(si=False, inactiva=False)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def proxy(self, ruta):
        base = clase_de(ruta)

        class Local(base):
            def make_connection(self, host):          # la clase real usa HTTPS; el servidor de prueba, HTTP
                if not (self._connection and self._connection[0] == host):
                    self._connection = host, http.client.HTTPConnection(host, timeout=5)
                return self._connection[1]
        tr = Local()
        return tr, xmlrpc.client.ServerProxy(f'https://127.0.0.1:{self.srv.server_port}/xmlrpc/2/object', transport=tr)

    def test_escritura_sin_respuesta_se_envia_una_vez(self):
        for ruta in ARCHIVOS:
            with self.subTest(ruta):
                _, odoo = self.proxy(ruta)
                CORTAR['si'] = False
                self.assertEqual(odoo.create(1), 7)
                RECIBIDAS.clear()
                CORTAR['si'] = True
                with self.assertRaises(OSError):
                    odoo.create(1)
                self.assertEqual(len(RECIBIDAS), 1)
                CORTAR['si'] = False
                self.assertEqual(odoo.create(1), 7)   # la siguiente llamada abre conexión nueva

    def test_conexion_inactiva_se_renueva(self):
        """Tras un rato sin uso el servidor cierra: la siguiente llamada no debe fallar ni repetirse."""
        CORTAR['inactiva'] = True
        for ruta in ARCHIVOS:
            with self.subTest(ruta):
                tr, odoo = self.proxy(ruta)
                odoo.create(1)
                time.sleep(0.05)
                tr.ultimo_uso -= 21
                RECIBIDAS.clear()
                self.assertEqual(odoo.create(1), 7)
                self.assertEqual(len(RECIBIDAS), 1)

    def test_copias_identicas(self):
        for ruta in ARCHIVOS:
            if '/odoo/' in ruta:      # el 1a1 no tiene copia vigente en test/
                continue
            a, b = (open(os.path.join(d, ruta), encoding='utf-8').read() for d in ('processes/wonderbrands', 'test'))
            self.assertEqual(a, b, ruta)


if __name__ == '__main__':
    unittest.main()
