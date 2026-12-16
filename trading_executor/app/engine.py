"""Kernlogik: Vorschläge abholen, prüfen, Freigabe einholen, ausführen, Not-Aus.

Netzwerk-Clients werden hineingereicht, damit alles mit Attrappen testbar ist.
"""

import datetime as dt
import secrets

from limits import effective_limits
from rules import Account, ProposalError, check_order, daily_loss_pct, parse_order
from state import now

HELP = (
    "Befehle:\n"
    "/status  Depot, Modus, heutige Vorschläge\n"
    "/stop  Not-Aus: offene Orders stornieren, nichts Neues\n"
    "/weiter PIN  Not-Aus aufheben\n"
    "/auto_an PIN  Auto-Modus einschalten\n"
    "/auto_aus  Auto-Modus ausschalten\n"
    "/pin_setzen PIN  PIN einmalig festlegen (6 bis 12 Ziffern)\n"
    "Nachrichten mit PIN lösche ich sofort wieder."
)


def today():
    return now().date().isoformat()


class Engine:
    def __init__(self, state, limits, broker, telegram, github, dry_run=False):
        self.state = state
        self.limits = limits
        self.broker = broker
        self.tg = telegram
        self.gh = github
        self.dry_run = dry_run
        stored = self.state.get("chat_id")
        if not self.tg.chat_id and stored:
            self.tg.chat_id = int(stored)
        if not self.tg.chat_id and not self.state.get("pairing_code"):
            self.state.set("pairing_code", "%06d" % secrets.randbelow(10 ** 6))

    @property
    def pairing_code(self):
        return None if self.tg.chat_id else self.state.get("pairing_code")

    # ------------------------------------------------------------ Daten
    def account(self):
        a = self.broker.account()
        return Account(equity=a["equity"], last_equity=a["last_equity"], cash=a["cash"],
                       positions=self.broker.positions())

    def _check(self, order, acct):
        lim = effective_limits(self.limits, self.state.auto_mode)
        asset = self.broker.asset(order.symbol)
        price = self.broker.last_price(order.symbol)
        return check_order(order, acct, lim, self.state.orders_placed_on(today()), price,
                           asset_class=asset["class"], tradable=asset["tradable"])

    # ------------------------------------------------------------ Not-Aus
    def emergency_stop(self, why):
        self.state.halt(why)
        try:
            self.broker.cancel_all()
        except Exception as e:  # Not-Aus bleibt aktiv, auch wenn Storno scheitert
            self.state.log("STORNO_FEHLER", fehler=str(e))
        self.tg.send("🛑 NOT-AUS: %s\nOffene Orders storniert, keine neuen Orders. "
                     "Aufheben mit /weiter PIN." % why)

    def safety_check(self):
        """Prüft das Tagesverlust-Limit. Gibt die Kontodaten zurück."""
        acct = self.account()
        loss = daily_loss_pct(acct)
        if not self.state.halted and loss >= self.limits.max_daily_loss_pct:
            self.emergency_stop("Tagesverlust %.2f %% erreicht Limit %.2f %%"
                                % (loss, self.limits.max_daily_loss_pct))
        return acct

    # ------------------------------------------------------------ Vorschläge
    def poll_proposals(self):
        if self.gh is None:
            return 0
        day = today()
        doc = self.gh.read_json("proposals/%s.json" % day)
        if not doc:
            return 0
        raw_orders = doc.get("orders", []) if isinstance(doc, dict) else []
        new = 0
        for raw in raw_orders[:50]:
            oid = str(raw.get("id", "")) if isinstance(raw, dict) else ""
            if oid and self.state.known(oid):
                continue
            new += 1
            try:
                order = parse_order(raw)
            except ProposalError as e:
                self.state.log("VORSCHLAG_UNGUELTIG", fehler=str(e), roh=str(raw)[:300])
                continue
            self._handle_new(order, day)
        return new

    def _handle_new(self, order, day):
        if self.state.halted:
            self.state.add_proposal(order, day, "blockiert", ["Not-Aus aktiv"])
            self.state.log("VORSCHLAG_BLOCKIERT", id=order.id)
            return
        chk = self._check(order, self.account())
        if not chk.ok:
            self.state.add_proposal(order, day, "abgelehnt_regeln", chk.reasons)
            self.state.log("REGEL_VERSTOSS", id=order.id, gruende=chk.reasons)
            self.tg.send("⛔ Vorschlag verworfen: %s %d %s @ %.2f\n- %s"
                         % (order.side.upper(), order.qty, order.symbol, order.limit_price,
                            "\n- ".join(chk.reasons)))
            return
        if self.state.auto_mode:
            self.state.add_proposal(order, day, "in_ausführung", [])
            self.state.log("AUTO_FREIGABE", id=order.id)
            self._execute(order.id)
            return
        self.state.add_proposal(order, day, "wartet", [])
        self.state.log("FREIGABE_ANGEFRAGT", id=order.id)
        self.tg.send(
            "📝 Order-Vorschlag\n%s %d %s, Limit %.2f USD (≈ %.0f USD)\nBegründung: %s\n"
            "Regeln geprüft ✓. Gültig %d Minuten."
            % (order.side.upper(), order.qty, order.symbol, order.limit_price, order.notional,
               order.reason or "-", self.limits.approval_minutes),
            buttons=[("✅ Freigeben", "a:" + order.id), ("❌ Ablehnen", "r:" + order.id)])

    def expire_old(self):
        limit = dt.timedelta(minutes=self.limits.approval_minutes)
        for p in self.state.proposals_on(today()):
            if p["status"] == "wartet" and now() - dt.datetime.fromisoformat(p["created"]) > limit:
                if self.state.set_status(p["id"], "verfallen", only_from="wartet"):
                    self.state.log("VERFALLEN", id=p["id"])

    # ------------------------------------------------------------ Ausführen
    def _execute(self, oid):
        """Erwartet Status in_ausführung. Prüft die Regeln mit frischen Daten erneut."""
        p = self.state.proposal(oid)
        order = parse_order(p["order"])
        if self.state.halted:
            self.state.set_status(oid, "blockiert")
            return "Not-Aus aktiv, nicht ausgeführt."
        chk = self._check(order, self.account())
        if not chk.ok:
            self.state.set_status(oid, "abgelehnt_regeln")
            self.state.log("REGEL_VERSTOSS_BEI_AUSFUEHRUNG", id=oid, gruende=chk.reasons)
            msg = "⛔ %s nicht ausgeführt:\n- %s" % (order.symbol, "\n- ".join(chk.reasons))
            self.tg.send(msg)
            return msg
        if self.dry_run:
            self.state.set_status(oid, "trockenlauf")
            self.state.log("TROCKENLAUF", id=oid, order=p["order"])
            msg = "🧪 Trockenlauf: %s %d %s @ %.2f wäre jetzt gesendet worden." % (
                order.side.upper(), order.qty, order.symbol, order.limit_price)
            self.tg.send(msg)
            return msg
        try:
            res = self.broker.place_limit_order(order)
        except Exception as e:
            self.state.set_status(oid, "fehler")
            self.state.log("ORDER_FEHLER", id=oid, fehler=str(e))
            self.tg.send("⚠️ Order %s fehlgeschlagen: %s" % (order.symbol, str(e)[:200]))
            return "Fehler"
        self.state.set_status(oid, "ausgeführt", broker_id=res.get("id"))
        self.state.log("ORDER_GESENDET", id=oid, broker_id=res.get("id"), order=p["order"])
        msg = "✅ Order gesendet (Paper): %s %d %s @ %.2f" % (
            order.side.upper(), order.qty, order.symbol, order.limit_price)
        self.tg.send(msg)
        return msg

    # ------------------------------------------------------------ Telegram
    def handle_update(self, upd):
        cb = upd.get("callback_query")
        if cb:
            return self._handle_callback(cb)
        msg = upd.get("message")
        if msg:
            return self._handle_message(msg)

    def _authorized(self, sender_id, chat_id):
        return bool(self.tg.chat_id) and sender_id == self.tg.chat_id and chat_id == self.tg.chat_id

    def _handle_callback(self, cb):
        sender = cb.get("from", {}).get("id")
        chat = cb.get("message", {}).get("chat", {}).get("id")
        if not self._authorized(sender, chat):
            self.state.log("FREMDER_ZUGRIFF", von=sender)
            return
        data = str(cb.get("data", ""))
        action, _, oid = data.partition(":")
        p = self.state.proposal(oid)
        if not p or action not in ("a", "r"):
            self.tg.answer_callback(cb["id"], "Unbekannter Vorschlag")
            return
        mid = cb.get("message", {}).get("message_id")
        if action == "r":
            if self.state.set_status(oid, "abgelehnt", only_from="wartet"):
                self.state.log("ABGELEHNT", id=oid)
                self.tg.answer_callback(cb["id"], "Abgelehnt")
                self.tg.edit(mid, "❌ Abgelehnt: %s" % p["order"]["symbol"])
            else:
                self.tg.answer_callback(cb["id"], "Nicht mehr offen (%s)" % p["status"])
            return
        self.expire_old()
        if not self.state.set_status(oid, "in_ausführung", only_from="wartet"):
            p = self.state.proposal(oid)
            self.tg.answer_callback(cb["id"], "Nicht mehr offen (%s)" % p["status"])
            return
        self.state.log("FREIGEGEBEN", id=oid)
        self.tg.answer_callback(cb["id"], "Freigegeben, prüfe und sende …")
        self.tg.edit(mid, "✅ Freigegeben: %s" % p["order"]["symbol"])
        return self._execute(oid)

    def _pair(self, msg, sender, chat):
        """Koppelt den ersten Chat, der /start mit dem Kopplungscode schickt.
        Den Code zeigen nur Add-on-Log und Dashboard. Danach ist die Kopplung fest."""
        text = str(msg.get("text", "")).strip().split()
        code = self.state.get("pairing_code")
        if (len(text) == 2 and text[0].split("@")[0] == "/start" and code
                and secrets.compare_digest(text[1], code) and sender == chat):
            self.state.set("chat_id", int(chat))
            self.state.set("pairing_code", None)
            self.tg.chat_id = int(chat)
            self.state.log("TELEGRAM_GEKOPPELT", chat_id=int(chat))
            self.tg.send("✅ Gekoppelt. Nur dieser Chat kann ab jetzt Orders freigeben.\n"
                         "Lege jetzt deine PIN fest: /pin_setzen 6 bis 12 Ziffern\n\n" + HELP)
        else:
            self.state.log("KOPPLUNG_FEHLGESCHLAGEN", von=sender)

    def _handle_message(self, msg):
        sender = msg.get("from", {}).get("id")
        chat = msg.get("chat", {}).get("id")
        if not self.tg.chat_id:
            return self._pair(msg, sender, chat)
        if not self._authorized(sender, chat):
            self.state.log("FREMDER_ZUGRIFF", von=sender)
            return
        text = str(msg.get("text", "")).strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if arg:  # Nachrichten mit PIN nicht im Chatverlauf stehen lassen
            self.tg.delete(msg.get("message_id"))

        if cmd == "/stop":
            self.emergency_stop("von Hand ausgelöst")
        elif cmd == "/auto_aus":
            self.state.set_auto(False)
            self.tg.send("Auto-Modus aus. Jede Order braucht wieder deine Freigabe.")
        elif cmd == "/pin_setzen":
            if self.state.pin_is_set():
                self.tg.send("PIN ist schon gesetzt. Ändern nur durch Löschen der Datenbank am NUC.")
            else:
                try:
                    self.state.set_pin(arg)
                    self.tg.send("PIN gespeichert.")
                except ValueError as e:
                    self.tg.send(str(e))
        elif cmd in ("/weiter", "/auto_an"):
            if not self.state.check_pin(arg):
                self.tg.send("PIN falsch oder gesperrt.")
                return
            if cmd == "/weiter":
                self.state.resume()
                self.tg.send("Not-Aus aufgehoben. Auto-Modus bleibt aus.")
            else:
                if self.state.halted:
                    self.tg.send("Erst Not-Aus aufheben.")
                else:
                    self.state.set_auto(True)
                    self.tg.send("🤖 Auto-Modus an. Orders innerhalb der Auto-Grenzen laufen ohne Freigabe. "
                                 "Ausschalten mit /auto_aus.")
        elif cmd == "/status":
            self.tg.send(self.status_text())
        else:
            self.tg.send(HELP)

    # ------------------------------------------------------------ Status
    def status(self):
        acct = self.account()
        return {
            "zeit": now().isoformat(), "modus": "auto" if self.state.auto_mode else "freigabe",
            "not_aus": self.state.halted, "konto": "paper",
            "depotwert": acct.equity, "vortag": acct.last_equity, "bargeld": acct.cash,
            "tagesverlust_pct": round(daily_loss_pct(acct), 3),
            "positionen": acct.positions,
            "vorschlaege_heute": self.state.proposals_on(today()),
            "grenzen": {k: (sorted(v) if isinstance(v, frozenset) else v)
                        for k, v in self.limits.__dict__.items()},
        }

    def status_text(self):
        s = self.status()
        lines = ["Depot (Paper): %.2f USD, Bargeld %.2f USD, heute %+.2f %%"
                 % (s["depotwert"], s["bargeld"], -s["tagesverlust_pct"]),
                 "Modus: %s%s" % (s["modus"], ", NOT-AUS AKTIV" if s["not_aus"] else "")]
        for p in s["vorschlaege_heute"]:
            o = p["order"]
            lines.append("- %s %s %s: %s" % (o["side"], o["qty"], o["symbol"], p["status"]))
        return "\n".join(lines)

    def publish_status(self):
        if self.gh is None:
            return
        self.gh.write_json("status/latest.json", self.status(), "Status-Update vom NUC")
