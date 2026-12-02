"""Clear a drawdown halt after client review."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.store import Store


def reset_drawdown(
    db_path: str = "data/bot.db",
    confirm: bool = False,
    reset_hwm_to: float | None = None,
) -> bool:
    """Clear drawdown_suspended in bot_state after explicit confirmation."""
    store = Store(db_path)
    try:
        suspended = store.get_state("drawdown_suspended") == "1"
        hwm = store.get_state("high_water_mark")
        print(f"DB: {db_path}")
        print(f"Current drawdown_suspended={suspended!r}, high_water_mark={hwm!r}")

        if not suspended and reset_hwm_to is None:
            print("Bot is not currently drawdown-suspended; nothing to clear.")
            return False

        if not confirm:
            answer = input("Type 'RESET' to clear drawdown suspension: ").strip()
            if answer != "RESET":
                print("Aborted; drawdown_suspended unchanged.")
                return False

        store.set_state("drawdown_suspended", "0")
        msg = "Drawdown suspension cleared via scripts/reset_drawdown.py."
        if reset_hwm_to is not None and reset_hwm_to > 0:
            store.set_state("high_water_mark", repr(float(reset_hwm_to)))
            msg += f" High-water mark updated to ${reset_hwm_to:,.2f}."
        store.insert_alert("Drawdown Reset", msg)
        print(msg)
        return True
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Clear a drawdown halt after client review.")
    parser.add_argument("--db", default="data/bot.db", help="Path to SQLite database.")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Skip interactive prompt and clear drawdown_suspended immediately.",
    )
    parser.add_argument(
        "--reset-hwm-to",
        type=float,
        default=None,
        help="Optional new high-water mark value if client explicitly resets peak.",
    )
    args = parser.parse_args()
    reset_drawdown(db_path=args.db, confirm=args.confirm, reset_hwm_to=args.reset_hwm_to)


if __name__ == "__main__":
    main()
