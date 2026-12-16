"""Einstiegspunkt des Add-ons."""

import json
import logging
import sys
import threading
import time

from clients import Alpaca, GitHub, Telegram
from dashboard import serve
from engine import Engine
from limits import ConfigError, limits_from_options
from state import State

OPTIONS = "/data/options.json"
DB = "/data/trading.db"
POLL_SECONDS = 60
STATUS_EVERY = 15 * 60

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("trading")


def load():
    with open(OPTIONS) as fh:
        opts = json.load(fh)
    limits = limits_from_options(opts)
    broker = Alpaca(opts.get("alpaca_key_id", ""), opts.get("alpaca_secret", ""))
    tg = Telegram(opts.get("telegram_token", ""), opts.get("telegram_chat_id", 0))
    gh = None
    if opts.get("github_token"):
        gh = GitHub(opts["github_token"], opts.get("github_repo", ""))
    else:
        log.warning("Kein GitHub-Token: Vorschläge werden nicht abgeholt, Status nicht geschrieben.")
    return Engine(State(DB), limits, broker, tg, gh, dry_run=bool(opts.get("dry_run", True)))


def telegram_loop(eng):
    while True:
        try:
            for upd in eng.tg.updates():
                try:
                    eng.handle_update(upd)
                except Exception:
                    log.exception("Fehler bei Telegram-Nachricht")
        except Exception as e:
            log.warning("Telegram nicht erreichbar: %s", e)
            time.sleep(15)


def main():
    try:
        eng = load()
    except (ConfigError, ValueError, OSError) as e:
        log.error("Konfiguration ungültig, Start abgebrochen: %s", e)
        sys.exit(1)

    acct = eng.broker.account()  # prüft den Schlüssel gegen das Paper-Konto
    log.info("Verbunden mit Alpaca Paper, Depot %.2f USD, Trockenlauf=%s", acct["equity"], eng.dry_run)
    eng.state.log("START", trockenlauf=eng.dry_run, grenzen=str(eng.limits))
    if eng.pairing_code:
        log.info("Telegram noch nicht gekoppelt. Schicke deinem Bot: /start %s", eng.pairing_code)
    eng.tg.send("▶️ Trading-Programm gestartet (Paper%s). /hilfe für Befehle."
                % (", Trockenlauf" if eng.dry_run else ""))
    serve(eng)
    threading.Thread(target=telegram_loop, args=(eng,), daemon=True).start()

    last_status = 0.0
    while True:
        try:
            eng.safety_check()
            if eng.broker.clock().get("is_open"):
                eng.poll_proposals()
            eng.expire_old()
            if time.time() - last_status > STATUS_EVERY:
                eng.publish_status()
                last_status = time.time()
        except Exception:
            log.exception("Fehler im Hauptdurchlauf")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
