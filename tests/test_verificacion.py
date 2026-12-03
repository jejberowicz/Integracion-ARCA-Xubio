"""Verificación mensual ARCA contra Xubio."""
import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.database.models import Base, Cliente, FuenteCompras, LibroIVAPresentado, Verificacion
from src.verificacion import clave_afip, comparar, listar_xubio, meses_del_anio, verificar_cliente

HOY = dt.date(2026, 3, 15)


def test_clave_usa_tipo_de_xubio_y_letra():
    assert clave_afip(11, 1, 764) == (1, "C-00001-00000764")
    assert clave_afip(13, 1, 5) == (3, "C-00001-00000005")  # NC C


def test_comparar_cuenta_faltantes_y_sobrantes():
    a = [(1, "C-00001-00000001"), (1, "C-00001-00000002")]
    x = [(1, "C-00001-00000002"), (1, "C-00001-00000009")]
    c = comparar(a, x)
    assert c.faltan == ["C-00001-00000001"] and c.sobran == ["C-00001-00000009"]
    assert not c.coincide


def test_mismo_numero_de_dos_proveedores_cuenta_dos_veces():
    k = (1, "B-00001-00000010")
    assert comparar([k, k], [k]).faltan == ["B-00001-00000010"]


def test_los_no_cargables_no_son_faltantes():
    k = (1, "B-01240-00160571")
    c = comparar([k], [], {k})
    assert c.coincide and c.no_cargables == ["B-01240-00160571"]


def test_meses_cerrados_del_anio():
    assert meses_del_anio(2026, HOY) == [(2026, 1), (2026, 2)]


def test_listar_xubio_parte_el_rango_si_llega_al_tope():
    pedidos = []

    def get(ruta, params):
        pedidos.append(params)
        d = dt.date.fromisoformat(params["fechaDesde"])
        h = dt.date.fromisoformat(params["fechaHasta"])
        dias = (h - d).days + 1
        return [{"n": i} for i in range(60 * dias)] if dias > 1 else [{"n": i} for i in range(60)]

    items = listar_xubio(get, "/x", dt.date(2026, 1, 1), dt.date(2026, 1, 4))
    assert len(items) == 240 and len(pedidos) > 1


# --- de punta a punta con fuentes falsas ---

@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def cbte(fecha, nro, tipo=11, total="100", trib="0"):
    return SimpleNamespace(tipo_cbte=tipo, pto_vta=1, nro=nro, fecha=fecha,
                           imp_total=Decimal(total), imp_trib=Decimal(trib))


class ArcaFalsa:
    def __init__(self, ventas, recibidas):
        self._v, self._r = ventas, recibidas

    def ventas(self, anio, mes):
        return [clave_afip(c.tipo_cbte, c.pto_vta, c.nro) for c in self._v if (c.fecha.year, c.fecha.month) == (anio, mes)]

    def recibidas(self, anio, mes):
        return [c for c in self._r if (c.fecha.year, c.fecha.month) == (anio, mes)]


class XubioFalso:
    def __init__(self, ventas, compras):
        self.datos = {"/comprobanteVentaBean": ventas, "/comprobanteCompraBean": compras}

    def get(self, ruta, params):
        d, h = params["fechaDesde"], params["fechaHasta"]
        return [i for i in self.datos[ruta] if d <= i["fecha"] <= h]


def item(fecha, numero, tipo=1):
    return {"fecha": fecha, "numeroDocumento": numero, "tipo": tipo}


def test_verifica_mes_a_mes(session):
    c = Cliente(cuit="20123456786", razon_social="PEREZ", xubio_client_id="1", xubio_secret_id="s",
                fuente_compras=FuenteCompras.MIS_COMPROBANTES, config_xubio={})
    session.add(c); session.flush()
    arca = ArcaFalsa(
        ventas=[cbte(dt.date(2026, 1, 5), 1), cbte(dt.date(2026, 2, 5), 2)],
        recibidas=[cbte(dt.date(2026, 1, 9), 7, tipo=6), cbte(dt.date(2026, 2, 9), 8, tipo=6, total="5", trib="5")],
    )
    xubio = XubioFalso(
        ventas=[item("2026-01-05", "C-00001-00000001")],               # falta la de febrero
        compras=[item("2026-01-09", "B-00001-00000007")],               # la de febrero no es cargable
    )
    cuenta = verificar_cliente(session, c, 2026, hoy=HOY, arca=arca, xubio=xubio)
    estados = {(v.periodo, v.tipo): v for v in session.query(Verificacion)}
    assert estados[("2026-01", "ventas")].estado == Verificacion.OK
    assert estados[("2026-02", "ventas")].estado == Verificacion.DIFERENCIAS
    assert estados[("2026-02", "ventas")].faltan == ["C-00001-00000002"]
    assert estados[("2026-02", "compras")].estado == Verificacion.OK
    assert estados[("2026-02", "compras")].no_cargables == ["B-00001-00000008"]
    assert cuenta["ventas_ok"] == 1 and cuenta["ventas_diferencias"] == 1


def test_sin_xubio_cuenta_solo_arca(session):
    c = Cliente(cuit="20123456786", razon_social="PEREZ", config_xubio={})
    session.add(c); session.flush()
    arca = ArcaFalsa([cbte(dt.date(2026, 1, 5), 1)], [])
    verificar_cliente(session, c, 2026, hoy=dt.date(2026, 2, 3), arca=arca)
    v = session.query(Verificacion).filter_by(tipo="ventas").one()
    assert v.estado == Verificacion.SIN_XUBIO and v.en_afip == 1


def test_con_libro_sin_presentar_queda_esperando(session):
    c = Cliente(cuit="20123456786", razon_social="PEREZ", clave_fiscal_usuario="20123456786",
                clave_fiscal_password="x", xubio_client_id="1", xubio_secret_id="s",
                fuente_compras=FuenteCompras.LIBRO_IVA, config_xubio={})
    session.add(c); session.flush()

    class PortalSinLibros:
        def libros_de_compras(self, cliente, periodos):
            return {p: None for p in periodos}

    verificar_cliente(session, c, 2026, hoy=dt.date(2026, 2, 3), arca=ArcaFalsa([], []),
                      xubio=XubioFalso([], []), portal=PortalSinLibros())
    v = session.query(Verificacion).filter_by(tipo="compras").one()
    assert v.estado == Verificacion.ESPERANDO_LIBRO


def test_error_de_arca_queda_registrado(session):
    c = Cliente(cuit="20123456786", razon_social="PEREZ", config_xubio={})
    session.add(c); session.flush()

    class ArcaRota:
        def ventas(self, *a):
            raise RuntimeError("login falló")

        def recibidas(self, *a):
            raise RuntimeError("login falló")

    verificar_cliente(session, c, 2026, hoy=dt.date(2026, 2, 3), arca=ArcaRota())
    assert {v.estado for v in session.query(Verificacion)} == {Verificacion.ERROR}


def test_ventas_se_comparan_contra_el_libro_y_avisan_si_emitidos_difiere(session):
    c = Cliente(cuit="20123456786", razon_social="PEREZ", clave_fiscal_usuario="20123456786",
                clave_fiscal_password="x", xubio_client_id="1", xubio_secret_id="s",
                fuente_compras=FuenteCompras.LIBRO_IVA, config_xubio={})
    session.add(c); session.flush()
    session.add(LibroIVAPresentado(
        cliente_id=c.id, periodo="2026-01", cantidad=0, compras=[], cantidad_ventas=1,
        ventas=[{"tipo_cbte": 11, "pto_vta": 1, "nro": 1, "emisor_cuit": "", "fecha": None, "total": None}],
    ))
    session.flush()
    arca = ArcaFalsa(ventas=[cbte(dt.date(2026, 1, 5), 1), cbte(dt.date(2026, 1, 6), 2)], recibidas=[])
    xubio = XubioFalso(ventas=[item("2026-01-05", "C-00001-00000001")], compras=[])
    verificar_cliente(session, c, 2026, hoy=dt.date(2026, 2, 3), arca=arca, xubio=xubio, portal=object())
    v = session.query(Verificacion).filter_by(tipo="ventas").one()
    assert v.origen == "libro_iva" and v.estado == Verificacion.OK
    assert "no están en el libro: C-00001-00000002" in v.detalle
