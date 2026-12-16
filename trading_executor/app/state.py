"""Zustand und Order-Log in SQLite unter /data (bleibt über Neustarts erhalten).

Hier liegen: Not-Aus, Auto-Modus, PIN (nur als Hash), alle Vorschläge und das
Log jeder Prüfung, Freigabe und Order.
"""

import datetime as dt
import hashlib
import hmac
import json
import os
import sqlite3
import threading

PIN_MAX_FAILS = 3


def now():
    return dt.datetime.now(dt.timezone.utc)


class State:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS proposals (
                id TEXT PRIMARY KEY, day TEXT, status TEXT, order_json TEXT,
                reasons TEXT, created TEXT, decided TEXT, broker_id TEXT);
            CREATE TABLE IF NOT EXISTS log (
                ts TEXT, kind TEXT, data TEXT);
        """)
        self.db.commit()

    # ------------------------------------------------------------ kv
    def get(self, k, default=None):
        with self.lock:
            row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, k, v):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v)))
            self.db.commit()

    # ------------------------------------------------------------ log
    def log(self, kind, **data):
        with self.lock:
            self.db.execute("INSERT INTO log VALUES (?,?,?)",
                            (now().isoformat(), kind, json.dumps(data, ensure_ascii=False)))
            self.db.commit()

    def recent_log(self, limit=100):
        with self.lock:
            rows = self.db.execute("SELECT ts, kind, data FROM log ORDER BY rowid DESC LIMIT ?",
                                   (limit,)).fetchall()
        return [{"ts": t, "kind": k, "data": json.loads(d)} for t, k, d in rows]

    # ------------------------------------------------------------ Schalter
    @property
    def halted(self):
        return bool(self.get("halted", False))

    def halt(self, why):
        self.set("halted", True)
        self.set("auto_mode", False)   # nach Not-Aus immer zurück auf Freigabe-Pflicht
        self.log("NOT_AUS", grund=why)

    def resume(self):
        self.set("halted", False)
        self.log("NOT_AUS_AUFGEHOBEN")

    @property
    def auto_mode(self):
        return bool(self.get("auto_mode", False)) and not self.halted

    def set_auto(self, on):
        self.set("auto_mode", bool(on))
        self.log("AUTO_MODUS", an=bool(on))

    # ------------------------------------------------------------ PIN
    def pin_is_set(self):
        return self.get("pin_hash") is not None

    def set_pin(self, pin):
        if not (pin.isdigit() and 6 <= len(pin) <= 12):
            raise ValueError("PIN muss 6 bis 12 Ziffern haben")
        salt = os.urandom(16).hex()
        self.set("pin_salt", salt)
        self.set("pin_hash", self._hash(pin, salt))
        self.set("pin_fails", 0)
        self.log("PIN_GESETZT")

    @staticmethod
    def _hash(pin, salt):
        return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()

    def check_pin(self, pin):
        """True bei richtiger PIN. Nach 3 Fehlversuchen: Not-Aus und Sperre."""
        if not self.pin_is_set() or self.get("pin_locked", False):
            return False
        ok = hmac.compare_digest(self._hash(pin, self.get("pin_salt")), self.get("pin_hash"))
        if ok:
            self.set("pin_fails", 0)
            return True
        fails = int(self.get("pin_fails", 0)) + 1
        self.set("pin_fails", fails)
        self.log("PIN_FALSCH", versuche=fails)
        if fails >= PIN_MAX_FAILS:
            self.set("pin_locked", True)
            self.halt("3 falsche PIN-Eingaben")
        return False

    # ------------------------------------------------------------ Vorschläge
    def add_proposal(self, order, day, status, reasons):
        with self.lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO proposals (id, day, status, order_json, reasons, created) "
                "VALUES (?,?,?,?,?,?)",
                (order.id, day, status, json.dumps(order.__dict__), json.dumps(reasons), now().isoformat()))
            self.db.commit()
            return cur.rowcount == 1

    def known(self, oid):
        with self.lock:
            return self.db.execute("SELECT 1 FROM proposals WHERE id=?", (oid,)).fetchone() is not None

    def proposal(self, oid):
        with self.lock:
            row = self.db.execute("SELECT id, day, status, order_json, reasons, created, broker_id "
                                  "FROM proposals WHERE id=?", (oid,)).fetchone()
        if not row:
            return None
        return {"id": row[0], "day": row[1], "status": row[2], "order": json.loads(row[3]),
                "reasons": json.loads(row[4] or "[]"), "created": row[5], "broker_id": row[6]}

    def set_status(self, oid, status, broker_id=None, only_from=None):
        """Setzt den Status. Mit only_from nur, wenn der alte Status passt
        (verhindert doppelte Ausführung bei doppeltem Klick)."""
        with self.lock:
            if only_from:
                cur = self.db.execute(
                    "UPDATE proposals SET status=?, decided=?, broker_id=COALESCE(?, broker_id) "
                    "WHERE id=? AND status=?", (status, now().isoformat(), broker_id, oid, only_from))
            else:
                cur = self.db.execute(
                    "UPDATE proposals SET status=?, decided=?, broker_id=COALESCE(?, broker_id) WHERE id=?",
                    (status, now().isoformat(), broker_id, oid))
            self.db.commit()
            return cur.rowcount == 1

    def orders_placed_on(self, day):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM proposals WHERE day=? AND status='ausgeführt'",
                                   (day,)).fetchone()[0]

    def proposals_on(self, day):
        with self.lock:
            rows = self.db.execute("SELECT id FROM proposals WHERE day=? ORDER BY created", (day,)).fetchall()
        return [self.proposal(r[0]) for r in rows]
