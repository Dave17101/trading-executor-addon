"""Dashboard für die Home-Assistant-Seitenleiste (Ingress).

Nur lesend. Einzige Aktion: Not-Aus. Riskante Aktionen gibt es hier bewusst nicht.
Lauscht nur auf Port 8099, den Home Assistant per Ingress freigibt.

Aufbau (Ideen aus FreqUI, Lumibot und dem Alpaca-Dashboard, kein fremder Code):
oben verbundenes Konto und Kontostand, darunter Depot gegen S&P 500 (SPY) als
Grafik, dann Kennzahlen mit Erklärung, Positionen, Vorschläge, Regeln, Protokoll.
"""

import datetime as dt
import html
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

INGRESS_PEER = "172.30.32.2"  # Home-Assistant-Supervisor (Ingress-Proxy)
BENCHMARK = "SPY"
CHART_CACHE_SECONDS = 900

e = html.escape


# ---------------------------------------------------------------- Formate
def berlin(ts):
    """UTC -> deutsche Zeit (MEZ/MESZ), ohne tzdata-Abhängigkeit."""
    if isinstance(ts, str):
        ts = dt.datetime.fromisoformat(ts)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    y = ts.year

    def last_sunday(month):
        d = dt.datetime(y, month, 31, 1, tzinfo=dt.timezone.utc)
        return d - dt.timedelta(days=(d.weekday() + 1) % 7)

    summer = last_sunday(3) <= ts < last_sunday(10)
    return ts.astimezone(dt.timezone(dt.timedelta(hours=2 if summer else 1)))


def hm(ts):
    return berlin(ts).strftime("%H:%M")


def usd(v, sign=False, dec=None):
    if dec is None:
        dec = 0 if abs(v) >= 1000 else 2
    s = ("{:+,.%df}" if sign else "{:,.%df}") % dec
    s = s.format(v).replace(",", "X").replace(".", ",").replace("X", ".").replace("-", "−")
    return s + " $"


def eur(v, sign=False, dec=None):
    return usd(v, sign, dec)[:-2] + " €"


def pct(v, sign=True, dec=1):
    s = ("{:+.%df}" if sign else "{:.%df}") % dec
    return s.format(v).replace(".", ",").replace("-", "−") + " %"


def cls(v):
    return "pos" if v > 0 else "neg" if v < 0 else ""


def ddmm(iso):
    return "%s.%s." % (iso[8:10], iso[5:7])


# ---------------------------------------------------------------- Daten für die Grafik
class ChartCache:
    """Holt Depotverlauf und SPY-Kurse höchstens alle 15 Minuten."""

    def __init__(self, broker):
        self.broker = broker
        self.lock = threading.Lock()
        self.at = 0.0
        self.data = None
        self.error = None

    def get(self):
        with self.lock:
            if time.time() - self.at > CHART_CACHE_SECONDS:
                try:
                    self.data = self._load()
                    self.error = None
                except Exception as ex:  # Grafik darf die Seite nie verhindern
                    self.error = str(ex)
                self.at = time.time()
            return self.data, self.error

    def _load(self):
        acct = self.broker.account()
        hist = self.broker.portfolio_history("1A")
        spy = self.broker.daily_closes(BENCHMARK, hist[0][0]) if hist else []
        return {"konto": str(acct.get("account_number", ""))[-4:], "hist": hist,
                "series": align(hist, spy)}


def align(hist, bench):
    """Verbindet Depot und Vergleichs-ETF tageweise. Fehlende ETF-Tage: Vortageswert."""
    bmap = dict(bench)
    out, last = [], None
    for day, eq in hist:
        last = bmap.get(day, last)
        out.append((day, eq, last))
    first_b = next((b for _, _, b in out if b), None)
    return [(d, eq, b if b is not None else first_b) for d, eq, b in out]


def chart_svg(series, bench_label="S&amp;P 500 (SPY)", money=usd):
    """Linien-Grafik in Prozent seit Beginn des Ausschnitts. Beide Linien starten bei 0 %."""
    if len(series) < 2:
        return ('<p class="muted">Noch zu wenige Tage für eine Grafik. Sie füllt sich ab dem zweiten '
                'Handelstag mit dem verbundenen Konto.</p>')
    e0 = series[0][1]
    b0 = next((b for _, _, b in series if b), None)
    dep = [(eq / e0 - 1) * 100 for _, eq, _ in series]
    spy = [((b / b0 - 1) * 100) if (b and b0) else None for _, _, b in series]
    vals = dep + [v for v in spy if v is not None] + [0]
    lo, hi = min(vals), max(vals)
    span = max(hi - lo, 1.0)
    step = next(s for s in (0.5, 1, 2, 5, 10, 20, 50) if span / s <= 6)
    lo, hi = math.floor(lo / step) * step, math.ceil(hi / step) * step
    if hi == lo:
        hi = lo + step
    W, H, L, R, T, B = 760, 260, 52, 160, 14, 28
    n = len(series)

    def x(i):
        return L + (W - L - R) * i / (n - 1)

    def y(v):
        return T + (H - T - B) * (hi - v) / (hi - lo)

    def path(a):
        pts, out = [(i, v) for i, v in enumerate(a) if v is not None], []
        for k, (i, v) in enumerate(pts):
            out.append("%s%.1f,%.1f" % ("M" if k == 0 else "L", x(i), y(v)))
        return " ".join(out)

    g = []
    t = lo
    while t <= hi + 1e-9:
        g.append('<line x1="%d" x2="%d" y1="%.1f" y2="%.1f" class="%s"/>'
                 '<text x="%d" y="%.1f" class="ax" text-anchor="end">%s</text>'
                 % (L, W - R, y(t), y(t), "zero" if abs(t) < 1e-9 else "grid", L - 6, y(t) + 4,
                    pct(t, dec=0 if step >= 1 else 1)))
        t += step
    for i in sorted({0, n // 2, n - 1}):
        g.append('<text x="%.1f" y="%d" class="ax" text-anchor="middle">%s</text>'
                 % (x(i), H - 6, ddmm(series[i][0])))
    # Hover: unsichtbare Spalten mit Tooltip je Tag
    colw = (W - L - R) / (n - 1)
    for i, (d, eq, _) in enumerate(series):
        tip = "%s: Depot %s (%s)" % (ddmm(d), money(eq), pct(dep[i]))
        if spy[i] is not None:
            tip += ", %s %s" % (html.unescape(bench_label), pct(spy[i]))
        g.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" class="hit"><title>%s</title></rect>'
                 % (x(i) - colw / 2, T, colw, H - T - B, e(tip)))
    ld, ls = y(dep[-1]), y(spy[-1]) if spy[-1] is not None else None
    if ls is not None and abs(ls - ld) < 16:
        ls = ld + 16 if ls >= ld else ld - 16
    labels = '<text x="%.1f" y="%.1f" class="lbl">Dein Depot %s</text>' % (x(n - 1) + 9, ld + 4, pct(dep[-1]))
    if ls is not None:
        labels += ('<text x="%.1f" y="%.1f" class="lbl2">%s %s</text>'
                   % (x(n - 1) + 9, ls + 4, bench_label, pct(spy[-1])))
    return ('<svg viewBox="0 0 %d %d" width="100%%" role="img" aria-label="Depot gegen S&amp;P 500">%s'
            '<path d="%s" class="spy"/><path d="%s" class="dep"/>'
            '<circle cx="%.1f" cy="%.1f" r="4" class="depdot"/>%s</svg>'
            % (W, H, "".join(g), path(spy), path(dep), x(n - 1), ld, labels))


def chart_block(series, prefix="r", **kw):
    if not series:
        return chart_svg([])
    ranges = [("w", "1 Woche", series[-6:]), ("m", "1 Monat", series[-22:]), ("a", "Seit Start", series)]
    radios = "".join('<input type="radio" name="%s" id="%s%s"%s hidden>'
                     % (prefix, prefix, k, " checked" if k == "a" else "") for k, _, _ in ranges)
    tabs = "".join('<label for="%s%s" class="t%s">%s</label>' % (prefix, k, k, lab) for k, lab, _ in ranges)
    panes = "".join('<div class="pane p%s">%s</div>' % (k, chart_svg(s, **kw)) for k, _, s in ranges)
    return radios + '<div class="tabs">%s</div>%s' % (tabs, panes)


# ---------------------------------------------------------------- Texte
LOG_DE = {
    "START": "Programm gestartet",
    "FREIGABE_ANGEFRAGT": "Vorschlag geprüft, Freigabe in Telegram angefragt",
    "FREIGEGEBEN": "Von dir freigegeben",
    "ABGELEHNT": "Von dir abgelehnt",
    "AUTO_FREIGABE": "Im Auto-Modus selbst freigegeben",
    "VERFALLEN": "Verfallen, keine Antwort rechtzeitig",
    "REGEL_VERSTOSS": "Verworfen, verstößt gegen die Sicherheitsregeln",
    "REGEL_VERSTOSS_BEI_AUSFUEHRUNG": "Beim Senden verworfen, Regeln nicht mehr erfüllt",
    "TROCKENLAUF": "Trockenlauf: Order nur simuliert, nichts gesendet",
    "ORDER_GESENDET": "Order an Alpaca gesendet",
    "ORDER_FEHLER": "Order fehlgeschlagen",
    "VORSCHLAG_BLOCKIERT": "Vorschlag blockiert, Not-Aus aktiv",
    "VORSCHLAG_UNGUELTIG": "Vorschlag unlesbar, übersprungen",
    "NOT_AUS": "NOT-AUS ausgelöst",
    "NOT_AUS_AUFGEHOBEN": "Not-Aus aufgehoben",
    "STORNO_FEHLER": "Offene Orders konnten nicht storniert werden",
    "AUTO_MODUS": "Auto-Modus umgeschaltet",
    "PIN_GESETZT": "PIN festgelegt",
    "PIN_FALSCH": "Falsche PIN eingegeben",
    "TELEGRAM_GEKOPPELT": "Telegram gekoppelt",
    "KOPPLUNG_FEHLGESCHLAGEN": "Telegram-Kopplung mit falschem Code versucht",
    "FREMDER_ZUGRIFF": "Nachricht von fremdem Telegram-Konto ignoriert",
}


def order_text(o):
    verb = "Kaufen" if o["side"] == "buy" else "Verkaufen"
    return "%s: %s × %s" % (verb, o["qty"], o["symbol"])


def log_text(r, proposal_lookup):
    d = r["data"]
    txt = LOG_DE.get(r["kind"], r["kind"])
    p = proposal_lookup(d["id"]) if d.get("id") else None
    if p:
        txt += " – " + order_text(p["order"])
    if r["kind"] == "AUTO_MODUS":
        txt += ": " + ("an" if d.get("an") else "aus")
    for key in ("grund", "fehler"):
        if d.get(key):
            txt += " (%s)" % str(d[key])[:120]
    if d.get("gruende"):
        txt += " (%s)" % "; ".join(d["gruende"])[:160]
    return txt


def proposal_card(p, approval_minutes):
    o, st = p["order"], p["status"]
    head = "<b>%s</b> zu höchstens %s je Stück (≈ %s)" % (
        e(order_text(o)), usd(o["limit_price"], dec=2), usd(o["qty"] * o["limit_price"]))
    if o["side"] == "sell":
        head = head.replace("zu höchstens", "zu mindestens")
    why = '<br><small>Warum: %s</small>' % e(o["reason"]) if o.get("reason") else ""
    created = dt.datetime.fromisoformat(p["created"])
    if st == "wartet":
        until = hm(created + dt.timedelta(minutes=approval_minutes))
        state, kind = "⏳ Wartet auf deine Freigabe in Telegram, verfällt um %s Uhr." % until, "wait"
    elif st == "ausgeführt":
        state, kind = "✓ An Alpaca gesendet.", "done"
    elif st == "trockenlauf":
        state, kind = "✓ Freigegeben, im Trockenlauf aber nicht gesendet.", "done"
    elif st == "in_ausführung":
        state, kind = "Wird gerade gesendet …", "wait"
    elif st == "abgelehnt_regeln":
        state, kind = "⛔ Verworfen, weil gegen die Regeln: %s" % e("; ".join(p["reasons"])), "bad"
    elif st == "abgelehnt":
        state, kind = "✗ Von dir abgelehnt.", "off"
    elif st == "verfallen":
        state, kind = "Verfallen, keine Freigabe innerhalb von %d Minuten." % approval_minutes, "off"
    elif st == "blockiert":
        state, kind = "⛔ Nicht ausgeführt, Not-Aus war aktiv.", "bad"
    else:
        state, kind = "Fehler beim Senden: %s" % e("; ".join(p["reasons"]) or st), "bad"
    return ('<div class="prop %s">%s%s<br><small>%s · eingegangen %s Uhr</small></div>'
            % (kind, head, why, state, hm(created)))


# ---------------------------------------------------------------- Seite
CSS = """
body{font-family:system-ui,sans-serif;margin:0;background:#f4f5f7;color:#191919}
.wrap{max-width:860px;margin:0 auto;padding:16px}
.card{background:#fff;border-radius:10px;padding:16px 18px;margin-bottom:14px;box-shadow:0 1px 2px rgba(0,0,0,.06)}
.top{display:flex;justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:12px}
.acct{font-size:13px;color:#666}.acct b{color:#191919}
.pills{display:flex;flex-direction:column;align-items:flex-end;gap:6px}
.pill{display:inline-block;padding:2px 9px;border-radius:10px;font-size:12px;font-weight:600}
.ok{background:#e3f4e6;color:#0a6b1a}.info{background:#e6effb;color:#1f5fae}.warn{background:#fdecc8;color:#7a5200}
.bad{background:#fde2e2;color:#a31515}
.big{font-size:34px;font-weight:700;margin:4px 0}
.sub{color:#444;font-size:15px;line-height:1.5}.muted{color:#666;font-size:13px}
.pos{color:#0a7d1e}.neg{color:#c62828}
h3{margin:0 0 8px;font-size:16px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.kpi{background:#fafafa;border-radius:8px;padding:10px}.kpi .v{font-size:20px;font-weight:700}
.kpi .e{font-size:12px;color:#666;margin-top:2px}
svg .grid{stroke:#e6e6e6}svg .zero{stroke:#999}svg .ax{font-size:11px;fill:#666}
svg .dep{fill:none;stroke:#257de0;stroke-width:2.5}
svg .spy{fill:none;stroke:#8a8a8a;stroke-width:2;stroke-dasharray:5 4}
svg .depdot{fill:#257de0;stroke:#fff;stroke-width:2}svg .lbl{font-size:12px;font-weight:600;fill:#191919}
svg .lbl2{font-size:12px;fill:#666}svg .hit{fill:transparent}svg .hit:hover{fill:rgba(0,0,0,.04)}
.tabs{display:flex;gap:4px;justify-content:flex-end;margin:-28px 0 6px}
.tabs label{font-size:12px;padding:3px 9px;border-radius:12px;border:1px solid #ddd;cursor:pointer}
.pane{display:none}
input[id$=w]:checked~.pw,input[id$=m]:checked~.pm,input[id$=a]:checked~.pa{display:block}
input[id$=w]:checked~.tabs .tw,input[id$=m]:checked~.tabs .tm,input[id$=a]:checked~.tabs .ta
{background:#191919;color:#fff;border-color:#191919}
.views{display:flex;gap:6px;margin-bottom:12px}
.views label{padding:7px 14px;border-radius:8px;background:#fff;border:1px solid #ddd;cursor:pointer;font-weight:600;font-size:14px}
.view{display:none}#vb:checked~.vb,#ve:checked~.ve{display:block}
#vb:checked~.views .lb,#ve:checked~.views .le{background:#191919;color:#fff;border-color:#191919}
.note{background:#eef4fc;border-radius:8px;padding:10px 12px;font-size:14px;margin-top:10px}
.hint{font-size:12px;color:#555}.num{white-space:nowrap}
table{width:100%;border-collapse:collapse}
td,th{padding:6px 4px;border-bottom:1px solid #eee;font-size:14px;text-align:left}
th{color:#666;font-weight:500;font-size:12px}
.bar{height:6px;background:#257de0;border-radius:3px}
.prop{border-left:4px solid #f2a600;padding:8px 12px;background:#fffaf0;border-radius:6px;margin-bottom:8px;font-size:14px}
.prop small{color:#555}.prop.done{border-color:#0a7d1e;background:#f2fbf3}
.prop.bad{border-color:#c62828;background:#fdf3f3;color:#191919}.prop.off{border-color:#aaa;background:#f6f6f6}
ul.rules{margin:0;padding-left:18px;font-size:14px;line-height:1.7}
details{font-size:13px}summary{cursor:pointer;font-weight:600}
.stop{display:flex;justify-content:space-between;align-items:center;gap:12px}
button{background:#c62828;color:#fff;border:0;padding:10px 16px;font-size:15px;border-radius:6px;white-space:nowrap}
.banner{padding:10px 14px;border-radius:8px;margin-bottom:12px;font-weight:600}
"""


def render(status, log, chart=None, chart_error=None, dry_run=False, proposal_lookup=None,
           real=None, real_error=None):
    proposal_lookup = proposal_lookup or (lambda _id: None)
    chart = chart or {}
    lim = status["grenzen"]
    eq, cash, prev = status["depotwert"], status["bargeld"], status.get("vortag") or status["depotwert"]
    hist = chart.get("hist") or []
    series = chart.get("series") or []

    # Banner
    banner = ""
    if status.get("kopplungscode"):
        banner += ('<div class="banner warn">Telegram noch nicht gekoppelt. Schick deinem Bot: '
                   '<code>/start %s</code></div>' % e(status["kopplungscode"]))
    if status["not_aus"]:
        banner += ('<div class="banner bad">NOT-AUS AKTIV: Der Bot sendet nichts. '
                   'Aufheben nur per Telegram mit /weiter PIN.</div>')

    # Kopf
    konto = chart.get("konto")
    acct = "Verbunden mit <b>Alpaca · Paper-Konto (Spielgeld)%s</b> · Stand %s Uhr" % (
        " …" + e(konto) if konto else "", hm(status["zeit"]))
    if hist:
        start_day, start_eq = hist[0]
        since = (eq / start_eq - 1) * 100
        sub = "Seit Start am %s (%s) <b class=\"%s\">%s</b>." % (
            ddmm(start_day), usd(start_eq), cls(since), pct(since))
        b0 = next((b for _, _, b in series if b), None)
        if b0 and series[-1][2]:
            sp = (series[-1][2] / b0 - 1) * 100
            diff = since - sp
            sub += (" Ein S&amp;P-500-ETF (SPY) hätte im selben Zeitraum <b>%s</b> gebracht. "
                    "Der Bot liegt damit <b>%s Prozentpunkte %s</b>."
                    % (pct(sp), pct(abs(diff), sign=False).replace(" %", ""),
                       "besser" if diff >= 0 else "schlechter"))
    else:
        sub = "Verlauf und Vergleich mit dem S&amp;P 500 erscheinen, sobald Daten vom Konto da sind."
    pills = ['<span class="pill bad">● Not-Aus aktiv</span>' if status["not_aus"]
             else '<span class="pill ok">● Läuft</span>',
             '<span class="pill warn">Auto-Modus: handelt ohne Rückfrage</span>' if status["modus"] == "auto"
             else '<span class="pill info">Jede Order braucht deine Freigabe</span>']
    if dry_run:
        pills.append('<span class="pill warn">Trockenlauf: keine echten Orders</span>')

    # Kennzahlen
    today_usd = eq - prev
    today_pct = (eq / prev - 1) * 100 if prev else 0
    loss_cap = prev * lim["max_daily_loss_pct"] / 100
    invested = sum(p["market_value"] for p in status["positionen"].values())
    n_pos = len(status["positionen"])
    used = sum(1 for p in status["vorschlaege_heute"] if p["status"] in ("ausgeführt", "trockenlauf"))
    kpis = [
        ('<span class="%s">%s</span>' % (cls(today_usd), usd(today_usd, sign=True)),
         "Heute (%s). Fällt das Depot an einem Tag um %s %% (%s), stoppt der Bot von selbst."
         % (pct(today_pct, dec=2), ("%g" % lim["max_daily_loss_pct"]).replace(".", ","), usd(-loss_cap))),
        (usd(cash), "Bargeld (%s des Depots). Mindestens %g %% bleiben immer unangelegt."
         % (pct(cash / eq * 100 if eq else 0, sign=False, dec=0), lim["min_cash_pct"])),
        (str(n_pos), "Aktien/ETFs im Depot, zusammen %s (%s)." % (
            usd(invested), pct(invested / eq * 100 if eq else 0, sign=False, dec=0))
         if n_pos else "Noch keine Aktien oder ETFs im Depot, alles liegt als Bargeld."),
        ("%d von %d" % (used, lim["max_orders_per_day"]), "Orders heute genutzt."),
    ]
    kpi_html = "".join('<div class="kpi"><div class="v">%s</div><div class="e">%s</div></div>' % k for k in kpis)

    # Positionen
    rows = []
    for s, p in sorted(status["positionen"].items(), key=lambda kv: -kv[1]["market_value"]):
        pl = p.get("unrealized_pl", 0)
        cost = p["market_value"] - pl
        plp = pl / cost * 100 if cost else 0
        share = p["market_value"] / eq * 100 if eq else 0
        rows.append('<tr><td><b>%s</b></td><td>%g</td><td>%s</td><td class="%s">%s (%s)</td>'
                    '<td><div class="bar" style="width:%.0f%%"></div><small>%s</small></td></tr>'
                    % (e(s), p["qty"], usd(p["market_value"]), cls(pl), usd(pl, sign=True), pct(plp),
                       min(100, share / max(lim["max_position_pct"], 1) * 100), pct(share, sign=False)))
    pos_html = ('<table><tr><th>Wert</th><th>Stück</th><th>Wert heute</th><th>Gewinn/Verlust seit Kauf</th>'
                '<th style="width:22%%">Anteil (Balken voll = Grenze %g %%)</th></tr>%s</table>'
                % (lim["max_position_pct"], "".join(rows))) if rows else \
        '<p class="muted">Keine Positionen. Der Bot hat noch nichts gekauft.</p>'

    props = "".join(proposal_card(p, lim["approval_minutes"]) for p in reversed(status["vorschlaege_heute"])) \
        or '<p class="muted">Heute keine Vorschläge. Die Analyse läuft werktags gegen 14:15 Uhr; ' \
           'kein Vorschlag heißt: kein Wert erfüllt die Kaufregeln.</p>'

    blocked = lim.get("blocked_symbols") or []
    rules = [
        "Höchstens <b>%s</b> pro Order und höchstens <b>%g %%</b> des Depots in einem Wert."
        % (usd(lim["max_order_usd"]), lim["max_position_pct"]),
        "Mindestens <b>%g %%</b> bleiben Bargeld." % lim["min_cash_pct"],
        "Fällt das Depot an einem Tag um <b>%g %%</b>, schaltet sich der Bot selbst ab (Not-Aus)."
        % lim["max_daily_loss_pct"],
        "Höchstens <b>%d Orders</b> am Tag. Ohne deine Antwort verfällt ein Vorschlag nach <b>%d Minuten</b>."
        % (lim["max_orders_per_day"], lim["approval_minutes"]),
        "Nur US-Aktien und ETFs, keine Optionen, kein Krypto, nur Spielgeld.",
    ]
    if blocked:
        rules.append("Gesperrt: %s." % e(", ".join(blocked)))
    rules_html = "".join("<li>%s</li>" % r for r in rules)

    log_rows = "".join('<tr><td style="white-space:nowrap">%s</td><td>%s</td></tr>'
                       % (berlin(r["ts"]).strftime("%d.%m. %H:%M"), e(log_text(r, proposal_lookup)))
                       for r in log) or '<tr><td>Noch keine Ereignisse.</td></tr>'

    chart_html = chart_block(series)
    if chart_error and not series:
        chart_html = '<p class="muted">Grafik gerade nicht verfügbar: %s</p>' % e(chart_error[:200])

    return """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Trading</title>
<style>%s</style></head><body><div class="wrap">%s
<input type="radio" name="view" id="vb" hidden checked><input type="radio" name="view" id="ve" hidden>
<div class="views"><label for="vb" class="lb">Bot (Spielgeld)</label><label for="ve" class="le">Mein echtes Depot</label></div>
<div class="view vb">
<div class="card"><div class="top"><div><div class="acct">%s</div>
<div class="big">%s</div><div class="sub">%s</div></div><div class="pills">%s</div></div></div>
<div class="card"><h3>Depot gegen S&amp;P 500</h3>%s
<div class="muted">Beide Linien starten bei 0 %%. Liegt die blaue Linie über der grauen, schlägt der Bot
einen einfachen S&amp;P-500-ETF. Mit der Maus über die Grafik fahren zeigt die Werte je Tag.</div></div>
<div class="card"><h3>Auf einen Blick</h3><div class="kpis">%s</div></div>
<div class="card"><h3>Was der Bot hält</h3>%s
<div class="muted" style="margin-top:6px">Verkauf wird vorgeschlagen, wenn ein Wert mehr als 8 %% im Minus ist
oder 3 %% unter seinen 50-Tage-Schnitt fällt.</div></div>
<div class="card"><h3>Vorschläge heute</h3>%s</div>
<div class="card"><h3>Sicherheitsregeln</h3><ul class="rules">%s</ul></div>
<div class="card"><details><summary>Protokoll (letzte Ereignisse, deutsche Zeit)</summary>
<table style="margin-top:8px">%s</table></details></div>
<form method="post" action="stop" onsubmit="return confirm('Not-Aus auslösen?')">
<div class="card stop"><div class="muted">Not-Aus storniert sofort alle offenen Orders und stoppt neue.
Wieder einschalten geht nur per Telegram mit deiner PIN.</div><button>Not-Aus</button></div></form>
</div><div class="view ve">%s</div>
</div></body></html>""" % (CSS, banner, acct, usd(eq, dec=2), sub, "".join(pills), chart_html, kpi_html,
                            pos_html, props, rules_html, log_rows, render_real(real, real_error))


BENCH_NAMES = {"VWCE.DE": "All-World-ETF"}


def render_real(d, err=None):
    """Echtes Depot (Trade Republic): nur Anzeige, Daten aus depot/status.json im privaten Repo."""
    if not d:
        why = ("Konnte die Daten nicht laden: %s" % e(err[:200])) if err else \
            "Noch keine Daten. Die tägliche Analyse schreibt sie werktags gegen 14:15 Uhr."
        return '<div class="card"><p class="muted">%s</p></div>' % why
    bench = BENCH_NAMES.get(d.get("vergleich"), e(d.get("vergleich", "")))
    head = ('<div class="card"><div class="acct">Dein echtes Depot bei <b>%s</b> · Bestand vom %s · '
            'Kurse vom %s, %s Uhr</div><div class="big">%s</div>'
            '<div class="sub">Seit Kauf <b class="%s">%s (%s)</b>. Heute <b class="%s">%s</b>.</div>'
            % (e(d.get("broker", "")), ddmm(d.get("bestand_stand", "")), ddmm(d["zeit"][:10]), hm(d["zeit"]),
               eur(d["wert_eur"], dec=2), cls(d["gv_eur"]), eur(d["gv_eur"], sign=True), pct(d["gv_pct"]),
               cls(d["heute_eur"]), eur(d["heute_eur"], sign=True)))
    if d.get("kommentar"):
        head += '<div class="note">%s</div>' % e(d["kommentar"])
    head += ('<div class="muted" style="margin-top:8px">Nur Anzeige: Der Bot handelt hier nichts, Orders gibst '
             'du selbst in der App ein. Die Hinweise folgen festen Regeln und sind keine Anlageberatung.</div></div>')

    series = []
    for row in d.get("verlauf") or []:
        try:
            series.append((row[0], float(row[1]), float(row[2])))
        except (ValueError, IndexError):
            pass
    chart = ('<div class="card"><h3>Depot gegen %s</h3>%s<div class="muted">Vergleich: Vanguard FTSE All-World (VWCE). Achtung: Sparplan-Einzahlungen '
             'erhöhen den Depotwert, ohne dass das Rendite ist. Der Vergleich ist erst aussagekräftig, '
             'wenn das berücksichtigt wird.</div></div>'
             % (bench, chart_block(series, prefix="e", bench_label=bench, money=eur)))

    rows = []
    for p in d.get("positionen", []):
        gv = p.get("gv_eur")
        gvtxt = '<span class="%s">%s (%s)</span>' % (cls(gv), eur(gv, sign=True), pct(p["gv_pct"])) \
            if gv is not None else "–"
        hints = "<br>".join(e(h).replace(" %", "&nbsp;%") for h in p.get("hinweise", [])) or "–"
        name = e(p["name"]) + (' <small class="muted">(Wert fest eingetragen)</small>' if p.get("manuell") else "")
        rows.append('<tr><td><b>%s</b><br><small class="muted">%s</small></td><td class="num">%s</td><td class="num">%s</td>'
                    '<td class="num">%s</td><td class="hint">%s</td></tr>'
                    % (name, e(p.get("art", "")), eur(p["wert_eur"]), gvtxt, pct(p["anteil_pct"], sign=False),
                       hints))
    table = ('<div class="card"><h3>Positionen</h3><table><tr><th>Wert</th><th>Wert heute</th>'
             '<th>Gewinn/Verlust seit Kauf</th><th>Anteil</th><th>Hinweise</th></tr>%s</table>'
             '<div class="muted" style="margin-top:6px">Hinweise: Abwärtstrend = Kurs mehr als 3 %% unter dem '
             'Durchschnitt der letzten 50 Tage. Klumpenrisiko = eine Einzelaktie über 20 %% des Depots. '
             'Die 8-%%-Grenze ist die Verkaufsregel des Spielgeld-Bots, für langfristige Anlagen '
             'ist sie nur ein Anhaltspunkt.</div></div>' % "".join(rows))
    if d.get("fehler"):
        table += '<div class="card muted">Keine Kurse für: %s</div>' % e("; ".join(d["fehler"]))
    return head + chart + table


class RealDepotCache:
    """Liest depot/status.json aus dem privaten Repo, höchstens alle 15 Minuten."""

    def __init__(self, gh):
        self.gh = gh
        self.lock = threading.Lock()
        self.at, self.data, self.error = 0.0, None, None

    def get(self):
        if self.gh is None:
            return None, "GitHub ist nicht eingerichtet"
        with self.lock:
            if time.time() - self.at > CHART_CACHE_SECONDS:
                try:
                    self.data, self.error = self.gh.read_json("depot/status.json"), None
                except Exception as ex:
                    self.error = str(ex)
                self.at = time.time()
            return self.data, self.error


def serve(engine, port=8099):
    charts = ChartCache(engine.broker)
    reals = RealDepotCache(engine.gh)

    class H(BaseHTTPRequestHandler):
        def _allowed(self):
            if self.client_address[0] != INGRESS_PEER:
                self.send_error(403)
                return False
            return True

        def do_GET(self):
            if not self._allowed():
                return
            try:
                st = engine.status()
                st["kopplungscode"] = engine.pairing_code
                chart, err = charts.get()
                real, rerr = reals.get()
                body = render(st, engine.state.recent_log(100), chart, err, engine.dry_run,
                              engine.state.proposal, real, rerr).encode()
            except Exception as ex:
                body = ("<p>Status nicht verfügbar: %s</p>" % html.escape(str(ex))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self._allowed():
                return
            if self.path.rstrip("/").endswith("stop"):
                engine.emergency_stop("Not-Aus im Dashboard")
            self.send_response(303)
            self.send_header("Location", "./")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("0.0.0.0", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
