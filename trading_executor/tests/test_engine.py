import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app") if os.path.isdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")) else os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from engine import Engine, today  # noqa: E402
from limits import ConfigError, Limits, limits_from_options, effective_limits  # noqa: E402
from rules import Account, ProposalError, check_order, parse_order  # noqa: E402
from state import State  # noqa: E402

CHAT = 4242


class FakeBroker:
    def __init__(self, equity=10000.0, last_equity=10000.0, cash=10000.0, price=100.0):
        self.acct = {"equity": equity, "last_equity": last_equity, "cash": cash}
        self.pos = {}
        self.price = price
        self.placed = []
        self.cancelled = 0
        self.asset_class = "us_equity"

    def account(self):
        return dict(self.acct)

    def positions(self):
        return dict(self.pos)

    def asset(self, s):
        return {"class": self.asset_class, "tradable": True}

    def last_price(self, s):
        return self.price

    def place_limit_order(self, o):
        self.placed.append(o)
        return {"id": "brk-%d" % len(self.placed)}

    def cancel_all(self):
        self.cancelled += 1


class FakeTG:
    chat_id = CHAT

    def __init__(self):
        self.sent = []
        self.deleted = []

    def send(self, text, buttons=None):
        self.sent.append((text, buttons))

    def answer_callback(self, i, t):
        pass

    def edit(self, m, t):
        pass

    def delete(self, m):
        self.deleted.append(m)


class FakeGH:
    def __init__(self, orders=None):
        self.orders = orders or []
        self.written = {}

    def read_json(self, path):
        return {"orders": self.orders} if path == "proposals/%s.json" % today() else None

    def write_json(self, path, data, msg):
        self.written[path] = data


def order(oid="o1", sym="AAPL", side="buy", qty=5, price=100.0):
    return {"id": oid, "symbol": sym, "side": side, "qty": qty, "limit_price": price, "reason": "Test"}


def cb(oid, action="a", sender=CHAT):
    return {"callback_query": {"id": "c", "data": "%s:%s" % (action, oid), "from": {"id": sender},
                               "message": {"message_id": 1, "chat": {"id": CHAT}}}}


def msg(text, sender=CHAT):
    return {"message": {"message_id": 9, "text": text, "from": {"id": sender}, "chat": {"id": CHAT}}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.state = State(os.path.join(self.tmp, "t.db"))
        self.broker = FakeBroker()
        self.tg = FakeTG()
        self.gh = FakeGH()
        self.eng = Engine(self.state, Limits(), self.broker, self.tg, self.gh)


class TestLimits(unittest.TestCase):
    def test_defaults_ok(self):
        lim = limits_from_options({})
        self.assertEqual(lim.max_order_usd, 1000.0)

    def test_absolute_caps_cannot_be_exceeded(self):
        for key, val in [("max_order_usd", 2500), ("max_position_pct", 25), ("min_cash_pct", 5),
                         ("max_orders_per_day", 11), ("max_daily_loss_pct", 6), ("approval_minutes", 500)]:
            with self.assertRaises(ConfigError, msg=key):
                limits_from_options({key: val})

    def test_rejects_garbage(self):
        for bad in ["abc", None, True, float("nan")]:
            with self.assertRaises(ConfigError):
                limits_from_options({"max_order_usd": bad})

    def test_auto_limits_tighter(self):
        lim = effective_limits(Limits(max_order_usd=2000, max_orders_per_day=10), auto_mode=True)
        self.assertEqual(lim.max_order_usd, 500.0)
        self.assertEqual(lim.max_orders_per_day, 3)


class TestRules(unittest.TestCase):
    acct = Account(equity=10000, last_equity=10000, cash=10000, positions={})

    def chk(self, o, acct=None, lim=None, n=0, price=100.0, **kw):
        return check_order(parse_order(o), acct or self.acct, lim or Limits(), n, price, **kw)

    def test_ok(self):
        self.assertTrue(self.chk(order()).ok)

    def test_parse_rejects(self):
        for bad in [order(sym="aapl1234"), order(side="short"), order(qty=1.5), order(qty=0),
                    order(price=-1), order(oid="bad id!"), "x"]:
            with self.assertRaises(ProposalError):
                parse_order(bad)

    def test_order_too_big(self):
        self.assertFalse(self.chk(order(qty=11)).ok)  # 1100 > 1000

    def test_position_cap(self):
        acct = Account(10000, 10000, 10000, {"AAPL": {"qty": 9, "market_value": 900}})
        self.assertFalse(self.chk(order(qty=2), acct=acct).ok)  # 1100 = 11 % > 10 %

    def test_cash_reserve(self):
        acct = Account(10000, 10000, 2400, {})
        self.assertFalse(self.chk(order(qty=5), acct=acct).ok)  # Bargeld fiele auf 19 %

    def test_daily_loss(self):
        acct = Account(9790, 10000, 9790, {})
        self.assertFalse(self.chk(order(), acct=acct).ok)

    def test_orders_per_day(self):
        self.assertFalse(self.chk(order(), n=5).ok)

    def test_no_short(self):
        self.assertFalse(self.chk(order(side="sell", qty=1)).ok)

    def test_no_crypto_or_options(self):
        self.assertFalse(self.chk(order(), asset_class="crypto").ok)

    def test_blocked_symbol(self):
        self.assertFalse(self.chk(order(), lim=Limits(blocked_symbols=frozenset({"AAPL"}))).ok)

    def test_price_far_from_market(self):
        self.assertFalse(self.chk(order(price=110)).ok)


class TestFlow(Base):
    def test_needs_approval_then_executes_once(self):
        self.gh.orders = [order()]
        self.eng.poll_proposals()
        self.assertEqual(self.state.proposal("o1")["status"], "wartet")
        self.assertEqual(self.broker.placed, [])
        self.eng.handle_update(cb("o1"))
        self.eng.handle_update(cb("o1"))  # Doppelklick
        self.assertEqual(len(self.broker.placed), 1)
        self.assertEqual(self.state.proposal("o1")["status"], "ausgeführt")

    def test_foreign_user_cannot_approve(self):
        self.gh.orders = [order()]
        self.eng.poll_proposals()
        self.eng.handle_update(cb("o1", sender=999))
        self.assertEqual(self.broker.placed, [])

    def test_reject(self):
        self.gh.orders = [order()]
        self.eng.poll_proposals()
        self.eng.handle_update(cb("o1", action="r"))
        self.eng.handle_update(cb("o1"))
        self.assertEqual(self.broker.placed, [])
        self.assertEqual(self.state.proposal("o1")["status"], "abgelehnt")

    def test_rule_violation_never_reaches_approval(self):
        self.gh.orders = [order(qty=50)]
        self.eng.poll_proposals()
        self.assertEqual(self.state.proposal("o1")["status"], "abgelehnt_regeln")
        self.eng.handle_update(cb("o1"))
        self.assertEqual(self.broker.placed, [])

    def test_rules_rechecked_at_execution(self):
        self.gh.orders = [order()]
        self.eng.poll_proposals()
        self.broker.price = 120.0  # Kurs ist weggelaufen
        self.eng.handle_update(cb("o1"))
        self.assertEqual(self.broker.placed, [])

    def test_proposal_processed_once(self):
        self.gh.orders = [order()]
        self.eng.poll_proposals()
        self.eng.poll_proposals()
        self.assertEqual(len([t for t, b in self.tg.sent if b]), 1)

    def test_dry_run_sends_nothing(self):
        self.eng.dry_run = True
        self.gh.orders = [order()]
        self.eng.poll_proposals()
        self.eng.handle_update(cb("o1"))
        self.assertEqual(self.broker.placed, [])
        self.assertEqual(self.state.proposal("o1")["status"], "trockenlauf")


class TestEmergency(Base):
    def test_daily_loss_triggers_stop(self):
        self.broker.acct["equity"] = 9750.0
        self.eng.safety_check()
        self.assertTrue(self.state.halted)
        self.assertEqual(self.broker.cancelled, 1)

    def test_halt_blocks_new_and_pending(self):
        self.gh.orders = [order()]
        self.eng.poll_proposals()
        self.eng.handle_update(msg("/stop"))
        self.eng.handle_update(cb("o1"))
        self.assertEqual(self.broker.placed, [])

    def test_resume_needs_pin(self):
        self.eng.handle_update(msg("/pin_setzen 123456"))
        self.eng.handle_update(msg("/stop"))
        self.eng.handle_update(msg("/weiter 000000"))
        self.assertTrue(self.state.halted)
        self.eng.handle_update(msg("/weiter 123456"))
        self.assertFalse(self.state.halted)

    def test_pin_messages_deleted(self):
        self.eng.handle_update(msg("/pin_setzen 123456"))
        self.assertEqual(self.tg.deleted, [9])

    def test_three_wrong_pins_lock(self):
        self.eng.handle_update(msg("/pin_setzen 123456"))
        for _ in range(3):
            self.eng.handle_update(msg("/auto_an 111111"))
        self.eng.handle_update(msg("/auto_an 123456"))
        self.assertFalse(self.state.auto_mode)
        self.assertTrue(self.state.halted)

    def test_pin_cannot_be_overwritten(self):
        self.eng.handle_update(msg("/pin_setzen 123456"))
        self.eng.handle_update(msg("/pin_setzen 654321"))
        self.assertTrue(self.state.check_pin("123456"))

    def test_foreign_user_cannot_command(self):
        self.eng.handle_update(msg("/pin_setzen 123456", sender=999))
        self.assertFalse(self.state.pin_is_set())


class TestNoGitHub(Base):
    def test_runs_without_github(self):
        self.eng.gh = None
        self.assertEqual(self.eng.poll_proposals(), 0)
        self.eng.publish_status()


class TestPairing(unittest.TestCase):
    def setUp(self):
        self.state = State(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.tg = FakeTG()
        self.tg.chat_id = 0
        self.eng = Engine(self.state, Limits(), FakeBroker(), self.tg, FakeGH())

    def test_code_generated_and_wrong_code_rejected(self):
        code = self.eng.pairing_code
        self.assertRegex(code, r"^\d{6}$")
        self.eng.handle_update(msg("/start 000000" if code != "000000" else "/start 111111", sender=CHAT))
        self.assertEqual(self.tg.chat_id, 0)

    def test_pairing_then_locked(self):
        code = self.eng.pairing_code
        self.eng.handle_update(msg("/start " + code, sender=CHAT))
        self.assertEqual(self.tg.chat_id, CHAT)
        self.assertIsNone(self.eng.pairing_code)
        # Ein Fremder kann danach weder koppeln noch Befehle geben
        self.eng.handle_update(msg("/start " + code, sender=999))
        self.eng.handle_update(msg("/pin_setzen 123456", sender=999))
        self.assertEqual(self.tg.chat_id, CHAT)
        self.assertFalse(self.state.pin_is_set())

    def test_pairing_survives_restart(self):
        self.eng.handle_update(msg("/start " + self.eng.pairing_code, sender=CHAT))
        tg2 = FakeTG()
        tg2.chat_id = 0
        Engine(self.state, Limits(), FakeBroker(), tg2, FakeGH())
        self.assertEqual(tg2.chat_id, CHAT)

    def test_unpaired_cannot_approve(self):
        self.eng.handle_update(cb("o1", sender=0))
        self.assertEqual(self.eng.broker.placed, [])


class TestAuto(Base):
    def setUp(self):
        super().setUp()
        self.eng.handle_update(msg("/pin_setzen 123456"))

    def test_auto_needs_pin(self):
        self.eng.handle_update(msg("/auto_an"))
        self.assertFalse(self.state.auto_mode)

    def test_auto_executes_within_auto_limits(self):
        self.eng.handle_update(msg("/auto_an 123456"))
        self.gh.orders = [order(oid="s", qty=4), order(oid="b", qty=8)]  # 400 ok, 800 > 500
        self.eng.poll_proposals()
        self.assertEqual([o.id for o in self.broker.placed], ["s"])
        self.assertEqual(self.state.proposal("b")["status"], "abgelehnt_regeln")

    def test_stop_turns_auto_off(self):
        self.eng.handle_update(msg("/auto_an 123456"))
        self.eng.handle_update(msg("/stop"))
        self.eng.handle_update(msg("/weiter 123456"))
        self.assertFalse(self.state.auto_mode)


class TestSecrets(unittest.TestCase):
    def test_telegram_token_redacted(self):
        from clients import redact
        url = "https://api.telegram.org/bot123456789:AAHsecretSECRETsecret_-x/getUpdates?offset=1"
        out = redact(url)
        self.assertNotIn("AAHsecret", out)
        self.assertEqual(out, "https://api.telegram.org/bot***/getUpdates")

    def test_other_urls_unchanged(self):
        from clients import redact
        self.assertEqual(redact("https://paper-api.alpaca.markets/v2/account"),
                         "https://paper-api.alpaca.markets/v2/account")


class TestDashboard(unittest.TestCase):
    STATUS = {"zeit": "2026-12-16T14:42:00+00:00", "modus": "freigabe", "not_aus": False,
              "depotwert": 10100.0, "vortag": 10050.0, "bargeld": 9000.0, "tagesverlust_pct": -0.5,
              "positionen": {"MSFT": {"qty": 2, "market_value": 1100.0, "unrealized_pl": 50.0}},
              "vorschlaege_heute": [], "grenzen": Limits().__dict__ | {"blocked_symbols": []}}

    def test_berlin_time(self):
        from dashboard import hm
        self.assertEqual(hm("2026-12-16T14:42:00+00:00"), "15:42")   # Winterzeit
        self.assertEqual(hm("2026-07-01T14:42:00+00:00"), "16:42")   # Sommerzeit

    def test_align_fills_missing_benchmark_days(self):
        from dashboard import align
        out = align([("2026-12-01", 100.0), ("2026-12-02", 101.0)], [("2026-12-01", 50.0)])
        self.assertEqual(out[1], ("2026-12-02", 101.0, 50.0))

    def test_render_with_and_without_chart(self):
        from dashboard import align, render
        hist = [("2026-12-0%d" % d, 10000.0 + d * 20) for d in range(1, 8)]
        spy = [(d, 600.0 + i) for i, (d, _) in enumerate(hist)]
        page = render(dict(self.STATUS), [], {"konto": "AXGW", "hist": hist, "series": align(hist, spy)},
                      None, True)
        self.assertIn("…AXGW", page)
        self.assertIn("<svg", page)
        self.assertIn("Trockenlauf", page)
        page = render(dict(self.STATUS, not_aus=True), [], {}, "Netzfehler", False)
        self.assertIn("NOT-AUS AKTIV", page)
        self.assertIn("nicht verfügbar", page)

    def test_real_depot_view(self):
        from dashboard import render_real
        real = {"zeit": "2026-12-16T19:00:00+00:00", "broker": "Trade Republic", "bestand_stand": "2026-12-16",
                "vergleich": "VWCE.DE", "wert_eur": 1000.0, "gv_eur": -50.0, "gv_pct": -4.8, "heute_eur": 3.0,
                "positionen": [{"name": "Test AG", "art": "Aktie", "wert_eur": 1000.0, "gv_eur": -50.0,
                                "gv_pct": -4.8, "anteil_pct": 100.0, "hinweise": ["Klumpenrisiko"]}],
                "verlauf": [["2026-12-15", "990", "160"], ["2026-12-16", "1000", "161"]], "kommentar": "<b>x</b>"}
        page = render_real(real)
        self.assertIn("Test AG", page)
        self.assertIn("1.000,00 €", page)
        self.assertIn("&lt;b&gt;x", page)          # Kommentar wird escaped
        self.assertIn("Noch keine Daten", render_real(None))


if __name__ == "__main__":
    unittest.main()
