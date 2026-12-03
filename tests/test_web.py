"""Panel web: decide qué se automatiza y por qué medio, sin mostrar secretos."""
import re

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src import config
from src.database.models import Base, Cliente, FuenteCompras, FuenteVentas, LogSync
from src.security import crypto
from src.web.app import create_app


@pytest.fixture
def fabrica(monkeypatch):
    monkeypatch.setattr(config, "FERNET_KEY", crypto.generar_clave())
    motor = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(motor)
    fabrica = sessionmaker(bind=motor, expire_on_commit=False)
    with fabrica() as s:
        s.add(Cliente(cuit="30712345671", razon_social="ACME SA", activo=False, config_xubio={}))
        s.commit()
    return fabrica


@pytest.fixture
def web(fabrica, monkeypatch):
    monkeypatch.delenv("WEB_PASSWORD", raising=False)
    app = create_app(session_factory=fabrica, testing=True)
    return app.test_client()


def _csrf(web) -> str:
    return re.search(r'name="csrf" value="([0-9a-f]+)"', web.get("/").get_data(as_text=True)).group(1)


def _cliente(fabrica, cuit="30712345671") -> Cliente:
    with fabrica() as s:
        return s.scalar(select(Cliente).where(Cliente.cuit == cuit))


def test_lista_los_clientes(web):
    html = web.get("/").get_data(as_text=True)
    assert "ACME SA" in html and "30-71234567-1" in html


def test_activa_ventas_y_elige_medios(web, fabrica):
    r = web.post("/cliente/30712345671", data={
        "csrf": _csrf(web), "ventas": "on", "fuente_ventas": "mis_comprobantes",
        "fuente_compras": "portal_iva_xubio", "dia": "10",
    })
    assert r.status_code == 302
    c = _cliente(fabrica)
    assert c.activo and c.fuente_compras == FuenteCompras.PORTAL_IVA_XUBIO and c.dia_sincronizacion == 10


def test_avisa_lo_que_falta_al_activar(web):
    r = web.post("/cliente/30712345671", data={
        "csrf": _csrf(web), "ventas": "on", "fuente_ventas": "mis_comprobantes",
        "fuente_compras": "ninguna", "dia": "10",
    }, follow_redirects=True)
    assert "le falta Clave Fiscal" in r.get_data(as_text=True)


def test_se_puede_cargar_compras_sin_verificar(web, fabrica):
    web.post("/cliente/30712345671", data={
        "csrf": _csrf(web), "fuente_ventas": "mis_comprobantes",
        "fuente_compras": "mis_comprobantes", "dia": "10",
    })
    assert _cliente(fabrica).fuente_compras == FuenteCompras.MIS_COMPROBANTES


def test_medio_de_compras_desconocido_no_se_guarda(web, fabrica):
    web.post("/cliente/30712345671", data={
        "csrf": _csrf(web), "fuente_ventas": "mis_comprobantes",
        "fuente_compras": "cualquiera", "dia": "10",
    })
    assert _cliente(fabrica).fuente_compras == FuenteCompras.NINGUNA


def test_monitoreo_muestra_la_grilla_con_detalle(web, fabrica):
    from src.database.models import Verificacion
    with fabrica() as s:
        c = s.scalar(select(Cliente))
        s.add(Verificacion(cliente_id=c.id, periodo="2026-01", tipo="ventas", estado="diferencias",
                           origen="emitidos", en_afip=5, en_xubio=4, faltan=["C-00001-00000005"]))
        s.commit()
    html = web.get("/monitoreo?anio=2026").get_data(as_text=True)
    assert "ene-26" in html and "dic-26" in html
    assert 'class="c rojo"' in html
    assert "Faltan en Xubio (1): C-00001-00000005" in html
    assert "En ARCA: 5" in html


def test_dia_fuera_de_rango_no_se_guarda(web, fabrica):
    web.post("/cliente/30712345671", data={
        "csrf": _csrf(web), "fuente_ventas": "mis_comprobantes", "fuente_compras": "ninguna", "dia": "31",
    })
    assert _cliente(fabrica).dia_sincronizacion is None


def test_sin_token_csrf_se_rechaza(web, fabrica):
    web.get("/")
    r = web.post("/cliente/30712345671", data={"ventas": "on", "fuente_ventas": "mis_comprobantes"})
    assert r.status_code == 400
    assert not _cliente(fabrica).activo


def test_credenciales_se_guardan_cifradas_y_no_se_muestran(web, fabrica):
    web.post("/cliente/30712345671/credenciales", data={
        "csrf": _csrf(web), "clave_fiscal_usuario": "20123456786",
        "clave_fiscal_password": "secreta-123", "xubio_client_id": "123456",
        "xubio_secret": "otro-secreto", "producto_xubio_id": "1000001",
    })
    c = _cliente(fabrica)
    assert c.clave_fiscal_usuario == "20123456786"
    assert crypto.descifrar(c.clave_fiscal_password) == "secreta-123"
    assert crypto.descifrar(c.xubio_secret_id) == "otro-secreto"
    assert c.config_xubio["producto_default_id"] == "1000001"
    html = web.get("/").get_data(as_text=True)
    assert "secreta-123" not in html and "otro-secreto" not in html
    assert c.clave_fiscal_password not in html


def test_campos_vacios_no_borran_credenciales(web, fabrica):
    web.post("/cliente/30712345671/credenciales", data={"csrf": _csrf(web), "clave_fiscal_password": "x1"})
    antes = _cliente(fabrica).clave_fiscal_password
    web.post("/cliente/30712345671/credenciales", data={"csrf": _csrf(web), "clave_fiscal_password": ""})
    assert _cliente(fabrica).clave_fiscal_password == antes


def test_usuario_de_clave_fiscal_no_puede_ser_empresa(web, fabrica):
    web.post("/cliente/30712345671/credenciales", data={
        "csrf": _csrf(web), "clave_fiscal_usuario": "30712345671",
    })
    assert _cliente(fabrica).clave_fiscal_usuario is None


def test_alta_entra_sin_automatizar_por_mis_comprobantes(web, fabrica):
    web.post("/alta", data={"csrf": _csrf(web), "cuit": "20-12345678-6", "razon_social": "PEREZ JUAN"})
    c = _cliente(fabrica, "20123456786")
    assert c.fuente_ventas == FuenteVentas.MIS_COMPROBANTES
    assert not c.activo and c.dia_sincronizacion == 10
    assert c.clave_fiscal_usuario == "20123456786"


def test_alta_rechaza_cuit_invalido_y_repetido(web, fabrica):
    web.post("/alta", data={"csrf": _csrf(web), "cuit": "20123456780", "razon_social": "X"})
    web.post("/alta", data={"csrf": _csrf(web), "cuit": "30712345671", "razon_social": "OTRA"})
    with fabrica() as s:
        assert s.query(Cliente).count() == 1


def test_baja_no_borra_nada(web, fabrica):
    with fabrica() as s:
        c = s.scalar(select(Cliente))
        c.activo = True
        s.add(LogSync(cliente_id=c.id, ok=True))
        s.commit()
    web.post("/cliente/30712345671/baja", data={"csrf": _csrf(web)})
    with fabrica() as s:
        assert s.query(Cliente).count() == 1 and s.query(LogSync).count() == 1
    assert not _cliente(fabrica).activo


def test_pide_usuario_y_contrasena(fabrica, monkeypatch):
    monkeypatch.setenv("WEB_PASSWORD", "clave-del-panel")
    monkeypatch.setenv("WEB_USUARIO", "estudio")
    web = create_app(session_factory=fabrica, testing=True).test_client()
    assert web.get("/").status_code == 401
    assert web.get("/", auth=("estudio", "mala")).status_code == 401
    assert web.get("/", auth=("estudio", "clave-del-panel")).status_code == 200


def test_sin_contrasena_no_arranca(fabrica, monkeypatch):
    monkeypatch.delenv("WEB_PASSWORD", raising=False)
    with pytest.raises(RuntimeError, match="WEB_PASSWORD"):
        create_app(session_factory=fabrica)


def test_se_puede_elegir_compras_verificadas_contra_el_libro(web, fabrica):
    web.post("/cliente/30712345671", data={
        "csrf": _csrf(web), "fuente_ventas": "mis_comprobantes",
        "fuente_compras": "libro_iva", "dia": "10",
    })
    c = _cliente(fabrica)
    assert c.fuente_compras == FuenteCompras.LIBRO_IVA
    html = web.get("/").get_data(as_text=True)
    assert "configuración de compras" in html
    # Empresa sin representado verificado en Portal IVA: se avisa.
    assert "Portal IVA de un representado" in html


# --- colores del monitoreo ---

from src.web.app import Carga, celda_manual, color_celda, siguiente_manual  # noqa: E402


def _v(estado, **k):
    from src.database.models import Verificacion
    return Verificacion(estado=estado, **k)


def test_colores_de_ventas_y_compras():
    assert color_celda(_v("ok", en_afip=5), Carga(), True) == ("verde", "5")
    assert color_celda(_v("diferencias", faltan=["x", "y"], sobran=[]), Carga(), True) == ("rojo", "−2")
    assert color_celda(_v("diferencias", faltan=["x"], sobran=[]), Carga(con_error=1), True)[0] == "amarillo"
    assert color_celda(_v("diferencias", faltan=[], sobran=["z"]), Carga(), True)[0] == "amarillo"
    # Sin Xubio: verde si el programa cargó todo, rojo si no
    assert color_celda(_v("sin_xubio", en_afip=3), Carga(subidos=3), True)[0] == "verde"
    assert color_celda(_v("sin_xubio", en_afip=3), Carga(), True) == ("rojo", "−3")
    # Esperando el libro pero ya cargado: verde (no se puede verificar todavía)
    assert color_celda(_v("esperando_libro", en_afip=4), Carga(subidos=4), True)[0] == "verde"
    assert color_celda(None, Carga(), True)[0] == "gris"


def test_mes_en_curso_nunca_es_rojo():
    assert color_celda(_v("diferencias", faltan=["x"], sobran=[]), Carga(pendientes=3), False)[0] == "neutro"
    assert color_celda(None, Carga(subidos=2), False)[0] == "verde"


def test_fila_manual_cicla_y_respeta_el_mes():
    assert celda_manual(None, True, "Banco", 1, 2026)["clase"] == "rojo"
    assert celda_manual(None, False, "Banco", 12, 2026)["clase"] == "neutro"
    assert siguiente_manual(None, True) == "amarillo"
    assert siguiente_manual("amarillo", True) == "verde"
    assert siguiente_manual("verde", True) is None


def test_clic_en_fila_manual(web, fabrica):
    web.post("/monitoreo/fila", data={"csrf": _csrf(web), "cuit": "30712345671", "nombre": "Banco Galicia"})
    from src.database.models import EstadoManual, FilaManual
    with fabrica() as s:
        fila = s.scalar(select(FilaManual))
    html = web.get("/monitoreo?anio=2026").get_data(as_text=True)
    assert "Banco Galicia" in html
    token = re.search(r'name="csrf" content="([0-9a-f]+)"', html).group(1)
    r = web.post("/monitoreo/manual", data={"csrf": token, "fila_id": fila.id, "periodo": "2026-01"})
    assert r.get_json()["clase"] == "amarillo"
    r = web.post("/monitoreo/manual", data={"csrf": token, "fila_id": fila.id, "periodo": "2026-01"})
    assert r.get_json()["clase"] == "verde"
    r = web.post("/monitoreo/manual", data={"csrf": token, "fila_id": fila.id, "periodo": "2026-01"})
    assert r.get_json()["clase"] == "rojo"
    with fabrica() as s:
        assert s.query(EstadoManual).count() == 0


def test_un_solo_guardar_guarda_configuracion_y_credenciales(web, fabrica):
    r = web.post("/cliente/30712345671", data={
        "csrf": _csrf(web), "ventas": "on", "fuente_ventas": "mis_comprobantes",
        "fuente_compras": "ninguna", "dia": "10",
        "xubio_client_id": " 1234 5678 ", "xubio_secret": "secreto-x",
    }, follow_redirects=True)
    c = _cliente(fabrica)
    assert c.activo and c.xubio_client_id == "12345678"
    assert crypto.descifrar(c.xubio_secret_id) == "secreto-x"
    assert "client_id de Xubio, secret de Xubio" in r.get_data(as_text=True)


def test_credencial_invalida_no_guarda_nada(web, fabrica):
    r = web.post("/cliente/30712345671", data={
        "csrf": _csrf(web), "ventas": "on", "fuente_ventas": "mis_comprobantes",
        "fuente_compras": "ninguna", "dia": "10", "xubio_client_id": "abc",
    }, follow_redirects=True)
    assert "no se guardó nada" in r.get_data(as_text=True)
    assert not _cliente(fabrica).activo
