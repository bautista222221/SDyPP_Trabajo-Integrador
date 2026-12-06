import base64
import hashlib
import json
import logging

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

logger = logging.getLogger(__name__)


class UsuarioBlockchain:
    def __init__(self, nombre=None, coordinador_url="http://coordinador:5000"):
        self.coordinador_url = coordinador_url.rstrip("/") if coordinador_url else "http://coordinador:5000"
        if nombre and self._es_sufijo_hex_valido(nombre):
            self._generar_wallet_personalizada(nombre.lower())
        else:
            if nombre:
                print(
                    f"[WARN] El nombre '{nombre}' no es un sufijo hexadecimal válido (máx 4 hex chars); "
                    "se generará una wallet estándar."
                )
            self.clave_privada = ec.generate_private_key(ec.SECP256K1())
            self.clave_publica = self.clave_privada.public_key()
            self.direccion = self._generar_direccion()

    @staticmethod
    def _es_sufijo_hex_valido(nombre: str) -> bool:
        if not isinstance(nombre, str) or not (1 <= len(nombre) <= 4):
            return False
        return all(c in "0123456789abcdefABCDEF" for c in nombre)

    def _generar_direccion(self) -> str:
        pub_bytes = self.clave_publica.public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo
        )
        return hashlib.sha256(pub_bytes).hexdigest()

    def _generar_wallet_personalizada(self, nombre: str):
        intentos = 0
        while True:
            intentos += 1
            clave_privada = ec.generate_private_key(ec.SECP256K1())
            clave_publica = clave_privada.public_key()
            pub_bytes = clave_publica.public_bytes(
                encoding=serialization.Encoding.DER,
                format=serialization.PublicFormat.SubjectPublicKeyInfo
            )
            direccion = hashlib.sha256(pub_bytes).hexdigest()
            if direccion.endswith(nombre):
                self.clave_privada = clave_privada
                self.clave_publica = clave_publica
                self.direccion = direccion
                print(f"[✓] Wallet personalizada encontrada en {intentos} intentos.")
                return

    def firmar_transaccion(self, transaccion: dict) -> str:
        mensaje = json.dumps(transaccion, sort_keys=True).encode()
        firma = self.clave_privada.sign(mensaje, ec.ECDSA(hashes.SHA256()))
        return base64.b64encode(firma).decode()

    def exportar_clave_publica(self) -> str:
        return self.clave_publica.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode()

    def exportar_clave_privada(self) -> str:
        return self.clave_privada.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption()
        ).decode()

    def registrar(self) -> bool:
        data = {
            "clave_publica": self.exportar_clave_publica()
        }
        try:
            url = f"{self.coordinador_url}/registro"
            response = requests.post(url, json=data, timeout=10)
            if response.status_code in (200, 201):
                print("[✅] Registro exitoso:", response.json())
                return True
            print("[❌] Error al registrar:", response.status_code, response.text)
            return False
        except requests.RequestException as e:
            print("[💥] Excepción durante el registro:", e)
            return False

    # Alias por compatibilidad con llamadas existentes
    def registar(self) -> bool:
        return self.registrar()

    def enviar_transaccion(self, destino: str, monto) -> bool:
        transaccion = {
            "de": self.direccion,
            "para": destino,
            "monto": monto,
        }

        firma = self.firmar_transaccion(transaccion)
        clave_publica = self.exportar_clave_publica()

        datos = {
            "transaccion": transaccion,
            "clave_publica": clave_publica,
            "firma": firma
        }
        try:
            url = f"{self.coordinador_url}/transaccion"
            response = requests.post(url, json=datos, timeout=10)
            if response.status_code in (200, 201, 202):
                print("[✅] Transacción enviada con éxito:", response.json())
                return True
            print("[❌] Error al enviar transacción:", response.status_code, response.text)
            return False
        except requests.RequestException as e:
            print("[💥] Excepción al enviar transacción:", e)
            return False
