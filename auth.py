import sqlite3
import time
from contextlib import contextmanager
from functools import wraps

from flask import Blueprint, abort, g, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from db import get_db

bp = Blueprint("auth", __name__, url_prefix="/api")
_PASSWORD_METHOD = "scrypt:32768:8:1"
# Spend the same hashing work for an unknown username without creating an account.
_DUMMY_HASH = f"{_PASSWORD_METHOD}$algonope-invalid$" + "0" * 128
_LOGIN_WINDOW = 60
_LOGIN_ATTEMPTS = 12


def _user(row):
    return {"id": row["id"], "username": row["username"], "role": row["role"]}


def _start_session(row):
    session.clear()
    session["user_id"] = row["id"]
    session["version"] = row["version"]
    return {"user": _user(row)}


@bp.before_app_request
def load_user():
    g.user = None
    if request.endpoint in {"index", "health", "static", "library.cast_stream"}:
        return
    user_id = session.get("user_id")
    if user_id is None:
        return
    row = (
        get_db()
        .execute(
            "SELECT id, username, role, version FROM users WHERE id = ?", (user_id,)
        )
        .fetchone()
    )
    if row is None or row["version"] != session.get("version"):
        # A late response to this request must not delete a newer login cookie.
        return
    g.user = row
    # A tab can still have the previous account's player open after a cookie change.
    viewer = request.headers.get("X-Algonope-Viewer")
    if viewer is not None and viewer != str(row["id"]):
        g.error_code = "viewer_changed"
        abort(409, "The signed-in account changed. Reopen this page.")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            abort(401, "Sign in first.")
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @login_required
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user["role"] != "admin":
            abort(403, "An admin account is required.")
        return view(*args, **kwargs)

    return wrapped


def _text(value, field, minimum, maximum):
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        abort(400, f"{field} must be {minimum}–{maximum} characters.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        abort(400, f"{field} contains invalid text.")
    return value


def _username(value):
    return _text(value, "Username", 1, 40)


def _password(value):
    return _text(value, "Password", 8, 128)


def _role(value):
    if value not in ("admin", "kid"):
        abort(400, "Role must be admin or kid.")
    return value


def _hash(password):
    return generate_password_hash(password, method=_PASSWORD_METHOD)


def _setup_needed(db):
    return db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None


def _reserve_login(db):
    address = request.remote_addr or "local"
    now = int(time.time())
    with db:
        db.execute("DELETE FROM login_limits WHERE expires <= ?", (now,))
        accepted = db.execute(
            """INSERT INTO login_limits (address, expires, attempts) VALUES (?, ?, 1)
               ON CONFLICT(address) DO UPDATE SET attempts = attempts + 1
               WHERE attempts < ? RETURNING expires""",
            (address, now + _LOGIN_WINDOW, _LOGIN_ATTEMPTS),
        ).fetchone()
        if accepted is not None:
            return 0
        expires = db.execute(
            "SELECT expires FROM login_limits WHERE address = ?", (address,)
        ).fetchone()["expires"]
        return expires - now


@contextmanager
def _admin_write(db):
    # Serialize the authorization check with account changes: two admins cannot
    # remove each other from concurrent requests and leave no administrator.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if (
            db.execute(
                "SELECT 1 FROM users WHERE id = ? AND version = ? AND role = 'admin'",
                (g.user["id"], g.user["version"]),
            ).fetchone()
            is None
        ):
            abort(401, "Sign in again.")
        yield


@bp.get("/session")
def get_session():
    return {
        "setup": _setup_needed(get_db()),
        "user": _user(g.user) if g.user is not None else None,
    }


@bp.post("/setup")
def setup():
    db = get_db()
    if not _setup_needed(db):
        abort(409, "Setup has already been completed.")
    data = request.get_json()
    username = _username(data.get("username"))
    password_hash = _hash(_password(data.get("password")))
    with db:
        row = db.execute(
            """INSERT INTO users (username, password_hash, role)
               SELECT ?, ?, 'admin' WHERE NOT EXISTS (SELECT 1 FROM users)
               RETURNING id, username, role, version""",
            (username, password_hash),
        ).fetchone()
        if row is None:
            abort(409, "Setup has already been completed.")
    return _start_session(row)


@bp.post("/login")
def login():
    data = request.get_json()
    username = _text(data.get("username"), "Username", 0, 40)
    password = _text(data.get("password"), "Password", 0, 128)
    db = get_db()
    retry_after = _reserve_login(db)
    if retry_after:
        return (
            {"error": "Too many sign-in attempts. Try again shortly."},
            429,
            {
                "Retry-After": str(retry_after),
            },
        )
    row = db.execute(
        "SELECT id, username, role, version, password_hash FROM users WHERE username = ?",
        (username,),
    ).fetchone()
    password_hash = row["password_hash"] if row is not None else _DUMMY_HASH
    if not check_password_hash(password_hash, password) or row is None:
        abort(401, "Invalid username or password.")
    return _start_session(row)


@bp.post("/logout")
def logout():
    session.clear()
    return {}


@bp.get("/users")
@admin_required
def list_users():
    rows = get_db().execute(
        "SELECT id, username, role FROM users ORDER BY username, id"
    )
    return {"users": [_user(row) for row in rows]}


@bp.post("/users")
@admin_required
def create_user():
    data = request.get_json()
    username = _username(data.get("username"))
    password = _password(data.get("password"))
    role = _role(data.get("role"))
    password_hash = _hash(password)
    db = get_db()
    try:
        with _admin_write(db):
            row = db.execute(
                """INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)
                   RETURNING id, username, role""",
                (username, password_hash, role),
            ).fetchone()
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
            raise
        abort(409, "That username is already in use.")
    return {"user": _user(row)}, 201


@bp.patch("/users/<int:id>")
@admin_required
def update_user(id):
    if id >= 2**63:
        abort(404, "Account not found.")
    data = request.get_json()
    username = _username(data["username"]) if "username" in data else None
    role = _role(data["role"]) if "role" in data else None
    if id == g.user["id"] and role == "kid":
        abort(400, "You cannot demote your own account.")
    password_hash = _hash(_password(data["password"])) if "password" in data else None
    db = get_db()
    try:
        with _admin_write(db):
            row = db.execute(
                """UPDATE users SET username = coalesce(?, username),
                                    password_hash = coalesce(?, password_hash),
                                    role = coalesce(?, role),
                                    version = version + CASE
                                        WHEN ? IS NOT NULL OR ? <> role THEN 1 ELSE 0
                                    END
                   WHERE id = ? RETURNING id, username, role""",
                (username, password_hash, role, password_hash, role, id),
            ).fetchone()
            if row is None:
                abort(404, "Account not found.")
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
            raise
        abort(409, "That username is already in use.")
    if id == g.user["id"] and password_hash is not None:
        session.clear()
    return {"user": _user(row)}


@bp.delete("/users/<int:id>")
@admin_required
def delete_user(id):
    if id >= 2**63:
        abort(404, "Account not found.")
    if id == g.user["id"]:
        abort(400, "You cannot delete your own account.")
    db = get_db()
    with _admin_write(db):
        if db.execute("DELETE FROM users WHERE id = ?", (id,)).rowcount == 0:
            abort(404, "Account not found.")
    return {}
