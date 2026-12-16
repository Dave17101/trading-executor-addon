"""Grenzen: absolute Obergrenzen (fest im Code) und Prüfung der Add-on-Optionen.

Die absoluten Obergrenzen kann weder ein Wert im Konfigurations-Tab noch ein
Vorschlag überschreiten. Ändern nur per neuer, geprüfter Version dieses Codes.
"""

from dataclasses import dataclass, field

# ---------------------------------------------------------------- absolut
ABS_MAX_ORDER_USD = 2000.0          # nie mehr pro Order
ABS_MAX_POSITION_PCT = 20.0         # nie mehr als 20 % des Depots in einer Aktie
ABS_MIN_CASH_PCT = 10.0             # mindestens 10 % bleiben immer Bargeld
ABS_MAX_ORDERS_PER_DAY = 10
ABS_MAX_DAILY_LOSS_PCT = 5.0        # spätestens hier greift der Not-Aus
ABS_MAX_APPROVAL_MINUTES = 240
ALLOWED_SIDES = ("buy", "sell")
ALLOWED_ASSET_CLASS = "us_equity"   # keine Optionen, kein Krypto

# Auto-Modus: engere Grenzen, unabhängig von den Optionen
AUTO_MAX_ORDER_USD = 500.0
AUTO_MAX_ORDERS_PER_DAY = 3

# Diese Version kann nur Paper-Trading. Echtgeld ist bewusst nicht eingebaut.
PAPER_BASE_URL = "https://paper-api.alpaca.markets"
DATA_BASE_URL = "https://data.alpaca.markets"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Limits:
    max_position_pct: float = 10.0
    min_cash_pct: float = 20.0
    max_order_usd: float = 1000.0
    max_orders_per_day: int = 5
    max_daily_loss_pct: float = 2.0
    approval_minutes: int = 120
    blocked_symbols: frozenset = field(default_factory=frozenset)


def _num(opts, key, default, lo, hi, integer=False):
    raw = opts.get(key, default)
    if isinstance(raw, bool):
        raise ConfigError("%s muss eine Zahl sein" % key)
    try:
        val = int(raw) if integer else float(raw)
    except (TypeError, ValueError):
        raise ConfigError("%s muss eine Zahl sein" % key)
    if val != val or not (lo <= val <= hi):  # NaN oder außerhalb
        raise ConfigError("%s muss zwischen %s und %s liegen (ist %s)" % (key, lo, hi, raw))
    return val


def limits_from_options(opts):
    """Baut die Grenzen aus /data/options.json. Wirft ConfigError, wenn ein
    Wert die absoluten Obergrenzen verletzt. Das Programm startet dann nicht."""
    if not isinstance(opts, dict):
        raise ConfigError("Optionen fehlen")
    blocked = opts.get("blocked_symbols", []) or []
    if not isinstance(blocked, list):
        raise ConfigError("blocked_symbols muss eine Liste sein")
    return Limits(
        max_position_pct=_num(opts, "max_position_pct", 10.0, 1.0, ABS_MAX_POSITION_PCT),
        min_cash_pct=_num(opts, "min_cash_pct", 20.0, ABS_MIN_CASH_PCT, 100.0),
        max_order_usd=_num(opts, "max_order_usd", 1000.0, 1.0, ABS_MAX_ORDER_USD),
        max_orders_per_day=_num(opts, "max_orders_per_day", 5, 1, ABS_MAX_ORDERS_PER_DAY, integer=True),
        max_daily_loss_pct=_num(opts, "max_daily_loss_pct", 2.0, 0.1, ABS_MAX_DAILY_LOSS_PCT),
        approval_minutes=_num(opts, "approval_minutes", 120, 1, ABS_MAX_APPROVAL_MINUTES, integer=True),
        blocked_symbols=frozenset(str(s).strip().upper() for s in blocked if str(s).strip()),
    )


def effective_limits(limits, auto_mode):
    """Im Auto-Modus gelten die engeren Auto-Grenzen."""
    if not auto_mode:
        return limits
    return Limits(
        max_position_pct=limits.max_position_pct,
        min_cash_pct=limits.min_cash_pct,
        max_order_usd=min(limits.max_order_usd, AUTO_MAX_ORDER_USD),
        max_orders_per_day=min(limits.max_orders_per_day, AUTO_MAX_ORDERS_PER_DAY),
        max_daily_loss_pct=limits.max_daily_loss_pct,
        approval_minutes=limits.approval_minutes,
        blocked_symbols=limits.blocked_symbols,
    )
