import base64
import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

import ntplib
import pika
import redis
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from flask import Flask, jsonify, request

app = Flask(__name__)

RABBITMQ_HOST = os.getenv("RABBITMQ_HOST", "rabbitmq")
RABBITMQ_PORT = int(os.getenv("RABBITMQ_PORT", "5672"))
RABBITMQ_USER = os.getenv("RABBITMQ_USER")
RABBITMQ_PASS = os.getenv("RABBITMQ_PASS")

REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logging.getLogger("pika").setLevel(logging.WARNING)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

logging.info("[INIT] Conectando a Redis en %s:%s...", REDIS_HOST, REDIS_PORT)
redis_client = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)

# Locks para sincronizar acceso a estado compartido y caché NTP entre hilos
estado_lock = threading.RLock()
ntp_lock = threading.Lock()

tarea_mineria_actual_global = None     # Almacena el bloque que se está minando actualmente
tarea_consumida_de_cola = False        # Indica si la tarea actual ya fue consumida de RabbitMQ
primer_bloque_encontrado_global = None # Primer resultado válido de la ronda
total_workers_en_ronda = 0
soluciones_exitosas_en_ronda = 0

hora_ntp_cache = None
momento_local_cache = None
duracion_cache_segundos = 60

CICLO_TOTAL = None

CONFIG = {
    "curva": "SECP256K1",                           # Curva elíptica utilizada para las firmas
    "alg": "md5",                                   # Algoritmo de hash utilizado
    "coins": 21000000,                              # Cantidad total de monedas en la blockchain
    "dificultad_inicial": "00",                     # Dificultad inicial de la minería
    "tiempo_ronda_seg": 45,                         # Ventana para obtener tareas de minería
    "tiempo_resultados_seg": 15,                    # Ventana para recibir resultados de minería
    "tiempo_espera_seg": 5,                         # Tiempo de espera entre rondas
    "max_intentos_mineria": 10,                     # Máximo de reintentos si no se obtiene resultado
    "premio_minado": 500,                           # Recompensa por minar un bloque
    "ntp_server": "ar.pool.ntp.org"                 # Servidor NTP utilizado para sincronizar la hora
}

configuracion_blockchain = {}


def obtener_conexion_rabbitmq():
    """Crea una conexión a RabbitMQ usando credenciales si están configuradas."""
    if RABBITMQ_USER and RABBITMQ_PASS:
        credentials = pika.PlainCredentials(RABBITMQ_USER, RABBITMQ_PASS)
        params = pika.ConnectionParameters(
            host=RABBITMQ_HOST,
            port=RABBITMQ_PORT,
            credentials=credentials
        )
    else:
        params = pika.ConnectionParameters(host=RABBITMQ_HOST, port=RABBITMQ_PORT)
    return pika.BlockingConnection(params)


def purgar_cola_mineria():
    """Limpia mensajes residuales de la cola mining_tasks en RabbitMQ."""
    connection = None
    try:
        connection = obtener_conexion_rabbitmq()
        channel = connection.channel()
        channel.queue_declare(queue='mining_tasks', durable=True)
        channel.queue_purge(queue='mining_tasks')
    except Exception as e:
        logging.warning("[⚠️] No se pudo purgar la cola mining_tasks: %s", e)
    finally:
        if connection and connection.is_open:
            connection.close()


def obtener_hora_ntp():
    global hora_ntp_cache, momento_local_cache
    with ntp_lock:
        ahora_local = time.time()

        if hora_ntp_cache is not None and momento_local_cache is not None:
            diferencia = ahora_local - momento_local_cache
            if diferencia < duracion_cache_segundos:
                return hora_ntp_cache + timedelta(seconds=diferencia)

        ntp_server = CONFIG.get("ntp_server")
        if not ntp_server:
            logging.warning("[NTP] No se configuró un servidor NTP. Usando hora local.")
            hora_ntp_cache = datetime.now()
            momento_local_cache = ahora_local
            return hora_ntp_cache

        try:
            client = ntplib.NTPClient()
            response = client.request(ntp_server, version=3, timeout=2)
            hora_ntp_cache = datetime.fromtimestamp(response.tx_time)
            momento_local_cache = ahora_local
            logging.info("[NTP] Hora sincronizada con %s", ntp_server)
            return hora_ntp_cache
        except Exception as e:
            logging.warning("[NTP] Error al obtener hora NTP (%s). Usando hora local.", e)
            hora_ntp_cache = datetime.now()
            momento_local_cache = ahora_local
            return hora_ntp_cache


def calcular_estado_y_ciclo(ahora_ts=None):
    """Calcula el estado actual del ciclo y los segundos restantes hasta la próxima fase."""
    if ahora_ts is None:
        ahora_ts = obtener_hora_ntp().timestamp()

    tiempo_genesis_str = CONFIG.get("time")
    if not tiempo_genesis_str:
        tiempo_genesis_str = obtener_hora_ntp().strftime("%Y-%m-%d %H:%M:%S")
        CONFIG["time"] = tiempo_genesis_str

    tiempo_genesis = datetime.strptime(tiempo_genesis_str, "%Y-%m-%d %H:%M:%S").timestamp()
    ciclo_total = CICLO_TOTAL or (
        CONFIG["tiempo_ronda_seg"] + CONFIG["tiempo_resultados_seg"] + CONFIG["tiempo_espera_seg"]
    )

    desde_genesis = max(0.0, ahora_ts - tiempo_genesis)
    en_ciclo = desde_genesis % ciclo_total

    t_ronda = CONFIG["tiempo_ronda_seg"]
    t_resultados = CONFIG["tiempo_resultados_seg"]

    if en_ciclo < t_ronda:
        return "ventana_tareas", t_ronda - en_ciclo, en_ciclo, ciclo_total
    elif en_ciclo < t_ronda + t_resultados:
        return "ventana_resultados", (t_ronda + t_resultados) - en_ciclo, en_ciclo, ciclo_total
    else:
        return "ventana_espera", ciclo_total - en_ciclo, en_ciclo, ciclo_total


def estado_actual():
    estado, _, _, _ = calcular_estado_y_ciclo()
    return estado


def ciclo_monitor():
    ultimo_estado = None
    while True:
        try:
            estado, tiempo_restante_fase, _, _ = calcular_estado_y_ciclo()

            if estado != ultimo_estado:
                logging.info("[⏳] Transición de estado: %s -> %s", ultimo_estado, estado)
                ultimo_estado = estado

                if estado == "ventana_tareas":
                    manejar_cambio_a_tareas()
                elif estado == "ventana_resultados":
                    manejar_cambio_a_resultados()
                else:
                    manejar_cambio_a_espera()

                # Recalcular tiempo restante luego de ejecutar el handler de transición
                _, tiempo_restante_fase, _, _ = calcular_estado_y_ciclo()

            espera = max(0.1, tiempo_restante_fase + 0.05)
            logging.info("[🕐] Estado '%s'. Esperando %.2fs hasta próximo cambio...", estado, espera)
            time.sleep(espera)
        except Exception:
            logging.exception("[❌] Error inesperado en ciclo_monitor")
            time.sleep(2)


# Endpoint para obtener estado del coordinador
@app.route('/estado', methods=['GET'])
def obtener_estado():
    estado, tiempo_restante_fase, en_ciclo, ciclo_total = calcular_estado_y_ciclo()
    return jsonify({
        "estado": estado,
        "tiempo_restante": max(0, round(ciclo_total - en_ciclo, 2)),
        "tiempo_restante_fase": max(0, round(tiempo_restante_fase, 2)),
        "tiempo_ronda": CONFIG["tiempo_ronda_seg"],
        "tiempo_resultados": CONFIG["tiempo_resultados_seg"],
        "tiempo_espera": CONFIG["tiempo_espera_seg"]
    }), 200


@app.route('/registro', methods=['POST'])
def registrar_usuario():
    datos = request.get_json(silent=True)
    if not isinstance(datos, dict) or 'clave_publica' not in datos:
        logging.warning("[❌] Registro fallido: falta clave_publica")
        return jsonify({"error": "Falta clave_publica"}), 400

    clave_publica_pem = datos["clave_publica"]
    try:
        clave_publica = serialization.load_pem_public_key(clave_publica_pem.encode())
        pub_bytes = clave_publica.public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo
        )
        direccion = hashlib.sha256(pub_bytes).hexdigest()
    except Exception as e:
        logging.warning("[❌] Registro fallido: clave_publica inválida (%s)", e)
        return jsonify({"error": "clave_publica inválida"}), 400

    redis_client.set(f"usuario:{direccion}", clave_publica_pem)
    redis_client.sadd("usuarios_registrados", direccion)
    logging.info("[📝] Usuario registrado: %s", direccion)
    return jsonify({"mensaje": "Usuario registrado", "direccion": direccion}), 201


# Endpoint para agregar una nueva transacción
@app.route('/transaccion', methods=['POST'])
def agregar_transaccion():
    datos = request.get_json(silent=True)

    if not isinstance(datos, dict) or 'transaccion' not in datos or 'clave_publica' not in datos or 'firma' not in datos:
        logging.error("[❌] Transacción incompleta: falta transaccion, clave_publica o firma")
        return jsonify({"error": "Faltan campos requeridos: transaccion, clave_publica, firma"}), 400

    transaccion = datos["transaccion"]
    clave_publica_pem = datos["clave_publica"]
    firma_b64 = datos["firma"]

    if not isinstance(transaccion, dict) or not all(k in transaccion for k in ("de", "para", "monto")):
        return jsonify({"error": "La transacción debe incluir 'de', 'para' y 'monto'"}), 400

    monto = transaccion["monto"]
    if isinstance(monto, bool) or not isinstance(monto, (int, float)) or monto <= 0:
        return jsonify({"error": "El monto debe ser un número positivo"}), 400

    # Verificar firma digital y correspondencia entre clave pública y dirección origen ('de')
    try:
        mensaje = json.dumps(transaccion, sort_keys=True).encode()
        firma = base64.b64decode(firma_b64, validate=True)
        clave_publica = serialization.load_pem_public_key(clave_publica_pem.encode())
        clave_publica.verify(firma, mensaje, ec.ECDSA(hashes.SHA256()))

        pub_bytes = clave_publica.public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo
        )
        direccion_firmante = hashlib.sha256(pub_bytes).hexdigest()
        if direccion_firmante != transaccion["de"]:
            logging.warning("[❌] Dirección origen no coincide con la clave pública firmante.")
            return jsonify({"error": "La dirección 'de' no corresponde a la clave pública"}), 403

        logging.info("[🔐] Firma verificada correctamente.")
    except InvalidSignature:
        logging.error("[❌] Firma inválida")
        return jsonify({"error": "Firma inválida"}), 400
    except Exception as e:
        logging.error("[❌] Error en la validación: %s", e)
        return jsonify({"error": f"Error en la validación: {str(e)}"}), 400

    if redis_client.exists(f"transaccion:{firma_b64}"):
        return jsonify({"error": "Transacción duplicada"}), 409

    entrada_pendiente = {
        "transaccion": transaccion,
        "firma": firma_b64,
        "clave_publica": clave_publica_pem
    }

    redis_client.set(f"transaccion:{firma_b64}", json.dumps(entrada_pendiente))
    redis_client.rpush("transacciones_pendientes", firma_b64)
    logging.info("[🧾] Transacción pendiente encolada en Redis: %s", transaccion)

    return jsonify({
        "mensaje": "Transacción válida y encolada para la próxima ronda.",
        "transaccion": transaccion
    }), 202


# Endpoint para ver todas las transacciones pendientes
@app.route('/transacciones', methods=['GET'])
def ver_transacciones():
    logging.info("[🔍] Consultando transacciones pendientes...")
    firmas = redis_client.lrange("transacciones_pendientes", 0, -1)
    transacciones = []
    for firma in firmas:
        tx_json = redis_client.get(f"transaccion:{firma}")
        if tx_json:
            transacciones.append(json.loads(tx_json))
    return jsonify(transacciones), 200


@app.route("/blockchain", methods=["GET"])
def obtener_blockchain():
    try:
        hashes_bloques = redis_client.lrange("blockchain", 0, -1)
        bloques = []

        for hash_bloque in hashes_bloques:
            if isinstance(hash_bloque, bytes):
                hash_bloque = hash_bloque.decode("utf-8")

            bloque_json = redis_client.get(f"bloque:{hash_bloque}")
            if not bloque_json:
                logging.warning("[⚠️] No se encontró bloque con hash: %s", hash_bloque)
                continue

            if isinstance(bloque_json, bytes):
                bloque_json = bloque_json.decode("utf-8")

            try:
                bloques.append(json.loads(bloque_json))
            except json.JSONDecodeError:
                logging.warning("[⚠️] JSON inválido para bloque %s: %s", hash_bloque, bloque_json)
                continue

        return jsonify(bloques), 200
    except Exception:
        logging.exception("[❌] Error al obtener blockchain")
        return jsonify({"error": "Error al obtener blockchain"}), 500


# Endpoint para obtener la configuración de la blockchain
@app.route("/configuracion", methods=["GET"])
def obtener_configuracion():
    config_json = redis_client.get("configuracion_blockchain")
    if not config_json:
        logging.info("[❌] No se encontró configuración de la blockchain.")
        return jsonify({"error": "Configuración no encontrada"}), 404
    return jsonify(json.loads(config_json)), 200


@app.route("/tarea", methods=["GET"])
def obtener_tarea():
    global tarea_mineria_actual_global, tarea_consumida_de_cola, total_workers_en_ronda

    estado = estado_actual()
    if estado != 'ventana_tareas':
        logging.info("[⏸️] No es el momento de solicitar tareas. Ventana actual: %s", estado)
        return jsonify({"mensaje": "No es el momento de solicitar tareas"}), 403

    logging.info("[⛏️] Buscando tarea de minería...")

    with estado_lock:
        if tarea_mineria_actual_global and tarea_consumida_de_cola:
            total_workers_en_ronda += 1
            logging.info("[WORKER_COUNT] Workers en esta ronda: %d", total_workers_en_ronda)
            return jsonify(tarea_mineria_actual_global), 200

        connection = None
        try:
            connection = obtener_conexion_rabbitmq()
            temp_channel = connection.channel()
            temp_channel.queue_declare(queue='mining_tasks', durable=True)
            method_frame, _, body = temp_channel.basic_get(queue='mining_tasks', auto_ack=False)
            if method_frame:
                tarea_mineria_actual_global = json.loads(body)
                tarea_consumida_de_cola = True
                total_workers_en_ronda += 1
                temp_channel.basic_ack(delivery_tag=method_frame.delivery_tag)
                logging.info("[WORKER_COUNT] Primer worker de la ronda (tarea obtenida de RabbitMQ).")
                return jsonify(tarea_mineria_actual_global), 200
            elif tarea_mineria_actual_global:
                tarea_consumida_de_cola = True
                total_workers_en_ronda += 1
                logging.info("[WORKER_COUNT] Workers en esta ronda: %d", total_workers_en_ronda)
                return jsonify(tarea_mineria_actual_global), 200
            else:
                logging.warning("[🟡] No hay tareas disponibles.")
                return jsonify({"mensaje": "No hay tareas disponibles"}), 204
        except Exception as e:
            logging.exception("[❌] Error al obtener tarea de RabbitMQ: %s", e)
            return jsonify({"error": "Error al obtener tarea"}), 500
        finally:
            if connection and connection.is_open:
                connection.close()


@app.route('/resultado', methods=['POST'])
def recibir_resultado_mineria():
    global primer_bloque_encontrado_global, soluciones_exitosas_en_ronda

    estado = estado_actual()
    if estado != 'ventana_resultados':
        logging.info("[⏸️] No es el momento de publicar resultados. Ventana actual: %s", estado)
        return jsonify({"mensaje": "No es el momento de publicar resultados"}), 403

    bloque = request.get_json(silent=True)
    logging.info("Recibiendo resultado de minería: %s", bloque)

    if not isinstance(bloque, dict) or not all(k in bloque for k in ('hash', 'nonce', 'direccion', 'index')):
        logging.warning("Bloque inválido o incompleto")
        return jsonify({"error": "Bloque inválido o incompleto (requiere index, hash, nonce, direccion)"}), 400

    nonce = bloque["nonce"]
    if isinstance(nonce, bool) or not isinstance(nonce, int) or nonce < 0:
        return jsonify({"error": "El nonce debe ser un entero no negativo"}), 400

    clave_publica = bloque["direccion"]
    bloque_original_id = bloque["index"]

    with estado_lock:
        if not tarea_mineria_actual_global or tarea_mineria_actual_global.get("index") != bloque_original_id:
            return jsonify({"error": "El index no corresponde a la tarea en curso"}), 400

        bloque_guardado_str = redis_client.get(f"tarea_bloque:{bloque_original_id}")
        if not bloque_guardado_str:
            return jsonify({"error": "Bloque original no encontrado en Redis"}), 400

        bloque_guardado = json.loads(bloque_guardado_str)
        bloque_guardado.pop("hash", None)
        bloque_guardado["nonce"] = nonce

        hash_calculado = calcular_hash(bloque_guardado)
        if hash_calculado != bloque["hash"]:
            logging.warning("Hash inválido. Calculado: %s | Recibido: %s", hash_calculado, bloque["hash"])
            return jsonify({"error": "Hash inválido"}), 400

        dificultad = bloque_guardado.get("dificultad") or redis_client.get("dificultad_actual") or CONFIG["dificultad_inicial"]
        if not bloque["hash"].startswith("0" * len(dificultad)):
            logging.warning("Hash no cumple la dificultad (%s)", dificultad)
            return jsonify({"error": f"No cumple la dificultad ({dificultad})"}), 400

        soluciones_exitosas_en_ronda += 1
        logging.info("Soluciones exitosas recibidas en esta ronda: %d", soluciones_exitosas_en_ronda)

        if primer_bloque_encontrado_global is None:
            bloque_final_para_guardar = bloque_guardado.copy()
            bloque_final_para_guardar["hash"] = bloque["hash"]

            primer_bloque_encontrado_global = {
                "bloque_validado": bloque_final_para_guardar,
                "hash_final": bloque_final_para_guardar["hash"],
                "clave_publica_minero": clave_publica
            }

            logging.info("✅ Primer bloque válido registrado para bloque %s", bloque_original_id)
            return jsonify({"mensaje": "Primer bloque válido agregado y recompensa asignada"}), 200
        else:
            logging.info("Resultado válido recibido para bloque index %s, pero ya fue encontrado por otro minero.", bloque_original_id)
            return jsonify({"mensaje": "Resultado válido pero bloque ya encontrado por otro minero"}), 200


def enviar_recompensa(clave_publica):
    recompensa = CONFIG.get("premio_minado", 0)
    if recompensa <= 0:
        logging.info("[⚠️] No se configuró una recompensa para el minado de bloques.")
        return

    hora = obtener_hora_ntp().strftime("%Y-%m-%d %H:%M:%S")
    transaccion_recompensa = {
        "de": "CoinBase",
        "para": clave_publica,
        "monto": recompensa,
    }
    bloque = {
        "index": redis_client.llen("blockchain"),
        "transacciones": [transaccion_recompensa],
        "prev_hash": obtener_ultimo_hash(),
        "timestamp": hora,
    }
    bloque["hash"] = calcular_hash(bloque)
    guardar_bloque_en_redis(bloque)


def calcular_hash(bloque):
    bloque_str = json.dumps(bloque, sort_keys=True, separators=(',', ':'))
    return hashlib.md5(bloque_str.encode()).hexdigest()


def guardar_bloque_en_redis(bloque):
    logging.info("[💾] Guardando bloque en Redis...")
    hash_bloque = bloque["hash"]
    bloque_id = str(bloque.get("index", 0))

    redis_client.set(f"bloque:{hash_bloque}", json.dumps(bloque))
    redis_client.set(f"bloque_id:{bloque_id}", hash_bloque)
    redis_client.rpush("blockchain", hash_bloque)
    logging.info("[📦] Bloque %s guardado con hash: %s", bloque_id, hash_bloque)


def obtener_ultimo_hash():
    if redis_client.llen("blockchain") == 0:
        return "0" * 64
    ultimo = redis_client.lindex("blockchain", -1)
    if not ultimo:
        return "0" * 64
    bloque_json = redis_client.get(f"bloque:{ultimo}")
    if not bloque_json:
        return ultimo
    bloque = json.loads(bloque_json)
    return bloque["hash"]


def obtener_dificultad_inicial():
    return CONFIG.get("dificultad_inicial", "00")


def ajustar_dificultad(hubo_tarea_activa):
    global total_workers_en_ronda, soluciones_exitosas_en_ronda

    dificultad_actual = redis_client.get("dificultad_actual") or CONFIG["dificultad_inicial"]

    if not hubo_tarea_activa or total_workers_en_ronda == 0:
        logging.info("[DIFICULTAD] Ronda sin workers activos; dificultad se mantiene en '%s'.", dificultad_actual)
        total_workers_en_ronda = 0
        soluciones_exitosas_en_ronda = 0
        return

    tasa_exito = soluciones_exitosas_en_ronda / total_workers_en_ronda
    logging.info(
        "[DIFICULTAD] Resumen de ronda: %d soluciones exitosas de %d workers (Tasa: %.2f)",
        soluciones_exitosas_en_ronda, total_workers_en_ronda, tasa_exito
    )

    nueva_dificultad = dificultad_actual
    if tasa_exito == 0:
        if len(dificultad_actual) > 2:
            nueva_dificultad = dificultad_actual[:-2]
        else:
            nueva_dificultad = "00"
        logging.info("[DIFICULTAD] Tasa de éxito del 0%%. Dificultad reducida de '%s' a '%s'.", dificultad_actual, nueva_dificultad)
    elif tasa_exito >= 0.90:
        nueva_dificultad = dificultad_actual + "00"
        logging.info("[DIFICULTAD] Tasa de éxito >=90%%. Dificultad aumentada de '%s' a '%s'.", dificultad_actual, nueva_dificultad)
    else:
        logging.info("[DIFICULTAD] Tasa de éxito en rango medio. Dificultad se mantiene en '%s'.", dificultad_actual)

    if nueva_dificultad != dificultad_actual:
        redis_client.set("dificultad_actual", nueva_dificultad)
        logging.info("[DIFICULTAD] Nueva dificultad '%s' guardada en Redis.", nueva_dificultad)

    total_workers_en_ronda = 0
    soluciones_exitosas_en_ronda = 0


def crear_bloque_genesis():
    logging.info("[🌱] Creando bloque génesis...")
    transaccion_origen = {
        "de": "0" * 64,
        "para": "CoinBase",
        "monto": CONFIG["coins"],
    }
    hora = CONFIG.get("time") or obtener_hora_ntp().strftime("%Y-%m-%d %H:%M:%S")
    bloque = {
        "index": 0,
        "transacciones": [transaccion_origen],
        "hash": "0" * 64,
        "nonce": 0,
        "configuracion": CONFIG,
        "dificultad": CONFIG.get("dificultad_inicial", "00"),
        "timestamp": hora
    }
    return bloque


def enviar_a_minar(bloque):
    global tarea_consumida_de_cola
    logging.info("[📤] Enviando bloque %s a minar...", bloque["index"])

    if not redis_client.exists(f"intentos:{bloque['index']}"):
        redis_client.set(f"intentos:{bloque['index']}", 1)
    redis_client.set(f"tarea_bloque:{bloque['index']}", json.dumps(bloque))

    connection = None
    try:
        connection = obtener_conexion_rabbitmq()
        channel = connection.channel()
        channel.queue_declare(queue='mining_tasks', durable=True)
        channel.queue_purge(queue='mining_tasks')
        channel.basic_publish(
            exchange='',
            routing_key='mining_tasks',
            body=json.dumps(bloque),
            properties=pika.BasicProperties(delivery_mode=2)
        )
        tarea_consumida_de_cola = False
        logging.info("[🚀] Bloque %s enviado a RabbitMQ.", bloque["index"])
    except Exception as e:
        logging.exception("[❌] Error al enviar bloque a RabbitMQ: %s", e)
    finally:
        if connection and connection.is_open:
            connection.close()


def procesar_bloque_encontrado(datos_primer_bloque):
    bloque_final = datos_primer_bloque["bloque_validado"].copy()
    clave_publica_minero = datos_primer_bloque["clave_publica_minero"]
    bloque_final["hash"] = datos_primer_bloque["hash_final"]

    guardar_bloque_en_redis(bloque_final)
    enviar_recompensa(clave_publica_minero)

    # Limpieza de mempool / transacciones procesadas
    redis_client.delete(f"intentos:{bloque_final['index']}")
    redis_client.delete("bloque_en_curso")
    for tx in bloque_final.get("transacciones", []):
        if isinstance(tx, dict) and "firma" in tx:
            redis_client.delete(f"transaccion:{tx['firma']}")
            redis_client.lrem("transacciones_pendientes", 0, tx["firma"])
        else:
            logging.info("[*] Transacción sin 'firma' (CoinBase). Transacción: %s", tx)

    logging.info("[🥳] Bloque %s minado con éxito y agregado a la blockchain.", bloque_final["index"])


def manejar_cambio_a_resultados():
    with estado_lock:
        idx = tarea_mineria_actual_global['index'] if tarea_mineria_actual_global else 'N/A'
    logging.info("[🏁] Cambio a ventana de resultados para bloque %s.", idx)


def manejar_cambio_a_tareas():
    with estado_lock:
        global total_workers_en_ronda, soluciones_exitosas_en_ronda
        total_workers_en_ronda = 0
        soluciones_exitosas_en_ronda = 0


def _reencolar_transacciones(bloque):
    """Devuelve transacciones de un bloque descartado a la cola pendiente."""
    for tx in bloque.get("transacciones", []):
        if isinstance(tx, dict) and "firma" in tx:
            firma = tx["firma"]
            if not redis_client.exists(f"transaccion:{firma}"):
                redis_client.set(f"transaccion:{firma}", json.dumps(tx))
            redis_client.rpush("transacciones_pendientes", firma)


def manejar_cambio_a_espera():
    global tarea_mineria_actual_global, primer_bloque_encontrado_global

    logging.info("[⏱️] Cambio a ventana de espera. Procesando estado de minería...")

    with estado_lock:
        hubo_tarea_activa = tarea_mineria_actual_global is not None

        if tarea_mineria_actual_global:
            bloque_index = tarea_mineria_actual_global["index"]
            logging.info("[🔎] Evaluando estado del bloque %s...", bloque_index)

            if primer_bloque_encontrado_global:
                logging.info("[✅] Se encontró un bloque válido durante la ronda. Procesando...")
                procesar_bloque_encontrado(primer_bloque_encontrado_global)
                primer_bloque_encontrado_global = None
                redis_client.delete(f"tarea_bloque:{bloque_index}")
                redis_client.delete(f"intentos:{bloque_index}")
                purgar_cola_mineria()
                tarea_mineria_actual_global = None
            else:
                logging.warning("[❌] Ningún minero resolvió la tarea. Evaluando reintento...")
                intentos = redis_client.incr(f"intentos:{bloque_index}")
                logging.info("[🔁] Intento actual: %d/%d", intentos, CONFIG["max_intentos_mineria"])

                if intentos > CONFIG["max_intentos_mineria"]:
                    logging.error("[🛑] Máximo de intentos alcanzado para bloque %s. Descartando y reencolando transacciones.", bloque_index)
                    _reencolar_transacciones(tarea_mineria_actual_global)
                    redis_client.delete(f"tarea_bloque:{bloque_index}")
                    redis_client.delete(f"intentos:{bloque_index}")
                    redis_client.delete("bloque_en_curso")
                    purgar_cola_mineria()
                    tarea_mineria_actual_global = None
                else:
                    logging.info("[📤] Manteniendo tarea %s activa para siguiente ronda (intento %d)...", bloque_index, intentos)
                    enviar_a_minar(tarea_mineria_actual_global)
        else:
            logging.info("[⚠️] No había tarea de minería activa al comenzar esta ventana.")

        logging.info("[⚙️] Ajustando dificultad en función de los resultados...")
        ajustar_dificultad(hubo_tarea_activa)

        if not tarea_mineria_actual_global:
            logging.info("[🚀] Preparando nueva tarea desde las transacciones pendientes...")
            crear_tarea_desde_pendientes()
        else:
            logging.info("[🕒] Tarea %s aún en curso. No se crea una nueva tarea.", tarea_mineria_actual_global["index"])


def crear_tarea_desde_pendientes():
    logging.info("[📥] Recuperando transacciones pendientes para nuevo bloque...")
    transacciones = []

    while redis_client.llen("transacciones_pendientes") > 0:
        firma = redis_client.lpop("transacciones_pendientes")
        if firma:
            t_json = redis_client.get(f"transaccion:{firma}")
            if t_json:
                transacciones.append(json.loads(t_json))
                logging.info("[➕] Transacción recuperada: %s", firma)

    if not transacciones:
        logging.info("[🟡] No hay transacciones pendientes para crear un nuevo bloque.")
        return

    logging.info("[📦] %d transacciones listas para minar. Creando bloque...", len(transacciones))
    crear_nueva_tarea(transacciones)


def crear_nueva_tarea(transacciones):
    global tarea_mineria_actual_global, primer_bloque_encontrado_global
    logging.info("[🧱] Creando nueva tarea de minería...")

    prox_indice = redis_client.llen("blockchain")
    hora = obtener_hora_ntp().strftime("%Y-%m-%d %H:%M:%S")
    dificultad_actual = redis_client.get("dificultad_actual") or CONFIG["dificultad_inicial"]

    new_block = {
        "index": prox_indice,
        "transacciones": transacciones,
        "prev_hash": obtener_ultimo_hash(),
        "nonce": 0,
        "dificultad": dificultad_actual,
        "timestamp": hora
    }

    logging.info("[🔧] Nueva tarea creada: índice %d, dificultad %s, %d transacciones.", prox_indice, dificultad_actual, len(transacciones))

    with estado_lock:
        tarea_mineria_actual_global = new_block
        primer_bloque_encontrado_global = None
        redis_client.set("bloque_en_curso", json.dumps(new_block))
        enviar_a_minar(new_block)

    return new_block


def cargar_configuracion_blockchain():
    global configuracion_blockchain, CICLO_TOTAL
    config_json = redis_client.get("configuracion_blockchain")
    logging.info("[⚙️] Cargando configuración de la blockchain desde Redis.")
    if config_json:
        configuracion_blockchain = json.loads(config_json)
        CONFIG.update(configuracion_blockchain)
    else:
        crear_configuracion()
    if not redis_client.exists("dificultad_actual"):
        redis_client.set("dificultad_actual", CONFIG["dificultad_inicial"])
    CICLO_TOTAL = CONFIG["tiempo_ronda_seg"] + CONFIG["tiempo_resultados_seg"] + CONFIG["tiempo_espera_seg"]


def crear_configuracion():
    global configuracion_blockchain, CICLO_TOTAL
    CONFIG["time"] = obtener_hora_ntp().strftime("%Y-%m-%d %H:%M:%S")
    config = CONFIG.copy()
    redis_client.set("configuracion_blockchain", json.dumps(config))
    redis_client.set("dificultad_actual", CONFIG["dificultad_inicial"])
    configuracion_blockchain = config
    CICLO_TOTAL = CONFIG["tiempo_ronda_seg"] + CONFIG["tiempo_resultados_seg"] + CONFIG["tiempo_espera_seg"]
    logging.info("[⚙️] Configuración almacenada en Redis.")
    return config


def esperar_redis(max_intentos=15, espera_seg=2):
    for intento in range(1, max_intentos + 1):
        try:
            if redis_client.ping():
                logging.info("[OK] Conectado a Redis.")
                return
        except Exception as e:
            logging.warning("[INIT] Esperando a Redis (%d/%d): %s", intento, max_intentos, e)
            time.sleep(espera_seg)
    raise RuntimeError("No se pudo conectar a Redis tras múltiples intentos.")


def inicializar_blockchain():
    global tarea_mineria_actual_global
    esperar_redis()
    logging.info("[🔧] Inicializando blockchain...")
    if redis_client.llen("blockchain") == 0:
        logging.info("[🧱] No se encontró blockchain. Generando configuración y bloque génesis...")
        crear_configuracion()
        bloque_genesis = crear_bloque_genesis()
        guardar_bloque_en_redis(bloque_genesis)
        logging.info("[🌱] Bloque génesis creado.")
    else:
        logging.info("[✅] Blockchain ya existe.")
        cargar_configuracion_blockchain()
        bloque_en_curso_json = redis_client.get("bloque_en_curso")
        if bloque_en_curso_json:
            tarea_mineria_actual_global = json.loads(bloque_en_curso_json)
            logging.info("[♻️] Tarea en curso restaurada: bloque %s", tarea_mineria_actual_global.get("index"))


if __name__ == "__main__":
    inicializar_blockchain()
    threading.Thread(target=ciclo_monitor, daemon=True).start()
    debug_mode = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    logging.info("[🚀] Coordinador ejecutándose en http://0.0.0.0:5000")
    app.run(debug=debug_mode, port=5000, host='0.0.0.0', use_reloader=False)
