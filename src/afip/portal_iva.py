"""Lectura del Libro IVA presentado en Portal IVA (solo lectura).

Lo presentado en Portal IVA es lo que va a la DDJJ y a los asientos: las
compras en Xubio tienen que ser exactamente las del libro. Mis Comprobantes
(Recibidos) trae de más, así que este módulo da la lista contra la cual se
filtra. Ver CLAUDE.md, "Portal IVA".

Recorrido verificado a mano contra el portal real:

    buscador del portal -> "Portal IVA" (pestaña nueva, siapweb)
      -> CONSULTAR de "Declaraciones juradas presentadas"
      -> CONSULTAR de "Libro IVA"            (#/livas.anteriores)
      -> fila del período -> botón "Ver"     (liva.afip.gob.ar/.../vistaPrevia.do)
      -> "Comprobantes de Compras"           (verCompras.do?t=21, se navega a la URL)
      -> DataTable con todas las filas

**Nunca** se toca "Nueva declaración jurada", RECTIFICAR, PRESENTACIÓN,
Importar, Guardar ni Agregar: cada clic se busca por su texto exacto y el de
"Ver" se elige por su título.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin

from src import config
from src.afip.mis_comprobantes import (
    BUSCADOR_PORTAL,
    Diagnostico,
    ErrorMisComprobantes,
    MisComprobantes,
    _cerrar_avisos_del_portal,
)
from src.database.models import Cliente
from src.security import crypto
from src.utils.helpers import normalizar_cuit

log = logging.getLogger(__name__)

NOMBRE_SERVICIO = "Portal IVA"

# Columnas del DataTable de compras (los encabezados vienen repetidos y no
# sirven para ubicarlas; verificado con cuatro libros reales).
# El listado de ventas tiene las mismas posiciones: en la 11 y la 12 va el
# comprador en vez del vendedor.
COL_FECHA, COL_TIPO, COL_PTO_VTA, COL_NRO, COL_NRO_HASTA = 0, 1, 3, 4, 5
COL_CUIT_VENDEDOR, COL_NOMBRE_VENDEDOR, COL_TOTAL = 11, 12, 23
#: Una fila de ventas puede agrupar un rango de tickets: se expande hasta este tope.
TOPE_RANGO = 5000

#: Un período del listado es "MM/AAAA" solo, nunca parte de una fecha.
_PERIODO = re.compile(r"(?<![\d/])(\d{2})/(\d{4})(?![\d/])")
_FECHA = re.compile(r"(?<![\d/])(\d{2})/(\d{2})/(\d{4})(?![\d/])")

#: Lo que se le pide al navegador: período, secuencia y fecha de cada fila que
#: tenga un botón "Ver", y su posición entre esos botones.
_JS_FILAS = """() => {
    const botones = [...document.querySelectorAll('button[title="Ver"], a[title="Ver"]')];
    return botones.map((b, indice) => {
        let nodo = b.parentElement, texto = '';
        // Se sube hasta el contenedor de la fila: el primero que nombra un
        // formulario (F2084, F2002...). Más arriba ya entrarían otras filas.
        while (nodo && !/\\bF\\d{4}\\b/.test(nodo.innerText || '')) nodo = nodo.parentElement;
        texto = nodo ? nodo.innerText : '';
        return {indice, texto};
    });
}"""

_JS_DATATABLE = """() => {
    const out = [];
    if (window.jQuery && jQuery.fn.dataTable) {
        jQuery('table').each(function () {
            if (jQuery.fn.dataTable.isDataTable(this)) {
                out.push(jQuery(this).DataTable().rows().data().toArray());
            }
        });
    }
    return out;
}"""


class ErrorPortalIVA(ErrorMisComprobantes):
    pass


@dataclass(frozen=True)
class CompraLibro:
    tipo_cbte: int
    pto_vta: int
    nro: int
    emisor_cuit: str
    fecha: dt.date | None = None
    total: Decimal | None = None
    emisor_nombre: str = ""

    @property
    def clave(self) -> tuple[int, int, int, str]:
        return (self.tipo_cbte, self.pto_vta, self.nro, self.emisor_cuit)

    def a_dict(self) -> dict:
        d = asdict(self)
        d["fecha"] = self.fecha.isoformat() if self.fecha else None
        d["total"] = str(self.total) if self.total is not None else None
        return d


@dataclass
class Presentacion:
    """Una fila del listado de libros presentados."""

    indice: int
    periodo: tuple[int, int]  # (año, mes)
    presentado_el: dt.date | None
    secuencia: str


@dataclass
class LibroIVA:
    periodo: tuple[int, int]
    presentado_el: dt.date | None
    secuencia: str
    compras: list[CompraLibro] = field(default_factory=list)
    #: Las ventas del mismo libro. La contraparte (emisor_*) es el comprador.
    ventas: list[CompraLibro] = field(default_factory=list)


# --- lógica pura (testeable sin navegador) ---

def parsear_fila_listado(indice: int, texto: str) -> Presentacion | None:
    """Saca período, fecha de presentación y secuencia del texto de una fila."""
    periodo = _PERIODO.search(texto)
    if not periodo:
        return None
    fecha = _FECHA.search(texto)
    presentado = None
    if fecha:
        d, m, a = (int(x) for x in fecha.groups())
        try:
            presentado = dt.date(a, m, d)
        except ValueError:
            presentado = None
    sec = re.search(r"(?:DJ\s+)?(?:Original|Rectificativa(?:\s*N?°?\s*\d+)?)", texto, re.I)
    secuencia = sec.group(0).strip() if sec else ""
    return Presentacion(
        indice=indice,
        periodo=(int(periodo.group(2)), int(periodo.group(1))),
        presentado_el=presentado,
        secuencia=secuencia,
    )


def elegir_presentacion(
    filas: list[Presentacion], periodo: tuple[int, int]
) -> Presentacion | None:
    """La presentación vigente del período: si hay rectificativas, la última."""
    candidatas = [f for f in filas if f.periodo == periodo]
    if not candidatas:
        return None
    return max(candidatas, key=lambda f: (f.presentado_el or dt.date.min, f.indice))


def _entero(valor) -> int:
    m = re.search(r"\d+", str(valor or ""))
    if not m:
        raise ValueError(f"sin número: {valor!r}")
    return int(m.group())


def _importe(valor) -> Decimal | None:
    try:
        return Decimal(str(valor).replace(",", "")) if valor not in (None, "") else None
    except InvalidOperation:
        return None


def _fecha(valor) -> dt.date | None:
    m = _FECHA.search(str(valor or ""))
    if not m:
        return None
    d, mes, a = (int(x) for x in m.groups())
    return dt.date(a, mes, d)


def parsear_compras(filas: list[list], expandir_rangos: bool = False) -> list[CompraLibro]:
    """Convierte las filas del DataTable (compras o ventas) en CompraLibro.

    Con ``expandir_rangos`` una fila "Número Desde / Número Hasta" (tickets
    agrupados en las ventas) da un comprobante por número.
    """
    compras = []
    for fila in filas:
        try:
            desde = _entero(fila[COL_NRO])
            hasta = desde
            if expandir_rangos and len(fila) > COL_NRO_HASTA and fila[COL_NRO_HASTA] not in (None, ""):
                hasta = max(desde, _entero(fila[COL_NRO_HASTA]))
                if hasta - desde > TOPE_RANGO:
                    raise ValueError(f"rango {desde}-{hasta} demasiado grande")
            for nro in range(desde, hasta + 1):
                compras.append(
                    CompraLibro(
                        tipo_cbte=_entero(fila[COL_TIPO]),
                        pto_vta=_entero(fila[COL_PTO_VTA]),
                        nro=nro,
                        emisor_cuit=normalizar_cuit(fila[COL_CUIT_VENDEDOR]) or "",
                        fecha=_fecha(fila[COL_FECHA]),
                        total=_importe(fila[COL_TOTAL]) if hasta == desde else None,
                        emisor_nombre=str(fila[COL_NOMBRE_VENDEDOR] or "").strip(),
                    )
                )
        except (IndexError, ValueError) as exc:
            raise ErrorPortalIVA(
                f"Una fila del Libro IVA no tiene la forma esperada ({exc}). "
                "Puede que Portal IVA haya cambiado las columnas."
            ) from exc
    return compras


# --- navegador ---

class PortalIVA:
    """Lee las compras de los libros presentados. Una sesión de navegador para
    todos los períodos pedidos."""

    def libros_de_compras(
        self, cliente: Cliente, periodos: list[tuple[int, int]], headless: bool = True
    ) -> dict[tuple[int, int], LibroIVA | None]:
        """Para cada período, el libro presentado o ``None`` si todavía no se
        presentó."""
        from playwright.sync_api import sync_playwright

        usuario, password = self._credenciales(cliente)
        perfil = config.DOWNLOADS_PATH / ".perfiles" / str(usuario)
        perfil.mkdir(parents=True, exist_ok=True)
        diag = Diagnostico(config.DOWNLOADS_PATH / ".debug" / str(cliente.cuit))
        resultado: dict[tuple[int, int], LibroIVA | None] = {}

        # Un login completo por período. Verificado: el visor del libro admite
        # una sola consulta por sesión; un segundo libro en la misma sesión da
        # "El usuario no está logueado o la sesión ha expirado".
        with sync_playwright() as p:
            for periodo in periodos:
                resultado[periodo] = self._un_periodo(p, perfil, headless, usuario, password, periodo, diag)
        return resultado

    def _credenciales(self, cliente: Cliente) -> tuple[str, str]:
        usuario = cliente.clave_fiscal_usuario
        password = crypto.descifrar(cliente.clave_fiscal_password)
        if not (usuario and password):
            raise ErrorPortalIVA(f"{cliente.cuit}: faltan las credenciales de Clave Fiscal.")
        if normalizar_cuit(usuario) != normalizar_cuit(cliente.cuit):
            # Solo se verificó con quien se representa a sí mismo. Leer el libro
            # de otro contribuyente exige elegirlo en el portal y ese paso no se
            # probó: mejor frenar que leer el libro equivocado.
            raise ErrorPortalIVA(
                f"{cliente.cuit}: leer Portal IVA de un representado (usuario "
                f"{usuario}) todavía no está verificado. Hay que configurar las "
                "compras de este cliente a mano por ahora."
            )
        return usuario, password

    def _un_periodo(self, p, perfil, headless, usuario, password, periodo, diag) -> LibroIVA | None:
        contexto = p.chromium.launch_persistent_context(
            user_data_dir=str(perfil), headless=headless,
            viewport={"width": 1440, "height": 900},
        )
        pagina = contexto.pages[0] if contexto.pages else contexto.new_page()
        pagina.set_default_timeout(30_000)
        try:
            MisComprobantes()._ir_al_portal(pagina, usuario, password, diag)
            servicio = self._abrir_portal_iva(pagina, diag)
            return self._leer_periodo(servicio, periodo, diag)
        except ErrorMisComprobantes:
            raise
        except Exception as exc:
            diag.volcar(contexto.pages[-1], "portal-iva-error")
            raise ErrorPortalIVA(f"Falló la lectura de Portal IVA: {exc}") from exc
        finally:
            contexto.close()

    def _abrir_portal_iva(self, pagina, diag: Diagnostico):
        log.info("Abriendo %s desde el portal", NOMBRE_SERVICIO)
        _cerrar_avisos_del_portal(pagina)
        pagina.fill(BUSCADOR_PORTAL, NOMBRE_SERVICIO)
        pagina.wait_for_timeout(2500)
        enlace = pagina.locator("a.dropdown-item", has_text="IVA").first
        if enlace.count() == 0:
            diag.volcar(pagina, "sin-portal-iva")
            raise ErrorPortalIVA(
                "El buscador del portal no encontró 'Portal IVA': el usuario no "
                "tiene el servicio adherido."
            )
        with pagina.context.expect_page(timeout=30_000) as nueva:
            enlace.click()
        servicio = nueva.value
        servicio.wait_for_load_state("networkidle")
        servicio.wait_for_timeout(2000)
        servicio.set_default_timeout(30_000)
        return servicio

    def _consultar(self, servicio, seccion: str, diag: Diagnostico) -> None:
        """Clic en el CONSULTAR de la tarjeta que nombra ``seccion``."""
        # Portal IVA es una aplicación de una sola página: después de navegar
        # tarda en dibujar las tarjetas, y "networkidle" no lo espera.
        try:
            servicio.get_by_text(seccion).first.wait_for(timeout=30_000)
            servicio.get_by_text("CONSULTAR", exact=True).first.wait_for(timeout=30_000)
        except Exception:
            pass  # el chequeo de abajo da el error con diagnóstico
        tarjeta = servicio.locator("div", has_text=seccion).filter(
            has=servicio.get_by_text("CONSULTAR", exact=True)
        ).last
        boton = tarjeta.get_by_text("CONSULTAR", exact=True).first
        if boton.count() == 0:
            diag.volcar(servicio, "portal-iva-sin-consultar")
            raise ErrorPortalIVA(f"No se encontró CONSULTAR de '{seccion}' en Portal IVA.")
        boton.click()
        servicio.wait_for_load_state("networkidle")
        servicio.wait_for_timeout(2500)

    def _listado(self, servicio, diag: Diagnostico) -> list[Presentacion]:
        """Las filas del listado de Libros IVA presentados."""
        self._consultar(servicio, "Declaraciones juradas presentadas", diag)
        self._consultar(servicio, "Libro IVA", diag)
        if "livas.anteriores" not in servicio.url:
            diag.volcar(servicio, "portal-iva-listado")
            raise ErrorPortalIVA("No se llegó al listado de libros presentados.")
        servicio.wait_for_timeout(1500)
        return [
            f for f in (parsear_fila_listado(x["indice"], x["texto"])
                        for x in servicio.evaluate(_JS_FILAS))
            if f is not None
        ]

    def presentaciones(self, cliente: Cliente, headless: bool = True) -> list[Presentacion]:
        """Todos los libros presentados del cliente (lista vacía si no tiene).

        Lanza ErrorPortalIVA si el usuario no tiene Portal IVA o es un
        representado (no verificado).
        """
        from playwright.sync_api import sync_playwright

        usuario, password = self._credenciales(cliente)
        perfil = config.DOWNLOADS_PATH / ".perfiles" / str(usuario)
        diag = Diagnostico(config.DOWNLOADS_PATH / ".debug" / str(cliente.cuit))
        with sync_playwright() as p:
            contexto = p.chromium.launch_persistent_context(
                user_data_dir=str(perfil), headless=headless,
                viewport={"width": 1440, "height": 900},
            )
            pagina = contexto.pages[0] if contexto.pages else contexto.new_page()
            pagina.set_default_timeout(30_000)
            try:
                MisComprobantes()._ir_al_portal(pagina, usuario, password, diag)
                servicio = self._abrir_portal_iva(pagina, diag)
                return self._listado(servicio, diag)
            except ErrorMisComprobantes:
                raise
            except Exception as exc:
                diag.volcar(contexto.pages[-1], "portal-iva-error")
                raise ErrorPortalIVA(f"Falló la lectura de Portal IVA: {exc}") from exc
            finally:
                contexto.close()

    def _leer_periodo(self, servicio, periodo: tuple[int, int], diag: Diagnostico) -> LibroIVA | None:
        anio, mes = periodo
        etiqueta = f"{mes:02d}/{anio}"
        filas = self._listado(servicio, diag)
        elegida = elegir_presentacion(filas, periodo)
        if elegida is None:
            log.info("Libro IVA %s: todavía no presentado", etiqueta)
            return None
        log.info("Libro IVA %s: presentado el %s (%s)", etiqueta, elegida.presentado_el, elegida.secuencia)

        boton = servicio.locator('button[title="Ver"], a[title="Ver"]').nth(elegida.indice)
        if "rectific" in (boton.inner_text() or "").lower():
            raise ErrorPortalIVA("El botón elegido no es 'Ver': se frena por seguridad.")
        # "Ver" lleva al visor del libro (liva.afip.gob.ar). Verificado: navega
        # en la misma pestaña; se busca en todas por si algún día abre otra.
        # No usar expect_page: esperar una pestaña que no llega hace que el
        # visor dé después "El usuario no está logueado".
        boton.click()
        vista = None
        for _ in range(30):
            servicio.wait_for_timeout(1000)
            vista = next(
                (pg for pg in servicio.context.pages if "liva.afip.gob.ar" in pg.url), None
            )
            if vista is not None:
                break
        if vista is None:
            diag.volcar(servicio, "portal-iva-sin-visor")
            raise ErrorPortalIVA("'Ver' no abrió el visor del Libro IVA.")
        vista.wait_for_load_state("networkidle")
        try:
            vista.get_by_text(f"Presentación {etiqueta}").first.wait_for(timeout=30_000)
        except Exception:
            pass  # el chequeo de abajo da el error con diagnóstico

        if f"Presentación {etiqueta}" not in vista.locator("body").inner_text():
            diag.volcar(vista, "portal-iva-vista")
            raise ErrorPortalIVA(f"La vista abierta no es la del período {etiqueta}.")

        # Los listados están en un menú plegado: se navega a sus URL, primero
        # compras y después ventas, en la misma sesión del visor.
        hrefs: dict[str, str] = {}
        for texto, href in vista.locator("a").evaluate_all(
            "els => els.map(e => [e.innerText.trim(), e.getAttribute('href') || ''])"
        ):
            hrefs.setdefault(texto, href)
        base = vista.url
        compras = parsear_compras(self._tabla(vista, base, hrefs, "Comprobantes de Compras", "verCompras", diag))
        ventas = parsear_compras(
            self._tabla(vista, base, hrefs, "Comprobantes de Ventas", "verVentas", diag),
            expandir_rangos=True,
        )
        log.info("Libro IVA %s: %s compras, %s ventas", etiqueta, len(compras), len(ventas))
        return LibroIVA(periodo, elegida.presentado_el, elegida.secuencia, compras, ventas)

    def _tabla(self, vista, base: str, hrefs: dict, texto_enlace: str, pagina: str, diag: Diagnostico) -> list[list]:
        """Navega a un listado del visor y devuelve las filas de su DataTable."""
        href = hrefs.get(texto_enlace)
        if not href or pagina not in href:
            diag.volcar(vista, "portal-iva-sin-listado")
            raise ErrorPortalIVA(f"No se encontró '{texto_enlace}' en el libro.")
        vista.goto(urljoin(base, href))
        vista.wait_for_load_state("networkidle")
        try:
            vista.wait_for_function(
                "() => window.jQuery && jQuery.fn.dataTable && "
                "jQuery('table').toArray().some(t => jQuery.fn.dataTable.isDataTable(t))",
                timeout=30_000,
            )
        except Exception:
            pass  # el chequeo de abajo da el error con diagnóstico
        tablas = vista.evaluate(_JS_DATATABLE)
        if len(tablas) != 1:
            diag.volcar(vista, "portal-iva-tablas")
            raise ErrorPortalIVA(f"Se esperaba una tabla en '{texto_enlace}' y hay {len(tablas)}.")
        return tablas[0]
