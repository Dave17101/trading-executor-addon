"""Dashboard für die Home-Assistant-Seitenleiste (Ingress).

Nur lesend. Einzige Aktion: Not-Aus. Riskante Aktionen gibt es hier bewusst nicht.
Lauscht nur auf Port 8099, den Home Assistant per Ingress freigibt.
"""

import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

INGRESS_PEER = "172.30.32.2"  # Home-Assistant-Supervisor (Ingress-Proxy)

STATUS_DE = {"wartet": "wartet auf Freigabe", "ausgeführt": "ausgeführt", "abgelehnt": "abgelehnt",
             "abgelehnt_regeln": "Regelverstoß", "verfallen": "verfallen", "blockiert": "Not-Aus",
             "trockenlauf": "Trockenlauf", "fehler": "Fehler", "in_ausführung": "wird gesendet"}


def render(status, log):
    e = html.escape
    pos_rows = "".join(
        "<tr><td>%s</td><td>%g</td><td>%.2f</td><td>%.2f</td></tr>"
        % (e(s), p["qty"], p["market_value"], p.get("unrealized_pl", 0))
        for s, p in sorted(status["positionen"].items())) or "<tr><td colspan=4>keine</td></tr>"
    prop_rows = "".join(
        "<tr><td>%s</td><td>%s %s %s @ %.2f</td><td>%s</td><td>%s</td></tr>"
        % (e(p["created"][11:16]), e(p["order"]["side"]), p["order"]["qty"], e(p["order"]["symbol"]),
           p["order"]["limit_price"], e(STATUS_DE.get(p["status"], p["status"])),
           e("; ".join(p["reasons"])))
        for p in status["vorschlaege_heute"]) or "<tr><td colspan=4>keine</td></tr>"
    log_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td><code>%s</code></td></tr>"
        % (e(r["ts"][:19].replace("T", " ")), e(r["kind"]), e(json.dumps(r["data"], ensure_ascii=False)[:200]))
        for r in log)
    lim_rows = "".join("<tr><td>%s</td><td>%s</td></tr>" % (e(k), e(str(v)))
                       for k, v in status["grenzen"].items())
    pair = status.get("kopplungscode")
    pair_html = ('<div class="halt" style="background:#ffe9b3">Telegram noch nicht gekoppelt. Schick deinem Bot: '
                 '<code>/start %s</code></div>' % e(pair)) if pair else ""
    banner = pair_html + ('<div class="halt">NOT-AUS AKTIV. Aufheben nur per Telegram mit /weiter PIN.</div>'
              if status["not_aus"] else "")
    return """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Trading</title>
<style>body{font-family:system-ui,sans-serif;margin:16px;color:#222}table{border-collapse:collapse;margin:8px 0 20px}
td,th{border-bottom:1px solid #ddd;padding:4px 8px;text-align:left;font-size:14px}.halt{background:#fdd;padding:10px;
font-weight:bold;margin-bottom:12px}.kpi{display:flex;gap:24px;flex-wrap:wrap}.kpi div{font-size:20px}
button{background:#c00;color:#fff;border:0;padding:10px 16px;font-size:16px;border-radius:6px}</style></head><body>
%s<h2>Trading-Bot (Paper)</h2>
<div class="kpi"><div>Depot: <b>%.2f USD</b></div><div>Bargeld: %.2f USD</div><div>Heute: %+.2f %%</div>
<div>Modus: <b>%s</b></div></div>
<form method="post" action="stop" onsubmit="return confirm('Not-Aus auslösen?')"><p><button>Not-Aus</button></p></form>
<h3>Positionen</h3><table><tr><th>Ticker</th><th>Stück</th><th>Wert USD</th><th>G/V USD</th></tr>%s</table>
<h3>Vorschläge heute</h3><table><tr><th>Zeit (UTC)</th><th>Order</th><th>Status</th><th>Gründe</th></tr>%s</table>
<h3>Aktive Grenzen</h3><table>%s</table>
<h3>Log</h3><table><tr><th>Zeit (UTC)</th><th>Ereignis</th><th>Details</th></tr>%s</table>
</body></html>""" % (banner, status["depotwert"], status["bargeld"], -status["tagesverlust_pct"],
                     e(status["modus"]), pos_rows, prop_rows, lim_rows, log_rows)


def serve(engine, port=8099):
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
                body = render(st, engine.state.recent_log(100)).encode()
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
