"""La migración que saca el CHECK viejo de clave fiscal, sobre una base SQLite temporal."""
from sqlalchemy import create_engine, text

from src.database import connection
from src.database.models import Base


def _base_vieja(tmp_path):
    motor = create_engine(f"sqlite:///{tmp_path / 'vieja.db'}")
    Base.metadata.create_all(motor)
    with motor.begin() as c:
        ddl = c.execute(text("SELECT sql FROM sqlite_master WHERE name='clientes_afip'")).scalar()
        viejo = ddl.rstrip().rstrip(")") + (
            ", CONSTRAINT ck_cliente_mc_requiere_clave_fiscal CHECK ("
            "(fuente_ventas <> 'mis_comprobantes') OR "
            "(clave_fiscal_usuario IS NOT NULL AND clave_fiscal_password IS NOT NULL)))"
        )
        c.exec_driver_sql("DROP TABLE clientes_afip")
        c.exec_driver_sql(viejo)
        c.exec_driver_sql(
            "INSERT INTO clientes_afip (id, razon_social, cuit, fuente_ventas, ambiente, "
            "clave_fiscal_usuario, clave_fiscal_password, config_xubio, activo, fuente_compras) "
            "VALUES (1, 'ACME SA', '30712345671', 'mis_comprobantes', 'produccion', "
            "'20123456786', 'x', '{}', 1, 'ninguna')"
        )
    return motor


def _insertar_sin_clave(motor):
    with motor.begin() as c:
        c.exec_driver_sql(
            "INSERT INTO clientes_afip (razon_social, cuit, fuente_ventas, ambiente, "
            "config_xubio, activo, fuente_compras) VALUES ('PEREZ', '20123456786', "
            "'mis_comprobantes', 'produccion', '{}', 0, 'ninguna')"
        )


def test_saca_el_check_y_conserva_las_filas(tmp_path, monkeypatch):
    motor = _base_vieja(tmp_path)
    try:
        _insertar_sin_clave(motor)
        raise AssertionError("la base vieja debería rechazar un cliente sin clave")
    except Exception as exc:
        assert "CHECK" in str(exc) or "constraint" in str(exc).lower()

    monkeypatch.setattr(connection, "engine", motor)
    connection._quitar_restricciones_viejas()

    _insertar_sin_clave(motor)
    with motor.connect() as c:
        filas = c.execute(text("SELECT cuit FROM clientes_afip ORDER BY id")).scalars().all()
        ddl = c.execute(text("SELECT sql FROM sqlite_master WHERE name='clientes_afip'")).scalar()
    assert filas == ["30712345671", "20123456786"]
    assert "ck_cliente_mc_requiere_clave_fiscal" not in ddl

    # Correrla de nuevo no hace nada.
    connection._quitar_restricciones_viejas()
