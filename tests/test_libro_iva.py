"""Compras verificadas contra el Libro IVA presentado (fuente 'libro_iva')."""
import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.afip.portal_iva import (
    CompraLibro, LibroIVA, elegir_presentacion, parsear_compras, parsear_fila_listado,
)
from src.database.models import (
    Base, Cliente, ComprobanteCompra, EstadoSync, FuenteCompras, LibroIVAPresentado,
)
from src.sync import (
    Resultado, compras_pendientes, conciliar_con_libro, meses_cerrados, periodos_sin_libro,
    sincronizar_cliente, subir_compras,
)

HOY = dt.date(2026, 12, 12)
CUIT_PROV = "30500010912"


# --- lectura del listado y de la tabla ---

def test_periodo_no_se_confunde_con_el_mes_de_una_fecha():
    # El error que hubo a mano: "07/2026" aparece dentro de "13/07/2026".
    fila = parsear_fila_listado(0, "F2084\t06/2026\tDJ Original\t13/07/2026\tRECTIFICAR")
    assert fila.periodo == (2026, 6)
    assert fila.presentado_el == dt.date(2026, 7, 13)
    assert fila.secuencia == "DJ Original"


def test_con_rectificativa_vale_la_ultima_presentacion():
    filas = [
        parsear_fila_listado(0, "F2084\t10/2026\tDJ Rectificativa 1\t20/11/2026"),
        parsear_fila_listado(1, "F2084\t10/2026\tDJ Original\t12/11/2026"),
        parsear_fila_listado(2, "F2084\t09/2026\tDJ Original\t13/10/2026"),
    ]
    assert elegir_presentacion(filas, (2026, 10)).indice == 0
    assert elegir_presentacion(filas, (2026, 11)) is None


def test_parsea_las_filas_del_datatable():
    fila = ["01/10/2026", "6", None, "93", "2134327"] + [None] * 6 + [CUIT_PROV, "PROVEEDOR SA"] + [None] * 10 + ["9863.31"]
    (c,) = parsear_compras([fila])
    assert c.clave == (6, 93, 2134327, CUIT_PROV)
    assert c.fecha == dt.date(2026, 10, 1) and c.total == Decimal("9863.31")


def test_meses_cerrados_excluye_el_mes_en_curso():
    assert meses_cerrados(dt.date(2026, 11, 1), dt.date(2026, 12, 20), HOY) == [(2026, 11)]


# --- conciliación ---

@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture
def cliente(session):
    c = Cliente(
        cuit="20123456786", razon_social="PEREZ JUAN", clave_fiscal_usuario="20123456786",
        clave_fiscal_password="x", fuente_compras=FuenteCompras.LIBRO_IVA,
        dia_sincronizacion=10, config_xubio={},
    )
    session.add(c)
    session.flush()
    return c


def compra(session, cliente, nro, estado=EstadoSync.PENDIENTE, total="100.00", trib="0"):
    c = ComprobanteCompra(
        cliente_id=cliente.id, emisor_cuit=CUIT_PROV, tipo_cbte=6, pto_vta=1, nro=nro,
        fecha=dt.date(2026, 11, 5), imp_total=Decimal(total), imp_trib=Decimal(trib),
        fuente="mis_comprobantes", estado_sync=estado,
    )
    session.add(c)
    session.flush()
    return c


class PortalFalso:
    def __init__(self, libros):
        self.libros = libros
        self.pedidos = []

    def libros_de_compras(self, cliente, periodos):
        self.pedidos.append(list(periodos))
        return {p: self.libros.get(p) for p in periodos}


def libro_nov(*nros):
    return LibroIVA((2026, 11), dt.date(2026, 12, 11), "DJ Original",
                    [CompraLibro(6, 1, n, CUIT_PROV) for n in nros])


def test_solo_se_suben_las_del_libro(session, cliente):
    a, b = compra(session, cliente, 1), compra(session, cliente, 2)
    r = Resultado()
    conciliar_con_libro(session, cliente, dt.date(2026, 11, 1), dt.date(2026, 11, 30), r,
                        PortalFalso({(2026, 11): libro_nov(1)}), HOY)
    assert a.en_libro_iva is True
    assert b.en_libro_iva is False and b.estado_sync == EstadoSync.IGNORADO
    assert r.compras_fuera_del_libro == 1
    assert compras_pendientes(session, cliente) == [a]


def test_sin_conciliar_no_se_sube_nada(session, cliente):
    compra(session, cliente, 1)
    assert compras_pendientes(session, cliente) == []


def test_libro_no_presentado_queda_esperando(session, cliente):
    compra(session, cliente, 1)
    r = Resultado()
    conciliar_con_libro(session, cliente, dt.date(2026, 11, 1), dt.date(2026, 11, 30), r,
                        PortalFalso({}), HOY)
    assert r.compras_esperando_libro == ["2026-11"]
    assert compras_pendientes(session, cliente) == []
    assert periodos_sin_libro(session, cliente, dt.date(2026, 11, 1), dt.date(2026, 11, 30), HOY) == ["2026-11"]


def test_un_libro_ya_leido_no_se_vuelve_a_pedir(session, cliente):
    portal = PortalFalso({(2026, 11): libro_nov(1)})
    for _ in range(2):
        conciliar_con_libro(session, cliente, dt.date(2026, 11, 1), dt.date(2026, 11, 30),
                            Resultado(), portal, HOY)
    assert portal.pedidos == [[(2026, 11)]]
    assert session.query(LibroIVAPresentado).count() == 1


def test_avisa_lo_del_libro_que_falta_en_recibidos_y_lo_subido_de_mas(session, cliente):
    compra(session, cliente, 1, estado=EstadoSync.SUBIDO)
    r = Resultado()
    conciliar_con_libro(session, cliente, dt.date(2026, 11, 1), dt.date(2026, 11, 30), r,
                        PortalFalso({(2026, 11): libro_nov(2)}), HOY)
    texto = "\n".join(r.avisos)
    assert "está en Xubio pero no en el Libro IVA de 11/2026" in texto
    assert "En el Libro IVA de 11/2026 pero no en Recibidos" in texto and "00000002" in texto


def test_compra_sin_importe_neto_es_aviso_y_no_falla(session, cliente):
    c = compra(session, cliente, 1, total="2037.89", trib="2037.89")
    c.en_libro_iva = True

    class XubioQueNoDebeLlamarse:
        def existente_compra(self, _):
            raise AssertionError("no tendría que consultar Xubio")

    r = Resultado()
    subir_compras(session, cliente, r, XubioQueNoDebeLlamarse())
    assert r.compras_fallidas == 0 and r.avisos
    assert compras_pendientes(session, cliente) == []


def test_last_sync_no_avanza_mientras_falta_el_libro(session, cliente, monkeypatch):
    import src.sync as sync

    monkeypatch.setattr(sync, "descargar", lambda *a, **k: None)
    monkeypatch.setattr(sync, "subir", lambda *a, **k: None)
    monkeypatch.setattr(sync, "descargar_compras", lambda *a, **k: None)
    monkeypatch.setattr(sync, "subir_compras", lambda *a, **k: None)
    monkeypatch.setattr(
        sync, "conciliar_con_libro",
        lambda s, c, d, h, r, **k: r.compras_esperando_libro.append("2026-11"),
    )
    r = sincronizar_cliente(session, cliente, dt.date(2026, 11, 1), dt.date(2026, 11, 30))
    assert r.ok and cliente.last_sync is None
    assert "esperando Libro IVA de 2026-11" in r.resumen()


def test_ventas_agrupadas_en_rango_se_expanden():
    fila = ["01/10/2026", "6", None, "2", "100", "103"] + [None] * 5 + ["", "CONSUMIDOR FINAL"] + [None] * 10 + ["400.00"]
    ventas = parsear_compras([fila], expandir_rangos=True)
    assert [v.nro for v in ventas] == [100, 101, 102, 103]
    assert parsear_compras([fila])[0].nro == 100  # sin expandir: una sola
