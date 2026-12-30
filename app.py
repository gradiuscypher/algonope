import json
import logging
import os
import secrets
import sys
from collections import deque
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic

from flask import Flask, abort, g, request
from flask.logging import default_handler
from werkzeug.exceptions import HTTPException

import auth
import channels
import db
import discovery
import library
import settings

_HTTP_ERROR_CODES = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    416: "range_not_satisfiable",
    429: "rate_limited",
    500: "internal_error",
    502: "upstream_error",
    503: "service_unavailable",
}
_HTTP_METHODS = frozenset(
    ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE")
)
_CLIENT_ERROR_OPERATIONS = (
    "playback",
    "cast",
    "progress",
    "network",
    "response",
    "render",
)
_CLIENT_ERROR_CODES = (
    "aborted",
    "network",
    "decode",
    "unsupported",
    "timeout",
    "unavailable",
    "invalid",
    "unknown",
    "other",
)
_CLIENT_ERROR_MAX_BYTES = 256
_CLIENT_ERROR_LOGS_PER_MINUTE = 20


def _secret_key():
    path = db.DATA_DIR / ".secret-key"
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        # Publish a complete, owner-only file without replacing a key created
        # by another initializer sharing this data directory.
        with NamedTemporaryFile(dir=db.DATA_DIR, prefix=".secret-key-") as temporary:
            temporary.write(secrets.token_bytes(32))
            temporary.flush()
            os.fsync(temporary.fileno())
            try:
                os.link(temporary.name, path)
            except FileExistsError:
                pass
        key = path.read_bytes()
    if len(key) != 32:
        raise RuntimeError("The persisted session key is invalid.")
    return key


def _is_api_request():
    return request.path == "/api" or request.path.startswith("/api/")


def _exception_context(error):
    # Traceback formatting and frame extraction can read source lines and
    # include filenames or locals. Keep only code names and line numbers.
    frames = deque(maxlen=8)
    frame = error.__traceback__
    while frame is not None:
        frames.append(
            {"function": frame.tb_frame.f_code.co_name, "line": frame.tb_lineno}
        )
        frame = frame.tb_next
    return {"exception_type": type(error).__name__, "frames": list(frames)}


def create_app():
    db.init_db()
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=_secret_key(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SECURE_COOKIE") == "1",
        MAX_CONTENT_LENGTH=1024 * 1024,
    )

    logger = app.logger
    logger.removeHandler(default_handler)
    if not logger.handlers:
        logger.addHandler(logging.StreamHandler(sys.stdout))
    logger.setLevel(logging.INFO)
    logger.propagate = False
    # The development server's access log includes the full signed cast URL.
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    client_error_lock = Lock()
    client_error_window_end = 0.0
    client_error_count = 0

    def allow_client_error_log():
        # A process-wide budget covers both reports and rejected submissions.
        # No account, address or client-provided string becomes a rate-limit key.
        nonlocal client_error_window_end, client_error_count
        with client_error_lock:
            now = monotonic()
            if now >= client_error_window_end:
                client_error_window_end = now + 60
                client_error_count = 0
            if client_error_count >= _CLIENT_ERROR_LOGS_PER_MINUTE:
                return False
            client_error_count += 1
            return True

    @app.before_request
    def require_json_mutations():
        if request.routing_exception is not None:
            return
        if request.endpoint == "client_errors":
            request.max_content_length = _CLIENT_ERROR_MAX_BYTES
        if not _is_api_request() or request.method not in {
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        }:
            return
        # This content type cannot be submitted cross-origin without preflight;
        # no authenticated mutation grants cross-origin access.
        if request.mimetype != "application/json":
            abort(415, "Send mutations as application/json.")
        if not isinstance(request.get_json(), dict):
            abort(400, "Expected a JSON object.")

    @app.after_request
    def finalize_response(response):
        api_request = _is_api_request()
        if api_request:
            response.headers["Cache-Control"] = "no-store"

        status = response.status_code
        report = g.get("client_error_report")
        if status < 400 and report is None:
            return response

        request_id = secrets.token_hex(16)
        code = g.get("error_code", _HTTP_ERROR_CODES.get(status, "http_error"))
        if api_request:
            response.headers["X-Request-ID"] = request_id
            if status >= 400:
                response.headers["X-Error-Code"] = code
        if request.endpoint == "client_errors" and not allow_client_error_log():
            return response

        record = {
            "service": "algonope",
            "event": "request_error",
            "method": request.method if request.method in _HTTP_METHODS else "OTHER",
            "endpoint": request.endpoint or "unmatched",
            "status": status,
            "code": code,
            "request_id": request_id,
        }
        if report is not None and status < 400:
            operation, client_code = report
            record.update(event="client_error", operation=operation, code=client_code)
        if (detail := g.get("error_detail")) is not None:
            record["detail"] = detail
        if (error := g.get("request_exception")) is not None:
            record.update(_exception_context(error))
        level = logging.ERROR if status >= 500 else logging.WARNING
        logger.log(level, "%s", json.dumps(record))
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        response = error.get_response()
        response.set_data(app.json.dumps({"error": error.description}))
        response.mimetype = "application/json"
        return response

    @app.errorhandler(Exception)
    def unexpected_error(error):
        g.request_exception = error
        return {"error": "Internal server error."}, 500

    @app.post("/api/client-errors")
    @auth.login_required
    def client_errors():
        body = request.get_json()
        if body.keys() != {"operation", "code"}:
            abort(400, "Expected a client error operation and code.")
        operation, code = body["operation"], body["code"]
        if operation not in _CLIENT_ERROR_OPERATIONS or code not in _CLIENT_ERROR_CODES:
            abort(400, "Unknown client error operation or code.")
        g.client_error_report = (operation, code)
        return {}

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/health")
    def health():
        return {"ok": True}

    app.teardown_appcontext(db.close_db)
    app.register_blueprint(auth.bp)
    app.register_blueprint(library.bp)
    app.register_blueprint(channels.bp)
    app.register_blueprint(discovery.bp)
    app.register_blueprint(settings.bp)
    return app
