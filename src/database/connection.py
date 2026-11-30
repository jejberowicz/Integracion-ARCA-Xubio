"""Conexión a la base de datos."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from src import config
from src.database.models import Base

engine = create_engine(
    config.DATABASE_URL,
    echo=config.SQL_ECHO,
    pool_pre_ping=True,
    future=True,
)

log = logging.getLogger(__name__)

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


@contextmanager
def get_session() -> Iterator[Session]:
    """Sesión transaccional: commit al salir bien, rollback si algo explota."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def crear_tablas() -> None:
    """Crea el esquema y agrega las columnas que falten."""
    Base.metadata.create_all(engine)
    _agregar_columnas_faltantes()
    _quitar_restricciones_viejas()


#: CHECK que ya no forman parte del modelo, por tabla.
RESTRICCIONES_VIEJAS = {"clientes_afip": ("ck_cliente_mc_requiere_clave_fiscal",)}


def _quitar_restricciones_viejas() -> None:
    """Saca de las bases existentes los CHECK que el modelo ya no tiene.

    SQLite no tiene DROP CONSTRAINT: la tabla se reconstruye con el esquema
    actual y se copian las filas (el procedimiento que recomienda SQLite).
    """
    from sqlalchemy import inspect, text
    from sqlalchemy.schema import CreateTable

    for nombre, restricciones in RESTRICCIONES_VIEJAS.items():
        if engine.dialect.name != "sqlite":
            with engine.begin() as conexion:
                for r in restricciones:
                    conexion.execute(text(f"ALTER TABLE {nombre} DROP CONSTRAINT IF EXISTS {r}"))
            continue

        with engine.connect() as conexion:
            ddl = conexion.execute(
                text("SELECT sql FROM sqlite_master WHERE type='table' AND name=:n"),
                {"n": nombre},
            ).scalar()
        if not ddl or not any(r in ddl for r in restricciones):
            continue

        tabla = Base.metadata.tables[nombre]
        temporal = f"{nombre}__nueva"
        columnas_viejas = {c["name"] for c in inspect(engine).get_columns(nombre)}
        columnas = ", ".join(c.name for c in tabla.columns if c.name in columnas_viejas)
        nueva = str(CreateTable(tabla).compile(engine)).replace(
            f"CREATE TABLE {nombre} ", f"CREATE TABLE {temporal} ", 1
        )
        with engine.connect() as conexion:
            conexion.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conexion.commit()
            with conexion.begin():
                conexion.exec_driver_sql(nueva)
                conexion.exec_driver_sql(
                    f"INSERT INTO {temporal} ({columnas}) SELECT {columnas} FROM {nombre}"
                )
                conexion.exec_driver_sql(f"DROP TABLE {nombre}")
                conexion.exec_driver_sql(f"ALTER TABLE {temporal} RENAME TO {nombre}")
                for indice in tabla.indexes:
                    indice.create(conexion)
                malos = conexion.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if malos:
                    raise RuntimeError(f"Claves foráneas rotas al migrar {nombre}: {malos}")
            conexion.exec_driver_sql("PRAGMA foreign_keys=ON")
            conexion.commit()
        log.info("Restricciones viejas quitadas de %s: %s", nombre, restricciones)


def _agregar_columnas_faltantes() -> None:
    """Agrega columnas nuevas a tablas que ya existen.

    ``create_all`` no modifica tablas existentes, y el proyecto todavía no usa
    Alembic. Agregar una columna con su default alcanza para los cambios que
    hubo hasta ahora; cualquier cosa más compleja va a necesitar migraciones
    de verdad.
    """
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    with engine.begin() as conexion:
        for tabla in Base.metadata.sorted_tables:
            if tabla.name not in inspector.get_table_names():
                continue
            existentes = {c["name"] for c in inspector.get_columns(tabla.name)}
            for columna in tabla.columns:
                if columna.name in existentes:
                    continue
                tipo = columna.type.compile(engine.dialect)
                sql = f"ALTER TABLE {tabla.name} ADD COLUMN {columna.name} {tipo}"
                if columna.default is not None and columna.default.is_scalar:
                    valor = columna.default.arg
                    sql += f" NOT NULL DEFAULT '{valor}'" if isinstance(valor, str) else ""
                conexion.execute(text(sql))
                log.info("Columna agregada: %s.%s", tabla.name, columna.name)
