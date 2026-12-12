"""Background worker: runs the nightly job at NIGHTLY_AT (APP_TZ).

Nightly job =
  1. reconciliation (Milestone 4)
  2. explain the day's fraud flags with the LLM (Milestone 5, Part B)
  3. delete idempotency keys older than 24 hours

    python -m app.worker          # loop forever
    python -m app.worker --once   # run the nightly job now and exit
"""
import logging
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg

from . import config, db, explain_flags, reconciliation
from .llm import get_llm
from .migrate import migrate

log = logging.getLogger("worker")


def cleanup_idempotency_keys(hours: int = 24) -> int:
    with db.connection() as conn:
        with conn.transaction():
            cur = conn.cursor()
            try:
                cur.execute("SELECT id FROM job_locks WHERE job_name = 'idempotency_cleanup' FOR UPDATE NOWAIT")
            except psycopg.errors.LockNotAvailable:
                return 0
            cur.execute("DELETE FROM idempotency_keys WHERE created_at < now() - make_interval(hours => %s)",
                        (hours,))
            return cur.rowcount


def nightly(triggered_by: str = "schedule") -> dict:
    out = {}
    try:
        r = reconciliation.run_reconciliation(triggered_by=triggered_by)
        out["reconciliation"] = {"run_id": r["run_id"], "status": r["status"], "issues": len(r["issues"])}
    except reconciliation.AlreadyRunning:
        out["reconciliation"] = {"status": "skipped", "reason": "already running"}
    out["explain_flags"] = explain_flags.explain_pending_flags(get_llm())
    out["idempotency_keys_deleted"] = cleanup_idempotency_keys()
    log.info("nightly job: %s", out)
    return out


def seconds_until_next_run(now: datetime) -> float:
    hh, mm = (int(x) for x in config.nightly_at().split(":"))
    nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    migrate()
    if "--once" in sys.argv:
        print(nightly(triggered_by="cli"))
        return
    tz = ZoneInfo(config.app_tz())
    while True:
        wait = seconds_until_next_run(datetime.now(tz))
        log.info("next nightly run in %.0f s (at %s %s)", wait, config.nightly_at(), config.app_tz())
        time.sleep(wait)
        try:
            nightly()
        except Exception:
            log.exception("nightly job failed")


if __name__ == "__main__":
    main()
