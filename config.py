"""Configuration loader for UzRailPass ticket monitor."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class MonitorConfig:
    """Typed runtime configuration for the ticket monitor."""

    bot_token: str
    chat_id: str
    target_date: str
    from_station_code: str
    to_station_code: str
    from_station_name: str
    to_station_name: str
    allowed_classes: tuple[str, ...]
    min_seats: int
    check_interval_seconds: int
    state_file: Path
    log_file: Path


def load_config(base_dir: Path | None = None) -> MonitorConfig:
    """Load configuration from .env and environment variables."""
    root = base_dir or Path(__file__).resolve().parent
    load_dotenv(root / ".env")

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env")

    raw_classes = os.environ.get("ALLOWED_CLASSES", "Plaskartli,Kupe")
    allowed = tuple(c.strip().lower() for c in raw_classes.split(",") if c.strip())

    return MonitorConfig(
        bot_token=bot_token,
        chat_id=chat_id,
        target_date=os.environ.get("TARGET_DATE", "2026-12-27").strip(),
        from_station_code=os.environ.get("FROM_STATION_CODE", "2900000").strip(),
        to_station_code=os.environ.get("TO_STATION_CODE", "2900790").strip(),
        from_station_name=os.environ.get("FROM_STATION", "TOSHKENT").strip(),
        to_station_name=os.environ.get("TO_STATION", "URGENCH").strip(),
        allowed_classes=allowed,
        min_seats=max(1, int(os.environ.get("MIN_SEATS", "1"))),
        check_interval_seconds=max(20, int(os.environ.get("CHECK_INTERVAL_SECONDS", "60"))),
        state_file=root / "state.json",
        log_file=root / "monitor.log",
    )
