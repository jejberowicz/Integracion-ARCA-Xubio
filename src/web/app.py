"""Panel web: qué CUIT se automatizan, por qué medio, y sus credenciales.

Es la cara de la misma base que usa la CLI: no tiene lógica propia de
sincronización. Lo que se decide acá lo lee el programador (o Airflow) en la
próxima corrida.

Seguridad:
- Usuario y contraseña obligatorios (HTTP Basic, `WEB_USUARIO`/`WEB_PASSWORD`).
  Sin contraseña configurada la app no arranca.
- Cada formulario lleva un token anti-CSRF ligado a la sesión.
- Los secretos (Clave Fiscal, secret de Xubio) se escriben cifrados y **nunca**
  se muestran: la página solo dice si están cargados.
- Pensada para la red del estudio, no para internet (ver README).
"""
from __future__ import annotations

import datetime as dt
import hmac
import os
import secrets
from dataclasses import dataclass
from typing import Callable

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.database.models import (
    Cliente,
    Comprobante,
    ComprobanteCompra,
    EstadoManual,
    EstadoSync,
    FilaManual,
    FuenteCompras,
    FuenteVentas,
    LogSync,
    Verificacion,
)
from src.security import crypto
from src.utils.helpers import cuit_valido, es_persona_fisica, formatear_cuit, normalizar_cuit

#: Lo que se puede elegir para las ventas, con el nombre que ve la persona.
MEDIOS_VENTAS = {
    FuenteVentas.MIS_COMPROBANTES: "Mis Comprobantes (Clave Fiscal)",
    FuenteVentas.WSFE: "Web service con certificado (no se usa)",
}

#: Para las compras. Con Portal IVA conviene verificar contra el libro
#: presentado; sin él (monotributistas, por ejemplo) se cargan tal cual
#: vienen de Recibidos.
MEDIOS_COMPRAS = {
    FuenteCompras.LIBRO_IVA: "Verificadas contra el Libro IVA",
    FuenteCompras.MIS_COMPROBANTES: "Todo Recibidos, sin verificar",
    FuenteCompras.PORTAL_IVA_XUBIO: "Las importa Xubio (Portal IVA)",
    FuenteCompras.NINGUNA: "No se cargan",
}

DIA_POR_DEFECTO = 10


def _producto_configurado(cliente: Cliente) -> bool:
    conf = cliente.config_xubio or {}
    return bool(conf.get("producto_default_id") or conf.get("producto_por_alicuota"))


def faltantes(cliente: Cliente) -> list[str]:
    """Lo que le falta a un cliente para que la carga automática ande."""
    falta = []
    if cliente.fuente_ventas == FuenteVentas.MIS_COMPROBANTES:
        if not cliente.clave_fiscal_password:
            falta.append("Clave Fiscal")
        elif not cliente.clave_fiscal_usuario:
            falta.append("usuario de Clave Fiscal")
    elif not (cliente.key_path and cliente.crt_path):
        falta.append("certificado")
    if not (cliente.xubio_client_id and cliente.xubio_secret_id):
        falta.append("credenciales de Xubio")
    if not _producto_configurado(cliente):
        falta.append("producto de Xubio")
    if cliente.fuente_compras in FuenteCompras.PROPIAS:
        compras = (cliente.config_xubio or {}).get("compras") or {}
        if not compras.get("producto_id"):
            falta.append("configuración de compras (mapear-compras)")
        if cliente.fuente_compras == FuenteCompras.LIBRO_IVA and (
            normalizar_cuit(cliente.clave_fiscal_usuario or "") != cliente.cuit
        ):
            falta.append("Portal IVA de un representado (sin verificar)")
    return falta


MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

ORIGEN = {"emitidos": "Mis Comprobantes (Emitidos)", "recibidos": "Mis Comprobantes (Recibidos)",
          "libro_iva": "Libro IVA presentado"}

VERDE, AMARILLO, ROJO, GRIS, NEUTRO = "verde", "amarillo", "rojo", "gris", "neutro"

TITULO_COLOR = {
    VERDE: "Cargado",
    AMARILLO: "Se intentó cargar y hubo errores",
    ROJO: "No está cargado",
    GRIS: "Todavía no se verificó",
    NEUTRO: "Mes en curso o futuro",
}


@dataclass
class Carga:
    """Lo que hizo este programa con los comprobantes de un mes."""

    subidos: int = 0
    con_error: int = 0
    pendientes: int = 0
    error_ejemplo: str | None = None


def _lista(nombre: str, numeros: list | None, tope: int = 6) -> list[str]:
    if not numeros:
        return []
    extra = f" y {len(numeros) - tope} más" if len(numeros) > tope else ""
    return [f"{nombre} ({len(numeros)}): " + ", ".join(numeros[:tope]) + extra]


def color_celda(v: Verificacion | None, carga: Carga, cerrado: bool) -> tuple[str, str]:
    """Color y texto corto de un recuadro de ventas o compras.

    Verde: cargado y coincide con ARCA, o cargado sin poder verificarlo.
    Amarillo: se intentó cargar y hubo errores (o Xubio tiene de más).
    Rojo: no está cargado. Nunca para el mes en curso o posteriores.
    """
    if not cerrado:
        if carga.con_error:
            return AMARILLO, "!"
        return (VERDE, str(carga.subidos)) if carga.subidos else (NEUTRO, "")

    if v is not None and v.estado == Verificacion.OK:
        return VERDE, str(v.en_afip or 0)
    if v is not None and v.estado == Verificacion.DIFERENCIAS:
        if v.faltan:
            return (AMARILLO, "!") if carga.con_error else (ROJO, f"−{len(v.faltan)}")
        return AMARILLO, f"+{len(v.sobran or [])}"

    # Sin una comparación contra Xubio: se juzga por lo que cargó el programa.
    if carga.con_error:
        return AMARILLO, "!"
    if carga.pendientes:
        return ROJO, f"−{carga.pendientes}"
    if v is not None and v.estado == Verificacion.SIN_XUBIO:
        if not v.en_afip:
            return VERDE, "0"
        return (VERDE, str(carga.subidos)) if carga.subidos >= v.en_afip else (ROJO, f"−{v.en_afip - carga.subidos}")
    if carga.subidos:
        return VERDE, str(carga.subidos)
    if v is not None and v.estado == Verificacion.ESPERANDO_LIBRO:
        return (VERDE, "0") if not v.en_afip else (ROJO, "…")
    return GRIS, ""


def _celda(v: Verificacion | None, carga: Carga, cerrado: bool, tipo: str, mes: int, anio: int) -> dict:
    clase, texto = color_celda(v, carga, cerrado)
    lineas = [f"{tipo.capitalize()} {MESES[mes - 1]}-{str(anio)[2:]}", TITULO_COLOR[clase]]
    if v is not None:
        if v.estado == Verificacion.OK:
            lineas[-1] = "Cargado y coincide con ARCA"
        elif v.estado == Verificacion.SIN_XUBIO:
            lineas.append("Sin credenciales de Xubio: no se pudo comparar")
        elif v.estado == Verificacion.ESPERANDO_LIBRO:
            lineas.append("El Libro IVA del mes todavía no está presentado")
        elif v.estado == Verificacion.ERROR:
            lineas.append("La verificación falló: " + (v.detalle or "")[:200])
        if v.origen:
            lineas.append(f"Fuente ARCA: {ORIGEN.get(v.origen, v.origen)}")
        if v.en_afip is not None:
            lineas.append(f"En ARCA: {v.en_afip}" + (f"  ·  En Xubio: {v.en_xubio}" if v.en_xubio is not None else ""))
        lineas += _lista("Faltan en Xubio", v.faltan)
        lineas += _lista("Sobran en Xubio", v.sobran)
        lineas += _lista("Xubio no los acepta (sin importe)", v.no_cargables)
    if carga.subidos or carga.con_error or carga.pendientes:
        lineas.append(
            f"Cargados por el programa: {carga.subidos}"
            + (f"  ·  con error: {carga.con_error}" if carga.con_error else "")
            + (f"  ·  pendientes: {carga.pendientes}" if carga.pendientes else "")
        )
    if carga.error_ejemplo:
        lineas.append("Error: " + carga.error_ejemplo[:200])
    if v is not None and v.verificado_en is not None:
        fecha = v.verificado_en if v.verificado_en.tzinfo else v.verificado_en.replace(tzinfo=dt.timezone.utc)
        lineas.append(f"Verificado el {fecha.astimezone():%d/%m/%Y %H:%M}")
    return {"clase": clase, "texto": texto, "tip": "\n".join(lineas)}


#: Ciclo de una fila manual al hacer clic. En meses cerrados, sin marca es rojo
#: (no tenemos el extracto); en el mes en curso o posteriores, sin marca es
#: neutro (todavía no puede haber extracto).
TIP_MANUAL = {
    ROJO: "No tenemos el extracto",
    AMARILLO: "Tenemos el extracto, falta pasarlo a la contabilidad",
    VERDE: "Extracto pasado a la contabilidad",
    NEUTRO: "Mes en curso: todavía no puede haber extracto",
}


def celda_manual(estado: str | None, cerrado: bool, nombre: str, mes: int, anio: int) -> dict:
    clase = estado or (ROJO if cerrado else NEUTRO)
    return {
        "clase": clase, "texto": "",
        "tip": f"{nombre} {MESES[mes - 1]}-{str(anio)[2:]}\n{TIP_MANUAL[clase]}\nClic para cambiar",
    }


def siguiente_manual(estado: str | None, cerrado: bool) -> str | None:
    """Próximo estado al hacer clic. None = sin marca (rojo o neutro según el mes)."""
    orden = [None, EstadoManual.AMARILLO, EstadoManual.VERDE]  # None: rojo o neutro
    actual = None if estado == EstadoManual.ROJO else estado
    return orden[(orden.index(actual) + 1) % len(orden)]


def _cargas(s: Session, anio: int) -> dict[tuple[int, str, str], Carga]:
    """Por cliente, mes y tipo: cuántos comprobantes subió el programa, cuántos
    fallaron y cuántos esperan."""
    resultado: dict[tuple[int, str, str], Carga] = {}
    for tipo, modelo in (("ventas", Comprobante), ("compras", ComprobanteCompra)):
        mes = func.strftime("%Y-%m", modelo.fecha)
        consulta = (
            select(modelo.cliente_id, mes, modelo.estado_sync, func.count(), func.max(modelo.error_sync))
            .where(modelo.fecha.between(dt.date(anio, 1, 1), dt.date(anio, 12, 31)))
            .group_by(modelo.cliente_id, mes, modelo.estado_sync)
        )
        for cliente_id, periodo, estado, cantidad, error in s.execute(consulta):
            carga = resultado.setdefault((cliente_id, periodo, tipo), Carga())
            if estado == EstadoSync.SUBIDO:
                carga.subidos += cantidad
            elif estado == EstadoSync.ERROR:
                carga.con_error += cantidad
                carga.error_ejemplo = carga.error_ejemplo or error
            elif estado == EstadoSync.PENDIENTE:
                carga.pendientes += cantidad
    return resultado


def _aplicar_credenciales(cliente: Cliente, form) -> tuple[str | None, list[str]]:
    """Valida y aplica los campos de credenciales que vengan con algo escrito.

    Devuelve (error, cambios). Con error no se aplica nada. Los campos vacíos
    no tocan lo que ya está cargado.
    """
    sin_espacios = lambda v: "".join((v or "").split())  # noqa: E731 - se pegan con espacios o saltos
    usuario_cf = normalizar_cuit(form.get("clave_fiscal_usuario") or "")
    clave = form.get("clave_fiscal_password") or ""
    xubio_id = sin_espacios(form.get("xubio_client_id"))
    xubio_secret = sin_espacios(form.get("xubio_secret"))
    producto = sin_espacios(form.get("producto_xubio_id"))

    if usuario_cf:
        if not cuit_valido(usuario_cf):
            return f"el usuario de Clave Fiscal {usuario_cf} no es un CUIT válido.", []
        if not es_persona_fisica(usuario_cf):
            return ("el usuario de Clave Fiscal tiene que ser el CUIT de una persona "
                    "física (el representante), no el de una empresa."), []
    if producto and not producto.isdigit():
        return "el producto de Xubio es un número (su ID interno, no el SKU).", []
    if xubio_id and not xubio_id.isdigit():
        return "el client_id de Xubio son solo dígitos: revisá que se haya copiado entero.", []

    cambios = []
    if usuario_cf:
        cliente.clave_fiscal_usuario = usuario_cf
        cambios.append("usuario de Clave Fiscal")
    if clave:
        cliente.clave_fiscal_password = crypto.cifrar(clave)
        if not cliente.clave_fiscal_usuario and es_persona_fisica(cliente.cuit):
            cliente.clave_fiscal_usuario = cliente.cuit
        cambios.append("Clave Fiscal")
    if xubio_id:
        cliente.xubio_client_id = xubio_id
        cambios.append("client_id de Xubio")
    if xubio_secret:
        cliente.xubio_secret_id = crypto.cifrar(xubio_secret)
        cambios.append("secret de Xubio")
    if producto:
        conf = dict(cliente.config_xubio or {})
        conf["producto_default_id"] = producto
        cliente.config_xubio = conf
        cambios.append("producto de Xubio")
    return None, cambios


def _cerrado(anio: int, mes: int, hoy: dt.date) -> bool:
    return (dt.date(anio, mes, 1) + dt.timedelta(days=32)).replace(day=1) <= hoy


def create_app(session_factory: Callable[[], Session] | None = None, testing: bool = False) -> Flask:
    app = Flask(__name__)
    app.config["TESTING"] = testing

    usuario = os.getenv("WEB_USUARIO", "estudio")
    password = os.getenv("WEB_PASSWORD", "")
    if not password and not testing:
        raise RuntimeError("Falta WEB_PASSWORD en el .env: el panel no arranca sin contraseña.")
    app.secret_key = os.getenv("WEB_SECRET") or secrets.token_hex(32)

    if session_factory is None:
        from src.database.connection import SessionLocal

        session_factory = SessionLocal

    # --- seguridad ---

    @app.before_request
    def _autenticar():
        if testing and not password:
            return None
        auth = request.authorization
        ok = (
            auth is not None
            and hmac.compare_digest(auth.username or "", usuario)
            and hmac.compare_digest(auth.password or "", password)
        )
        if not ok:
            return (
                "Usuario o contraseña incorrectos.",
                401,
                {"WWW-Authenticate": 'Basic realm="Carga ARCA - Xubio"'},
            )
        return None

    def _token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    @app.before_request
    def _verificar_csrf():
        if request.method == "POST":
            enviado = request.form.get("csrf", "")
            if not hmac.compare_digest(enviado, session.get("csrf", "")):
                abort(400, "Formulario vencido: recargá la página y probá de nuevo.")

    app.jinja_env.globals.update(
        csrf=_token,
        usuario_web=usuario,
        formatear_cuit=formatear_cuit,
        MEDIOS_VENTAS=MEDIOS_VENTAS,
        MEDIOS_COMPRAS=MEDIOS_COMPRAS,
    )

    # --- vistas ---

    @app.get("/")
    def index():
        with session_factory() as s:
            clientes = list(s.scalars(select(Cliente).order_by(Cliente.razon_social)))
            ultimo = dict(
                s.execute(
                    select(LogSync.cliente_id, func.max(LogSync.id)).group_by(LogSync.cliente_id)
                ).all()
            )
            logs = {
                log.cliente_id: log
                for log in s.scalars(select(LogSync).where(LogSync.id.in_(ultimo.values())))
            }
            filas = []
            for c in clientes:
                log = logs.get(c.id)
                lineas = (log.detalle or "").splitlines() if log else []
                filas.append({
                    "c": c, "falta": faltantes(c), "log": log,
                    "esperando": [x for x in lineas if x.startswith("esperando")],
                    "avisos": [x[len("aviso: "):] for x in lineas if x.startswith("aviso: ")],
                })
            s.expunge_all()
        return render_template(
            "index.html",
            seccion="configuracion",
            filas=filas,
            automatizados=sum(1 for f in filas if f["c"].activo),
        )

    @app.get("/monitoreo")
    def monitoreo():
        hoy = dt.date.today()
        try:
            anio = int(request.args.get("anio") or hoy.year)
        except ValueError:
            anio = hoy.year
        with session_factory() as s:
            clientes = list(s.scalars(select(Cliente).order_by(Cliente.razon_social)))
            verifs = {
                (v.cliente_id, v.periodo, v.tipo): v
                for v in s.scalars(select(Verificacion).where(Verificacion.periodo.like(f"{anio}-%")))
            }
            cargas = _cargas(s, anio)
            filas_manuales: dict[int, list[FilaManual]] = {}
            for fm in s.scalars(select(FilaManual).order_by(FilaManual.orden, FilaManual.nombre)):
                filas_manuales.setdefault(fm.cliente_id, []).append(fm)
            estados = {
                (e.fila_id, e.periodo): e.estado
                for e in s.scalars(select(EstadoManual).where(EstadoManual.periodo.like(f"{anio}-%")))
            }
            filas = []
            for c in clientes:
                renglones = []
                for tipo in ("ventas", "compras"):
                    celdas = []
                    for mes in range(1, 13):
                        periodo = f"{anio}-{mes:02d}"
                        celdas.append(_celda(
                            verifs.get((c.id, periodo, tipo)),
                            cargas.get((c.id, periodo, tipo), Carga()),
                            _cerrado(anio, mes, hoy), tipo, mes, anio,
                        ))
                    renglones.append({"nombre": tipo, "celdas": celdas, "fila_id": None})
                for fm in filas_manuales.get(c.id, []):
                    celdas = []
                    for mes in range(1, 13):
                        periodo = f"{anio}-{mes:02d}"
                        celda = celda_manual(estados.get((fm.id, periodo)), _cerrado(anio, mes, hoy), fm.nombre, mes, anio)
                        celda["periodo"] = periodo
                        celdas.append(celda)
                    renglones.append({"nombre": fm.nombre, "celdas": celdas, "fila_id": fm.id})
                filas.append({"c": c, "renglones": renglones})
            s.expunge_all()
        return render_template(
            "monitoreo.html", seccion="monitoreo", hoy=hoy, filas=filas, anio=anio, meses=MESES,
            ultima=max((v.verificado_en for v in verifs.values()), default=None),
        )

    @app.post("/monitoreo/manual")
    def cambiar_manual():
        """Clic en un recuadro de una fila manual: pasa al estado siguiente."""
        periodo = request.form.get("periodo") or ""
        try:
            anio, mes = (int(x) for x in periodo.split("-"))
            fila_id = int(request.form.get("fila_id") or "")
            dt.date(anio, mes, 1)
        except ValueError:
            abort(400, "Período o fila inválidos.")
        cerrado = _cerrado(anio, mes, dt.date.today())
        with session_factory() as s:
            fila = s.get(FilaManual, fila_id)
            if fila is None:
                abort(404, "No existe esa fila.")
            actual = s.scalar(select(EstadoManual).where(
                EstadoManual.fila_id == fila_id, EstadoManual.periodo == periodo))
            nuevo = siguiente_manual(actual.estado if actual else None, cerrado)
            if nuevo is None:
                if actual is not None:
                    s.delete(actual)
            elif actual is None:
                s.add(EstadoManual(fila_id=fila_id, periodo=periodo, estado=nuevo))
            else:
                actual.estado = nuevo
            s.commit()
            return jsonify(celda_manual(nuevo, cerrado, fila.nombre, mes, anio))

    @app.post("/monitoreo/fila")
    def agregar_fila():
        """Agrega una fila manual (ej.: "Banco Galicia") a un cliente."""
        cuit = normalizar_cuit(request.form.get("cuit") or "")
        nombre = " ".join((request.form.get("nombre") or "").split())[:80]
        if not nombre:
            flash("Falta el nombre de la fila.", "error")
            return redirect(url_for("monitoreo"))
        with session_factory() as s:
            cliente = _cliente_o_404(s, cuit)
            if s.scalar(select(FilaManual).where(FilaManual.cliente_id == cliente.id, FilaManual.nombre == nombre)):
                flash(f"{cliente.razon_social} ya tiene la fila {nombre}.", "error")
            else:
                s.add(FilaManual(cliente_id=cliente.id, nombre=nombre))
                s.commit()
                flash(f"{cliente.razon_social}: fila {nombre} agregada.", "ok")
        return redirect(url_for("monitoreo"))

    @app.post("/monitoreo/fila/<int:fila_id>/quitar")
    def quitar_fila(fila_id: int):
        with session_factory() as s:
            fila = s.get(FilaManual, fila_id)
            if fila is None:
                abort(404, "No existe esa fila.")
            s.delete(fila)
            s.commit()
            flash(f"Fila {fila.nombre} quitada.", "ok")
        return redirect(url_for("monitoreo"))

    @app.post("/cliente/<cuit>")
    def guardar(cuit: str):
        with session_factory() as s:
            cliente = _cliente_o_404(s, cuit)
            ventas = request.form.get("ventas") == "on"
            fuente_ventas = request.form.get("fuente_ventas", cliente.fuente_ventas)
            fuente_compras = request.form.get("fuente_compras", cliente.fuente_compras)
            dia_txt = (request.form.get("dia") or "").strip()

            if fuente_ventas not in MEDIOS_VENTAS:
                return _error(f"Medio de ventas desconocido: {fuente_ventas}")
            if fuente_compras not in MEDIOS_COMPRAS:
                return _error(f"Medio de compras desconocido: {fuente_compras}")
            try:
                dia = int(dia_txt) if dia_txt else None
            except ValueError:
                return _error("El día tiene que ser un número del 1 al 28.")
            if dia is not None and not 1 <= dia <= 28:
                return _error("El día tiene que ser un número del 1 al 28.")
            if fuente_ventas == FuenteVentas.WSFE and not (cliente.key_path and cliente.crt_path):
                cliente.key_path = cliente.key_path or f"{cliente.cuit}.key"
                cliente.crt_path = cliente.crt_path or f"{cliente.cuit}.crt"

            error, cambios_cred = _aplicar_credenciales(cliente, request.form)
            if error:
                s.rollback()
                return _error(f"{cliente.razon_social}: no se guardó nada, {error}")
            cliente.activo = ventas
            cliente.fuente_ventas = fuente_ventas
            cliente.fuente_compras = fuente_compras
            cliente.dia_sincronizacion = dia
            s.commit()

            aviso = ""
            if cambios_cred:
                aviso = f" Credenciales: {', '.join(cambios_cred)}."
            if ventas and (falta := faltantes(cliente)):
                aviso += f" Ojo: le falta {', '.join(falta)}; la carga va a avisar hasta que se complete."
            flash(f"{cliente.razon_social}: guardado.{aviso}", "aviso" if "Ojo" in aviso else "ok")
        return redirect(url_for("index") + f"#c{cuit}")

    @app.post("/cliente/<cuit>/credenciales")
    def credenciales(cuit: str):
        """Solo credenciales (lo usa también el formulario único de la tarjeta)."""
        with session_factory() as s:
            cliente = _cliente_o_404(s, cuit)
            error, cambios = _aplicar_credenciales(cliente, request.form)
            if error:
                return _error(f"{cliente.razon_social}: {error}")
            s.commit()
            flash(
                f"{cliente.razon_social}: "
                + (f"actualizado {', '.join(cambios)}." if cambios else "no había nada para cambiar."),
                "ok",
            )
        return redirect(url_for("index") + f"#c{cuit}")

    @app.post("/alta")
    def alta():
        cuit = normalizar_cuit(request.form.get("cuit") or "")
        razon = (request.form.get("razon_social") or "").strip()
        if not cuit_valido(cuit):
            return _error("El CUIT no es válido (revisá el dígito verificador).")
        if not razon:
            return _error("Falta la razón social.")
        with session_factory() as s:
            if s.scalar(select(Cliente).where(Cliente.cuit == cuit)):
                return _error(f"Ya existe un cliente con CUIT {formatear_cuit(cuit)}.")
            s.add(
                Cliente(
                    cuit=cuit,
                    razon_social=razon,
                    fuente_ventas=FuenteVentas.MIS_COMPROBANTES,
                    fuente_compras=FuenteCompras.NINGUNA,
                    clave_fiscal_usuario=cuit if es_persona_fisica(cuit) else None,
                    config_xubio={},
                    dia_sincronizacion=DIA_POR_DEFECTO,
                    activo=False,
                )
            )
            s.commit()
        flash(
            f"{razon} dado de alta, todavía sin automatizar. Cargale las credenciales "
            "y activá las ventas cuando esté listo.",
            "ok",
        )
        return redirect(url_for("index") + f"#c{cuit}")

    @app.post("/cliente/<cuit>/baja")
    def baja(cuit: str):
        """Saca al cliente de la carga automática. No borra nada: lo ya
        cargado y la bitácora son registros contables."""
        with session_factory() as s:
            cliente = _cliente_o_404(s, cuit)
            cliente.activo = False
            if cliente.fuente_compras == FuenteCompras.MIS_COMPROBANTES:
                cliente.fuente_compras = FuenteCompras.NINGUNA
            s.commit()
            flash(f"{cliente.razon_social}: dado de baja de la carga automática.", "ok")
        return redirect(url_for("index") + f"#c{cuit}")

    def _cliente_o_404(s: Session, cuit: str) -> Cliente:
        cliente = s.scalar(select(Cliente).where(Cliente.cuit == normalizar_cuit(cuit)))
        if cliente is None:
            abort(404, "No existe ese cliente.")
        return cliente

    def _error(texto: str):
        flash(texto, "error")
        return redirect(url_for("index"))

    @app.template_filter("fecha")
    def _fecha(valor: dt.datetime | None) -> str:
        if not valor:
            return "—"
        if valor.tzinfo is None:  # SQLite devuelve UTC sin zona
            valor = valor.replace(tzinfo=dt.timezone.utc)
        valor = valor.astimezone()
        return valor.strftime("%d/%m/%Y %H:%M")

    return app


def main() -> Flask:  # punto de entrada de gunicorn: "src.web.app:main()"
    return create_app()
