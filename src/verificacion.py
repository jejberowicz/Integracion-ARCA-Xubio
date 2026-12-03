"""Verificación mensual: lo que dice ARCA contra lo que hay en Xubio.

Para cada cliente y mes cerrado compara, por número de comprobante:

- **ventas**: Mis Comprobantes "Emitidos" contra las ventas de Xubio;
- **compras**: el Libro IVA presentado (fuente ``libro_iva``) o Mis
  Comprobantes "Recibidos" (el resto) contra las compras de Xubio.

Solo lee: no sube ni borra nada. El resultado queda en la tabla
``verificaciones`` y lo muestra la pantalla de monitoreo del panel.

La comparación es por (tipo de Xubio, número con letra): así la cuenta no
depende de qué sistema cargó el comprobante en Xubio (este programa, el
importador de Portal IVA de Xubio o alguien a mano).
"""
from __future__ import annotations

import datetime as dt
import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.database.models import (
    Cliente,
    ComprobanteCompra,
    FuenteCompras,
    LibroIVAPresentado,
    Verificacion,
)
from src.xubio import mapeo

log = logging.getLogger(__name__)

TOPE_LISTADO = 100

Clave = tuple[int, str]  # (tipo de Xubio, "B-00001-00000123")


def clave_afip(tipo_cbte: int, pto_vta: int, nro: int) -> Clave:
    class _C:  # numero_formateado solo necesita estos tres atributos
        pass

    c = _C()
    c.tipo_cbte, c.pto_vta, c.nro = tipo_cbte, pto_vta, nro
    try:
        tipo = mapeo.tipo_xubio(tipo_cbte)
    except mapeo.ErrorMapeo:
        tipo = -tipo_cbte  # sin equivalencia: nunca va a coincidir, se ve como faltante
    return (tipo, mapeo.numero_formateado(c))


def clave_xubio(item: dict) -> Clave:
    return (int(item.get("tipo") or 0), (item.get("numeroDocumento") or "").strip())


def _texto(clave: Clave) -> str:
    return clave[1]


def meses_del_anio(anio: int, hoy: dt.date) -> list[tuple[int, int]]:
    """Los meses cerrados del año (el mes en curso todavía no se carga)."""
    return [
        (anio, m) for m in range(1, 13)
        if (dt.date(anio, m, 1) + dt.timedelta(days=32)).replace(day=1) <= hoy
    ]


def _limites(anio: int, mes: int) -> tuple[dt.date, dt.date]:
    inicio = dt.date(anio, mes, 1)
    return inicio, (inicio + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)


def _periodo(anio: int, mes: int) -> str:
    return f"{anio:04d}-{mes:02d}"


@dataclass
class Comparacion:
    en_afip: int
    en_xubio: int
    faltan: list[str]
    sobran: list[str]
    no_cargables: list[str] = field(default_factory=list)

    @property
    def coincide(self) -> bool:
        return not self.faltan and not self.sobran


def comparar(
    afip: Iterable[Clave], xubio: Iterable[Clave], no_cargables: set[Clave] = frozenset()
) -> Comparacion:
    """Compara como multiconjuntos: un mismo número de dos proveedores cuenta dos veces."""
    a, x = Counter(afip), Counter(xubio)
    excluidas = Counter({k: a[k] for k in no_cargables if k in a and k not in x})
    faltan = a - x - excluidas
    sobran = x - a
    return Comparacion(
        en_afip=sum(a.values()),
        en_xubio=sum(x.values()),
        faltan=sorted(_texto(k) for k in faltan.elements()),
        sobran=sorted(_texto(k) for k in sobran.elements()),
        no_cargables=sorted(_texto(k) for k in excluidas.elements()),
    )


# --- Xubio ---

def listar_xubio(get: Callable, ruta: str, desde: dt.date, hasta: dt.date) -> list[dict]:
    """Todo lo de Xubio entre dos fechas. La API recorta los listados, así que
    si un pedido llega al tope se parte el rango en dos hasta que no llegue."""
    items = get(ruta, {"fechaDesde": desde.isoformat(), "fechaHasta": hasta.isoformat()}) or []
    if len(items) < TOPE_LISTADO:
        return items
    if desde == hasta:
        raise RuntimeError(
            f"Xubio devolvió el tope de {TOPE_LISTADO} comprobantes para el "
            f"{desde}: no se puede contar con certeza."
        )
    medio = desde + (hasta - desde) // 2
    return listar_xubio(get, ruta, desde, medio) + listar_xubio(
        get, ruta, medio + dt.timedelta(days=1), hasta
    )


# --- ARCA ---

class FuenteARCA:
    """Lo que dice ARCA, un año de un cliente. Se baja una vez y se reparte por mes."""

    def __init__(self, cliente: Cliente, desde: dt.date, hasta: dt.date):
        self.cliente, self.desde, self.hasta = cliente, desde, hasta
        self._cache: dict[bool, list | Exception] = {}

    def _bajar(self, recibidos: bool) -> list:
        """Baja una sola vez por solapa; si falla, el error se recuerda y se
        repite para cada mes en vez de volver a intentar la descarga."""
        if recibidos not in self._cache:
            from src.afip.mis_comprobantes import MisComprobantes

            try:
                mc = MisComprobantes()
                ruta = mc.descargar_csv(self.cliente, self.desde, self.hasta, recibidos=recibidos)
                self._cache[recibidos] = list(
                    mc.importar_csv(ruta, self.desde, self.hasta, recibidos=recibidos)
                )
            except Exception as exc:
                self._cache[recibidos] = exc
        valor = self._cache[recibidos]
        if isinstance(valor, Exception):
            raise valor
        return valor

    def ventas(self, anio: int, mes: int) -> list[Clave]:
        inicio, fin = _limites(anio, mes)
        return [
            clave_afip(c.tipo_cbte, c.pto_vta, c.nro)
            for c in self._bajar(recibidos=False) if inicio <= c.fecha <= fin
        ]

    def recibidas(self, anio: int, mes: int) -> list:
        inicio, fin = _limites(anio, mes)
        return [c for c in self._bajar(recibidos=True) if inicio <= c.fecha <= fin]


# --- verificación ---

def _guardar(session: Session, cliente: Cliente, periodo: str, tipo: str, **campos) -> Verificacion:
    fila = session.scalar(
        select(Verificacion).where(
            Verificacion.cliente_id == cliente.id,
            Verificacion.periodo == periodo,
            Verificacion.tipo == tipo,
        )
    )
    if fila is None:
        fila = Verificacion(cliente_id=cliente.id, periodo=periodo, tipo=tipo)
        session.add(fila)
    for nombre in ("estado", "origen", "en_afip", "en_xubio", "faltan", "sobran", "no_cargables", "detalle"):
        setattr(fila, nombre, campos.get(nombre))
    fila.verificado_en = dt.datetime.now(dt.timezone.utc)
    session.flush()
    return fila


def _resultado(comp: Comparacion | None, en_afip: int, hay_xubio: bool) -> dict:
    if not hay_xubio:
        return {"estado": Verificacion.SIN_XUBIO, "en_afip": en_afip}
    return {
        "estado": Verificacion.OK if comp.coincide else Verificacion.DIFERENCIAS,
        "en_afip": comp.en_afip, "en_xubio": comp.en_xubio,
        "faltan": comp.faltan, "sobran": comp.sobran, "no_cargables": comp.no_cargables,
    }


def verificar_cliente(
    session: Session,
    cliente: Cliente,
    anio: int,
    hoy: dt.date | None = None,
    solo_pendientes: bool = False,
    arca: FuenteARCA | None = None,
    xubio=None,
    portal=None,
) -> dict[str, int]:
    """Verifica los meses cerrados del año. Devuelve cuántos quedaron en cada estado."""
    from src.sync import conciliar_con_libro, Resultado

    hoy = hoy or dt.date.today()
    meses = meses_del_anio(anio, hoy)
    if solo_pendientes:
        ok = {
            (v.periodo, v.tipo)
            for v in session.scalars(
                select(Verificacion).where(
                    Verificacion.cliente_id == cliente.id, Verificacion.estado == Verificacion.OK
                )
            )
        }
        meses = [m for m in meses if not {(_periodo(*m), "ventas"), (_periodo(*m), "compras")} <= ok]
    cuenta: Counter = Counter()
    if not meses:
        return dict(cuenta)

    desde, hasta = _limites(*meses[0])[0], _limites(*meses[-1])[1]
    arca = arca or FuenteARCA(cliente, desde, hasta)
    hay_xubio = bool(cliente.xubio_client_id and cliente.xubio_secret_id)
    if hay_xubio and xubio is None:
        from src.xubio.client import XubioClient

        xubio = XubioClient(cliente)
    con_libro = cliente.fuente_compras == FuenteCompras.LIBRO_IVA

    if con_libro:
        try:
            conciliar_con_libro(session, cliente, desde, hasta, Resultado(), portal=portal, hoy=hoy)
        except Exception as exc:  # el libro falla: las compras de esos meses quedan en error
            log.error("%s: no se pudo leer el Libro IVA: %s", cliente.cuit, exc)
    libros = {
        l.periodo: l for l in session.scalars(
            select(LibroIVAPresentado).where(LibroIVAPresentado.cliente_id == cliente.id)
        )
    }

    for anio_m, mes in meses:
        periodo = _periodo(anio_m, mes)
        inicio, fin = _limites(anio_m, mes)

        # Ventas: contra el Libro IVA presentado si está; si no, contra Emitidos.
        try:
            emitidos = arca.ventas(anio_m, mes)
            libro = libros.get(periodo) if con_libro else None
            nota = None
            if libro is not None and libro.ventas is not None:
                afip = [clave_afip(int(x["tipo_cbte"]), int(x["pto_vta"]), int(x["nro"])) for x in libro.ventas]
                origen = "libro_iva"
                if sorted(afip) != sorted(emitidos):
                    dif = comparar(emitidos, afip)
                    nota = (f"Ojo: Mis Comprobantes tiene {len(emitidos)} y el libro {len(afip)}"
                            + (f"; no están en el libro: {', '.join(dif.faltan[:5])}" if dif.faltan else "")
                            + (f"; no están en Emitidos: {', '.join(dif.sobran[:5])}" if dif.sobran else ""))
            else:
                afip, origen = emitidos, "emitidos"
            comp = None
            if hay_xubio:
                from src.xubio.client import RUTA_COMPROBANTE_VENTA

                comp = comparar(afip, [clave_xubio(i) for i in listar_xubio(xubio.get, RUTA_COMPROBANTE_VENTA, inicio, fin)])
            datos = _resultado(comp, len(afip), hay_xubio)
            _guardar(session, cliente, periodo, "ventas", origen=origen, detalle=nota, **datos)
        except Exception as exc:
            datos = {"estado": Verificacion.ERROR}
            _guardar(session, cliente, periodo, "ventas", estado=Verificacion.ERROR, detalle=str(exc)[:1000])
        cuenta[f"ventas_{datos['estado']}"] += 1

        # Compras
        try:
            recibidas = arca.recibidas(anio_m, mes)
            sin_neto = {
                clave_afip(c.tipo_cbte, c.pto_vta, c.nro)
                for c in recibidas if c.imp_total - c.imp_trib <= 0
            }
            if con_libro:
                libro = libros.get(periodo)
                if libro is None:
                    datos = {"estado": Verificacion.ESPERANDO_LIBRO, "en_afip": len(recibidas)}
                    _guardar(session, cliente, periodo, "compras", origen="libro_iva",
                             detalle=f"{len(recibidas)} en Recibidos; el libro no está presentado", **datos)
                    cuenta[f"compras_{datos['estado']}"] += 1
                    continue
                afip = [clave_afip(int(x["tipo_cbte"]), int(x["pto_vta"]), int(x["nro"])) for x in libro.compras]
                sin_neto |= {
                    clave_afip(int(x["tipo_cbte"]), int(x["pto_vta"]), int(x["nro"]))
                    for x in libro.compras if x.get("total") in ("0", "0.00", 0)
                }
                origen = "libro_iva"
            else:
                afip = [clave_afip(c.tipo_cbte, c.pto_vta, c.nro) for c in recibidas]
                origen = "recibidos"
            comp = None
            if hay_xubio:
                from src.xubio.client import RUTA_COMPROBANTE_COMPRA

                comp = comparar(
                    afip,
                    [clave_xubio(i) for i in listar_xubio(xubio.get, RUTA_COMPROBANTE_COMPRA, inicio, fin)],
                    sin_neto,
                )
            datos = _resultado(comp, len(afip), hay_xubio)
            _guardar(session, cliente, periodo, "compras", origen=origen, **datos)
        except Exception as exc:
            datos = {"estado": Verificacion.ERROR}
            _guardar(session, cliente, periodo, "compras", estado=Verificacion.ERROR, detalle=str(exc)[:1000])
        cuenta[f"compras_{datos['estado']}"] += 1

    return dict(cuenta)
