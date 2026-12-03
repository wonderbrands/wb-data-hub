"""Decodifica un .env recuperado de Kestra (SECRET_<NOMBRE>=<base64>).

Quita el prefijo SECRET_ y decodifica cada valor de base64.
El .env original NO se modifica: el resultado se escribe en `.env` junto a este
script (esta en .gitignore), que es el que encuentra load_dotenv() al correr
invoice_creation_1a1_local_V18.py.

Uso (desde esta carpeta):
    ..\\..\\..\\..\\..\\.venv\\Scripts\\python.exe decode_env_kestra.py
    ..\\..\\..\\..\\..\\.venv\\Scripts\\python.exe decode_env_kestra.py ruta\\al\\.env

Nunca imprime valores, solo nombres de variables y conteos.
"""
import base64
import binascii
import os
import sys

PREFIJO = 'SECRET_'
AQUI = os.path.dirname(os.path.abspath(__file__))
SALIDA = os.path.join(AQUI, '.env')


def buscar_env():
    """Sube de carpeta hasta encontrar un .env distinto del de salida."""
    carpeta = AQUI
    while True:
        ruta = os.path.join(carpeta, '.env')
        if os.path.isfile(ruta) and os.path.abspath(ruta) != os.path.abspath(SALIDA):
            return ruta
        padre = os.path.dirname(carpeta)
        if padre == carpeta:
            return None
        carpeta = padre


def decodificar(valor):
    """base64 -> texto. Lanza ValueError si no es base64 valido o no es UTF-8."""
    valor = valor.strip().strip('"').strip("'")
    valor += '=' * (-len(valor) % 4)          # relleno por si Kestra lo quito
    try:
        return base64.b64decode(valor, validate=True).decode('utf-8')
    except (binascii.Error, UnicodeDecodeError) as e:
        raise ValueError(str(e))


def main():
    entrada = sys.argv[1] if len(sys.argv) > 1 else buscar_env()
    if not entrada or not os.path.isfile(entrada):
        sys.exit('No encontre el .env. Pasa la ruta como argumento.')
    if os.path.abspath(entrada) == os.path.abspath(SALIDA):
        sys.exit('La entrada y la salida son el mismo archivo; pasa otra ruta.')

    lineas_salida, decodificadas, copiadas, fallidas = [], [], [], []
    with open(entrada, encoding='utf-8-sig') as f:
        for linea in f:
            texto = linea.strip()
            if not texto or texto.startswith('#') or '=' not in texto:
                continue
            nombre, valor = texto.split('=', 1)
            nombre = nombre.strip()
            if nombre.startswith('export '):
                nombre = nombre[len('export '):].strip()

            if not nombre.startswith(PREFIJO):
                lineas_salida.append(f'{nombre}={valor}')     # sin prefijo: tal cual
                copiadas.append(nombre)
                continue

            nombre_limpio = nombre[len(PREFIJO):]
            try:
                real = decodificar(valor)
            except ValueError:
                fallidas.append(nombre)
                continue
            # Comillas dobles + escapes para que dotenv respete saltos de linea,
            # comillas y '#' dentro del valor.
            escapado = real.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')
            lineas_salida.append(f'{nombre_limpio}="{escapado}"')
            decodificadas.append(nombre_limpio)

    with open(SALIDA, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lineas_salida) + '\n')

    print(f'Entrada : {entrada}')
    print(f'Salida  : {SALIDA}')
    print(f'Decodificadas: {len(decodificadas)} | copiadas sin prefijo: {len(copiadas)} | '
          f'no decodificables (omitidas): {len(fallidas)}')
    if fallidas:
        print('No eran base64 valido (revisar a mano):', ', '.join(fallidas))
    print('Variables decodificadas:', ', '.join(decodificadas))


if __name__ == '__main__':
    main()
