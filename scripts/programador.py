"""Programador de la carga automática, para correr dentro de Docker.

Hace lo mismo que el DAG de Airflow, sin Airflow: una vez por día, a la hora
`PROGRAMADOR_HORA`, le pregunta a la base a quién le toca (`clientes-hoy`) y
corre la carga de cada uno por separado, así un cliente con problemas no frena
a los demás.

Mismas reglas que el DAG:
- La **descarga** se reintenta (`PROGRAMADOR_REINTENTOS` veces, con espera)
  salvo que el código de salida diga que hace falta una persona (2).
- La **subida a Xubio no se reintenta**: un POST fallido no dice si el
  comprobante quedó creado.
- Si un cliente falla, `last_sync` no avanza, así que mañana vuelve a estar en
  la lista: la recuperación es automática.

Uso: python scripts/programador.py [--ahora]   (--ahora: una pasada y sale)
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

RAIZ = Path(__file__).resolve().parents[1]
PYTHON = os.getenv("CARGA_DATOS_ARCA_PYTHON", sys.executable)
HORA = int(os.getenv("PROGRAMADOR_HORA", "7"))
REINTENTOS = int(os.getenv("PROGRAMADOR_REINTENTOS", "2"))
ESPERA_REINTENTO = int(os.getenv("PROGRAMADOR_ESPERA_SEGUNDOS", "600"))
TIMEOUT = 45 * 60

SALIDA_REQUIERE_ATENCION = 2

log = logging.getLogger("programador")

Ejecutar = Callable[[list[str]], subprocess.CompletedProcess]


def ejecutar(argumentos: list[str]) -> subprocess.CompletedProcess:
    comando = [PYTHON, "main.py", *argumentos]
    log.info("Ejecutando: main.py %s", " ".join(argumentos))
    try:
        proceso = subprocess.run(
            comando, cwd=RAIZ, capture_output=True, text=True, timeout=TIMEOUT
        )
    except subprocess.TimeoutExpired:
        log.error("Se pasó de %s minutos: se corta", TIMEOUT // 60)
        return subprocess.CompletedProcess(comando, 1, "", "timeout")
    for linea in (proceso.stdout or "").strip().splitlines():
        log.info("  %s", linea)
    if proceso.returncode != 0 and proceso.stderr:
        log.info("  --- log ---\n%s", proceso.stderr.strip()[-4000:])
    return proceso


def clientes_de_hoy(correr: Ejecutar = ejecutar) -> list[str]:
    proceso = correr(["clientes-hoy", "--json"])
    if proceso.returncode != 0:
        raise RuntimeError("clientes-hoy falló")
    return json.loads(proceso.stdout.strip().splitlines()[-1] or "[]")


def sincronizar(cuit: str, correr: Ejecutar = ejecutar, dormir: Callable[[float], None] = time.sleep) -> str:
    """Descarga (con reintentos) y después sube (sin reintentos). Devuelve
    'ok', 'falla' o 'requiere_atencion'."""
    for intento in range(REINTENTOS + 1):
        codigo = correr(["sync", "--cuit", cuit, "--solo-descargar", "--igualmente"]).returncode
        if codigo == 0:
            break
        if codigo == SALIDA_REQUIERE_ATENCION:
            log.warning("%s: requiere que alguien lo resuelva a mano; no se reintenta", cuit)
            return "requiere_atencion"
        if intento < REINTENTOS:
            log.warning("%s: falló la descarga, reintento en %ss", cuit, ESPERA_REINTENTO)
            dormir(ESPERA_REINTENTO)
    else:
        return "falla"

    codigo = correr(["sync", "--cuit", cuit, "--solo-subir", "--igualmente"]).returncode
    # Después de cargar, se controla contra ARCA para la pantalla de monitoreo.
    # Solo lee; si falla no cambia el resultado de la carga.
    correr(["verificar", "--cuit", cuit, "--solo-pendientes"])
    if codigo == 0:
        return "ok"
    return "requiere_atencion" if codigo == SALIDA_REQUIERE_ATENCION else "falla"


def pasada(correr: Ejecutar = ejecutar, dormir: Callable[[float], None] = time.sleep) -> dict[str, str]:
    cuits = clientes_de_hoy(correr)
    log.info("Hoy le toca a %s cliente(s)", len(cuits))
    resultados = {cuit: sincronizar(cuit, correr, dormir) for cuit in cuits}
    for cuit, estado in resultados.items():
        log.info("%s: %s", cuit, estado)
    return resultados


def proxima_corrida(ahora: dt.datetime, hora: int = HORA) -> dt.datetime:
    objetivo = ahora.replace(hour=hora, minute=0, second=0, microsecond=0)
    return objetivo if objetivo > ahora else objetivo + dt.timedelta(days=1)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    if "--ahora" in sys.argv:
        pasada()
        return
    log.info("Programador iniciado: corre todos los días a las %02d:00", HORA)
    while True:
        siguiente = proxima_corrida(dt.datetime.now())
        log.info("Próxima corrida: %s", siguiente.strftime("%d/%m/%Y %H:%M"))
        time.sleep(max(1.0, (siguiente - dt.datetime.now()).total_seconds()))
        try:
            pasada()
        except Exception:
            log.exception("La pasada falló; se intenta de nuevo mañana")


if __name__ == "__main__":
    main()
