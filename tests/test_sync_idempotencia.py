"""La sincronización tiene que poder correrse dos veces sin duplicar nada."""
import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.afip.base import AlicuotaIVA, ComprobanteNormalizado
from src.database.models import Base, Cliente, Comprobante, EstadoSync, FuenteVentas
from src.sync import _persistir


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture
def cliente(session):
    c = Cliente(
        cuit="30712345678",
        razon_social="Test SA",
        fuente_ventas=FuenteVentas.WSFE,
        key_path="test.key",
        crt_path="test.crt",
    )
    session.add(c)
    session.flush()
    return c


def comprobante(nro=1):
    return ComprobanteNormalizado(
        tipo_cbte=1,
        pto_vta=3,
        nro=nro,
        fecha=dt.date(2026, 3, 5),
        imp_total=Decimal("12100.00"),
        imp_neto=Decimal("10000.00"),
        imp_iva=Decimal("2100.00"),
        alicuotas_iva=[AlicuotaIVA(5, Decimal("10000.00"), Decimal("2100.00"))],
        fuente="wsfe",
    )


def test_primera_carga_lo_inserta(session, cliente):
    assert _persistir(session, cliente, comprobante()) is True
    session.flush()
    assert session.query(Comprobante).count() == 1


def test_segunda_carga_no_duplica(session, cliente):
    _persistir(session, cliente, comprobante())
    session.flush()
    assert _persistir(session, cliente, comprobante()) is False
    session.flush()
    assert session.query(Comprobante).count() == 1


def test_numeros_distintos_conviven(session, cliente):
    for nro in (1, 2, 3):
        _persistir(session, cliente, comprobante(nro))
    session.flush()
    assert session.query(Comprobante).count() == 3


def test_arranca_pendiente_y_guarda_las_alicuotas(session, cliente):
    _persistir(session, cliente, comprobante())
    session.flush()
    guardado = session.query(Comprobante).one()
    assert guardado.estado_sync == EstadoSync.PENDIENTE
    assert guardado.xubio_id is None
    assert guardado.alicuotas_iva == [
        {"id": 5, "base_imp": "10000.00", "importe": "2100.00"}
    ]


# --- No duplicar lo que ya está en Xubio ---

class XubioFalso:
    """Stub del cliente: responde qué comprobantes ya están cargados."""

    def __init__(self, existentes=None, mas_antiguo=None):
        self.existentes = existentes or {}
        self.mas_antiguo = mas_antiguo
        self.subidos = []

    def existente_en_xubio(self, cbte):
        from src.xubio.mapeo import numero_formateado

        numero = numero_formateado(cbte)
        if numero in self.existentes:
            return "existe", self.existentes[numero]
        if self.mas_antiguo and cbte.fecha < self.mas_antiguo:
            return "sin_certeza", None
        return "no_existe", None

    def subir_comprobante(self, cbte):
        self.subidos.append(cbte)
        return "nuevo-123"


@pytest.fixture
def guardado(session, cliente):
    from src.sync import _persistir

    _persistir(session, cliente, comprobante(nro=747))
    session.flush()
    return session.query(Comprobante).one()


def test_no_sube_lo_que_ya_esta_en_xubio(session, cliente, guardado, monkeypatch):
    from src import sync

    falso = XubioFalso(existentes={"A-00003-00000747": "9000002"})
    monkeypatch.setattr(sync, "XubioClient", lambda c: falso)

    resultado = sync.Resultado()
    sync.subir(session, cliente, resultado)

    # Lo importante: no se creó nada en la contabilidad del cliente.
    assert falso.subidos == []
    assert resultado.ya_estaban == 1
    assert resultado.subidos == 0
    assert guardado.estado_sync == EstadoSync.SUBIDO
    assert guardado.xubio_id == "9000002"


def test_sube_lo_que_no_esta(session, cliente, guardado, monkeypatch):
    from src import sync

    falso = XubioFalso()
    monkeypatch.setattr(sync, "XubioClient", lambda c: falso)

    resultado = sync.Resultado()
    sync.subir(session, cliente, resultado)

    assert len(falso.subidos) == 1
    assert resultado.subidos == 1
    assert guardado.xubio_id == "nuevo-123"


def test_ante_la_duda_no_sube(session, cliente, guardado, monkeypatch):
    from src import sync

    # El comprobante es anterior a lo que la API de Xubio devuelve, así que no
    # se puede saber si ya está. Duplicar es peor que dejarlo pendiente.
    falso = XubioFalso(mas_antiguo=dt.date(2026, 12, 1))
    monkeypatch.setattr(sync, "XubioClient", lambda c: falso)

    resultado = sync.Resultado()
    sync.subir(session, cliente, resultado)

    assert falso.subidos == []
    assert resultado.sin_certeza == 1
    assert guardado.estado_sync == EstadoSync.ERROR
    assert "No se pudo confirmar" in guardado.error_sync


# --- Calendario por cliente ---

from src.sync import corresponde_sincronizar  # noqa: E402


def con_calendario(dia=None, ultima=None):
    return Cliente(
        cuit="30712345671", razon_social="ACME SA",
        fuente_ventas=FuenteVentas.WSFE, key_path="a.key", crt_path="a.crt",
        dia_sincronizacion=dia, last_sync=ultima,
    )


def test_sin_dia_configurado_se_sincroniza_siempre():
    assert corresponde_sincronizar(con_calendario(), dt.date(2026, 8, 3))
    assert corresponde_sincronizar(con_calendario(), dt.date(2026, 8, 25))


def test_antes_del_dia_no_le_toca():
    assert not corresponde_sincronizar(con_calendario(dia=10), dt.date(2026, 8, 9))


def test_el_dia_justo_le_toca():
    assert corresponde_sincronizar(con_calendario(dia=10), dt.date(2026, 8, 10))


def test_no_se_repite_dentro_del_mismo_mes():
    cliente = con_calendario(dia=10, ultima=dt.datetime(2026, 8, 10, 7, 0))
    assert not corresponde_sincronizar(cliente, dt.date(2026, 8, 11))
    assert not corresponde_sincronizar(cliente, dt.date(2026, 8, 28))


def test_una_corrida_perdida_se_recupera_al_dia_siguiente():
    # La máquina estuvo apagada el 10: el 11 tiene que correr igual, en vez de
    # esperar al mes que viene.
    cliente = con_calendario(dia=10, ultima=dt.datetime(2026, 7, 10, 7, 0))
    assert corresponde_sincronizar(cliente, dt.date(2026, 8, 11))


def test_al_mes_siguiente_vuelve_a_tocar():
    cliente = con_calendario(dia=10, ultima=dt.datetime(2026, 8, 10, 7, 0))
    assert corresponde_sincronizar(cliente, dt.date(2026, 9, 10))


def test_last_sync_con_zona_horaria_no_rompe():
    cliente = con_calendario(
        dia=10, ultima=dt.datetime(2026, 8, 10, 7, 0, tzinfo=dt.timezone.utc)
    )
    assert not corresponde_sincronizar(cliente, dt.date(2026, 8, 11))


# --- Período que cubre cada corrida ---

from src.sync import rango_por_defecto  # noqa: E402


def test_con_dia_se_carga_el_mes_cerrado_anterior():
    # El 10 de noviembre se carga octubre entero, y nada de noviembre.
    cliente = con_calendario(dia=10, ultima=dt.datetime(2026, 10, 10, 7, 0))
    assert rango_por_defecto(cliente, hoy=dt.date(2026, 11, 10)) == (
        dt.date(2026, 10, 1), dt.date(2026, 10, 31)
    )


def test_con_dia_y_sin_sync_previo_se_carga_el_mes_anterior():
    cliente = con_calendario(dia=10)
    assert rango_por_defecto(cliente, hoy=dt.date(2027, 1, 12)) == (
        dt.date(2026, 12, 1), dt.date(2026, 12, 31)
    )


def test_con_dia_un_mes_perdido_se_recupera_en_la_misma_corrida():
    # El último sync fue el 10/09 (cubrió agosto): octubre no se corrió nunca.
    cliente = con_calendario(dia=10, ultima=dt.datetime(2026, 9, 10, 7, 0))
    assert rango_por_defecto(cliente, hoy=dt.date(2026, 11, 10)) == (
        dt.date(2026, 9, 1), dt.date(2026, 10, 31)
    )


def test_con_dia_el_mes_en_curso_no_se_toca_aunque_haya_sync_en_el_mes():
    cliente = con_calendario(dia=10, ultima=dt.datetime(2026, 11, 26, 7, 0))
    desde, hasta = rango_por_defecto(cliente, hoy=dt.date(2026, 11, 27))
    assert hasta == dt.date(2026, 10, 31)


def test_sin_dia_va_desde_el_ultimo_sync_hasta_hoy():
    cliente = con_calendario(ultima=dt.datetime(2026, 8, 20, 7, 0))
    assert rango_por_defecto(cliente, hoy=dt.date(2026, 8, 25)) == (
        dt.date(2026, 8, 19), dt.date(2026, 8, 25)
    )
