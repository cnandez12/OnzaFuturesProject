"""Contrato de entrega a CryptoPilot AI.

Independiente del resto: no toca TradingView, Telegram, VORZA ni la contabilidad.
CryptoPilot ejecuta las señales con dinero real en la cuenta de cada cliente, así
que este módulo es deliberadamente conservador: destino fijo, entradas con
vigencia corta y nunca se guarda ni se registra el secreto.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
import os
import re

import requests

ENTRY_URL = "https://trade.cryptopilot-ai.com/api/v1/signals/provider"
CLOSE_URL = ENTRY_URL + "/close"
ALL_TIMEFRAMES = ("15M", "30M", "1H", "4H")
# all: se envían todas las entradas; cada temporalidad de un símbolo es una
#      operación independiente en CryptoPilot.
# first: mientras una señal enviada siga abierta, no se envían otras del símbolo.
POLICIES = ("all", "first")
TIMEFRAME = re.compile(r"^[0-9]{1,3}[MHDW]$")
EXTERNAL_ID = re.compile(r"^[A-Za-z0-9._:\-]{1,80}$")


def enabled() -> bool:
    return os.getenv("CRYPTOPILOT_ENABLED", "false").strip().lower() == "true"


def integer(name: str, default: int, low: int, high: int) -> int:
    value = os.getenv(name, str(default)).strip()
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError(name + " debe ser entero")
    number = int(value)
    if not low <= number <= high:
        raise ValueError(name + " fuera de rango")
    return number


@dataclass(frozen=True)
class Settings:
    secret: str
    expires: int            # minutos de vigencia de una entrada
    close_expires: int      # minutos de vigencia de un cierre
    rate: int               # peticiones por minuto
    timeframes: frozenset
    policy: str             # qué hacer con varias señales del mismo símbolo


def settings() -> Settings:
    # Destino fijo por HTTPS: el secreto no puede acabar en otro host por un error de configuración.
    if os.getenv("CRYPTOPILOT_URL", ENTRY_URL).strip() != ENTRY_URL:
        raise ValueError("CRYPTOPILOT_URL no coincide con el endpoint de CryptoPilot")
    secret = os.getenv("CRYPTOPILOT_WEBHOOK_SECRET", "").strip()
    if secret.lower() in {"", "0", "false", "your_secret", "your-secret", "changeme"}:
        raise ValueError("CRYPTOPILOT_WEBHOOK_SECRET pendiente")
    if any(ord(char) < 32 or ord(char) == 127 for char in secret):
        raise ValueError("CRYPTOPILOT_WEBHOOK_SECRET invalida")
    raw = os.getenv("CRYPTOPILOT_TIMEFRAMES", ",".join(ALL_TIMEFRAMES))
    frames = frozenset(part.strip().upper() for part in raw.split(",") if part.strip())
    if not frames or not frames <= set(ALL_TIMEFRAMES):
        raise ValueError("CRYPTOPILOT_TIMEFRAMES admite 15M, 30M, 1H y 4H")
    policy = os.getenv("CRYPTOPILOT_SAME_SYMBOL", "all").strip().lower()
    if policy not in POLICIES:
        raise ValueError("CRYPTOPILOT_SAME_SYMBOL debe ser all o first")
    return Settings(secret,
                    integer("CRYPTOPILOT_EXPIRES_MINUTES", 3, 1, 30),
                    integer("CRYPTOPILOT_CLOSE_EXPIRES_MINUTES", 15, 1, 120),
                    integer("CRYPTOPILOT_RATE_PER_MINUTE", 60, 1, 100),
                    frames, policy)


def price(value) -> float:
    if isinstance(value, bool):
        raise ValueError("Precio invalido")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Precio invalido") from None
    if not number.is_finite() or number <= 0:
        raise ValueError("Precio invalido")
    result = float(number)
    if not math.isfinite(result):
        raise ValueError("Precio fuera de rango")
    return result


def _identity(payload: dict) -> tuple[str, str, str]:
    from onza_contract import internal_pair
    sid = payload.get("signalId")
    if not isinstance(sid, str) or not EXTERNAL_ID.fullmatch(sid):
        raise ValueError("external_id invalido")
    direction = str(payload.get("direction", "")).upper()
    if direction not in ("LONG", "SHORT"):
        raise ValueError("Direccion invalida")
    return sid, internal_pair(payload["symbol"]), direction


def adapt_entry(payload: dict) -> dict:
    """Entrada de Onza → cuerpo de POST /signals/provider. Sin el secreto."""
    if payload.get("typeSignal") != "entry":
        raise ValueError("Solo las entradas se publican como señal nueva")
    sid, symbol, direction = _identity(payload)
    lev = payload.get("leverage")
    if type(lev) is not int or not 1 <= lev <= 125:
        raise ValueError("Apalancamiento invalido")
    tps = payload.get("takeProfits")
    if not isinstance(tps, list) or len(tps) != 3:
        raise ValueError("Se requieren exactamente tres objetivos")
    entry = price(payload.get("entry"))
    stop = price((payload.get("stopLoss") or {}).get("price"))
    targets = [price((tp or {}).get("price")) for tp in tps]
    levels = [stop, entry] + targets
    rising = direction == "LONG"
    if not all((a < b) if rising else (a > b) for a, b in zip(levels, levels[1:])):
        raise ValueError("Niveles SL/TP incoherentes")
    # La temporalidad decide qué hace CryptoPilot con la señal: la contraria de
    # la MISMA temporalidad cierra la operación y abre la nueva; las de otras
    # temporalidades del mismo símbolo conviven con ella.
    timeframe = str(payload.get("timeframe", "")).upper()
    if not TIMEFRAME.fullmatch(timeframe):
        raise ValueError("Temporalidad invalida")
    return {"symbol": symbol, "side": direction, "entry": entry, "stop_loss": stop,
            "take_profits": targets, "leverage": lev, "external_id": sid,
            "timeframe": timeframe}


def adapt_close(payload: dict) -> dict:
    """Cierre por señal contraria → cuerpo de POST /signals/provider/close. Sin el secreto."""
    if payload.get("typeSignal") != "close":
        raise ValueError("Solo el cierre por señal contraria se envía como cierre")
    sid, symbol, direction = _identity(payload)
    # `side` hace que CryptoPilot cierre solo posiciones de esa dirección.
    return {"symbol": symbol, "action": "close", "side": direction, "external_id": sid}


@dataclass(frozen=True)
class Result:
    state: str                    # delivered | retry | failed | skipped
    detail: str
    http: int | None = None
    remote_id: str | None = None
    clients: int | None = None
    duplicate: bool | None = None
    remote_status: str | None = None
    retry_after: int = 0


def _retry_after(response, minimum: int) -> int:
    value = response.headers.get("Retry-After", "") if hasattr(response, "headers") else ""
    return max(minimum, min(int(value), 600)) if str(value).isdigit() else minimum


def _rejected(response) -> Result:
    """Respuestas que no confirman la entrega."""
    status = response.status_code
    if status in (401, 403):
        # Secreto distinto en los dos lados: se repite hasta que venza, por si se corrige a tiempo.
        return Result("retry", "HTTP %d; secreto rechazado por CryptoPilot" % status, status, retry_after=30)
    if status == 429:
        return Result("retry", "HTTP 429; limite de peticiones", status, retry_after=_retry_after(response, 10))
    if status in (404, 408) or 500 <= status <= 599:
        return Result("retry", "HTTP %d; CryptoPilot no disponible" % status, status)
    return Result("failed", "HTTP %d; rechazado por CryptoPilot" % status, status)


def entry_result(body: dict, response) -> Result:
    status = response.status_code
    if status not in (200, 201):
        return _rejected(response)
    try:
        data = response.json()
        ident = data["id"]
        if type(ident) is not int or ident < 1 or data["symbol"] != body["symbol"]:
            raise ValueError()
        echoed = data.get("external_id")
        if echoed is not None and echoed != body["external_id"]:
            raise ValueError()
        clients = data.get("clients_targeted")
        if clients is not None and (type(clients) is not int or clients < 0):
            raise ValueError()
        duplicate = bool(data.get("duplicate")) or status == 200
    except (ValueError, KeyError, TypeError, AttributeError):
        # Con external_id el reintento es seguro: CryptoPilot no ejecuta dos veces.
        return Result("retry", "HTTP %d sin acuse valido" % status, status)
    detail = "Ya recibida por CryptoPilot" if duplicate else (
        "Entregada" if clients else "Entregada; ningun cliente con el bot activo")
    return Result("delivered", detail, status, str(ident), clients, duplicate, "accepted")


def close_result(body: dict, response) -> Result:
    status = response.status_code
    if status != 200:
        return _rejected(response)
    try:
        data = response.json()
        remote = data["status"]
        if remote not in ("processing", "no_trades") or data["symbol"] != body["symbol"]:
            raise ValueError()
        users = data.get("users_affected", 0)
        if type(users) is not int or users < 0:
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError):
        return Result("retry", "HTTP 200 sin acuse de cierre valido", status)
    detail = "Cierre en curso" if remote == "processing" else "Sin posiciones abiertas de ese lado"
    return Result("delivered", detail, status, clients=users, remote_status=remote)


def send(kind: str, body: dict, secret: str, transport=requests.post) -> Result:
    """Único punto que usa el secreto: se añade aquí y no se guarda en ninguna parte."""
    if not enabled():
        return Result("skipped", "CRYPTOPILOT_ENABLED=false")
    if kind not in ("entry", "close"):
        return Result("failed", "Tipo de entrega invalido; no enviado")
    if not secret or not isinstance(body, dict) or "secret" in body:
        return Result("failed", "Entrega invalida; no enviada")
    url = ENTRY_URL if kind == "entry" else CLOSE_URL
    try:
        response = transport(url, headers={"Content-Type": "application/json"},
                             json={**body, "secret": secret}, timeout=10, allow_redirects=False)
    except requests.RequestException as exc:
        return Result("retry", "Recepcion no confirmada; " + type(exc).__name__)
    return entry_result(body, response) if kind == "entry" else close_result(body, response)
