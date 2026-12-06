FROM python:3.11-slim

# Instalar compilador C++ y OpenSSL dev (Debian Bookworm)
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libssl-dev \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . .

# Instalar dependencias de Python requeridas
RUN pip install --no-cache-dir \
    cryptography \
    requests

# Compilar el minero C++
RUN g++ -O3 MineroCPU.cpp -o MineroMD5CPU -lcrypto

ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python3", "worker.py"]
CMD ["101", "http://coordinator:5000"]
