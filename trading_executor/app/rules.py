"""Regelprüfung für einen einzelnen Order-Vorschlag.

Reine Funktionen ohne Netzwerk, damit sie vollständig getestet werden können.
"""

import math
import re
from dataclasses import dataclass

from limits import ALLOWED_SIDES, ALLOWED_ASSET_CLASS, ABS_MAX_ORDER_USD

TICKER = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")


@dataclass
class Order:
    id: str
    symbol: str
    side: str
    qty: int
    limit_price: float
    reason: str = ""

    @property
    def notional(self):
        return self.qty * self.limit_price


class ProposalError(ValueError):
    pass


def parse_order(raw):
    """Prüft das Format eines Vorschlags aus der Cloud-Analyse."""
    if not isinstance(raw, dict):
        raise ProposalError("Vorschlag ist kein Objekt")
    oid = str(raw.get("id", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", oid):
        raise ProposalError("ungültige Vorschlags-ID")
    sym = str(raw.get("symbol", "")).strip().upper()
    if not TICKER.match(sym):
        raise ProposalError("ungültiger Ticker %r" % sym)
    side = str(raw.get("side", "")).strip().lower()
    if side not in ALLOWED_SIDES:
        raise ProposalError("Seite muss buy oder sell sein")
    qty = raw.get("qty")
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        raise ProposalError("Stückzahl muss eine ganze Zahl > 0 sein")
    price = raw.get("limit_price")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        raise ProposalError("Limit-Preis muss eine positive Zahl sein")
    reason = str(raw.get("reason", ""))[:500]
    return Order(oid, sym, side, qty, float(price), reason)


@dataclass
class Account:
    equity: float          # aktueller Depotwert inkl. Bargeld
    last_equity: float     # Depotwert zum Vortagesschluss
    cash: float
    positions: dict        # symbol -> {"qty": float, "market_value": float}


@dataclass
class Check:
    ok: bool
    reasons: list


def daily_loss_pct(account):
    if account.last_equity <= 0:
        return 0.0
    return (account.last_equity - account.equity) / account.last_equity * 100.0


def check_order(order, account, limits, orders_today, last_price, asset_class="us_equity",
                tradable=True, max_price_deviation_pct=5.0):
    """Gibt Check(ok, Gründe) zurück. Jeder verletzte Punkt landet in reasons."""
    r = []
    if asset_class != ALLOWED_ASSET_CLASS:
        r.append("nur US-Aktien und ETFs erlaubt (ist %s)" % asset_class)
    if not tradable:
        r.append("%s ist bei Alpaca nicht handelbar" % order.symbol)
    if order.symbol in limits.blocked_symbols:
        r.append("%s steht auf deiner Sperrliste" % order.symbol)
    if orders_today >= limits.max_orders_per_day:
        r.append("Tageslimit von %d Orders erreicht" % limits.max_orders_per_day)
    if order.notional > min(limits.max_order_usd, ABS_MAX_ORDER_USD) + 1e-9:
        r.append("Ordergröße %.2f USD über Limit %.2f USD" % (order.notional, limits.max_order_usd))
    if account.equity <= 0:
        r.append("Depotwert unbekannt")
    else:
        loss = daily_loss_pct(account)
        if loss >= limits.max_daily_loss_pct:
            r.append("Tagesverlust %.2f %% hat Limit %.2f %% erreicht" % (loss, limits.max_daily_loss_pct))
    if last_price is None or not math.isfinite(last_price) or last_price <= 0:
        r.append("kein aktueller Kurs für %s" % order.symbol)
    else:
        dev = abs(order.limit_price - last_price) / last_price * 100.0
        if dev > max_price_deviation_pct:
            r.append("Limit %.2f weicht %.1f %% vom Kurs %.2f ab" % (order.limit_price, dev, last_price))

    pos = account.positions.get(order.symbol, {"qty": 0.0, "market_value": 0.0})
    if order.side == "buy" and account.equity > 0:
        new_value = pos["market_value"] + order.notional
        if new_value / account.equity * 100.0 > limits.max_position_pct + 1e-9:
            r.append("Position %s wäre %.1f %% des Depots (max. %.1f %%)"
                     % (order.symbol, new_value / account.equity * 100.0, limits.max_position_pct))
        cash_after = account.cash - order.notional
        if cash_after / account.equity * 100.0 < limits.min_cash_pct - 1e-9:
            r.append("Bargeld fiele auf %.1f %% (min. %.1f %%)"
                     % (cash_after / account.equity * 100.0, limits.min_cash_pct))
    if order.side == "sell" and order.qty > pos["qty"] + 1e-9:
        r.append("Verkauf von %d Stück, gehalten werden nur %s (keine Leerverkäufe)" % (order.qty, pos["qty"]))
    return Check(ok=not r, reasons=r)
