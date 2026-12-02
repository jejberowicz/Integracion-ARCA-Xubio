# Carga_Datos_Arca

Descarga las ventas de ARCA (ex AFIP) y las carga en Xubio, para varias empresas.

**Todos los clientes van por `mis_comprobantes`** (portal de ARCA con Clave
Fiscal): es la fuente que se configura por defecto en el alta.

| Fuente | Cuándo usarla | Qué necesita |
|---|---|---|
| `mis_comprobantes` | **La que se usa.** Comprobantes en Línea, controlador fiscal, talonario manual | Clave Fiscal |
| `wsfe` | *Posible adaptación a futuro, hoy no se usa.* Solo sirve si el cliente factura desde un sistema integrado por web service | Certificado digital (`.key` + `.crt`) |

> **Por qué no `wsfe`.** Se evaluó y no resultó viable: ningún cliente factura
> desde un punto de venta de web service, y nadie iba a empezar a facturar
> desde uno nuevo solo para esto. El código queda por si algún cliente llega a
> tener un facturador integrado por API.

> **Importante.** WSFEv1 solo ve los puntos de venta habilitados para web
> service. Si el cliente factura desde el portal de Comprobantes en Línea, sus
> comprobantes **no se pueden leer por API**, por más que el certificado esté
> bien: `FECompUltimoAutorizado` devuelve 11002 ("El punto de venta no se
> encuentra habilitado a usar en el presente WS") y `FECompConsultar` devuelve
> 602. Verificado contra producción. Esos clientes van por `mis_comprobantes`.
>
> Antes de tramitar un certificado, conviene mirar en ARCA
> (*Administración de puntos de venta y domicilios*) de qué sistema es el punto
> de venta: si dice "Comprobantes en Línea", el certificado no sirve para nada.

Las dos fuentes traen el desglose de IVA por alícuota: el CSV del portal tiene
una columna de importe y otra de base por cada tasa (2,5 / 5 / 10,5 / 21 / 27).
La inferencia quedó solo como respaldo para formatos viejos que no tengan esas
columnas, y cuando se usa queda marcado en `alicuotas_inferidas`.

## Puesta en marcha

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
python main.py generar-clave    # pegar el resultado en FERNET_KEY del .env

docker compose up -d            # PostgreSQL
python main.py init-db
```

Si venías de la base SQLite original:

```bash
python scripts/migrar_sqlite.py data/empresa_contable.db
```

## De dónde salen las credenciales

**AFIP, fuente `wsfe`** — por cada cliente hace falta un certificado digital:

1. Generar la clave y el CSR (o usar `scripts/generar_csr.py`, que lo hace para
   toda la planilla):
   ```bash
   openssl genrsa -out .certs/30712345671.key 2048
   openssl req -new -key .certs/30712345671.key \
     -subj "/C=AR/O=ACME SA/CN=carga-datos/serialNumber=CUIT 30712345671" \
     -out .certs/30712345671.csr
   ```
   ARCA valida `O` contra la razón social y `serialNumber` contra el CUIT.
2. En ARCA con Clave Fiscal: *Administración de Certificados Digitales* →
   **Agregar alias** → subir el `.csr` → descargar el `.crt` como
   `.certs/<CUIT>.crt`.
3. En *Administrador de Relaciones de Clave Fiscal* → **Nueva Relación** →
   en "Servicio" apretar **Buscar** → **WebServices** → **Facturación
   Electrónica**, y como representante elegir el alias del certificado.

   **No está en "Servicios Interactivos"**: esa rama es la de los servicios con
   pantalla web. WSFE es un web service y está en la rama *WebServices* del
   mismo selector. Sin este paso el certificado autentica pero no devuelve
   ningún punto de venta.
4. Si trabajás como contador, el cliente tiene que **delegarte** el servicio.

Homologación es otro circuito: los certificados se gestionan por **WSASS –
Autogestión Certificados Homologación**, pegando el texto del CSR en vez de
subir el archivo. No son intercambiables con los de producción, y WSASS no es
delegable (hay que entrar con la Clave Fiscal de la persona física).

**AFIP, fuente `mis_comprobantes`** — usuario y Clave Fiscal, sin certificado.

El usuario es **siempre el CUIT de una persona física**: el de una empresa da
"Número de CUIL/CUIT incorrecto" (verificado contra el portal). Para un cliente
persona jurídica hay que cargar el CUIT de su titular o representante, y esa
persona tiene que tener delegado *Mis Comprobantes* de la empresa.

**Xubio** — en el panel de *cada empresa*: Configuración → API/Integraciones →
crear una aplicación. Da un `client_id` y un `secret`. Son distintos por
empresa, por eso se guardan por cliente y no en el `.env`.

## Alta de clientes

```bash
# Cliente con facturación electrónica propia
python main.py alta-cliente \
  --cuit 30-71234567-1 --razon-social "ACME SA" \
  --fuente wsfe --key-path acme.key --crt-path acme.crt \
  --xubio-client-id XXX --xubio-secret YYY --producto-xubio-id 123

# Cliente con controlador fiscal
python main.py alta-cliente \
  --cuit 27-12345678-0 --razon-social "Kiosco Don José" \
  --fuente mis_comprobantes \
  --clave-fiscal-usuario 27123456780 --clave-fiscal-password '...' \
  --xubio-client-id ZZZ --xubio-secret WWW --producto-xubio-id 456
```

Las rutas de certificados relativas se resuelven contra `BASE_CERTS_PATH`.
La Clave Fiscal y el secret de Xubio se guardan cifrados con `FERNET_KEY`.

`--producto-xubio-id` es obligatorio en la práctica: Xubio exige un
producto/servicio existente en cada línea del comprobante, y ni AFIP ni Mis
Comprobantes devuelven el detalle de líneas. El ID se averigua con
`probar-xubio --listar productos` (ver abajo).

## Verificar antes de sincronizar

```bash
python main.py probar-afip  --cuit 30712345671   # WSAA + puntos de venta
python main.py probar-xubio --cuit 30712345671   # autenticación
python main.py probar-xubio --cuit 30712345671 --listar productos
```

`probar-afip` autentica contra WSAA y lista los puntos de venta habilitados sin
descargar comprobantes: es la forma barata de saber si el certificado quedó bien
asociado al servicio de Facturación Electrónica.

## Uso diario

```bash
python main.py sync                                  # todos los clientes activos
python main.py sync --cuit 30712345671               # uno solo
python main.py sync --desde 2026-03-01 --hasta 2026-03-31
python main.py sync --solo-descargar                 # bajar de ARCA sin subir
python main.py sync --solo-subir                     # reintentar lo que falló

python main.py pendientes                            # qué no entró todavía en Xubio
python main.py listar-clientes
```

Sin `--desde`, arranca desde el último sync menos un día (solape deliberado).
Correr dos veces el mismo período **no duplica**: la clave natural
`(cliente, tipo, punto de venta, número)` es única.

## Mis Comprobantes

El portal no tiene API: se automatiza con Playwright.

**La Clave Fiscal es siempre de una persona física.** El CUIT de una empresa no
sirve como usuario del portal (ARCA responde "Número de CUIL/CUIT incorrecto").
Por eso `clave_fiscal_usuario` es el CUIT de quien entra —el contador,
normalmente— y la empresa se elige después como representado. Un mismo usuario
sirve para todos los clientes que lo hayan delegado, así que no hay que pedirle
la clave a nadie.

```bash
# Primera vez: navegador visible, por si pide captcha o segundo factor.
# La sesión queda guardada en el perfil y las corridas siguientes entran solas.
python main.py scrapear --cuit 30712345671 --headed

python main.py scrapear --cuit 30712345671 --desde 2026-07-01 --hasta 2026-07-31
```

El perfil del navegador es **por usuario de login**, no por cliente: una sesión
sirve para todas las empresas de esa persona.

### Cuando el portal cambia

El layout de Mis Comprobantes cambia cada tanto y rompe los selectores. Para eso
está el modo exploración, que entra, recorre hasta el servicio y guarda captura,
HTML e inventario de elementos de cada paso:

```bash
python main.py scrapear --cuit 30712345671 --explorar
```

Los archivos quedan en `data/descargas/.debug/<CUIT>/`:

| Archivo | Qué tiene | ¿Se puede compartir? |
|---|---|---|
| `.txt` | inventario de elementos: ids, nombres, tipos, textos | **Sí**, es lo que hace falta para escribir selectores |
| `.png` | captura de pantalla | Mirala antes: puede tener datos del contribuyente |
| `.html` | HTML crudo, solo si se pide expresamente | **No**: lleva tokens de sesión y datos fiscales |

El `.txt` no incluye el contenido de los campos —solo si están completos o no—
ni el id de sesión de la URL. Está pensado para poder pasarlo sin revisarlo
línea por línea.

### Salida manual

Si el scraping falla, el CSV bajado a mano se levanta igual:

```
data/descargas/<CUIT>/ventas_<AAAAMMDD>_<AAAAMMDD>.csv
```

```bash
python main.py importar-csv --cuit 27123456780 ventas_marzo.csv
```

## Estructura

```
main.py                      CLI
src/config.py                configuración desde .env
src/security/crypto.py       cifrado de secretos (Fernet)
src/database/                modelos y conexión (SQLAlchemy)
src/afip/
  base.py                    interfaz FuenteVentas + ComprobanteNormalizado
  wsaa.py                    autenticación AFIP y cache del Ticket de Acceso
  wsfe.py                    fuente 'wsfe' (Comprobantes en Línea / WSFEv1)
  mis_comprobantes.py        fuente 'mis_comprobantes' (portal + CSV)
  inferencia.py              reconstrucción del desglose de IVA
  tablas.py                  tipos de comprobante y alícuotas de AFIP
src/xubio/
  client.py                  OAuth2 + HTTP + alta de comprobantes
  mapeo.py                   traducción AFIP -> Xubio
src/sync.py                  orquestador
airflow/dags/                DAG de Airflow (reemplaza al cron)
scripts/airflow.sh           instalar, iniciar y probar Airflow
```

Para agregar una fuente nueva alcanza con heredar de `FuenteVentas`, decorarla
con `@registrar` y darle un `nombre`.

## Tests

```bash
pytest -q
```

Cubren la inferencia de alícuotas, el parseo del CSV, el mapeo a Xubio, la firma
CMS del WSAA, los códigos de salida que lee Airflow y la idempotencia. Nada de
eso toca la red.

Los del DAG necesitan Airflow, que vive en otro virtualenv, así que se saltean
con `pytest` a secas:

```bash
.venv-airflow/bin/python -m pytest tests/test_dag_airflow.py
```

## Pendiente de verificar contra las APIs reales

- **Esquema de la API de Xubio** (`src/xubio/client.py`, `src/xubio/mapeo.py`):
  los nombres de rutas y campos están escritos según la documentación pública de
  la v1.1 y hay que contrastarlos con una cuenta real antes de operar. Está todo
  concentrado en esos dos archivos.
- **Navegación dentro de Mis Comprobantes** (`descargar_csv`): el login está
  automatizado, la exportación del CSV todavía no.
- Probar `wsfe` primero con `AFIP_AMBIENTE=homologacion`.

## Alta masiva desde planilla

Para varios clientes conviene una planilla (`.xlsx` o `.csv`) en vez de un
`alta-cliente` por cada uno.

Columnas mínimas: **RAZON SOCIAL** y **CUIT**. Opcionales: `fuente`, `ambiente`,
`key_path`, `crt_path`, `clave_fiscal_usuario`, `clave_fiscal_password`,
`xubio_client_id`, `xubio_secret`, `producto_xubio_id`. El orden, las mayúsculas
y las tildes no importan.

```bash
# 1. Generar la clave y el CSR de cada cliente con certificado
python scripts/generar_csr.py .certs/clientes.xlsx --dry-run
python scripts/generar_csr.py .certs/clientes.xlsx

# 2. Subir cada .csr a ARCA y bajar el .crt como <CUIT>.crt en .certs/

# 3. Dar de alta todos
python main.py alta-masiva .certs/clientes.xlsx --dry-run
python main.py alta-masiva .certs/clientes.xlsx

# 4. Completar datos que se averiguan después (IDs de producto, credenciales):
#    agregar las columnas a la misma planilla y volver a correr
python main.py alta-masiva .certs/clientes.xlsx --actualizar --dry-run
python main.py alta-masiva .certs/clientes.xlsx --actualizar
```

`--actualizar` aplica solo las celdas **no vacías**: la planilla completa datos,
nunca los borra. Es idempotente, así que se puede correr las veces que haga
falta a medida que vas consiguiendo credenciales. Sin `--actualizar`, los
clientes que ya existen se saltean.

El `producto_xubio_id` no se puede saber antes de tener las credenciales
cargadas, así que el orden natural es: alta con lo que tengas, después
`probar-xubio --listar productos`, y después `--actualizar`. Para consultar los
maestros sin haber dado de alta nada todavía:

```bash
python main.py probar-xubio --client-id XXX --secret YYY --listar productos
```

Los archivos se nombran por CUIT (`30712345671.key` / `.crt`), así el alta
deduce las rutas sola y no hay que cargarlas en la planilla.

`generar_csr.py` nunca pisa una clave existente: si ya hay un certificado
emitido contra ella, regenerarla lo invalidaría.

## Productos de Xubio por alícuota

En Xubio la tasa de IVA es un atributo del producto, así que un producto
"Servicio al 21%" no sirve para una línea al 10,5 % ni para una exenta. Hay que
crear un producto por cada alícuota que el cliente facture:

| Producto en Xubio | Tasa IVA | Para |
|---|---|---|
| Servicio al 21% | 21 % | la mayoría de las ventas |
| Servicio al 10,5% | 10,5 % | alícuota reducida |
| Servicio exento / no gravado | 0 % | exentos y no gravados |

El ID interno (numérico) no es el Código/SKU: se obtiene con
`probar-xubio --listar productos`. Después:

```bash
python main.py mapear-producto --cuit 30701234568 --alicuota 21   --producto-id 101
python main.py mapear-producto --cuit 30701234568 --alicuota 10.5 --producto-id 102
python main.py mapear-producto --cuit 30701234568 --alicuota 0    --producto-id 103

python main.py ver-config --cuit 30701234568
```

Las alícuotas que no estén mapeadas caen en `producto_default_id`. Si el cliente
factura todo al 21 %, alcanza con ese default y no hace falta mapear nada.

### Cuidado con Excel y los identificadores largos

El `client_id` de Xubio tiene ~99 dígitos. Si la celda no está formateada como
**Texto**, Excel lo interpreta como número y lo guarda en notación científica
(`5,51249281159823E+98`), perdiendo todo menos los primeros quince dígitos. El
valor original no se puede recuperar.

Antes de pegar credenciales: seleccionar la columna → Formato de celdas →
**Texto**. `alta-masiva` detecta el patrón y rechaza la fila en vez de guardar
una credencial rota que después falla con un error de autenticación difícil de
rastrear.

## Trabajar con un subconjunto de clientes

`sync` y `analizar-xubio` procesan solo los clientes activos, así que se puede
poner en marcha de a poco sin borrar nada:

```bash
# Dejar activos únicamente estos dos
python main.py activar --cuit 27123456780 --cuit 20123456786 --solo

python main.py desactivar --cuit 30701234568
```

Los inactivos quedan en la base con toda su configuración; volver a activarlos
es un comando.

## El programa no emite comprobantes

Asociar el servicio **Facturación Electrónica (WSFE)** en ARCA es lo que da
acceso a WSFEv1, y ese servicio permite tanto consultar como emitir: AFIP no
ofrece una variante de solo lectura. La garantía tiene que estar del lado del
código.

De WSFEv1 se invocan únicamente tres métodos, los tres de consulta:

| Método | Para qué |
|---|---|
| `FEParamGetPtosVenta` | listar los puntos de venta habilitados |
| `FECompUltimoAutorizado` | saber hasta qué número llegó cada uno |
| `FECompConsultar` | leer un comprobante ya emitido |

Nunca se llama `FECAESolicitar`, que es el método que emite. `tests/
test_solo_lectura_afip.py` lo verifica sobre el código fuente y falla si
alguien agrega una llamada de escritura, así que la garantía no depende de
acordarse.

**WSFEv1 no lee los comprobantes hechos desde Comprobantes en Línea.** Ver la
sección siguiente: es una limitación de AFIP, no del programa.

## Sin Docker: `make run`

En esta misma máquina (WSL), con el `.venv` del proyecto:

```bash
make run          # panel (http://localhost:8080) + carga diaria; Ctrl+C corta los dos
make panel        # solo el panel
make ahora        # una pasada de la carga ya mismo
```

Hace falta `WEB_PASSWORD` en el `.env`. La carga diaria corre mientras la
terminal esté abierta; para dejarla siempre prendida, usar Docker.

## Docker: panel web y carga automática

Es la forma recomendada de dejarlo andando. Levanta dos contenedores con la
misma imagen y la misma base (`data/clientes.db`):

| Servicio | Qué hace |
|---|---|
| `web` | Panel en http://localhost:8080 para decidir qué CUIT se automatizan |
| `programador` | Todos los días a las `PROGRAMADOR_HORA` corre la carga de los clientes a los que les toca |

```bash
cp .env.example .env          # completar FERNET_KEY, WEB_PASSWORD y WEB_SECRET
docker compose up -d --build
docker compose logs -f programador
```

**El panel.** Por cada cliente se elige:

- **Ventas:** automáticas sí/no y el medio (Mis Comprobantes; el web service
  queda para el futuro).
- **Compras:** no se cargan, o las importa Xubio desde Portal IVA. Desde el
  Libro IVA presentado, cuando esté implementado.
- **Día del mes:** con 10, el 10 de cada mes se carga el mes anterior entero.
- **Credenciales:** Clave Fiscal, Xubio y producto. Se guardan cifradas y la
  página nunca las vuelve a mostrar; los campos vacíos no borran nada.
- **Alta y baja.** Un alta entra sin automatizar. Una baja solo saca al
  cliente de la carga automática: no borra comprobantes ni bitácora.

También muestra qué le falta a cada uno y cómo salió su última corrida.

**El programador** sigue las mismas reglas que el DAG de Airflow: reintenta la
descarga, **nunca** la subida a Xubio, y no insiste con lo que necesita una
persona (captcha, 2FA, un trámite en ARCA). Si un cliente falla, al día
siguiente vuelve a estar en la lista. `python scripts/programador.py --ahora`
hace una pasada y sale.

**Un solo programador a la vez.** Si se usa Docker, apagar el Airflow de la
máquina (`scripts/airflow.sh`): los dos correrían la misma carga.

**Seguridad.** El panel pide usuario y contraseña (`WEB_USUARIO`,
`WEB_PASSWORD`) y no arranca sin contraseña. El puerto se publica solo en
`127.0.0.1`: para abrirlo a la red del estudio, cambiar `ports` a
`"8080:8080"` en `docker-compose.yml`. **No exponerlo a internet** sin HTTPS
adelante: maneja datos alcanzados por el secreto profesional.

Dentro de Docker el navegador corre sin pantalla: si ARCA pide captcha o
segundo factor, hay que resolverlo una vez fuera de Docker con
`python main.py scrapear --cuit ... --headed`.

## Corrida automatizada (Airflow)

El objetivo es que no haya nada que tipear ni que ejecutar a mano.

**Las credenciales se cargan una sola vez** y quedan cifradas en la base:

```bash
# Una por cliente. --usuario es el CUIT de la PERSONA FÍSICA que entra al
# portal (el titular o representante), que rara vez coincide con el CUIT del
# cliente. La contraseña se pide sin mostrarla en pantalla.
python main.py credencial-fiscal --cuit 30-71234567-1 --usuario 20-12345678-6

# Si varias empresas comparten representante, una sola carga alcanza:
python main.py credencial-fiscal --cuit 30-71234567-1 --cuit 30-70123456-8 \
  --usuario 20-12345678-6
```

También se pueden cargar en lote desde la planilla, con las columnas
`clave_fiscal_usuario` y `clave_fiscal_password`, y `alta-masiva --actualizar`.
Tener veinte Claves Fiscales en un `.xlsx` en claro es un riesgo a considerar:
en la base quedan cifradas, en la planilla no.

Y después, el orquestador:

```bash
scripts/airflow.sh instalar   # crea .venv-airflow y la base de Airflow
scripts/airflow.sh iniciar    # scheduler + web en http://localhost:8080
```

El DAG `arca_xubio_sincronizacion` corre todos los días a las 7 (hora de Buenos
Aires) y arma **una rama por cliente**:

```
clientes_de_hoy ──┬── cliente[30712345671] ── descargar ── subir ──┐
                  ├── cliente[27123456780] ── descargar ── subir ──┼── resumen
                  └── cliente[20123456786] ── descargar ── subir ──┘
```

### Por qué Airflow y no el cron

El script de cron corría todo en un proceso: un cliente con la credencial
vencida se llevaba puestos a los demás, y el log era un archivo de texto que
había que ir a buscar a mano.

| | cron (`scripts/sincronizar.sh`) | Airflow |
|---|---|---|
| Aislamiento | un proceso para los 20 | una rama por cliente; el que falla no frena al resto |
| Reintentos | ninguno, hasta mañana | la descarga sola, a los 15 minutos, dos veces |
| Subida a Xubio | igual que todo lo demás | `retries=0` explícito: un POST fallido no se reintenta |
| "Esto lo tiene que ver alguien" | una línea en el log | tarea en rojo que no reintenta, con el motivo |
| Una corrida a la vez | `flock` a mano | `max_active_runs=1` |
| Historial | `data/logs/sync_AAAAMMDD.log`, borrado a los 60 días | por tarea y por corrida, en la web |
| Correr de nuevo un día puntual | editar el comando y rezar | *Clear* sobre esa tarea, o disparar con otros parámetros |

Lo que **no** cambió: el pipeline. Airflow no hace nada que la CLI no hiciera;
llama a `main.py` igual que lo hacía el shell.

### Airflow va en su propio virtualenv

`.venv-airflow`, aparte de `.venv`. Airflow 2.x pide SQLAlchemy < 2.0 y el
proyecto usa 2.0.36: en un mismo entorno uno de los dos queda roto. Por eso el
DAG **no importa nada del proyecto**: lo invoca por subprocess contra
`.venv/bin/python`, y lo único que cruza la frontera es el código de salida.

| Código de salida de `main.py sync` | Qué hace Airflow |
|---|---|
| 0 | tarea en verde |
| 1 (falla transitoria: la red, un 500 de Xubio) | reintenta |
| 2 (requiere atención: captcha, 2FA, un trámite en ARCA) | falla y **no** reintenta |

Nadie va a resolver un captcha porque el scheduler pruebe de nuevo en quince
minutos: esa distinción es toda la diferencia entre un reintento útil y ruido.

### Cada cuánto se sincroniza cada cliente

El DAG corre **todos los días**, pero cada cliente tiene su propio calendario,
que vive en la base y no en el `schedule`:

```bash
python main.py calendario --cuit 30712345671 --dia 10   # una vez por mes, el 10
python main.py calendario --cuit 30712345671            # vuelve a diario
python main.py clientes-hoy                             # a quién le toca hoy
```

Con un día configurado, se sincroniza a partir de ese día y solo si todavía no
se hizo en el mes en curso. Si la corrida de ese día se pierde —la máquina
apagada, un error— se recupera en la siguiente, en vez de esperar al mes que
viene. La primera tarea del DAG (`clientes_de_hoy`) es exactamente esa pregunta,
y de su respuesta salen las ramas.

El tope es 28 para que el día exista también en febrero. Para forzar una corrida
fuera de calendario, desde la web: *Trigger DAG w/ config*, con los parámetros
`cuits` (lista de CUIT), `igualmente`, `desde` y `hasta`. Desde la terminal sigue
andando `python main.py sync --cuit X`.

### Probar el DAG sin levantar nada

```bash
scripts/airflow.sh probar          # corre el DAG entero en este proceso
.venv-airflow/bin/python -m pytest tests/test_dag_airflow.py
```

`probar` toca ARCA y Xubio de verdad: es la corrida real, no un simulacro. Los
tests, en cambio, solo verifican que el DAG parsee y conserve su forma (que la
subida no reintente, que haya una sola corrida a la vez); se saltean solos si se
corren con el intérprete del proyecto, que no tiene Airflow.

### Que arranque solo

`airflow standalone` es para desarrollo: se cae con la terminal. Para dejarlo
andando, un servicio de systemd por proceso (`scheduler` y `api-server`/
`webserver`), o `restart: always` en un compose. Todavía no está armado.

### Qué esperar en el resumen

```
OK                27123456780 [mis_comprobantes]: 42 descargados, 12 nuevos, 12 subidos
REQUIERE ATENCIÓN 20123456786 [wsfe]: 0 descargados, 0 nuevos, 0 subidos
FALLA             30712345671 [mis_comprobantes]: 8 descargados, 8 nuevos, 0 subidos, 8 fallidos
```

**REQUIERE ATENCIÓN** es distinto de **FALLA**: significa que reintentar no lo va
a destrabar porque falta hacer algo a mano (un trámite en ARCA, un captcha, una
credencial). Un **FALLA** suele resolverse solo en la corrida siguiente.

Un cliente que falla no frena a los demás: cada uno se procesa por separado y el
resumen los lista a todos.

## No duplicar lo que ya está en Xubio

La unicidad `(cliente, tipo, punto de venta, número)` evita que la
sincronización cargue dos veces el mismo comprobante, pero **no sabe nada de lo
que ya hay en Xubio** cargado a mano o desde otro sistema.

Antes de crear un comprobante, el programa le pregunta a Xubio si ya existe ese
número. Los casos:

| Situación | Qué hace |
|---|---|
| Ya está en Xubio | Lo marca como subido con el ID existente. No crea nada |
| No está | Lo crea |
| No se puede confirmar | **No lo sube** y lo deja para revisión manual |

El tercer caso pasa con comprobantes más viejos que los que devuelve la API: en
la duda no se sube, porque duplicar en la contabilidad de un cliente es más caro
que dejar algo pendiente.

Conviene correr `analizar-xubio` antes de la primera sincronización de un
cliente, para ver desde cuándo tiene comprobantes cargados.

## Chequeo antes de pushear

El repositorio trae un hook que cancela el push si algún commit lleva datos
reales de clientes: CUIT, razones sociales, credenciales de Xubio, CAEs o IDs de
comprobantes. Los busca contra la propia base, así que no hay una lista que
mantener.

```bash
git config core.hooksPath .githooks     # una vez por clon
```

Si frena por un falso positivo: `git push --no-verify`.
