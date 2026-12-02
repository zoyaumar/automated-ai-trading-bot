"""Pass-check audit script — reads SQLite log and validates decisions & stops."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.store import Store


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def run_audit(db_path: str = "data/bot.db") -> dict:
    store = Store(db_path)
    try:
        decisions = store.fetch_all("SELECT * FROM decisions ORDER BY id ASC")
        orders = store.fetch_all("SELECT * FROM orders ORDER BY id ASC")
        alerts = store.fetch_all("SELECT * FROM alerts ORDER BY id ASC")
        responses = store.fetch_all("SELECT * FROM responses ORDER BY id ASC")
        cycles = store.fetch_all("SELECT * FROM cycles ORDER BY id ASC")

        rule_violations = 0
        for d in decisions:
            if d["approved"] and d["shares"] is not None:
                entry = d["entry_price"]
                stop = d["stop_price"]
                target = d["target_price"]
                if (
                    d["shares"] <= 0
                    or entry is None
                    or stop is None
                    or target is None
                    or not (0 < stop < entry < target)
                ):
                    rule_violations += 1

        stop_coverage_issues = 0
        for o in orders:
            if o["side"] == "BUY" and o["status"] == "filled":
                filled_dt = _parse_iso(o["filled_at"])
                stop_dt = _parse_iso(o["stop_live_at"])
                if filled_dt is None or stop_dt is None:
                    stop_coverage_issues += 1
                elif (stop_dt - filled_dt).total_seconds() > 60:
                    stop_coverage_issues += 1

        reconciliation_mismatches = sum(
            1 for a in alerts if a["kind"] == "Reconciliation Mismatch"
        )
        heartbeat_silent_alerts = sum(
            1 for a in alerts if a["kind"] == "Heartbeat Silent"
        )
        ai_cost_usd = sum(float(r["cost_usd"] or 0.0) for r in responses)
        last_summary_date = store.get_state("last_summary_date")

        return {
            "cycles": len(cycles),
            "decisions": len(decisions),
            "orders": len(orders),
            "rule_violations": rule_violations,
            "stop_coverage_issues": stop_coverage_issues,
            "reconciliation_mismatches": reconciliation_mismatches,
            "heartbeat_ok": heartbeat_silent_alerts == 0,
            "daily_summary_ok": last_summary_date is not None,
            "last_summary_date": last_summary_date,
            "ai_cost_usd": round(ai_cost_usd, 6),
        }
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Audit SQLite bot logs.")
    parser.add_argument("--db", default="data/bot.db", help="Path to SQLite database.")
    args = parser.parse_args()
    print(run_audit(args.db))
