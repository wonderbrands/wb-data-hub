FROM python:3.12-slim

# Configuraciones para evitar basura en los logs y definir la zona horaria
ENV PYTHONUNBUFFERED=1
ENV TZ=America/Mexico_City

# Dependencias del sistema operativo necesarias para compilar MySQL
RUN apt-get update && apt-get install -y \
    pkg-config \
    default-libmysqlclient-dev \
    build-essential \
    python3-dev \
    git \
    && rm -rf /var/lib/apt/lists/*

# Librerias Python
RUN pip install --no-cache-dir \
    mysql-connector-python==9.4.0 \
    mysqlclient==2.2.8 \
    pymysql \
    requests \
    python-dotenv \
    python-dateutil \
    tzdata \
    pandas \
    gspread \
    google-auth \
    PyPDF2 \
    cryptography==46.0.7 \
    openpyxl==3.1.5
# cryptography: firma con la e.firma (FIEL) las peticiones al web service de
# descarga masiva del SAT (test/.../walmart/_sat_descarga.py).
# openpyxl: Excel del control mensual de CFDI (processes/.../odoo/control_cfdi_mensual.py).