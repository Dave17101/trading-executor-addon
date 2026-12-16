"""Schlanke HTTP-Clients für Alpaca (nur Paper), Telegram und GitHub.

Nur Python-Standardbibliothek. Schlüssel werden nie geloggt.
"""

import base64
import datetime as dt
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from limits import PAPER_BASE_URL, DATA_BASE_URL

TIMEOUT = 20


class HttpError(RuntimeError):
    pass


_SECRET_IN_URL = re.compile(r"/bot[^/]+/")


def redact(url):
    """Entfernt Query und den Telegram-Bot-Token aus einer URL fürs Protokoll."""
    return _SECRET_IN_URL.sub("/bot***/", url.split("?")[0])


def _request(method, url, headers=None, body=None, timeout=TIMEOUT):
    data = None
    headers = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode("utf-8", "replace")
        raise HttpError("%s %s -> %s %s" % (method, redact(url), e.code, detail))
    except urllib.error.URLError as e:
        raise HttpError("%s %s -> %s" % (method, redact(url), e.reason))


# ---------------------------------------------------------------- Alpaca
class Alpaca:
    """Nur Paper-Trading. Die Basis-URL ist fest und nicht konfigurierbar."""

    def __init__(self, key_id, secret):
        if not key_id or not secret:
            raise ValueError("Alpaca-Schlüssel fehlt")
        self._h = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}

    def _get(self, path, base=PAPER_BASE_URL):
        return _request("GET", base + path, self._h)

    def account(self):
        a = self._get("/v2/account")
        return {"equity": float(a["equity"]), "last_equity": float(a["last_equity"]),
                "cash": float(a["cash"]), "status": a.get("status"),
                "account_number": a.get("account_number", "")}

    def positions(self):
        out = {}
        for p in self._get("/v2/positions") or []:
            out[p["symbol"]] = {"qty": float(p["qty"]), "market_value": float(p["market_value"]),
                                "unrealized_pl": float(p.get("unrealized_pl") or 0)}
        return out

    def asset(self, symbol):
        a = self._get("/v2/assets/" + urllib.parse.quote(symbol))
        return {"class": a.get("class"), "tradable": bool(a.get("tradable"))}

    def last_price(self, symbol):
        d = self._get("/v2/stocks/%s/trades/latest" % urllib.parse.quote(symbol), base=DATA_BASE_URL)
        return float(d["trade"]["p"])

    def portfolio_history(self, period="1A"):
        """Depotwert je Handelstag: Liste von (datum_iso, wert). Tage ohne Wert fehlen."""
        d = self._get("/v2/account/portfolio/history?period=%s&timeframe=1D"
                      % urllib.parse.quote(period)) or {}
        out = []
        for ts, eq in zip(d.get("timestamp") or [], d.get("equity") or []):
            if eq:
                out.append((dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat(), float(eq)))
        return out

    def daily_closes(self, symbol, start):
        """Schlusskurse je Tag ab start (YYYY-MM-DD), kostenloser IEX-Datenstrom."""
        q = urllib.parse.urlencode({"timeframe": "1Day", "start": start, "feed": "iex",
                                    "adjustment": "all", "limit": 1000})
        d = self._get("/v2/stocks/%s/bars?%s" % (urllib.parse.quote(symbol), q), base=DATA_BASE_URL) or {}
        return [(b["t"][:10], float(b["c"])) for b in d.get("bars") or []]

    def clock(self):
        return self._get("/v2/clock")

    def place_limit_order(self, order):
        body = {"symbol": order.symbol, "qty": str(order.qty), "side": order.side,
                "type": "limit", "time_in_force": "day",
                "limit_price": "%.2f" % order.limit_price,
                "client_order_id": "tb-" + order.id}
        return _request("POST", PAPER_BASE_URL + "/v2/orders", self._h, body)

    def cancel_all(self):
        return _request("DELETE", PAPER_BASE_URL + "/v2/orders", self._h)

    def open_orders(self):
        return self._get("/v2/orders?status=open")


# ---------------------------------------------------------------- Telegram
class Telegram:
    def __init__(self, token, chat_id):
        if not token:
            raise ValueError("Telegram-Token fehlt")
        self.token = token
        self._base = "https://api.telegram.org/bot%s/" % token
        self.chat_id = int(chat_id or 0)   # 0 = noch nicht gekoppelt
        self.offset = 0

    def _call(self, method, **params):
        res = _request("POST", self._base + method, body=params, timeout=40)
        if not res or not res.get("ok"):
            raise HttpError("Telegram %s fehlgeschlagen" % method)
        return res["result"]

    def send(self, text, buttons=None, chat_id=None):
        target = chat_id or self.chat_id
        if not target:
            return None
        params = {"chat_id": target, "text": text, "disable_web_page_preview": True}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
        return self._call("sendMessage", **params)

    def answer_callback(self, cb_id, text):
        try:
            self._call("answerCallbackQuery", callback_query_id=cb_id, text=text[:190])
        except HttpError:
            pass

    def edit(self, message_id, text):
        try:
            self._call("editMessageText", chat_id=self.chat_id, message_id=message_id, text=text)
        except HttpError:
            pass

    def delete(self, message_id):
        try:
            self._call("deleteMessage", chat_id=self.chat_id, message_id=message_id)
        except HttpError:
            pass

    def updates(self, timeout=25):
        res = self._call("getUpdates", offset=self.offset, timeout=timeout,
                         allowed_updates=["message", "callback_query"])
        if res:
            self.offset = res[-1]["update_id"] + 1
        return res


# ---------------------------------------------------------------- GitHub
class GitHub:
    """Liest Vorschläge und schreibt den Status in das private Repo."""

    def __init__(self, token, repo, branch="main"):
        if not token or not repo or repo.count("/") != 1:
            raise ValueError("GitHub-Token oder Repo fehlt")
        self._h = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "trading-executor"}
        self.repo = repo
        self.branch = branch

    def _url(self, path):
        return "https://api.github.com/repos/%s/contents/%s?ref=%s" % (
            self.repo, urllib.parse.quote(path), self.branch)

    def read_json(self, path):
        try:
            res = _request("GET", self._url(path), self._h)
        except HttpError as e:
            if "-> 404" in str(e):
                return None
            raise
        return json.loads(base64.b64decode(res["content"]))

    def write_json(self, path, data, message):
        sha = None
        try:
            sha = _request("GET", self._url(path), self._h)["sha"]
        except HttpError as e:
            if "-> 404" not in str(e):
                raise
        body = {"message": message, "branch": self.branch,
                "content": base64.b64encode(json.dumps(data, indent=2, ensure_ascii=False).encode()).decode()}
        if sha:
            body["sha"] = sha
        url = "https://api.github.com/repos/%s/contents/%s" % (self.repo, urllib.parse.quote(path))
        return _request("PUT", url, self._h, body)
