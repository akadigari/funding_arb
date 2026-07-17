"""
ledger.py — persistence for open positions, closed trades, and the funding
ledger, so --live-paper can be stopped and restarted without losing state.

Storage is a single JSON file (data_store/ledger.json). This is a paper
sim, not a production trading system — JSON is plenty and stays human
readable, which matters when you're learning.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict

import config
from position import FundingEvent, Position


def _position_to_dict(p: Position) -> dict:
    d = asdict(p)
    return d


def _position_from_dict(d: dict) -> Position:
    events = [FundingEvent(**e) for e in d.pop("funding_ledger")]
    p = Position(**{k: v for k, v in d.items() if k != "funding_ledger"})
    p.funding_ledger = events
    return p


def load() -> dict:
    """Return {"open": [Position, ...], "closed": [Position, ...]}."""
    if not os.path.exists(config.LEDGER_FILE):
        return {"open": [], "closed": []}
    with open(config.LEDGER_FILE, "r") as f:
        raw = json.load(f)
    return {
        "open": [_position_from_dict(p) for p in raw.get("open", [])],
        "closed": [_position_from_dict(p) for p in raw.get("closed", [])],
    }


def save(open_positions: list[Position], closed_positions: list[Position]):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    raw = {
        "open": [_position_to_dict(p) for p in open_positions],
        "closed": [_position_to_dict(p) for p in closed_positions],
    }
    tmp_path = config.LEDGER_FILE + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(raw, f, indent=2)
    os.replace(tmp_path, config.LEDGER_FILE)  # atomic — never leaves a half-written file
