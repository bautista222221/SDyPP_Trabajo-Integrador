FROM nvidia/cuda:12.0.0-devel-ubuntu22.04

# Instalar dependencias del sistema
RUN apt-get update && apt-get install -y \
    build-essential \
    ca-certificates \
    python3 \
    python3-pip \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY MineroMD5.cu .
COPY json.hpp .
COPY workerGPU.py .
COPY Usuario.py .

# Instalar dependencias de Python necesarias
RUN pip3 install --no-cache-dir \
    cryptography \
    requests

# Compilar el ejecutable CUDA (sm_75 + PTX para GPUs más recientes)
RUN nvcc -O3 -o MineroMD5 MineroMD5.cu \
    -I/usr/local/cuda/include -L/usr/local/cuda/lib64 -lcudart \
    -gencode arch=compute_75,code=sm_75 \
    -gencode arch=compute_75,code=compute_75

ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python3", "workerGPU.py"]
CMD ["201", "http://coordinator:5000"]
