"""SQLite log and state.

Alpaca is the source of truth. This store is append-only audit logging plus a
small key/value table (bot_state) for things that must survive a restart: the
pause flag and the equity high-water mark.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    mode TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    market_open INTEGER NOT NULL,
    paused INTEGER NOT NULL,
    drawdown_suspended INTEGER NOT NULL,
    ended_at TEXT
);

CREATE TABLE IF NOT EXISTS prompts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_text TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    FOREIGN KEY(cycle_id) REFERENCES cycles(id)
);

CREATE TABLE IF NOT EXISTS responses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt_id INTEGER NOT NULL,
    raw_text TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    received_at TEXT NOT NULL,
    FOREIGN KEY(prompt_id) REFERENCES prompts(id)
);

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    action TEXT NOT NULL,
    confidence REAL,
    stop_loss_pct REAL,
    take_profit_pct REAL,
    reasoning TEXT,
    received_at TEXT NOT NULL,
    FOREIGN KEY(cycle_id) REFERENCES cycles(id)
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    approved INTEGER NOT NULL,
    shares REAL,
    entry_price REAL,
    stop_price REAL,
    target_price REAL,
    reason TEXT,
    config_hash TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    FOREIGN KEY(cycle_id) REFERENCES cycles(id)
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    qty REAL,
    limit_price REAL,
    stop_price REAL,
    take_profit_price REAL,
    client_order_id TEXT UNIQUE,
    status TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    filled_at TEXT,
    stop_live_at TEXT,
    status_updated_at TEXT,
    FOREIGN KEY(cycle_id) REFERENCES cycles(id)
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    taken_at TEXT NOT NULL,
    equity REAL NOT NULL,
    cash REAL NOT NULL,
    buying_power REAL NOT NULL,
    daily_start_equity REAL,
    high_water_mark REAL NOT NULL,
    drawdown_pct REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sent_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_CYCLE_FLAGS = ("market_open", "paused", "drawdown_suspended")
_ORDER_STATUSES = ("submitted", "filled", "canceled", "expired", "rejected")

# Valid status transitions: current_status -> set of allowed next statuses
_ORDER_TRANSITIONS = {
    "submitted": {"filled", "canceled", "expired", "rejected"},
    "filled": set(),           # terminal
    "canceled": set(),         # terminal
    "expired": set(),          # terminal
    "rejected": set(),         # terminal
}


class Store:
    def __init__(self, db_path: str | Path = "data/bot.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, timeout=10
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA journal_mode=WAL")  # local disk only
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            # Databases created before these columns existed.
            self._add_column_if_missing("cycles", "ended_at", "TEXT")
            self._add_column_if_missing("orders", "status_updated_at", "TEXT")
            self._conn.commit()

    def _add_column_if_missing(self, table: str, column: str, decl: str) -> None:
        # table/column/decl are internal constants, never user input.
        cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def now_iso(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    # --- cycles ---

    def insert_cycle(self, mode: str, config_hash: str, market_open: bool,
                     paused: bool, drawdown_suspended: bool) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO cycles (started_at, mode, config_hash, market_open, "
                "paused, drawdown_suspended) VALUES (?,?,?,?,?,?)",
                (self.now_iso(), mode, config_hash,
                 int(market_open), int(paused), int(drawdown_suspended)),
            )
            return cur.lastrowid

    def update_cycle(self, cycle_id: int, **flags: bool) -> None:
        """Mark the cycle finished (sets ended_at once) and optionally correct its flags.

        Accepted flags: market_open, paused, drawdown_suspended.
        """
        unknown = set(flags) - set(_CYCLE_FLAGS)
        if unknown:
            raise ValueError(f"unknown cycle field(s): {', '.join(sorted(unknown))}")

        with self.transaction() as conn:
            # Only set ended_at if not already set
            existing = conn.execute(
                "SELECT ended_at FROM cycles WHERE id=?", (cycle_id,)
            ).fetchone()
            if existing and existing["ended_at"] is not None:
                # Already ended - only update flags if provided
                if flags:
                    assignments = []
                    params = []
                    for name, value in flags.items():
                        assignments.append(f"{name}=?")
                        params.append(int(value))
                    params.append(cycle_id)
                    conn.execute(
                        f"UPDATE cycles SET {', '.join(assignments)} WHERE id=?", params
                    )
                return

            # First time ending - set ended_at and any flags
            assignments = ["ended_at=?"]
            params = [self.now_iso()]
            for name, value in flags.items():
                assignments.append(f"{name}=?")
                params.append(int(value))
            params.append(cycle_id)
            conn.execute(
                f"UPDATE cycles SET {', '.join(assignments)} WHERE id=?", params
            )

    # --- LLM audit ---

    def insert_prompt(self, cycle_id: int, provider: str, model: str,
                      prompt_text: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO prompts (cycle_id, provider, model, prompt_text, sent_at) "
                "VALUES (?,?,?,?,?)",
                (cycle_id, provider, model, prompt_text, self.now_iso()),
            )
            return cur.lastrowid

    def insert_response(self, prompt_id: int, raw_text: str,
                        input_tokens: int | None, output_tokens: int | None,
                        cost_usd: float | None) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO responses (prompt_id, raw_text, input_tokens, "
                "output_tokens, cost_usd, received_at) VALUES (?,?,?,?,?,?)",
                (prompt_id, raw_text, input_tokens, output_tokens, cost_usd,
                 self.now_iso()),
            )
            return cur.lastrowid

    def prune_prompts_and_responses(self, max_cycles: int = 1000) -> int:
        """Delete prompts and responses for old cycles beyond max_cycles.

        Keeps the most recent max_cycles cycles with their prompts/responses.
        Returns number of cycles pruned.
        """
        with self.transaction() as conn:
            # Find cycle IDs to keep (most recent max_cycles)
            keep = conn.execute(
                "SELECT id FROM cycles ORDER BY started_at DESC LIMIT ?", (max_cycles,)
            ).fetchall()
            keep_ids = {row["id"] for row in keep}

            # Count how many cycles will be pruned
            pruned = conn.execute(
                "SELECT COUNT(*) FROM cycles WHERE id NOT IN ({})".format(
                    ",".join("?" * len(keep_ids)) if keep_ids else "NULL"
                ), tuple(keep_ids)
            ).fetchone()[0]

            if pruned == 0:
                return 0

            # Get prompt IDs to delete
            prompt_ids = conn.execute(
                "SELECT id FROM prompts WHERE cycle_id NOT IN ({})".format(
                    ",".join("?" * len(keep_ids)) if keep_ids else "NULL"
                ), tuple(keep_ids)
            ).fetchall()
            prompt_id_list = [row["id"] for row in prompt_ids]

            if prompt_id_list:
                # Delete responses for those prompts
                conn.execute(
                    "DELETE FROM responses WHERE prompt_id IN ({})".format(
                        ",".join("?" * len(prompt_id_list))
                    ), tuple(prompt_id_list)
                )

            # Delete prompts for old cycles
            conn.execute(
                "DELETE FROM prompts WHERE cycle_id NOT IN ({})".format(
                    ",".join("?" * len(keep_ids)) if keep_ids else "NULL"
                ), tuple(keep_ids)
            )

            # Delete cycles beyond max_cycles
            conn.execute(
                "DELETE FROM cycles WHERE id NOT IN ({})".format(
                    ",".join("?" * len(keep_ids)) if keep_ids else "NULL"
                ), tuple(keep_ids)
            )

            return pruned

    def insert_proposal(self, cycle_id: int, ticker: str, action: str,
                        confidence: float | None, stop_loss_pct: float | None,
                        take_profit_pct: float | None, reasoning: str | None) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO proposals (cycle_id, ticker, action, confidence, "
                "stop_loss_pct, take_profit_pct, reasoning, received_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (cycle_id, ticker, action, confidence, stop_loss_pct,
                 take_profit_pct, reasoning, self.now_iso()),
            )
            return cur.lastrowid

    def insert_decision(self, cycle_id: int, ticker: str, approved: bool,
                        shares: float | None, entry_price: float | None,
                        stop_price: float | None, target_price: float | None,
                        reason: str, config_hash: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO decisions (cycle_id, ticker, approved, shares, "
                "entry_price, stop_price, target_price, reason, config_hash, decided_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (cycle_id, ticker, int(approved), shares, entry_price,
                 stop_price, target_price, reason, config_hash, self.now_iso()),
            )
            return cur.lastrowid

    # --- orders ---

    def insert_order(self, cycle_id: int, ticker: str, side: str, order_type: str,
                     qty: float | None, limit_price: float | None,
                     stop_price: float | None, take_profit_price: float | None,
                     client_order_id: str | None, status: str) -> int:
        """Insert an order row. If client_order_id is already recorded (a retry, or
        an order the broker recovered), the existing row is left alone and its id
        is returned."""
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO orders (cycle_id, ticker, side, order_type, qty, "
                "limit_price, stop_price, take_profit_price, client_order_id, "
                "status, submitted_at, status_updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(client_order_id) DO NOTHING",
                (cycle_id, ticker, side, order_type, qty, limit_price,
                 stop_price, take_profit_price, client_order_id, status,
                 self.now_iso(), self.now_iso()),
            )
            if cur.rowcount == 0 and client_order_id is not None:
                row = conn.execute(
                    "SELECT id FROM orders WHERE client_order_id=?", (client_order_id,)
                ).fetchone()
                return row["id"]
            return cur.lastrowid

    def update_order_status(self, client_order_id: str, status: str,
                            filled_at: str | None = None,
                            stop_live_at: str | None = None) -> bool:
        """Set an order's status with transition validation.

        Valid transitions:
        - submitted -> filled, canceled, expired, rejected
        - filled, canceled, expired, rejected are terminal (no outgoing transitions)

        Returns True if an order with that client_order_id exists and transition was applied.
        Returns False if order not found or transition invalid.
        """
        if status not in _ORDER_STATUSES:
            raise ValueError(f"invalid order status: {status!r}")

        with self.transaction() as conn:
            # Check current status
            row = conn.execute(
                "SELECT status FROM orders WHERE client_order_id=?", (client_order_id,)
            ).fetchone()
            if row is None:
                return False

            current = row["status"]
            allowed = _ORDER_TRANSITIONS.get(current, set())
            if status not in allowed:
                # Invalid transition (e.g., filled -> submitted)
                return False

            assignments = ["status=?", "status_updated_at=?"]
            params: list[Any] = [status, self.now_iso()]
            if filled_at:
                assignments.append("filled_at=?")
                params.append(filled_at)
            if stop_live_at:
                assignments.append("stop_live_at=?")
                params.append(stop_live_at)
            params.append(client_order_id)
            cur = conn.execute(
                f"UPDATE orders SET {', '.join(assignments)} WHERE client_order_id=?", params
            )
            return cur.rowcount > 0

    def update_order_fill(self, client_order_id: str, filled_at: str,
                          stop_live_at: str | None = None) -> None:
        """Record a fill. To record a cancel, use update_order_status(..., 'canceled')."""
        if not filled_at:
            raise ValueError(
                "filled_at is required; use update_order_status(coid, 'canceled') "
                "to record a cancel"
            )
        self.update_order_status(
            client_order_id, "filled", filled_at=filled_at, stop_live_at=stop_live_at
        )

    # --- equity / alerts ---

    def insert_equity_snapshot(self, equity: float, cash: float, buying_power: float,
                               daily_start_equity: float | None,
                               high_water_mark: float, drawdown_pct: float) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO equity_snapshots (taken_at, equity, cash, buying_power, "
                "daily_start_equity, high_water_mark, drawdown_pct) VALUES (?,?,?,?,?,?,?)",
                (self.now_iso(), equity, cash, buying_power, daily_start_equity,
                 high_water_mark, drawdown_pct),
            )
            return cur.lastrowid

    def insert_alert(self, kind: str, message: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO alerts (sent_at, kind, message) VALUES (?,?,?)",
                (self.now_iso(), kind, message),
            )
            return cur.lastrowid

    # --- key/value state ---

    def get_state(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM bot_state WHERE key=?", (key,)
            ).fetchone()
            return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO bot_state (key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (key, value, self.now_iso()),
            )

    # --- queries for reconciliation, summaries, and audit ---

    def get_orders_by_status(self, status: str) -> list[dict[str, Any]]:
        if status not in _ORDER_STATUSES:
            raise ValueError(f"invalid order status: {status!r}")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM orders WHERE status=? ORDER BY id ASC", (status,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_latest_stop_for_symbol(self, symbol: str) -> float | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT stop_price FROM orders "
                "WHERE UPPER(ticker)=UPPER(?) AND side='BUY' "
                "AND status IN ('submitted', 'filled') AND stop_price IS NOT NULL "
                "ORDER BY id DESC LIMIT 1",
                (symbol,),
            ).fetchone()
            return float(row["stop_price"]) if row else None

    def get_latest_target_for_symbol(self, symbol: str) -> float | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT take_profit_price FROM orders "
                "WHERE UPPER(ticker)=UPPER(?) AND side='BUY' "
                "AND status IN ('submitted', 'filled') AND take_profit_price IS NOT NULL "
                "ORDER BY id DESC LIMIT 1",
                (symbol,),
            ).fetchone()
            return float(row["take_profit_price"]) if row else None

    def get_latest_buy_order_for_symbol(self, symbol: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM orders "
                "WHERE UPPER(ticker)=UPPER(?) AND side='BUY' "
                "AND status IN ('submitted', 'filled') "
                "ORDER BY id DESC LIMIT 1",
                (symbol,),
            ).fetchone()
            return dict(row) if row else None

    def get_tracked_client_order_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT client_order_id FROM orders WHERE client_order_id IS NOT NULL"
            ).fetchall()
            return {str(r["client_order_id"]) for r in rows}

    def get_bot_active_symbols(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT UPPER(ticker) AS ticker FROM orders "
                "WHERE side='BUY' AND status IN ('submitted', 'filled')"
            ).fetchall()
            return {str(r["ticker"]) for r in rows}

    def get_daily_summary_stats(self, start_iso: str, end_iso: str) -> dict[str, Any]:
        with self._lock:
            proposals = self._conn.execute(
                "SELECT COUNT(*) FROM proposals WHERE received_at >= ? AND received_at < ?",
                (start_iso, end_iso),
            ).fetchone()[0]
            approvals = self._conn.execute(
                "SELECT COUNT(*) FROM decisions "
                "WHERE decided_at >= ? AND decided_at < ? "
                "AND approved=1 AND COALESCE(reason, '') != 'hold'",
                (start_iso, end_iso),
            ).fetchone()[0]
            rejections = self._conn.execute(
                "SELECT COUNT(*) FROM decisions "
                "WHERE decided_at >= ? AND decided_at < ? AND approved=0",
                (start_iso, end_iso),
            ).fetchone()[0]
            reason_rows = self._conn.execute(
                "SELECT reason, COUNT(*) AS cnt FROM decisions "
                "WHERE decided_at >= ? AND decided_at < ? "
                "AND approved=0 AND COALESCE(reason, '') != '' "
                "GROUP BY reason ORDER BY cnt DESC LIMIT 5",
                (start_iso, end_iso),
            ).fetchall()
            ai_cost = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM responses "
                "WHERE received_at >= ? AND received_at < ?",
                (start_iso, end_iso),
            ).fetchone()[0]
            return {
                "proposals": int(proposals),
                "approvals": int(approvals),
                "rejections": int(rejections),
                "top_rejection_reasons": [str(r["reason"]) for r in reason_rows],
                "ai_cost": float(ai_cost or 0.0),
            }

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Read-only query helper for reporting and audit scripts."""
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]