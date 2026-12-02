"""El programador de Docker: mismas reglas que el DAG de Airflow."""
import datetime as dt
import importlib.util
import subprocess
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "programador", Path(__file__).resolve().parents[1] / "scripts" / "programador.py"
)
programador = importlib.util.module_from_spec(spec)
spec.loader.exec_module(programador)


class Falso:
    """Responde a cada comando con el código que se le indique, en orden."""

    def __init__(self, codigos: dict[str, list[int]], hoy="[]"):
        self.codigos = codigos
        self.hoy = hoy
        self.llamadas: list[list[str]] = []

    def __call__(self, args):
        self.llamadas.append(args)
        if args[0] == "clientes-hoy":
            return subprocess.CompletedProcess(args, 0, self.hoy + "\n", "")
        if args[0] == "verificar":
            return subprocess.CompletedProcess(args, 0, "", "")
        clave = "subir" if "--solo-subir" in args else "descargar"
        return subprocess.CompletedProcess(args, self.codigos[clave].pop(0), "", "")


def nada(_):
    pass


def test_todo_bien_descarga_y_sube():
    f = Falso({"descargar": [0], "subir": [0]})
    assert programador.sincronizar("30712345671", f, nada) == "ok"
    assert [x[0] for x in f.llamadas] == ["sync", "sync", "verificar"]


def test_la_descarga_se_reintenta():
    f = Falso({"descargar": [1, 1, 0], "subir": [0]})
    assert programador.sincronizar("30712345671", f, nada) == "ok"


def test_si_hace_falta_una_persona_no_se_reintenta_ni_se_sube():
    f = Falso({"descargar": [2], "subir": []})
    assert programador.sincronizar("30712345671", f, nada) == "requiere_atencion"
    assert len(f.llamadas) == 1


def test_descarga_que_nunca_anda_no_sube():
    f = Falso({"descargar": [1, 1, 1], "subir": []})
    assert programador.sincronizar("30712345671", f, nada) == "falla"
    assert all("--solo-subir" not in a for a in f.llamadas)


def test_la_subida_no_se_reintenta():
    f = Falso({"descargar": [0], "subir": [1]})
    assert programador.sincronizar("30712345671", f, nada) == "falla"
    assert sum("--solo-subir" in a for a in f.llamadas) == 1


def test_pasada_corre_cada_cliente_de_hoy():
    f = Falso({"descargar": [0, 2], "subir": [0]}, hoy='["30712345671", "20123456786"]')
    assert programador.pasada(f, nada) == {"30712345671": "ok", "20123456786": "requiere_atencion"}


def test_proxima_corrida():
    assert programador.proxima_corrida(dt.datetime(2026, 12, 10, 6, 0), 7) == dt.datetime(2026, 12, 10, 7, 0)
    assert programador.proxima_corrida(dt.datetime(2026, 12, 10, 8, 0), 7) == dt.datetime(2026, 12, 11, 7, 0)
