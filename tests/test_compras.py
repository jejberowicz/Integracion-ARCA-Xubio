"""Compras: CSV de Recibidos, persistencia, armado para Xubio y subida.

Datos ficticios. El encabezado es el que devuelve el portal en la solapa
Recibidos: trae las columnas del emisor *y* las del receptor, que es el propio
cliente.
"""
import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.afip.mis_comprobantes import ErrorMisComprobantes, MisComprobantes
from src.database.models import (
    Base,
    Cliente,
    ComprobanteCompra,
    EstadoSync,
    FuenteCompras,
    FuenteVentas,
)
from src.sync import Resultado, _persistir_compra, subir_compras
from src.xubio import mapeo
from src.xubio.client import TOPE_LISTADO, ErrorXubio, XubioClient

CLIENTE_CUIT = "20123456786"
PROVEEDOR_A = "30712345671"
PROVEEDOR_B = "30500010912"

ENCABEZADO = (
    '"Fecha de Emisión";"Tipo de Comprobante";"Punto de Venta";"Número Desde";'
    '"Número Hasta";"Cód. Autorización";"Tipo Doc. Emisor";"Nro. Doc. Emisor";'
    '"Denominación Emisor";"Tipo Doc. Receptor";"Nro. Doc. Receptor";"Tipo Cambio";'
    '"Moneda";"Imp. Neto Gravado IVA 0%";"IVA 2,5%";"Imp. Neto Gravado IVA 2,5%";'
    '"IVA 5%";"Imp. Neto Gravado IVA 5%";"IVA 10,5%";"Imp. Neto Gravado IVA 10,5%";'
    '"IVA 21%";"Imp. Neto Gravado IVA 21%";"IVA 27%";"Imp. Neto Gravado IVA 27%";'
    '"Imp. Neto Gravado Total";"Imp. Neto No Gravado";"Imp. Op. Exentas";'
    '"Otros Tributos";"Total IVA";"Imp. Total"'
)

# Factura B de un proveedor, con una percepción de 30 en "Otros Tributos".
FACTURA_B = (
    f"05/08/2026;6;92;1234;1234;71234567890123;80;{PROVEEDOR_A};PROVEEDOR UNO SA;"
    f"80;{CLIENTE_CUIT};1,00;$;;;;;;;;2100,00;10000,00;;;"
    "10000,00;0,00;0,00;30,00;2100,00;12130,00"
)

# Mismo tipo, punto de venta y número, pero de otro proveedor.
FACTURA_B_OTRO = (
    f"06/08/2026;6;92;1234;1234;71234567890124;80;{PROVEEDOR_B};PROVEEDOR DOS SRL;"
    f"80;{CLIENTE_CUIT};1,00;$;;;;;;;;;;;;"
    "0,00;0,00;0,00;0,00;0,00;500,00"
)


def escribir(tmp_path, filas, encabezado=ENCABEZADO):
    ruta = tmp_path / "compras.csv"
    ruta.write_text("\n".join([encabezado, *filas]) + "\n", encoding="utf-8")
    return ruta


# --- CSV de Recibidos ---

def test_la_contraparte_es_el_emisor_y_no_el_receptor(tmp_path):
    compra = next(
        MisComprobantes().importar_csv(escribir(tmp_path, [FACTURA_B]), recibidos=True)
    )
    assert compra.doc_nro == PROVEEDOR_A
    assert compra.receptor_nombre == "PROVEEDOR UNO SA"
    assert compra.doc_tipo == 80


def test_campos_e_importes_de_la_compra(tmp_path):
    compra = next(
        MisComprobantes().importar_csv(escribir(tmp_path, [FACTURA_B]), recibidos=True)
    )
    assert (compra.tipo_cbte, compra.pto_vta, compra.nro) == (6, 92, 1234)
    assert compra.fecha == dt.date(2026, 8, 5)
    assert compra.imp_total == Decimal("12130.00")
    assert compra.imp_trib == Decimal("30.00")
    assert compra.imp_iva == Decimal("2100.00")


def test_sin_columna_del_emisor_no_se_puede_leer_como_compra(tmp_path):
    # Un CSV de Emitidos no tiene emisor: leerlo como compras sería cargar
    # las ventas a nombre de los clientes.
    sin_emisor = ENCABEZADO.replace('"Nro. Doc. Emisor"', '"Otra Cosa"')
    with pytest.raises(ErrorMisComprobantes):
        list(
            MisComprobantes().importar_csv(
                escribir(tmp_path, [FACTURA_B], sin_emisor), recibidos=True
            )
        )


# --- Persistencia ---

@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture
def cliente(session):
    c = Cliente(
        cuit=CLIENTE_CUIT,
        razon_social="Cliente Exento",
        fuente_ventas=FuenteVentas.MIS_COMPROBANTES,
        fuente_compras=FuenteCompras.MIS_COMPROBANTES,
        clave_fiscal_usuario=CLIENTE_CUIT,
        clave_fiscal_password="cifrada",
        config_xubio={
            "compras": {"modo": "sin_iva", "producto_id": "111", "percepcion_id": "-130"}
        },
    )
    session.add(c)
    session.flush()
    return c


def _compras(tmp_path, filas):
    return list(MisComprobantes().importar_csv(escribir(tmp_path, filas), recibidos=True))


def test_cargar_dos_veces_no_duplica(session, cliente, tmp_path):
    (compra,) = _compras(tmp_path, [FACTURA_B])
    assert _persistir_compra(session, cliente, compra) is True
    session.flush()
    assert _persistir_compra(session, cliente, compra) is False
    session.flush()
    assert session.query(ComprobanteCompra).count() == 1


def test_mismo_numero_de_dos_proveedores_conviven(session, cliente, tmp_path):
    for compra in _compras(tmp_path, [FACTURA_B, FACTURA_B_OTRO]):
        assert _persistir_compra(session, cliente, compra) is True
    session.flush()
    assert {c.emisor_cuit for c in session.query(ComprobanteCompra)} == {
        PROVEEDOR_A, PROVEEDOR_B,
    }


# --- Payload ---

def compra(tipo=6, total="12130.00", trib="30.00", **extra):
    datos = dict(
        cliente_id=1, emisor_cuit=PROVEEDOR_A, emisor_nombre="PROVEEDOR UNO SA",
        tipo_cbte=tipo, pto_vta=92, nro=1234, fecha=dt.date(2026, 8, 5),
        imp_total=Decimal(total), imp_trib=Decimal(trib), moneda="PES",
        cotizacion=Decimal("1"), fuente="mis_comprobantes",
    )
    datos.update(extra)
    return ComprobanteCompra(**datos)


def test_payload_con_la_forma_de_las_compras_reales():
    p = mapeo.armar_payload_compra(compra(), proveedor_id=55, producto_id="111",
                                   percepcion_id="-130")
    assert p["tipo"] == 1
    assert p["numeroDocumento"] == "B-00092-00001234"
    assert p["proveedor"] == {"ID": 55}
    # Xubio ignora el punto de venta en el alta: va solo dentro del número.
    assert "puntoVenta" not in p
    assert "provincia" not in p
    assert p["fecha"] == p["fechaComprobante"] == p["fechaFiscal"] == p["fechaVto"] == "2026-08-05"
    assert p["cotizacion"] == 1 and isinstance(p["cotizacion"], int)
    assert p["importetotal"] == 12130.0
    assert p["importeGravado"] == 12100.0
    assert p["importeImpuestos"] == 30.0

    (item,) = p["transaccionProductoItems"]
    assert item["producto"] == {"ID": 111}
    assert item["importe"] == item["precio"] == item["total"] == 12100.0
    assert item["iva"] == 0.0

    assert p["transaccionPercepcionItems"] == [
        {"percepcionImpuesto": {"ID": -130}, "importe": 30.0}
    ]


def test_lleva_la_provincia_del_proveedor_si_se_conoce():
    p = mapeo.armar_payload_compra(compra(), 55, "111", "-130", provincia_id=43)
    assert p["provincia"] == {"ID": 43}


def test_sin_tributos_no_lleva_percepciones():
    p = mapeo.armar_payload_compra(compra(total="500.00", trib="0"), 55, "111", None)
    assert p["transaccionPercepcionItems"] == []
    assert p["importeImpuestos"] == 0.0


def test_nota_de_credito_va_con_tipo_3_e_importes_positivos():
    p = mapeo.armar_payload_compra(compra(tipo=8, total="500.00", trib="0"), 55, "111", None)
    assert p["tipo"] == 3
    assert p["importetotal"] == 500.0


def test_liquidacion_b_va_con_tipo_17_y_letra_b():
    # Como la carga el importador de Portal IVA de Xubio.
    p = mapeo.armar_payload_compra(
        compra(tipo=64, total="6400.00", trib="0", pto_vta=1009, nro=20810), 55, "111", None
    )
    assert p["tipo"] == 17
    assert p["numeroDocumento"] == "B-01009-00020810"


def test_tributos_sin_percepcion_configurada_no_se_sube():
    with pytest.raises(mapeo.ErrorMapeo, match="falta configurar las compras"):
        mapeo.armar_payload_compra(compra(), 55, "111", None)


def test_sin_producto_configurado_no_se_sube():
    with pytest.raises(mapeo.ErrorMapeo, match="Falta configurar las compras"):
        mapeo.armar_payload_compra(compra(), 55, None, "-130")


def test_proveedor_nuevo_con_cuit_formateado():
    datos = mapeo.datos_proveedor_xubio(compra())
    assert datos["cuit"] == "30-71234567-1"
    assert datos["identificacionTributaria"] == {"ID": 9}
    assert len(datos["nombre"]) <= 30
    # Xubio exige la categoría fiscal; una factura B la emite un inscripto.
    assert datos["categoriaFiscal"] == {"ID": 1}


def test_quien_emite_factura_c_se_da_de_alta_como_monotributista():
    assert mapeo.datos_proveedor_xubio(compra(tipo=11))["categoriaFiscal"] == {"ID": 4}


# --- Control de duplicados contra Xubio ---

class XubioDeMentira(XubioClient):
    """XubioClient sin red: el listado del día y los proveedores son fijos."""

    def __init__(self, del_dia, proveedores=None):
        self._compras_por_dia = {}
        self._proveedores_por_cuit = dict(proveedores or {})
        self.del_dia = del_dia

    def get(self, ruta, params=None):
        return self.del_dia


def test_misma_compra_ya_cargada():
    x = XubioDeMentira(
        [{"numeroDocumento": "B-00092-00001234", "proveedor": {"ID": 55},
          "importetotal": 999.0, "transaccionid": 7}],
        proveedores={PROVEEDOR_A: 55},
    )
    assert x.existente_compra(compra()) == ("existe", 7)


def test_mismo_numero_pero_otro_proveedor_y_otro_total_no_es_la_misma():
    x = XubioDeMentira(
        [{"numeroDocumento": "B-00092-00001234", "proveedor": {"ID": 99},
          "importetotal": 1.0, "transaccionid": 7}],
        proveedores={PROVEEDOR_A: 55},
    )
    assert x.existente_compra(compra()) == ("no_existe", None)


def test_proveedor_sin_cuit_en_xubio_se_reconoce_por_el_total():
    x = XubioDeMentira(
        [{"numeroDocumento": "B-00092-00001234", "proveedor": {"ID": 99},
          "importetotal": 12130.0, "transaccionid": 7}],
    )
    assert x.existente_compra(compra()) == ("existe", 7)


def test_listado_del_dia_recortado_no_da_certeza():
    otras = [{"numeroDocumento": f"B-00001-{i:08d}", "importetotal": 1.0}
             for i in range(TOPE_LISTADO)]
    assert XubioDeMentira(otras).existente_compra(compra()) == ("sin_certeza", None)


# --- Subida ---

class XubioFalso:
    def __init__(self, estados, falla=None):
        self.estados = estados
        self.falla = falla
        self.subidas = []

    def existente_compra(self, c):
        return self.estados.get(c.emisor_cuit, ("no_existe", None))

    def subir_compra(self, c):
        if self.falla:
            raise ErrorXubio(self.falla)
        self.subidas.append(c)
        return "900"


def _cargar(session, cliente, tmp_path):
    for c in _compras(tmp_path, [FACTURA_B, FACTURA_B_OTRO]):
        _persistir_compra(session, cliente, c)
    session.flush()


def test_sube_las_nuevas_y_no_duplica_las_que_ya_estaban(session, cliente, tmp_path):
    _cargar(session, cliente, tmp_path)
    falso = XubioFalso({PROVEEDOR_B: ("existe", 42)})
    resultado = Resultado(con_compras=True)

    subir_compras(session, cliente, resultado, xubio=falso)

    assert [c.emisor_cuit for c in falso.subidas] == [PROVEEDOR_A]
    assert (resultado.compras_subidas, resultado.compras_ya_estaban) == (1, 1)
    estados = {c.emisor_cuit: (c.estado_sync, c.xubio_id) for c in session.query(ComprobanteCompra)}
    assert estados == {
        PROVEEDOR_A: (EstadoSync.SUBIDO, "900"),
        PROVEEDOR_B: (EstadoSync.SUBIDO, "42"),
    }


def test_sin_certeza_no_se_sube(session, cliente, tmp_path):
    _cargar(session, cliente, tmp_path)
    falso = XubioFalso({PROVEEDOR_A: ("sin_certeza", None), PROVEEDOR_B: ("sin_certeza", None)})
    resultado = Resultado(con_compras=True)

    subir_compras(session, cliente, resultado, xubio=falso)

    assert falso.subidas == []
    assert resultado.compras_sin_certeza == 2
    assert {c.estado_sync for c in session.query(ComprobanteCompra)} == {EstadoSync.ERROR}


def test_una_falla_queda_registrada_y_la_corrida_no_es_ok(session, cliente, tmp_path):
    _cargar(session, cliente, tmp_path)
    resultado = Resultado(con_compras=True)

    subir_compras(session, cliente, resultado, xubio=XubioFalso({}, falla="rechazada"))

    assert resultado.compras_fallidas == 2
    assert not resultado.ok
    assert all("rechazada" in c.error_sync for c in session.query(ComprobanteCompra))


def test_el_resumen_muestra_las_compras_solo_si_corresponde():
    assert "compras" not in Resultado(cuit="1").resumen()
    assert "compras: 0 descargadas" in Resultado(cuit="1", con_compras=True).resumen()
