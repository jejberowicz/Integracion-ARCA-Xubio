# Carga_Datos_Arca — estado del proyecto

Sincroniza las ventas de ARCA (ex AFIP) hacia Xubio para las ~20 empresas de un
estudio contable. Corre desatendido, orquestado por Airflow.

Español rioplatense en código, comentarios, commits y CLI.

---

## Cómo está armado

```
main.py                   CLI (click). Único punto de entrada
src/config.py             lee el .env
src/security/crypto.py    cifrado Fernet de secretos guardados en la base
src/database/models.py    Cliente, Comprobante, TicketAcceso, LogSync
src/importador.py         lectura de planillas .xlsx/.csv
src/afip/
  base.py                 FuenteVentas (interfaz) + ComprobanteNormalizado
  wsaa.py                 autenticación AFIP, cache del Ticket de Acceso (12 h)
  wsfe.py                 fuente 'wsfe'  (WSFEv1, con certificado)
  mis_comprobantes.py     fuente 'mis_comprobantes' (scraping + CSV)
  inferencia.py           reconstrucción de alícuotas (solo respaldo)
  tablas.py               tipos de comprobante y alícuotas de AFIP
  transporte.py           TLS especial para AFIP
src/xubio/client.py       OAuth2, HTTP, maestros, alta de comprobantes
src/xubio/mapeo.py        traducción AFIP -> Xubio (todo el esquema vive acá)
src/sync.py               orquestador
src/web/                  panel web (Flask): configuración y monitoreo mes a mes
src/verificacion.py       control ARCA contra Xubio, por mes (lo lee el monitoreo)
src/afip/portal_iva.py    lectura del Libro IVA presentado (solo lectura)
scripts/programador.py    carga diaria dentro de Docker (reemplaza a Airflow ahí)
Dockerfile, docker-compose.yml   servicios web + programador
airflow/dags/             DAG diario, una rama por cliente
scripts/airflow.sh        instalar / iniciar / probar Airflow
```

Flujo: ARCA → `ComprobanteNormalizado` → tabla `comprobantes_venta` → Xubio.
La fuente se elige por cliente (`clientes_afip.fuente_ventas`); el orquestador
no sabe cuál es.

**Todos los clientes van por `mis_comprobantes`**, y es lo que queda al dar de
alta. `wsfe` (certificado + punto de venta de web service) se evaluó y **no es
viable hoy**: ningún cliente factura desde un punto de venta de web service y
nadie iba a abrir uno nuevo solo para esto. El código queda como posible
adaptación a futuro. Un cliente en `mis_comprobantes` puede no tener todavía
la Clave Fiscal: queda configurado y el sync avisa que faltan las credenciales.

**Compras.** Xubio tiene su propio módulo de importación desde Portal IVA, así
que para muchos clientes las compras no son asunto de este programa: cargarlas
también las duplicaría. Eso se registra en `clientes_afip.fuente_compras`
(`portal_iva_xubio` | `mis_comprobantes` | `ninguna`). `analizar-xubio` informa cuántas
compras hay y hasta cuándo llegan, pero **no deduce el origen**: unas compras
cargadas ayer pueden venir del módulo de Xubio o de alguien cargándolas a mano,
y el registro no lo distingue. La decisión la toma quien conoce al cliente.

Con `fuente_compras = mis_comprobantes`, `sync` baja también la solapa
"Recibidos" (`#btnRecibidos`, misma pantalla y selectores que Emitidos), las
guarda en `comprobantes_compra` y las sube a Xubio. Solo está implementado el
modo **sin IVA** (clientes sin crédito fiscal: exentos en IVA y
monotributistas): se configura con `mapear-compras`.

> **Lo presentado en Portal IVA es sagrado.** El Libro IVA presentado es lo que
> va a la DDJJ y después a los asientos: las compras en Xubio tienen que ser
> **exactamente** las de ese libro. Recibidos trae de más (julio 2026 de un
> cliente: 40 recibidas, 24 en el libro). Por eso subir todo Recibidos está
> mal: nadie tiene que tener `fuente_compras = mis_comprobantes`.

**`fuente_compras = libro_iva`** es la forma correcta (`src/afip/portal_iva.py`,
`conciliar_con_libro` en `src/sync.py`): baja Recibidos, lee el libro
presentado de cada mes cerrado (tabla `libros_iva`, se lee una sola vez) y
marca `en_libro_iva` en cada compra. Solo se suben las que están en el libro;
las otras quedan `ignorado`. Avisa (sin frenar) lo del libro que falta en
Recibidos y lo subido a Xubio que no está en el libro (**nunca** borra de
Xubio). Si el libro de un mes no está presentado, ese mes queda esperando y
`last_sync` no avanza: la corrida del día siguiente vuelve a mirar. Los libros
se presentan entre el 11 y el 13, así que las compras entran unos días después
del día 10. Solo verificado para quien se representa a sí mismo.

Hoy **todos los clientes cargan compras**: `libro_iva` los que presentan Libro
IVA en 2026, `mis_comprobantes` (todo Recibidos, sin verificar) el resto:
monotributistas, los que no presentaron libros en 2026 y las empresas que
entran con la clave de un representante (Portal IVA para representados no
está verificado).

**Verificación y monitoreo.** `main.py verificar` (`src/verificacion.py`)
compara mes a mes lo que dice ARCA (Emitidos; Libro IVA o Recibidos) contra
los listados de Xubio, por (tipo de Xubio, número con letra), y guarda el
resultado en `verificaciones`. La pantalla `/monitoreo` del panel lo muestra
como grilla cliente × mes, con el detalle al pasar el mouse. Los comprobantes
sin importe neto (que Xubio no acepta) no cuentan como faltantes: se listan
aparte. Solo lee; el programador la corre después de cada carga.

Colores del monitoreo (`color_celda` en `src/web/app.py`): **verde** cargado
(coincide con ARCA, o cargado sin poder verificar), **amarillo** se intentó y
hubo errores (o Xubio tiene de más), **rojo** no está cargado. El mes en curso
y los siguientes nunca van en rojo. Sin credenciales de Xubio no hay forma de
saber qué hay cargado: se juzga por lo que subió el programa.

**Filas manuales** (`filas_manuales`, `estados_manuales`): controles que se
marcan con un clic en el monitoreo, como un extracto bancario. Rojo: no
tenemos el extracto; amarillo: lo tenemos y falta pasarlo; verde: pasado. Se
agregan y quitan desde la misma pantalla. Los nombres de las filas son datos
del cliente: viven en la base, no en el código.

> **PENDIENTE IMPORTANTE — Otros Tributos de las compras.** El CSV de ARCA trae
> "Otros Tributos" como un único total, sin decir qué impuesto es. Hoy van todos
> a la percepción configurada ("Otras Percepciones", −130). Hay que cruzarlos
> con **Mis Retenciones** de ARCA para cargar como **percepción de IVA** las que
> correspondan y dejar el resto en otros tributos. Las compras a revisar son las
> de `comprobantes_compra` con `imp_trib > 0` y `xubio_id` cargado.

Base: SQLite por defecto (`DATABASE_URL` en el `.env`). El modelo también
soporta Postgres (hay un `docker-compose.yml`), pero hoy se usa SQLite.

---

## Hechos verificados contra las APIs reales

Todo esto se comprobó con credenciales de producción. **No son suposiciones y
contradice lo que dice la documentación o lo que parecería razonable.** Si algo
acá parece raro, es porque la realidad es rara.

### AFIP / WSFEv1

- **WSFEv1 NO puede leer los comprobantes hechos desde Comprobantes en Línea.**
  Solo ve puntos de venta habilitados para web service. Un punto de venta del
  portal devuelve `11002` en `FECompUltimoAutorizado` y `602` en
  `FECompConsultar`. Por eso `wsfe` sirve únicamente para clientes que facturan
  desde un sistema propio integrado por API.
- Los servidores de AFIP negocian Diffie-Hellman con clave de 1024 bits y
  OpenSSL 3 los rechaza (`DH_KEY_TOO_SMALL`). Hace falta `SECLEVEL=1`, y al
  construir el contexto SSL a mano hay que cargar las CA raíz explícitamente
  (ver `src/afip/transporte.py`).
- El servicio se asocia en *Administrador de Relaciones → Nueva Relación →
  Buscar → **WebServices** → Facturación Electrónica*. **No** está en "Servicios
  Interactivos".
- Sin esa asociación, WSAA responde "Computador no autorizado a acceder al
  servicio".
- El TA dura 12 h y AFIP rechaza pedir otro mientras haya uno vigente: por eso
  se cachea en `tickets_acceso`.

### Portal Mis Comprobantes

- La Clave Fiscal es **siempre de una persona física**. El CUIT de una empresa
  da "Número de CUIL/CUIT incorrecto". Para un cliente persona jurídica hay que
  usar el CUIT de su representante.
- Una credencial suele cubrir **varias empresas** (ver comando `representados`).
- `https://serviciosjava2.afip.gob.ar/mis-comprobantes/` **está muerta** (404).
  Al servicio (`https://fes.afip.gob.ar/mcmp/jsp/index.do`) se llega escribiendo
  "Mis Comprobantes" en `#buscadorInput` del portal y clickeando
  `a.dropdown-item`; **abre una pestaña nueva**.
- La primera pantalla del servicio lista un panel por empresa representada
  (`a.panel`); el propio usuario aparece **dos veces**.
- Quien **solo se representa a sí mismo** no ve la lista de empresas: el
  servicio abre directo en el menú Emitidos/Recibidos
  (`setearContribuyente.do?idContribuyente=0`).
- Al entrar, el portal puede mostrar avisos que **tapan el buscador** (ej.:
  "Registrar correo electrónico"). Se cierran con "Recordar más tarde"; si no,
  parece que el usuario no tiene el servicio.
- Después: `#btnEmitidos` → `#fechaEmision` (un solo campo, daterangepicker,
  formato `dd/mm/aaaa - dd/mm/aaaa`) → `#buscarComprobantes`.
- **La descarga es un ZIP** con el CSV adentro.
- La sesión expira rápido: el perfil persistente **no** la mantiene entre
  corridas. Cada corrida se loguea.
- El CSV **sí trae el IVA discriminado**, con un par de columnas por alícuota
  (`IVA 21%` / `Imp. Neto Gravado IVA 21%`, etc.). La inferencia quedó solo como
  respaldo.
- Cuidado al mapear columnas: `Imp. Neto Gravado Total` se pisa por prefijo con
  `Imp. Neto Gravado IVA 0%`, y `Total IVA` con `IVA 21%`. **La coincidencia
  exacta va primero.**

### Portal IVA (Libro IVA presentado)

- Se llega igual que a Mis Comprobantes: buscador del portal → "Portal IVA"
  (abre pestaña nueva en `siapweb.cloud.afip.gob.ar/iva/#/init`).
- **No tocar "Nueva declaración jurada"** (crea borradores) **ni RECTIFICAR**.
  Lo de solo lectura: "Declaraciones juradas presentadas" → CONSULTAR →
  "Libro IVA" → CONSULTAR. Lista una fila por período (formulario F2084, la
  de sujetos exentos) con tres botones: acuse, **Ver** y Rectificar.
- "Ver" abre `liva.afip.gob.ar/liva/jsp/vistaPrevia.do`, que tiene un botón
  PRESENTACIÓN (no tocar). Las compras están en `verCompras.do?t=21`; el
  enlace está en un menú plegado, así que se navega a la URL.
- El listado es un DataTable paginado: se leen todas las filas con
  `jQuery(tabla).DataTable().rows().data()`. Columnas útiles: 0 fecha
  (dd/mm/aaaa), 1 tipo, 3 punto de venta, 4 número, **11 CUIT del vendedor**
  (los nombres de columna vienen repetidos y no sirven para ubicarla),
  23 total. El botón "CSV" de la pantalla no dispara una descarga.
- Cada libro registra solo comprobantes con fecha de su propio período.
- El listado de compras de un exento **no trae percepciones**.
- Portal IVA es una aplicación de una sola página: después de cada navegación
  hay que **esperar** a que dibuje (las tarjetas, la pestaña de "Ver", el
  DataTable); `networkidle` no alcanza.
- Volver a la URL de inicio deja la página en blanco: la sesión viaja en el
  enlace del buscador del portal.
- "Ver" **navega en la misma pestaña** al visor (`liva.afip.gob.ar`). No usar
  `expect_page`: esperar una pestaña que no llega hace que después el visor
  responda "El usuario no está logueado o la sesión ha expirado".
- El visor admite **un libro por sesión**: un segundo libro en el mismo login
  da ese mismo error. Se hace un login por período (~20 s cada uno).
- El período de una fila se compara exacto ("07/2026" aparece también dentro
  de la fecha de presentación "13/07/2026" de otra fila).

### Xubio

- Token: `POST` al TokenEndpoint con `grant_type` como form-data y credenciales
  en Basic auth. Con `GET` devuelve **200 y cuerpo vacío**, que es la peor forma
  posible de fallar.
- **Los errores de validación llegan con estado 401** y el motivo en
  `description`, enterrado bajo un stack trace de Java. No confundirlos con
  token vencido: reintentarlos en un POST puede duplicar el comprobante.
- **La API ignora los filtros por CUIT** (`?identificacionTributaria=`,
  `?CUIT=`, `?codigo=` devuelven la lista completa). Solo funciona `?nombre=`,
  que no sirve porque Xubio recorta los nombres a 30 caracteres. El CUIT figura
  únicamente en el **detalle** de cada cliente, así que hay que indexar
  pidiéndolos uno por uno.
- No existe recurso de productos: `/productoBean` y variantes dan 500. El
  catálogo se deduce de los renglones de los comprobantes ya cargados.
- Esquema de `comprobanteVentaBean`, verificado leyendo registros reales:
  - `tipo` es un **entero** (1 factura, 2 nota de débito, 3 nota de crédito).
  - La letra fiscal **no es un campo**: va como prefijo de `numeroDocumento`
    (`"C-00001-00000764"`).
  - Los maestros se referencian como objetos `{"ID": n}` (moneda, cliente,
    puntoVenta). La moneda es un ID negativo fijo: −2 pesos, −3 dólares.
  - Importes: `importeGravado`, `importeImpuestos`, `importetotal` (esta última
    **toda en minúscula**).
  - `condicionDePago` es obligatorio.
  - En los renglones, **`iva` es el importe en pesos, no el porcentaje.** La
    tasa se deduce dividiendo por `importe`.
  - **`cotizacion` debe ser el entero `1`**: con `1.0` rechaza con "La
    cotización para moneda principal no puede ser distinta de 1".
- En Xubio la tasa de IVA es atributo del **producto**, así que hace falta un
  producto por alícuota (`config_xubio.producto_por_alicuota`).
- La API acepta `fechaDesde`/`fechaHasta` en los listados de comprobantes (los
  dos o ninguno: si falta uno da 406). Sin filtro devuelve una tanda recortada.

### Xubio — compras

Verificado contra compras reales importadas en Xubio desde el CSV de Portal
IVA (133 de 133 con la misma forma) y con altas por API:

- `comprobanteCompraBean`. Un cliente sin crédito fiscal (exento en IVA)
  va con **un renglón sin IVA** por
  el total menos los tributos, contra un producto de compras fijo; los
  tributos van en `transaccionPercepcionItems`.
- Proveedores en **`/ProveedorBean`, con mayúscula**: `/proveedorBean` da 500.
  Como con los clientes, el listado no trae CUIT y el filtro se ignora; el CUIT
  está en el detalle, en `cuit` (minúscula).
- Alta de proveedor: **`categoriaFiscal` es obligatoria** ("Debe indicar la
  categoría fiscal"). IDs: 1 inscripto, 3 consumidor final, 4 monotributista,
  5 exento.
- **La API ignora `puntoVenta` en el alta** de compras: queda `_____` se mande
  como texto, como número o no se mande. El número completo queda en
  `numeroDocumento`. La `provincia` sí se guarda (se usa la del proveedor).
- Liquidación B (AFIP 64) es **`tipo` 17** en Xubio, con letra B en
  `numeroDocumento` y el mismo renglón que una factura (verificado con una que
  cargó el importador de Portal IVA de Xubio).
- **Xubio no acepta compras con el renglón en $0** ("Debe especificar el precio
  para el producto") ni sin renglones ("Debe especificar al menos un item").
  Quedan afuera los comprobantes de total $0 y las notas de crédito que son
  enteras tributo, aunque estén en el libro presentado.
- `DELETE /comprobanteCompraBean/{id}` borra la compra (verificado: deja de
  aparecer en el listado del día).
- **El Libro IVA presentado es un subconjunto de Recibidos** (verificado,
  julio a octubre de 2026 de un cliente): todo lo del libro está en
  Recibidos, pero no al revés. Ver "Lo presentado en Portal IVA es sagrado".

---

## Estado actual

| Pieza | Estado |
|---|---|
| Descarga por `mis_comprobantes` (scraping) | Funciona end-to-end |
| Descarga por `wsfe` | Funciona, pero no se usa: queda como adaptación a futuro |
| Parseo del CSV con alícuotas reales | Funciona |
| Alta de comprobante en Xubio | **Verificado con uno real** (`transaccionid 9000001`) |
| Protección contra duplicados en Xubio | Funciona (17 detectados como ya cargados) |
| Compras por `mis_comprobantes` (Recibidos → Xubio) | Funciona técnicamente, pero **no usar**: sube de más (ver Portal IVA) |
| Compras `libro_iva` (Recibidos filtrado por el libro presentado) | Verificado en vivo: agosto a octubre 2026 de un cliente concilian exacto contra Xubio |
| Compras con IVA discriminado (inscriptos) | No implementado |
| DAG de Airflow (`arca_xubio_sincronizacion`) | Parsea y corre; falta dejarlo como servicio |
| 231 tests | Pasan, sin tocar la red (6 del DAG, solo con Airflow instalado) |

### Clientes

20 cargados. Los tres primeros son los únicos configurados:

| Cliente | Estado |
|---|---|
| EMPRESA DEMO S.A. (30712345671) | Completo y probado. `mis_comprobantes`, producto 1000001 |
| PEREZ MARIA LAURA (27123456780) | Xubio OK. Falta fuente correcta. Usa 4 productos, mezcla 0 % y 21 % |
| GOMEZ JUAN CARLOS (20123456786) | Xubio OK, producto 1000002. Monotributista, todo Factura C |
| Los otros 17 | Inactivos, sin credenciales |

Una misma Clave Fiscal suele cubrir varias empresas: la del tercer cliente
representa a otras tres que **no están** en la planilla. Conviene correr
`representados` antes de salir a pedir credenciales cliente por cliente.

> Los nombres y CUIT de este archivo son ficticios. El repositorio no lleva
> datos reales de clientes: son de un estudio contable y están alcanzados por el
> secreto profesional.

---

## Orquestación

**Docker** (`docker compose up -d`) es la forma recomendada: un panel web
(`src/web/app.py`) y un programador (`scripts/programador.py`) que todos los
días corre `clientes-hoy` y la carga de cada uno, con las mismas reglas que el
DAG (se reintenta la descarga, nunca la subida). El panel es solo otra cara de
la base: "Ventas automáticas" es `clientes_afip.activo`, el medio de compras
es `fuente_compras`. No ofrece compras por Recibidos (ver Portal IVA), nunca
muestra secretos y la baja no borra nada. Detalles en el README.

Airflow sigue funcionando para quien lo tenga instalado:

El cron (`scripts/sincronizar.sh`) fue reemplazado por Airflow. El pipeline no
cambió: el DAG llama a `main.py` por subprocess, igual que hacía el shell.

- **Airflow vive en `.venv-airflow`, aparte del `.venv` del proyecto.** Airflow
  2.x pide SQLAlchemy < 2.0 y acá se usa 2.0.36. Por eso el DAG **no importa
  nada de `src/`**: si aparece un `from src...` en `airflow/dags/`, está mal.
- Lo único que cruza esa frontera es el **código de salida** de `main.py sync`:
  0 bien, 1 falla transitoria (se reintenta), 2 requiere que alguien resuelva
  algo a mano (no se reintenta). Está en `_codigo_de_salida`, con tests.
- **La descarga se reintenta; la subida a Xubio no** (`retries=0`). Un POST
  fallido no dice si el comprobante quedó creado igual.
- El calendario por cliente sigue en la base (`dia_sincronizacion`), no en el
  `schedule`. El DAG corre a diario y `clientes-hoy` decide las ramas.
- **Criterio del estudio: se cargan meses cerrados.** Con día 10, el 10 de
  noviembre se suben ventas y compras de octubre entero, y nada de noviembre
  (`rango_por_defecto`). Si se perdió un mes, la corrida siguiente lo recupera
  (arranca en el mes del último sync). Sin día configurado se sigue cargando
  hasta hoy; todos los clientes activos tienen día 10.
- `max_active_runs=1` reemplaza al `flock`; `max_active_tasks=1` evita dos
  navegadores de Playwright a la vez y dos escritores sobre SQLite.
- `tests/test_dag_airflow.py` se saltea solo si se corre con el intérprete del
  proyecto. Para correrlo de verdad:
  `.venv-airflow/bin/python -m pytest tests/test_dag_airflow.py`.

## Trampas conocidas

1. **`alta-masiva` ignora la columna `fuente` de la planilla.** Decía `wsfe`
   para los 20 y cada `--actualizar` revertía lo configurado. Ahora los
   clientes nuevos quedan en `mis_comprobantes` y a los existentes no se les
   cambia la fuente (solo con `cambiar-fuente`).
2. **Excel rompe los identificadores largos.** El `client_id` de Xubio tiene 99
   dígitos; si la celda no está en formato Texto, Excel lo guarda como
   `5,51E+98` y el valor **se pierde**. `alta-masiva` lo detecta y rechaza la
   fila.
3. **Los clientes pueden tener comprobantes ya cargados a mano en Xubio.** Antes
   de subir se consulta si el número existe. Si no se puede confirmar (más viejo
   que lo que devuelve la API), **no se sube**.
4. **Un POST fallido no se reintenta**: no hay forma de saber si el comprobante
   se creó igual.
5. Los CUIT de ejemplo tienen que ser válidos: la CLI valida el dígito
   verificador.

---

## Comandos

```bash
# Puesta a punto
python main.py init-db
python main.py generar-clave                    # FERNET_KEY para el .env

# Alta y configuración
python main.py alta-masiva planilla.xlsx [--actualizar] [--dry-run]
python main.py credencial-fiscal --cuit A --cuit B --usuario 20XXXXXXXXX
python main.py cambiar-fuente --cuit A --fuente mis_comprobantes
python main.py mapear-producto --cuit A --alicuota 21 --producto-id N
python main.py mapear-punto-venta --cuit A --pto-vta 1
python main.py cambiar-fuente-compras --cuit A --fuente mis_comprobantes
python main.py mapear-compras --cuit A --producto-id N --percepcion-id M
python main.py activar --cuit A [--solo]

# Diagnóstico (todo de solo lectura)
python main.py ver-config --cuit A
python main.py probar-afip --cuit A
python main.py probar-xubio --cuit A [--listar productos]
python main.py analizar-xubio [--cuit A]        # qué productos usa cada uno
python main.py representados --usuario 20XXXXXXXXX
python main.py libro-iva --cuit A --periodo 2026-10  # lee el libro presentado
python main.py verificar [--cuit A] [--anio 2026] [--solo-pendientes]
python main.py scrapear --cuit A --explorar     # vuelca el DOM del portal

# Operación
python main.py sync [--cuit A] [--solo-descargar|--solo-subir] [--solo-compras]
python main.py pendientes [--cuit A] [--compras]
python main.py clientes-hoy [--json]            # a quién le toca hoy (lo usa el DAG)
python main.py scrapear --cuit A --desde 2026-07-01 --hasta 2026-07-31 [--recibidos]
python main.py importar-csv --cuit A [--compras] archivo.csv
```

---

## Reglas de trabajo

- **Verificar contra la API real antes de escribir el mapeo.** Cada vez que se
  asumió algo, estaba mal. Los modos `--explorar` y `analizar-xubio` existen
  para eso.
- **Nunca emitir comprobantes en AFIP.** Solo se usan `FECompConsultar`,
  `FECompUltimoAutorizado` y `FEParamGetPtosVenta`.
  `tests/test_solo_lectura_afip.py` falla si alguien agrega una escritura.
- **Antes de escribir en Xubio, preguntar si ya existe.** Duplicar en la
  contabilidad de un cliente es más caro que dejar algo pendiente.
- **No pedir la Clave Fiscal por chat.** Se carga cifrada con
  `credencial-fiscal`. El diagnóstico del scraping está saneado para poder
  compartirse (`tests/test_diagnostico_no_filtra.py`).
- Nada de certificados, planillas, bases ni perfiles de navegador en git: ver
  `.gitignore`.
- Hay un hook que frena el push si detecta datos de clientes en los commits.
  Se instala con `git config core.hooksPath .githooks` (hace falta una vez por
  clon). Compara contra los datos de la propia base, así que se mantiene solo a
  medida que se cargan clientes.
- **Tampoco datos de clientes en el código.** Razones sociales, CUIT, CAE e
  importes de comprobantes reales están alcanzados por el secreto profesional,
  aunque no sean credenciales. Los ejemplos del README, los tests y este archivo
  usan datos ficticios con CUIT de dígito verificador válido. Verificar contra
  producción es necesario, pero lo que se verificó no se copia al repositorio.
