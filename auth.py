"""Autenticacion y persistencia por usuario: cuentas, sesiones e informes.

Sin dependencias externas: PBKDF2 (hashlib) para contraseñas y tokens
aleatorios (secrets) para sesiones, todo en SQLite (APP_DB).
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

APP_DB = os.getenv("APP_DB", "reclutador.sqlite")
SESION_DIAS = int(os.getenv("SESION_DIAS", "7"))
_ITERACIONES = 200_000
_conn: sqlite3.Connection | None = None


def init_db(path: str | None = None):
    """Crea (o reemplaza) la conexion y asegura las tablas."""
    global _conn
    if _conn is not None:
        _conn.close()
    _conn = sqlite3.connect(path or APP_DB, check_same_thread=False)
    _conn.execute("PRAGMA foreign_keys = ON")
    _conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS usuarios(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password TEXT NOT NULL,
            creado_en TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sesiones(
            token TEXT PRIMARY KEY,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            expira_en TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS informes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            pid TEXT NOT NULL,
            puesto TEXT NOT NULL,
            seleccion TEXT NOT NULL,
            notas TEXT NOT NULL,
            resultado TEXT NOT NULL,
            creado_en TEXT NOT NULL);
        """)
    _conn.commit()


def _ahora() -> datetime:
    return datetime.now(timezone.utc)


# ---------------- usuarios ----------------
def crear_usuario(username: str, password: str) -> int:
    username = username.strip()
    if not re.fullmatch(r"[\w.@+-]{3,40}", username):
        raise ValueError(
            "El usuario debe tener entre 3 y 40 caracteres: letras, numeros, . @ _ + -")
    if len(password) < 6:
        raise ValueError("La contrasena debe tener al menos 6 caracteres")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), _ITERACIONES).hex()
    try:
        cur = _conn.execute(
            "INSERT INTO usuarios(username, password, creado_en) VALUES (?,?,?)",
            (username, f"pbkdf2${_ITERACIONES}${salt}${digest}", _ahora().isoformat()))
        _conn.commit()
    except sqlite3.IntegrityError:
        raise ValueError("Ese nombre de usuario ya existe")
    return cur.lastrowid


def verificar_usuario(username: str, password: str) -> int | None:
    row = _conn.execute(
        "SELECT id, password FROM usuarios WHERE username = ?",
        (username.strip(),)).fetchone()
    if not row:
        return None
    try:
        esquema, iteraciones, salt, digest = row[1].split("$")
        if esquema != "pbkdf2":
            return None
        calculado = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt), int(iteraciones)).hex()
    except (ValueError, TypeError):
        return None
    return row[0] if hmac.compare_digest(calculado, digest) else None


# ---------------- sesiones ----------------
def crear_sesion(usuario_id: int) -> str:
    token = secrets.token_urlsafe(32)
    _conn.execute(
        "INSERT INTO sesiones(token, usuario_id, expira_en) VALUES (?,?,?)",
        (token, usuario_id, (_ahora() + timedelta(days=SESION_DIAS)).isoformat()))
    _conn.commit()
    return token


def usuario_por_sesion(token: str | None) -> dict | None:
    if not token:
        return None
    row = _conn.execute(
        "SELECT u.id, u.username, s.expira_en FROM sesiones s "
        "JOIN usuarios u ON u.id = s.usuario_id WHERE s.token = ?",
        (token,)).fetchone()
    if not row:
        return None
    if datetime.fromisoformat(row[2]) < _ahora():
        cerrar_sesion(token)
        return None
    return {"id": row[0], "username": row[1]}


def cerrar_sesion(token: str | None):
    if token:
        _conn.execute("DELETE FROM sesiones WHERE token = ?", (token,))
        _conn.commit()


# ---------------- informes ----------------
def guardar_informe(usuario_id: int, pid: str, puesto: str,
                    seleccion: list[str], notas: str, resultado: str) -> int:
    cur = _conn.execute(
        "INSERT INTO informes(usuario_id, pid, puesto, seleccion, notas, resultado, creado_en) "
        "VALUES (?,?,?,?,?,?,?)",
        (usuario_id, pid, puesto, json.dumps(seleccion, ensure_ascii=False),
         notas, resultado, _ahora().isoformat()))
    _conn.commit()
    return cur.lastrowid


def listar_informes(usuario_id: int) -> list[dict]:
    return [
        {"id": r[0], "pid": r[1], "puesto": r[2], "seleccion": json.loads(r[3]),
         "notas": r[4], "creado_en": r[5]}
        for r in _conn.execute(
            "SELECT id, pid, puesto, seleccion, notas, creado_en FROM informes "
            "WHERE usuario_id = ? ORDER BY id DESC", (usuario_id,))
    ]


def obtener_informe(usuario_id: int, informe_id: int) -> dict | None:
    r = _conn.execute(
        "SELECT puesto, seleccion, notas, resultado FROM informes "
        "WHERE id = ? AND usuario_id = ?", (informe_id, usuario_id)).fetchone()
    if not r:
        return None
    return {"puesto": r[0], "seleccion": json.loads(r[1]), "notas": r[2],
            "resultado": r[3]}


def borrar_informe(usuario_id: int, informe_id: int) -> bool:
    cur = _conn.execute(
        "DELETE FROM informes WHERE id = ? AND usuario_id = ?",
        (informe_id, usuario_id))
    _conn.commit()
    return cur.rowcount > 0
