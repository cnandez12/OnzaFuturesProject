"""Acceso público de consulta a CryptoPilot; autenticación para otras operaciones.

El hostname del dashboard expone sus páginas y APIs de lectura por decisión
explícita del propietario. El webhook conserva su autenticación independiente.
"""

from __future__ import annotations

import hmac
import os

from flask import Response, jsonify, redirect, request

OPEN_PATHS = frozenset({
    "/health", "/health/vorza", "/health/telegram", "/webhook/tradingview",
})
OPEN_PREFIXES = ("/api/public/",)
PUBLIC_DASHBOARD_HOSTS = frozenset({"cryptopilotai.up.railway.app"})
READ_ONLY_PREFIXES = ("/static/", "/api/sim/", "/api/chart/", "/api/audit/", "/api/bitunix/")


def public_read_enabled() -> bool:
    """La lectura abierta del panel en su hostname público. Con
    DASHBOARD_PUBLIC_READ=false ese hostname pide la misma credencial que el resto:
    el panel se consulta entonces desde el centro de señales privado de CryptoPilot."""
    return os.getenv("DASHBOARD_PUBLIC_READ", "true").strip().lower() != "false"


def moved_url() -> str:
    """Adónde enviar a quien abre el panel antiguo sin credencial (DASHBOARD_MOVED_URL)."""
    target = os.getenv("DASHBOARD_MOVED_URL", "").strip()
    return target if target.startswith("https://") else ""


def install_dashboard_auth(app):
    @app.before_request
    def require_dashboard_password():
        host = request.host.partition(":")[0].lower()
        if host in PUBLIC_DASHBOARD_HOSTS and request.method in {"GET", "HEAD"}:
            if public_read_enabled():
                if request.path == "/" or request.path.startswith(READ_ONLY_PREFIXES):
                    return None
            elif request.path == "/" and request.authorization is None and moved_url():
                return redirect(moved_url(), code=302)
        if (request.path in OPEN_PATHS or request.path.startswith(OPEN_PREFIXES)
                or request.method == "OPTIONS"):
            return None
        expected = os.getenv("DASHBOARD_TOKEN", "")
        if not expected:
            return jsonify(error="Panel bloqueado: falta configurar DASHBOARD_TOKEN"), 503
        auth = request.authorization
        supplied = ""
        if auth is not None:
            # Navegador: cualquier usuario y el token como contraseña. Scripts: Bearer.
            supplied = (auth.password if auth.type == "basic" else auth.token) or ""
        if hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            return None
        return Response("Acceso restringido", 401, {
            "WWW-Authenticate": 'Basic realm="CryptoPilot AI", charset="UTF-8"',
            "Cache-Control": "no-store",
        })
