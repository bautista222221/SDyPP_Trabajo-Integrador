import os
import sys
from usuarios.Usuario import UsuarioBlockchain

COORDINADOR_URL = sys.argv[1] if len(sys.argv) >= 2 else os.getenv("COORDINADOR_URL", "http://localhost:5000")

usuario1 = UsuarioBlockchain(nombre="001", coordinador_url=COORDINADOR_URL)
usuario2 = UsuarioBlockchain(nombre="002", coordinador_url=COORDINADOR_URL)

print("[INFO] Usuario 1 dirección:", usuario1.direccion)
print("[INFO] Usuario 2 dirección:", usuario2.direccion)

usuario1.registrar()
usuario2.registrar()

usuario1.enviar_transaccion(monto=100, destino=usuario2.direccion)
