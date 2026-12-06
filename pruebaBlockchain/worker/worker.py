import json
import os
import subprocess
import sys
import tempfile
import time

import requests
from Usuario import UsuarioBlockchain

COORDINADOR_URL = None
MINERO_EJECUTABLE = os.getenv("MINERO_EJECUTABLE", "./MineroMD5CPU")
START_NONCE = int(os.getenv("START_NONCE", "0"))
END_NONCE = int(os.getenv("END_NONCE", "-1"))

usuario = None
configuracion = None


def log(msg):
    print(msg, flush=True)


def obtener_estado_coordinador():
    try:
        resp = requests.get(f"{COORDINADOR_URL}/estado", timeout=10)
        if resp.status_code == 200:
            return resp.json()
        log(f"[WORKER] Error al obtener estado del coordinador: {resp.status_code}, {resp.text}")
        return None
    except requests.RequestException as e:
        log(f"[WORKER] Excepción al consultar /estado: {e}")
        return None


def obtener_configuracion():
    global configuracion
    try:
        resp = requests.get(f"{COORDINADOR_URL}/configuracion", timeout=10)
        log(f"[WORKER] Respuesta /configuracion: {resp.status_code}")
        if resp.status_code == 200:
            configuracion = resp.json()
            return True
        log(f"[WORKER] Error al obtener configuración del Coordinador: {resp.status_code}, {resp.text}")
        configuracion = None
        return False
    except requests.RequestException as e:
        log(f"[WORKER] Excepción al obtener configuración: {e}")
        configuracion = None
        return False


def esperar_y_obtener_estado(objetivo="ventana_tareas", abortar_si_estado=None):
    while not configuracion:
        log("[SYNC] No hay configuración. Reintentando obtener /configuracion en 5s...")
        time.sleep(5)
        obtener_configuracion()

    log(f"[SYNC] Esperando cambio a '{objetivo}'...")

    while True:
        estado = obtener_estado_coordinador()
        if not estado:
            log("[SYNC] No se pudo obtener estado del coordinador. Reintentando en 5s...")
            time.sleep(5)
            continue

        estado_actual = estado.get("estado")
        tiempo_restante = estado.get("tiempo_restante_fase", estado.get("tiempo_restante", 5))

        if estado_actual == objetivo:
            log(f"[SYNC] Estado alcanzado: '{objetivo}' ✅")
            return objetivo

        if abortar_si_estado and estado_actual == abortar_si_estado:
            log(f"[SYNC] Se alcanzó '{estado_actual}' antes de '{objetivo}'. Abortando espera.")
            return estado_actual

        espera = max(0.5, min(5.0, float(tiempo_restante)))
        log(f"[SYNC] Estado actual: '{estado_actual}'. Esperando a '{objetivo}' ({tiempo_restante:.2f}s restantes)...")
        time.sleep(espera)


def obtener_tarea():
    estado = esperar_y_obtener_estado("ventana_tareas")
    if estado != "ventana_tareas":
        log("[WORKER] Aún no es la ventana de tareas. Reintentando más tarde...")
        return None
    try:
        resp = requests.get(f"{COORDINADOR_URL}/tarea", timeout=10)
        log(f"[WORKER] Respuesta /tarea: {resp.status_code}")
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code == 204:
            log("[WORKER] No hay tareas pendientes en esta ronda.")
        elif resp.status_code != 403:
            log(f"[WORKER] Respuesta inesperada en /tarea: {resp.status_code} {resp.text}")
    except requests.RequestException as e:
        log(f"[WORKER] Error al obtener tarea: {e}")
    return None


def enviar_resultado_al_coordinador(tarea_original, resultado_minado):
    try:
        if resultado_minado.get("status") != "solution_found":
            log(f"[WORKER] No se envía bloque. Estado: {resultado_minado.get('status')}")
            return False

        # Si ya pasamos a ventana_espera, el bloque de esta ronda venció; evitar enviar tarde
        estado_alcanzado = esperar_y_obtener_estado("ventana_resultados", abortar_si_estado="ventana_espera")
        if estado_alcanzado != "ventana_resultados":
            log("[WORKER] Ventana de resultados perdida; descartando envío tardío.")
            return False

        bloque_final = tarea_original.copy()
        bloque_final["nonce"] = resultado_minado.get("nonce_found")
        bloque_final["hash"] = resultado_minado.get("block_hash_result")
        bloque_final["direccion"] = usuario.direccion

        resp = requests.post(f"{COORDINADOR_URL}/resultado", json=bloque_final, timeout=10)
        resp.raise_for_status()
        log(f"[WORKER] Bloque enviado exitosamente. Respuesta: {resp.json()}")
        return True

    except requests.exceptions.RequestException as e:
        log(f"[WORKER] Error al enviar resultado: {e}")
        if hasattr(e, 'response') and e.response is not None:
            log(f"[WORKER] Respuesta del Coordinador (ERROR): {e.response.text}")
        return False
    except Exception as e:
        log(f"[WORKER] Error inesperado al enviar resultado: {e}")
        return False


def ejecutar_minero(tarea):
    tmp_path = None
    try:
        start_nonce = START_NONCE
        end_nonce = END_NONCE

        if not os.path.exists(MINERO_EJECUTABLE):
            log(f"[WORKER] Error: Ejecutable no encontrado en '{MINERO_EJECUTABLE}'")
            return {"status": "miner_not_found"}

        if not os.access(MINERO_EJECUTABLE, os.X_OK):
            log(f"[WORKER] Error: Ejecutable sin permisos de ejecución: '{MINERO_EJECUTABLE}'")
            return {"status": "miner_no_exec_permission"}

        log(f"[WORKER] Iniciando minero CPU con rango nonce [{start_nonce}, {end_nonce}]...")

        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False, encoding='utf-8') as tmp_json:
            json.dump(tarea, tmp_json)
            tmp_path = tmp_json.name

        tiempo_ronda = configuracion.get("tiempo_ronda_seg", 45) if configuracion else 45
        timeout_seg = int(os.getenv("MINER_TIMEOUT_SEC", str(max(10, tiempo_ronda))))

        cmd = [os.path.abspath(MINERO_EJECUTABLE), tmp_path, str(start_nonce), str(end_nonce)]
        log(f"[WORKER] Ejecutando comando: {cmd} (timeout={timeout_seg}s)")

        resultado = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout_seg
        )

        salida = resultado.stdout.strip()
        log(f"[WORKER] LOG completo del minero:\n{salida}")

        lineas = salida.splitlines()
        posibles_jsons = [l.strip() for l in lineas if l.strip().startswith('{') and l.strip().endswith('}')]
        if not posibles_jsons:
            log("[WORKER] No se encontró JSON válido en la salida del minero.")
            return {"status": "invalid_json_output", "details": salida}

        ultima_linea = posibles_jsons[-1]
        salida_json = json.loads(ultima_linea)

        if "status" in salida_json:
            return salida_json
        return {"status": "malformed_miner_output", "details": ultima_linea}

    except subprocess.TimeoutExpired:
        log("[WORKER] Tiempo de ejecución del minero excedido para esta ventana.")
        return {"status": "timeout"}
    except FileNotFoundError:
        log(f"[WORKER] Error: No se encontró el ejecutable '{MINERO_EJECUTABLE}'.")
        return {"status": "miner_not_found"}
    except Exception as e:
        log(f"[WORKER] Error inesperado al ejecutar el minero: {e}")
        return {"status": "unexpected_error", "details": str(e)}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def bucle_principal_worker():
    log(f"[WORKER] Worker CPU iniciado. Conectando al Coordinador en {COORDINADOR_URL}")
    while True:
        tarea = obtener_tarea()

        if tarea and all(k in tarea for k in ["prev_hash", "transacciones", "index", "dificultad"]):
            log(f"[WORKER] Tarea recibida (bloque {tarea.get('index')}, dificultad {tarea.get('dificultad')})")
            resultado_minero = ejecutar_minero(tarea)

            if resultado_minero:
                status = resultado_minero.get("status")
                if status == "solution_found":
                    hash_res = resultado_minero.get('block_hash_result', '')
                    log(f"[WORKER] ¡SOLUCIÓN ENCONTRADA! Nonce: {resultado_minero.get('nonce_found')}, Hash: {hash_res[:12]}...")
                    enviar_resultado_al_coordinador(tarea, resultado_minero)
                elif status == "no_solution_found":
                    log("[WORKER] Minero finalizó sin encontrar solución.")
                else:
                    log(f"[WORKER] Minero finalizó con estado: {status} ({resultado_minero.get('details', 'N/A')})")
            else:
                log("[WORKER] Resultado inválido del minero.")
        else:
            log("[WORKER] Sin tareas válidas en esta ronda. Esperando...")
            time.sleep(5)


def main():
    global usuario, COORDINADOR_URL

    nombre_worker = sys.argv[1] if len(sys.argv) >= 2 else os.getenv("NOMBRE_WORKER", "101")
    url_coord = sys.argv[2] if len(sys.argv) >= 3 else os.getenv("COORDINADOR_URL", "http://coordinador:5000")
    COORDINADOR_URL = url_coord.rstrip("/")

    usuario = UsuarioBlockchain(nombre=nombre_worker, coordinador_url=COORDINADOR_URL)
    log(f"[WORKER] Worker '{nombre_worker}' inicializado con dirección {usuario.direccion}.")
    usuario.registrar()

    log("[WORKER] Obteniendo configuración de la blockchain...")
    while not obtener_configuracion():
        log("[WORKER] Esperando a que el coordinador esté disponible (5s)...")
        time.sleep(5)

    bucle_principal_worker()


if __name__ == "__main__":
    main()
