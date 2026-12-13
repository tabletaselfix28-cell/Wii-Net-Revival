# -*- coding: utf-8 -*-
"""
Base de datos de MailMii.

Dos opciones, la misma tabla y las mismas consultas:
  * MySQL / MariaDB de alwaysdata (recomendado): se activa al poner MYSQL_HOST.
        MYSQL_HOST   mysql-TUCUENTA.alwaysdata.net
        MYSQL_USER   tu usuario de base de datos
        MYSQL_CLAVE  su contraseña
        MYSQL_BD     nombre de la base (ej. TUCUENTA_mailmii)
    Necesita el paquete pymysql:  python3 -m pip install --user pymysql
  * SQLite (por defecto, sin configurar nada): un archivo mailmii.db dentro de la
    carpeta cache/ (o la ruta de MAILMII_BD). Solo usa la librería estándar.

La tabla se crea sola la primera vez.
"""
import os
import sqlite3
import threading

TABLA = "mailmii_cuentas"
COLUMNAS = ("codigo", "nombre", "gmail", "clave_app_cifrada", "clave_hash", "creada", "ultimo_acceso")

_cfg = {"leer": lambda n, d="": os.environ.get(n, d), "carpeta": "."}
_listo = {}
_lock = threading.Lock()


class ErrorBD(Exception):
    pass


class Duplicado(Exception):
    def __init__(self, campo):
        super().__init__(campo)
        self.campo = campo


def configurar(leer, carpeta):
    _cfg["leer"] = leer
    _cfg["carpeta"] = carpeta
    _listo.clear()


def _c(nombre, defecto=""):
    return _cfg["leer"](nombre, defecto)


def usa_mysql():
    return bool(_c("MYSQL_HOST"))


def ruta_sqlite():
    return _c("MAILMII_BD") or os.path.join(_cfg["carpeta"], "mailmii.db")


def descripcion():
    return ("MySQL de alwaysdata (%s)" % _c("MYSQL_HOST")) if usa_mysql() else "SQLite (%s)" % ruta_sqlite()


def faltantes():
    if not usa_mysql():
        return []
    f = [n for n in ("MYSQL_USER", "MYSQL_CLAVE", "MYSQL_BD") if not _c(n)]
    try:
        import pymysql  # noqa: F401
    except Exception:
        f.append("el paquete <b>pymysql</b> (python3 -m pip install --user pymysql)")
    return f


def _mensaje_mysql(e):
    codigo = e.args[0] if e.args and isinstance(e.args[0], int) else 0
    if codigo == 1045:
        return "MySQL rechaz&oacute; el usuario o la contrase&ntilde;a (revisa MYSQL_USER y MYSQL_CLAVE)."
    if codigo == 1049:
        return "La base de datos de MySQL no existe (revisa MYSQL_BD)."
    if codigo in (2002, 2003, 2005, 2013, 2006):
        return "No se pudo conectar al servidor MySQL (revisa MYSQL_HOST)."
    if codigo == 1044:
        return "Ese usuario de MySQL no tiene permiso sobre la base de datos."
    return "Error de MySQL (c&oacute;digo %s, %s)." % (codigo or "?", e.__class__.__name__)


class _Conexion:
    """Una conexión por operación: sencilla y segura entre hilos."""

    def __init__(self):
        self.mysql = usa_mysql()
        try:
            if self.mysql:
                import pymysql
                self.con = pymysql.connect(host=_c("MYSQL_HOST"), user=_c("MYSQL_USER"), password=_c("MYSQL_CLAVE"),
                                           database=_c("MYSQL_BD"), charset="utf8mb4", connect_timeout=10,
                                           read_timeout=20, write_timeout=20, autocommit=False)
            else:
                ruta = ruta_sqlite()
                carpeta = os.path.dirname(os.path.abspath(ruta))
                os.makedirs(carpeta, exist_ok=True)
                self.con = sqlite3.connect(ruta, timeout=15)
                self.con.row_factory = sqlite3.Row
        except ErrorBD:
            raise
        except Exception as e:
            if self.mysql:
                raise ErrorBD(_mensaje_mysql(e))
            raise ErrorBD("No se pudo abrir el archivo de base de datos (%s)." % e.__class__.__name__)

    def ejecutar(self, sql, params=()):
        if self.mysql:
            sql = sql.replace("?", "%s")
            cur = self.con.cursor()
        else:
            cur = self.con.cursor()
        try:
            cur.execute(sql, params)
        except Exception as e:
            self.con.rollback()
            raise self._traducir(e)
        return cur

    def _traducir(self, e):
        nombre = e.__class__.__name__
        texto = str(e).lower()
        if nombre == "IntegrityError":
            if "gmail" in texto:
                return Duplicado("gmail")
            return Duplicado("codigo")
        if self.mysql:
            return ErrorBD(_mensaje_mysql(e))
        return ErrorBD("Error de base de datos (%s)." % nombre)

    def filas(self, cur):
        if self.mysql:
            nombres = [d[0] for d in cur.description]
            return [dict(zip(nombres, f)) for f in cur.fetchall()]
        return [dict(f) for f in cur.fetchall()]

    def cerrar(self):
        try:
            self.con.close()
        except Exception:
            pass


def _con():
    c = _Conexion()
    clave = descripcion()
    if _listo.get(clave) is None:
        with _lock:
            if _listo.get(clave) is None:
                if c.mysql:
                    ddl = ("CREATE TABLE IF NOT EXISTS %s ("
                           "codigo CHAR(4) NOT NULL PRIMARY KEY, nombre VARCHAR(60) NOT NULL, "
                           "gmail VARCHAR(190) NOT NULL, clave_app_cifrada TEXT NOT NULL, "
                           "clave_hash VARCHAR(255) NOT NULL, creada VARCHAR(40) NOT NULL, "
                           "ultimo_acceso VARCHAR(40) NULL, UNIQUE KEY gmail_unico (gmail)) "
                           "DEFAULT CHARSET=utf8mb4" % TABLA)
                else:
                    ddl = ("CREATE TABLE IF NOT EXISTS %s ("
                           "codigo TEXT NOT NULL PRIMARY KEY, nombre TEXT NOT NULL, gmail TEXT NOT NULL UNIQUE, "
                           "clave_app_cifrada TEXT NOT NULL, clave_hash TEXT NOT NULL, creada TEXT NOT NULL, "
                           "ultimo_acceso TEXT)" % TABLA)
                try:
                    c.ejecutar(ddl)
                    c.con.commit()
                except Exception:
                    c.cerrar()
                    raise
                _listo[clave] = True
    return c


def _consulta(sql, params=()):
    c = _con()
    try:
        return c.filas(c.ejecutar(sql, params))
    finally:
        c.cerrar()


def _escribir(sql, params=()):
    c = _con()
    try:
        cur = c.ejecutar(sql, params)
        c.con.commit()
        return cur.rowcount
    finally:
        c.cerrar()


def probar():
    """Devuelve (True, resumen) o (False, motivo). Nunca lanza."""
    try:
        n = _consulta("SELECT COUNT(*) AS n FROM %s" % TABLA)[0]["n"]
        return True, "funciona (%d cuentas guardadas)" % n
    except (ErrorBD, Duplicado) as e:
        return False, str(e)
    except Exception as e:
        return False, "error inesperado (%s)" % e.__class__.__name__


def obtener(codigo):
    f = _consulta("SELECT * FROM %s WHERE codigo = ?" % TABLA, (codigo,))
    return f[0] if f else None


def varias(codigos):
    if not codigos:
        return {}
    marcas = ",".join("?" for _ in codigos)
    return {f["codigo"]: f for f in _consulta("SELECT * FROM %s WHERE codigo IN (%s)" % (TABLA, marcas), tuple(codigos))}


def por_gmail(gmail):
    f = _consulta("SELECT * FROM %s WHERE gmail = ?" % TABLA, (gmail,))
    return f[0] if f else None


def codigos_usados():
    return {f["codigo"] for f in _consulta("SELECT codigo FROM %s" % TABLA)}


def insertar(fila):
    cols = ",".join(COLUMNAS)
    marcas = ",".join("?" for _ in COLUMNAS)
    _escribir("INSERT INTO %s (%s) VALUES (%s)" % (TABLA, cols, marcas), tuple(fila.get(c) for c in COLUMNAS))
    return obtener(fila["codigo"])


def actualizar(codigo, campos):
    campos = {k: v for k, v in campos.items() if k in COLUMNAS and k != "codigo"}
    if not campos:
        return obtener(codigo)
    sets = ",".join("%s = ?" % k for k in campos)
    _escribir("UPDATE %s SET %s WHERE codigo = ?" % (TABLA, sets), tuple(campos.values()) + (codigo,))
    return obtener(codigo)


def borrar(codigo):
    _escribir("DELETE FROM %s WHERE codigo = ?" % TABLA, (codigo,))
