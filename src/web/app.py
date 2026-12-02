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
from typing import Callable

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.database.models import Cliente, FuenteCompras, FuenteVentas, LogSync
from src.security import crypto
from src.utils.helpers import cuit_valido, es_persona_fisica, formatear_cuit, normalizar_cuit

#: Lo que se puede elegir para las ventas, con el nombre que ve la persona.
MEDIOS_VENTAS = {
    FuenteVentas.MIS_COMPROBANTES: "Mis Comprobantes (Clave Fiscal)",
    FuenteVentas.WSFE: "Web service con certificado (no se usa)",
}

#: Para las compras. 'mis_comprobantes' (Recibidos) no se ofrece: sube de más
#: hasta que la fuente sea el Libro IVA presentado (ver CLAUDE.md).
MEDIOS_COMPRAS = {
    FuenteCompras.NINGUNA: "No se cargan",
    FuenteCompras.PORTAL_IVA_XUBIO: "Las importa Xubio (módulo Portal IVA)",
    FuenteCompras.LIBRO_IVA: "Este programa: Mis Comprobantes verificado contra el Libro IVA presentado",
}
COMPRAS_SOLO_LECTURA = {
    FuenteCompras.MIS_COMPROBANTES: "Este programa, desde Recibidos (no recomendado)",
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
        formatear_cuit=formatear_cuit,
        MEDIOS_VENTAS=MEDIOS_VENTAS,
        MEDIOS_COMPRAS=MEDIOS_COMPRAS,
        COMPRAS_SOLO_LECTURA=COMPRAS_SOLO_LECTURA,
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
            filas=filas,
            automatizados=sum(1 for f in filas if f["c"].activo),
        )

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
            # Recibidos no se puede elegir desde acá, pero si ya estaba se respeta.
            if fuente_compras not in MEDIOS_COMPRAS and fuente_compras != cliente.fuente_compras:
                return _error("Ese medio de compras no se puede elegir desde el panel.")
            try:
                dia = int(dia_txt) if dia_txt else None
            except ValueError:
                return _error("El día tiene que ser un número del 1 al 28.")
            if dia is not None and not 1 <= dia <= 28:
                return _error("El día tiene que ser un número del 1 al 28.")
            if fuente_ventas == FuenteVentas.WSFE and not (cliente.key_path and cliente.crt_path):
                cliente.key_path = cliente.key_path or f"{cliente.cuit}.key"
                cliente.crt_path = cliente.crt_path or f"{cliente.cuit}.crt"

            cliente.activo = ventas
            cliente.fuente_ventas = fuente_ventas
            cliente.fuente_compras = fuente_compras
            cliente.dia_sincronizacion = dia
            s.commit()

            aviso = ""
            if ventas and (falta := faltantes(cliente)):
                aviso = f" Ojo: le falta {', '.join(falta)}; la carga va a avisar hasta que se complete."
            flash(f"{cliente.razon_social}: guardado.{aviso}", "aviso" if aviso else "ok")
        return redirect(url_for("index") + f"#c{cuit}")

    @app.post("/cliente/<cuit>/credenciales")
    def credenciales(cuit: str):
        with session_factory() as s:
            cliente = _cliente_o_404(s, cuit)
            usuario_cf = normalizar_cuit(request.form.get("clave_fiscal_usuario") or "")
            clave = request.form.get("clave_fiscal_password") or ""
            xubio_id = (request.form.get("xubio_client_id") or "").strip()
            xubio_secret = request.form.get("xubio_secret") or ""
            producto = (request.form.get("producto_xubio_id") or "").strip()

            if usuario_cf:
                if not cuit_valido(usuario_cf):
                    return _error(f"El usuario de Clave Fiscal {usuario_cf} no es un CUIT válido.")
                if not es_persona_fisica(usuario_cf):
                    return _error(
                        "El usuario de Clave Fiscal tiene que ser el CUIT de una persona "
                        "física (el representante), no el de una empresa."
                    )
            if producto and not producto.isdigit():
                return _error("El producto de Xubio es un número (su ID).")
            if xubio_id and not xubio_id.isdigit():
                return _error("El client_id de Xubio son solo dígitos.")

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
