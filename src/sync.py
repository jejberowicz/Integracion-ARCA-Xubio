"""Orquestador: ARCA -> base de datos -> Xubio.

El flujo es el mismo para todos los clientes; lo único que cambia es la fuente
de ventas, que se resuelve por configuración (``cliente.fuente_ventas``).

Las compras van por una rama aparte que solo corre si el cliente tiene
``fuente_compras = mis_comprobantes``. Para los demás, las compras no son
asunto de este programa (las carga el módulo de Portal IVA de Xubio, o nadie).
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.afip.base import ComprobanteNormalizado, obtener_fuente
from src.database.models import (
    Cliente,
    Comprobante,
    ComprobanteCompra,
    EstadoSync,
    FuenteCompras,
    LogSync,
)
from src.xubio.client import ErrorXubio, XubioClient
from src.xubio.mapeo import ErrorMapeo

log = logging.getLogger(__name__)

MAX_INTENTOS_SUBIDA = 5


@dataclass
class Resultado:
    cuit: str = ""
    fuente: str = ""
    descargados: int = 0
    nuevos: int = 0
    subidos: int = 0
    fallidos: int = 0
    #: Ya estaban en Xubio (cargados a mano o por otro sistema).
    ya_estaban: int = 0
    #: No se pudo confirmar si están; se dejan sin tocar.
    sin_certeza: int = 0
    #: Compras: solo se usan si el cliente las tiene a cargo de este programa.
    con_compras: bool = False
    compras_descargadas: int = 0
    compras_nuevas: int = 0
    compras_subidas: int = 0
    compras_fallidas: int = 0
    compras_ya_estaban: int = 0
    compras_sin_certeza: int = 0
    errores: list[str] = field(default_factory=list)
    #: True cuando el fallo lo tiene que resolver una persona (captcha, 2FA,
    #: un trámite pendiente en ARCA). En una corrida por cron es la diferencia
    #: entre "reintentar mañana" y "andá a hacer algo".
    requiere_atencion: bool = False

    @property
    def ok(self) -> bool:
        return not self.errores and self.fallidos == 0 and self.compras_fallidas == 0

    def resumen(self) -> str:
        partes = [
            f"{self.descargados} descargados",
            f"{self.nuevos} nuevos",
            f"{self.subidos} subidos",
        ]
        if self.ya_estaban:
            partes.append(f"{self.ya_estaban} ya estaban")
        if self.sin_certeza:
            partes.append(f"{self.sin_certeza} sin confirmar")
        partes.append(f"{self.fallidos} fallidos")
        texto = f"{self.cuit} [{self.fuente}]: " + ", ".join(partes)
        if self.con_compras:
            compras = [
                f"{self.compras_descargadas} descargadas",
                f"{self.compras_nuevas} nuevas",
                f"{self.compras_subidas} subidas",
            ]
            if self.compras_ya_estaban:
                compras.append(f"{self.compras_ya_estaban} ya estaban")
            if self.compras_sin_certeza:
                compras.append(f"{self.compras_sin_certeza} sin confirmar")
            compras.append(f"{self.compras_fallidas} fallidas")
            texto += " | compras: " + ", ".join(compras)
        return texto


def corresponde_sincronizar(cliente: Cliente, hoy: dt.date | None = None) -> bool:
    """Si hoy le toca a este cliente según su calendario.

    Sin día configurado, se sincroniza siempre. Con día configurado, se
    sincroniza a partir de ese día del mes y solo si todavía no se hizo en el
    mes en curso: así una corrida perdida (la máquina apagada, un error) se
    recupera al día siguiente en vez de esperar al mes que viene.
    """
    if cliente.dia_sincronizacion is None:
        return True

    hoy = hoy or dt.date.today()
    dia = max(1, min(int(cliente.dia_sincronizacion), 28))
    if hoy.day < dia:
        return False

    objetivo = dt.date(hoy.year, hoy.month, dia)
    if cliente.last_sync is None:
        return True
    ultima = cliente.last_sync
    if ultima.tzinfo is not None:
        ultima = ultima.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return ultima.date() < objetivo


def clientes_activos(session: Session, cuit: str | None = None) -> list[Cliente]:
    consulta = select(Cliente).where(Cliente.activo.is_(True)).order_by(Cliente.razon_social)
    if cuit:
        consulta = consulta.where(Cliente.cuit == cuit)
    return list(session.scalars(consulta))


# --- Paso 1: descargar y persistir ---

def _persistir(session: Session, cliente: Cliente, cbte: ComprobanteNormalizado) -> bool:
    """Guarda el comprobante si no estaba. Devuelve True si es nuevo.

    La unicidad natural (cliente, tipo, punto de venta, número) hace que volver a
    correr la sincronización sobre un período ya procesado no duplique nada.
    """
    existente = session.scalar(
        select(Comprobante).where(
            Comprobante.cliente_id == cliente.id,
            Comprobante.tipo_cbte == cbte.tipo_cbte,
            Comprobante.pto_vta == cbte.pto_vta,
            Comprobante.nro == cbte.nro,
        )
    )
    if existente is not None:
        return False

    session.add(
        Comprobante(
            cliente_id=cliente.id,
            tipo_cbte=cbte.tipo_cbte,
            pto_vta=cbte.pto_vta,
            nro=cbte.nro,
            fecha=cbte.fecha,
            doc_tipo=cbte.doc_tipo,
            doc_nro=cbte.doc_nro,
            receptor_nombre=cbte.receptor_nombre,
            imp_total=cbte.imp_total,
            imp_neto=cbte.imp_neto,
            imp_iva=cbte.imp_iva,
            imp_op_ex=cbte.imp_op_ex,
            imp_tot_conc=cbte.imp_tot_conc,
            imp_trib=cbte.imp_trib,
            moneda=cbte.moneda,
            cotizacion=cbte.cotizacion,
            concepto=cbte.concepto,
            cae=cbte.cae,
            fecha_vto_cae=cbte.fecha_vto_cae,
            alicuotas_iva=[a.to_dict() for a in cbte.alicuotas_iva],
            alicuotas_inferidas=cbte.alicuotas_inferidas,
            fuente=cbte.fuente,
            raw=cbte.raw,
            estado_sync=EstadoSync.PENDIENTE,
        )
    )
    return True


def descargar(
    session: Session,
    cliente: Cliente,
    desde: dt.date,
    hasta: dt.date,
    resultado: Resultado,
) -> None:
    fuente = obtener_fuente(cliente.fuente_ventas)
    log.info(
        "Descargando ventas de %s (%s) desde %s hasta %s",
        cliente.cuit, cliente.fuente_ventas, desde, hasta,
    )

    for cbte in fuente.obtener_ventas(cliente, desde, hasta):
        resultado.descargados += 1
        if _persistir(session, cliente, cbte):
            resultado.nuevos += 1

    session.flush()


# --- Paso 2: subir a Xubio ---

def pendientes(session: Session, cliente: Cliente) -> list[Comprobante]:
    return list(
        session.scalars(
            select(Comprobante)
            .where(
                Comprobante.cliente_id == cliente.id,
                Comprobante.estado_sync.in_((EstadoSync.PENDIENTE, EstadoSync.ERROR)),
                Comprobante.intentos_sync < MAX_INTENTOS_SUBIDA,
            )
            .order_by(Comprobante.fecha, Comprobante.pto_vta, Comprobante.nro)
        )
    )


def subir(session: Session, cliente: Cliente, resultado: Resultado) -> None:
    a_subir = pendientes(session, cliente)
    if not a_subir:
        log.info("%s: no hay comprobantes pendientes de subir", cliente.cuit)
        return

    xubio = XubioClient(cliente)
    log.info("%s: subiendo %s comprobantes a Xubio", cliente.cuit, len(a_subir))

    for cbte in a_subir:
        cbte.intentos_sync += 1
        try:
            # Xubio puede tener el comprobante cargado a mano o desde otro
            # sistema. Nuestra clave única no lo sabe, así que hay que
            # preguntarle a Xubio antes de crear nada.
            estado, xubio_id = xubio.existente_en_xubio(cbte)

            if estado == "existe":
                cbte.xubio_id = str(xubio_id)
                cbte.estado_sync = EstadoSync.SUBIDO
                cbte.error_sync = None
                cbte.fecha_sync = dt.datetime.now(dt.timezone.utc)
                resultado.ya_estaban += 1
                log.info("%s ya estaba en Xubio, no se duplica", cbte)
                continue

            if estado == "sin_certeza":
                # Más viejo que lo que la API devuelve: ante la duda, no se
                # sube. Duplicar en la contabilidad de un cliente es peor que
                # dejarlo pendiente.
                cbte.estado_sync = EstadoSync.ERROR
                cbte.error_sync = (
                    "No se pudo confirmar si ya está en Xubio (es anterior a los "
                    "comprobantes que devuelve la API). Revisalo a mano y, si "
                    "corresponde, marcalo como ignorado."
                )
                resultado.sin_certeza += 1
                continue

            cbte.xubio_id = xubio.subir_comprobante(cbte)
            cbte.estado_sync = EstadoSync.SUBIDO
            cbte.error_sync = None
            cbte.fecha_sync = dt.datetime.now(dt.timezone.utc)
            resultado.subidos += 1
        except ErrorXubio as exc:
            cbte.estado_sync = EstadoSync.ERROR
            cbte.error_sync = str(exc)[:2000]
            resultado.fallidos += 1
            log.error("Falló la subida de %s: %s", cbte, exc)
        finally:
            # Se persiste comprobante por comprobante: si la corrida se corta,
            # no se repite lo que ya entró en Xubio.
            session.flush()


# --- Compras ---

def maneja_compras(cliente: Cliente) -> bool:
    """Si las compras de este cliente las carga este programa."""
    return cliente.fuente_compras == FuenteCompras.MIS_COMPROBANTES


def _persistir_compra(
    session: Session, cliente: Cliente, cbte: ComprobanteNormalizado
) -> bool:
    """Guarda la compra si no estaba. Devuelve True si es nueva.

    En las compras ``doc_nro`` y ``receptor_nombre`` son los del emisor (ver
    ``MisComprobantes.obtener_compras``).
    """
    from src.utils.helpers import normalizar_cuit

    emisor = normalizar_cuit(cbte.doc_nro) or (cbte.doc_nro or "").strip()
    existente = session.scalar(
        select(ComprobanteCompra).where(
            ComprobanteCompra.cliente_id == cliente.id,
            ComprobanteCompra.emisor_cuit == emisor,
            ComprobanteCompra.tipo_cbte == cbte.tipo_cbte,
            ComprobanteCompra.pto_vta == cbte.pto_vta,
            ComprobanteCompra.nro == cbte.nro,
        )
    )
    if existente is not None:
        return False

    session.add(
        ComprobanteCompra(
            cliente_id=cliente.id,
            emisor_cuit=emisor,
            emisor_doc_tipo=cbte.doc_tipo,
            emisor_nombre=cbte.receptor_nombre,
            tipo_cbte=cbte.tipo_cbte,
            pto_vta=cbte.pto_vta,
            nro=cbte.nro,
            fecha=cbte.fecha,
            imp_total=cbte.imp_total,
            imp_neto=cbte.imp_neto,
            imp_iva=cbte.imp_iva,
            imp_op_ex=cbte.imp_op_ex,
            imp_tot_conc=cbte.imp_tot_conc,
            imp_trib=cbte.imp_trib,
            moneda=cbte.moneda,
            cotizacion=cbte.cotizacion,
            cae=cbte.cae,
            alicuotas_iva=[a.to_dict() for a in cbte.alicuotas_iva],
            fuente=cbte.fuente,
            raw=cbte.raw,
            estado_sync=EstadoSync.PENDIENTE,
        )
    )
    return True


def descargar_compras(
    session: Session,
    cliente: Cliente,
    desde: dt.date,
    hasta: dt.date,
    resultado: Resultado,
) -> None:
    # Las compras salen siempre de Mis Comprobantes, aunque las ventas vengan
    # por web service: WSFEv1 no informa comprobantes recibidos.
    from src.afip.mis_comprobantes import MisComprobantes

    log.info("Descargando compras de %s desde %s hasta %s", cliente.cuit, desde, hasta)
    for cbte in MisComprobantes().obtener_compras(cliente, desde, hasta):
        resultado.compras_descargadas += 1
        if _persistir_compra(session, cliente, cbte):
            resultado.compras_nuevas += 1
    session.flush()


def compras_pendientes(session: Session, cliente: Cliente) -> list[ComprobanteCompra]:
    return list(
        session.scalars(
            select(ComprobanteCompra)
            .where(
                ComprobanteCompra.cliente_id == cliente.id,
                ComprobanteCompra.estado_sync.in_((EstadoSync.PENDIENTE, EstadoSync.ERROR)),
                ComprobanteCompra.intentos_sync < MAX_INTENTOS_SUBIDA,
            )
            .order_by(ComprobanteCompra.fecha, ComprobanteCompra.emisor_cuit,
                      ComprobanteCompra.nro)
        )
    )


def subir_compras(
    session: Session, cliente: Cliente, resultado: Resultado, xubio: XubioClient | None = None
) -> None:
    """Sube las compras pendientes. Misma política que las ventas: preguntar
    antes de crear, no subir ante la duda y no reintentar un POST fallido."""
    a_subir = compras_pendientes(session, cliente)
    if not a_subir:
        log.info("%s: no hay compras pendientes de subir", cliente.cuit)
        return

    xubio = xubio or XubioClient(cliente)
    log.info("%s: subiendo %s compras a Xubio", cliente.cuit, len(a_subir))

    for compra in a_subir:
        compra.intentos_sync += 1
        try:
            estado, xubio_id = xubio.existente_compra(compra)

            if estado == "existe":
                compra.xubio_id = str(xubio_id)
                compra.estado_sync = EstadoSync.SUBIDO
                compra.error_sync = None
                compra.fecha_sync = dt.datetime.now(dt.timezone.utc)
                resultado.compras_ya_estaban += 1
                log.info("%s ya estaba en Xubio, no se duplica", compra)
                continue

            if estado == "sin_certeza":
                compra.estado_sync = EstadoSync.ERROR
                compra.error_sync = (
                    "No se pudo confirmar si ya está en Xubio (el listado de ese "
                    "día vino recortado). Revisala a mano."
                )
                resultado.compras_sin_certeza += 1
                continue

            compra.xubio_id = xubio.subir_compra(compra)
            compra.estado_sync = EstadoSync.SUBIDO
            compra.error_sync = None
            compra.fecha_sync = dt.datetime.now(dt.timezone.utc)
            resultado.compras_subidas += 1
        except (ErrorXubio, ErrorMapeo) as exc:
            compra.estado_sync = EstadoSync.ERROR
            compra.error_sync = str(exc)[:2000]
            resultado.compras_fallidas += 1
            log.error("Falló la subida de %s: %s", compra, exc)
        finally:
            session.flush()


# --- Corrida completa ---

def sincronizar_cliente(
    session: Session,
    cliente: Cliente,
    desde: dt.date,
    hasta: dt.date,
    solo_descargar: bool = False,
    solo_subir: bool = False,
    solo_compras: bool = False,
) -> Resultado:
    resultado = Resultado(
        cuit=cliente.cuit, fuente=cliente.fuente_ventas, con_compras=maneja_compras(cliente)
    )
    bitacora = LogSync(
        cliente_id=cliente.id,
        fuente=cliente.fuente_ventas,
        desde=desde,
        hasta=hasta,
    )
    session.add(bitacora)
    session.flush()

    try:
        if not solo_compras:
            if not solo_subir:
                descargar(session, cliente, desde, hasta, resultado)
            if not solo_descargar:
                subir(session, cliente, resultado)

        if resultado.con_compras:
            if not solo_subir:
                descargar_compras(session, cliente, desde, hasta, resultado)
            if not solo_descargar:
                subir_compras(session, cliente, resultado)

        # Con --solo-compras las ventas no se tocaron: no se puede dar el
        # período por sincronizado.
        if not solo_descargar and not solo_compras and resultado.ok:
            cliente.last_sync = dt.datetime.now(dt.timezone.utc)
    except Exception as exc:
        resultado.errores.append(f"{type(exc).__name__}: {exc}")
        resultado.requiere_atencion = _necesita_una_persona(exc)
        log.exception("Error sincronizando %s", cliente.cuit)
    finally:
        bitacora.fin = dt.datetime.now(dt.timezone.utc)
        bitacora.descargados = resultado.descargados
        bitacora.nuevos = resultado.nuevos
        bitacora.subidos = resultado.subidos
        bitacora.fallidos = resultado.fallidos
        if resultado.con_compras:
            bitacora.compras_nuevas = resultado.compras_nuevas
            bitacora.compras_subidas = resultado.compras_subidas
            bitacora.compras_fallidas = resultado.compras_fallidas
        bitacora.ok = resultado.ok
        bitacora.detalle = "\n".join(resultado.errores) or None
        session.flush()

    return resultado


def _necesita_una_persona(exc: Exception) -> bool:
    """Distingue lo que se arregla solo de lo que hay que ir a resolver."""
    from src.afip.mis_comprobantes import LoginAsistidoRequerido

    if isinstance(exc, LoginAsistidoRequerido):
        return True
    # Trámites pendientes en ARCA: reintentar no los va a arreglar.
    texto = str(exc).lower()
    return any(
        marca in texto
        for marca in (
            "computador no autorizado",
            "no se encuentra habilitado a usar en el presente ws",
            "certificado expirado",
            "faltan las credenciales",
            "falta configurar las compras",
        )
    )


def rango_por_defecto(
    cliente: Cliente, dias_atras: int = 31, hoy: dt.date | None = None
) -> tuple[dt.date, dt.date]:
    """Qué período cubre una corrida sin fechas explícitas.

    Con día de sincronización (el criterio del estudio: el 10 de noviembre se
    carga octubre), se cargan **solo meses cerrados**: hasta el último día del
    mes anterior. Desde el primer día del mes del último sync, que es el
    primero que todavía no se cubrió entero; si se perdió algún mes, se
    recupera en la misma corrida. El mes en curso no se toca nunca.

    Sin día configurado: desde el último sync (con solape de un día) hasta hoy.
    """
    hoy = hoy or dt.date.today()
    if cliente.dia_sincronizacion is not None:
        inicio_mes = hoy.replace(day=1)
        hasta = inicio_mes - dt.timedelta(days=1)
        desde = hasta.replace(day=1)
        if cliente.last_sync is not None:
            desde = min(desde, cliente.last_sync.date().replace(day=1))
        return desde, hasta

    if cliente.last_sync:
        desde = cliente.last_sync.date() - dt.timedelta(days=1)
    else:
        desde = hoy - dt.timedelta(days=dias_atras)
    return desde, hoy
