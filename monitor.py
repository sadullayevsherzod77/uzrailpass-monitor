"""Continuous monitor that alerts via Telegram when matching train seats appear."""

from __future__ import annotations

import argparse
import json
import logging
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from checker import CarAvailability, CheckBlockedError, TRAINS_PAGE_URL, TrainSummary, UzRailPassChecker
from config import MonitorConfig, load_config
from telegram_client import escape_html, send_telegram_message

# Configure UTF-8 stdout on Windows so Cyrillic/Uzbek train data prints cleanly.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

logger = logging.getLogger("uzrailpass_monitor")

REMINDER_COOLDOWN_SECONDS = 120
HOURLY_HEARTBEAT_SECONDS = 3600


def setup_logging(log_file: Path) -> None:
    """Configure console and rotating file logging."""
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = RotatingFileHandler(
        log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)


def format_uzs(amount: int | None) -> str:
    """Format an integer UZS tariff with thin spaces."""
    if amount is None:
        return "narx ko'rsatilmagan"
    return f"{amount:,}".replace(",", " ") + " so'm"


def filter_matching_trains(
    trains: list[TrainSummary],
    allowed_classes: tuple[str, ...],
    min_seats: int,
) -> list[tuple[TrainSummary, list[CarAvailability]]]:
    """Return trains that have at least min_seats in any allowed wagon class."""
    matches: list[tuple[TrainSummary, list[CarAvailability]]] = []
    for train in trains:
        matching_cars = [
            car
            for car in train.cars
            if car.class_key in allowed_classes and car.free_seats >= min_seats
        ]
        if matching_cars:
            matches.append((train, matching_cars))
    return matches


def build_signature(
    matches: list[tuple[str, str, TrainSummary, list[CarAvailability]]]
) -> str:
    """Create a deterministic state signature for deduplicating identical alerts."""
    parts: list[str] = []
    for _code, station_name, train, cars in matches:
        car_parts = ",".join(f"{c.class_key}:{c.free_seats}" for c in cars)
        parts.append(f"{station_name}/{train.number}({car_parts})")
    return "|".join(parts)


def format_alert_message(
    config: MonitorConfig,
    matches: list[tuple[str, str, TrainSummary, list[CarAvailability]]],
) -> str:
    """Format an HTML Telegram notification for matching available tickets."""
    lines = [
        "🚆 <b>CHIPTA CHIQDI!</b>",
        f"📅 <b>Sana:</b> {escape_html(config.target_date)}",
        "",
    ]
    for _code, station_name, train, cars in matches:
        lines.append(
            f"📍 <b>{escape_html(config.from_station_name)} → {escape_html(station_name)}</b>"
        )
        lines.append(
            f"<b>{escape_html(train.number)} ({escape_html(train.train_type)})</b> — {escape_html(train.brand)}"
        )
        lines.append(
            f"🕒 {escape_html(train.departure_date)} → {escape_html(train.arrival_date)} ({escape_html(train.time_on_way)})"
        )
        lines.append(
            f"🛤 {escape_html(train.origin_from)} → {escape_html(train.origin_to)}"
        )
        for car in cars:
            detail_bits: list[str] = []
            if car.down_seats:
                detail_bits.append(f"pastki: {car.down_seats}")
            if car.up_seats:
                detail_bits.append(f"yuqori: {car.up_seats}")
            side_total = car.lateral_down + car.lateral_up
            if side_total:
                detail_bits.append(f"yon: {side_total}")
            detail_str = f" ({', '.join(detail_bits)})" if detail_bits else ""
            lines.append(
                f"  • <b>{escape_html(car.class_label)}:</b> <b>{car.free_seats} ta joy</b>{detail_str} — {format_uzs(car.tariff_uzs)}"
            )
        lines.append("")

    lines.append(f"👉 <a href=\"{TRAINS_PAGE_URL}\">Hozir ochib band qilish</a>")
    return "\n".join(lines)


def load_state(path: Path) -> dict[str, object]:
    """Load persisted alert state from disk."""
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(path: Path, state: dict[str, object]) -> None:
    """Persist alert state to disk."""
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def format_status_message(
    config: MonitorConfig,
    target_date: str,
    train_count: int,
    summary: str,
) -> str:
    """Format a concise Uzbek hourly/manual status check message in Tashkent time."""
    tz_uz = timezone(timedelta(hours=5))
    now_uz = datetime.now(tz_uz).strftime("%H:%M")
    dest_names = ", ".join(name for _, name in config.destinations)
    return (
        f"ℹ️ <b>Hisobot ({now_uz} Toshkent vaqti)</b>\n"
        f"📍 {escape_html(config.from_station_name)} → {escape_html(dest_names)}\n"
        f"📅 Sana: <b>{escape_html(target_date)}</b>\n"
        f"🚆 <code>{escape_html(summary)}</code>\n"
        "Hozircha Plaskartli/Kupe joyi yo'q, kuzatish davom etmoqda."
    )


def write_match_report(
    path: Path,
    target_date: str,
    matches: list[tuple[str, str, TrainSummary, list[CarAvailability]]],
) -> None:
    """Persist structured match details for downstream booking automation."""
    payload = {
        "target_date": target_date,
        "found_at": datetime.now(timezone(timedelta(hours=5))).isoformat(timespec="seconds"),
        "matches": [
            {
                "station_code": station_code,
                "station_name": station_name,
                "number": t.number,
                "brand": t.brand,
                "departure": t.departure_date,
                "arrival": t.arrival_date,
                "cars": [
                    {
                        "class_key": c.class_key,
                        "class_label": c.class_label,
                        "free_seats": c.free_seats,
                        "down_seats": c.down_seats,
                        "up_seats": c.up_seats,
                        "tariff_uzs": c.tariff_uzs,
                    }
                    for c in cars
                ],
            }
            for station_code, station_name, t, cars in matches
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def run_once(
    checker: UzRailPassChecker,
    config: MonitorConfig,
    target_date: str,
    dry_run: bool = False,
    exit_seats: int = 0,
    match_file: Path | None = None,
) -> tuple[int, str]:
    """Run a single check cycle across all configured destination stations."""
    all_matches: list[tuple[str, str, TrainSummary, list[CarAvailability]]] = []
    station_summaries: list[str] = []
    total_train_entries = 0

    if isinstance(UzRailPassChecker, type) and isinstance(checker, UzRailPassChecker):
        dest_codes = [code for code, _name in config.destinations]
        trains_by_code = checker.fetch_trains_batch(
            target_date=target_date,
            dep_code=config.from_station_code,
            arv_codes=dest_codes,
        )
    else:
        trains_by_code = {
            dest_code: checker.fetch_trains(
                target_date=target_date,
                dep_code=config.from_station_code,
                arv_code=dest_code,
            )
            for dest_code, _dest_name in config.destinations
        }

    for dest_code, dest_name in config.destinations:
        trains = trains_by_code.get(dest_code, [])
        total_train_entries += len(trains)
        matches = filter_matching_trains(trains, config.allowed_classes, config.min_seats)
        for train, cars in matches:
            all_matches.append((dest_code, dest_name, train, cars))
        train_bits = ",".join(
            f"{t.number}:{'/'.join(f'{c.class_label}={c.free_seats}' for c in t.cars) or '0'}"
            for t in trains
        )
        station_summaries.append(f"{dest_name}[{train_bits or 'none'}]")

    summary = " | ".join(station_summaries) if total_train_entries > 0 else ""
    logger.info("Checked %s: %s", target_date, summary or "no trains")

    if not all_matches:
        return (0, summary)

    if exit_seats > 0 and match_file is not None:
        qualifying = [
            entry
            for entry in all_matches
            if sum(c.free_seats for c in entry[3]) >= exit_seats
        ]
        if qualifying:
            write_match_report(match_file, target_date, qualifying)

    msg = format_alert_message(config, all_matches)
    if dry_run:
        logger.info("DRY RUN alert message:\n%s", msg)
        return (len(all_matches), summary)

    state = load_state(config.state_file)
    sig = build_signature(all_matches)
    now_ts = time.time()
    last_sig = state.get("last_signature")
    last_sent = float(state.get("last_alert_ts") or 0)

    if sig != last_sig or (now_ts - last_sent) >= REMINDER_COOLDOWN_SECONDS:
        sent = send_telegram_message(config.bot_token, config.chat_id, msg)
        if sent:
            state["last_signature"] = sig
            state["last_alert_ts"] = now_ts
            state["last_alert_iso"] = datetime.now().isoformat(timespec="seconds")
            save_state(config.state_file, state)
            logger.info("Telegram alert sent for %s", sig)
    else:
        logger.info("Matching seats unchanged (%s); skipping duplicate alert.", sig)

    return (len(all_matches), summary)


def main() -> int:
    parser = argparse.ArgumentParser(description="UzRailPass ticket monitor")
    parser.add_argument("--once", action="store_true", help="Check once and exit")
    parser.add_argument(
        "--duration-seconds",
        type=int,
        default=0,
        help="Run checks repeatedly for up to N seconds and exit cleanly (0 = run forever)",
    )
    parser.add_argument("--date", help="Override target YYYY-MM-DD date")
    parser.add_argument("--dry-run", action="store_true", help="Do not send Telegram messages")
    parser.add_argument(
        "--notify-status",
        action="store_true",
        help="Send one status message on the first check even if 0 seats are found",
    )
    parser.add_argument(
        "--exit-on-seats",
        type=int,
        default=0,
        help="Exit 0 after alerting when a train has at least N matching seats (0 = keep running)",
    )
    parser.add_argument(
        "--quiet-start",
        action="store_true",
        help="Skip the startup Telegram message and only alert when seats are found",
    )
    args = parser.parse_args()

    config = load_config()
    target_date = args.date or config.target_date
    setup_logging(config.log_file)

    if args.date and args.date != config.target_date:
        # Keep display date aligned with override during tests.
        config = MonitorConfig(
            **{**config.__dict__, "target_date": target_date}
        )

    checker = UzRailPassChecker()
    consecutive_errors = 0
    blocked_notified = False
    status_notified = False
    started_at = time.monotonic()
    last_heartbeat_at = started_at
    match_file = config.state_file.with_name("match_found.json")
    if args.exit_on_seats > 0 and match_file.exists():
        match_file.unlink()

    def maybe_send_status(match_count: int, summary: str) -> None:
        nonlocal status_notified, last_heartbeat_at
        now_mono = time.monotonic()
        should_send_periodic = (
            args.duration_seconds == 0
            and config.status_report_seconds > 0
            and (now_mono - last_heartbeat_at) >= config.status_report_seconds
        )
        should_send_initial = not status_notified and args.notify_status
        if args.dry_run or not (should_send_initial or should_send_periodic):
            return
        if match_count == 0:
            train_count = len([s for s in summary.split(" | ") if s]) if summary else 0
            msg = format_status_message(config, target_date, train_count, summary)
            if send_telegram_message(config.bot_token, config.chat_id, msg):
                logger.info("Telegram status heartbeat sent.")
        status_notified = True
        last_heartbeat_at = now_mono

    def notify_blocked(exc: CheckBlockedError) -> None:
        logger.error("Monitor paused due to site block/CAPTCHA: %s", exc)
        if not blocked_notified and not args.dry_run:
            send_telegram_message(
                config.bot_token,
                config.chat_id,
                f"⚠️ <b>Kuzatuv to'xtatildi:</b> sayt cheklovi yoki CAPTCHA chiqdi ({escape_html(str(exc))}).",
            )

    try:
        if args.once:
            for attempt in range(2):
                try:
                    match_count, summary = run_once(
                        checker, config, target_date, dry_run=args.dry_run
                    )
                    maybe_send_status(match_count, summary)
                    return 0
                except CheckBlockedError as exc:
                    notify_blocked(exc)
                    return 2
                except Exception as exc:
                    logger.warning("Single check attempt %d failed: %s", attempt + 1, exc)
                    checker.reset()
                    if attempt == 0:
                        time.sleep(3)
                        continue
                    logger.error("Single check failed after retry: %s", exc)
                    return 1

        logger.info(
            "Starting monitor: %s -> %s on %s (classes=%s, interval=%ss, duration=%ss)",
            config.from_station_name,
            ",".join(name for _, name in config.destinations),
            target_date,
            ",".join(config.allowed_classes),
            config.check_interval_seconds,
            args.duration_seconds,
        )
        if args.duration_seconds == 0 and not args.dry_run and not args.quiet_start:
            dest_names = ", ".join(name for _, name in config.destinations)
            send_telegram_message(
                config.bot_token,
                config.chat_id,
                (
                    "🔎 <b>Kuzatuv ishga tushdi!</b>\n"
                    f"📍 {escape_html(config.from_station_name)} → {escape_html(dest_names)}\n"
                    f"📅 Sana: <b>{escape_html(target_date)}</b>\n"
                    f"🚃 Vagon: <b>Plaskartli / Kupe</b>\n"
                    f"⏱ Oraliq: ~{config.check_interval_seconds} soniya\n\n"
                    "Joy chiqqan zahoti Telegram'ga xabar yuboraman"
                    + (
                        f" va {args.exit_on_seats}+ ta joyda avtomatik band qilishga o'taman."
                        if args.exit_on_seats > 0
                        else "."
                    )
                ),
            )

        successful_checks = 0
        tz_uz = timezone(timedelta(hours=5))
        while True:
            try:
                run_kwargs = {}
                if args.exit_on_seats > 0:
                    run_kwargs = {
                        "exit_seats": args.exit_on_seats,
                        "match_file": match_file,
                    }
                match_count, summary = run_once(
                    checker, config, target_date, dry_run=args.dry_run, **run_kwargs
                )
                maybe_send_status(match_count, summary)
                successful_checks += 1
                consecutive_errors = 0
                blocked_notified = False
                if args.exit_on_seats > 0 and match_file.exists():
                    logger.info(
                        "Found >= %d seats (%s); exiting cleanly to trigger booking.",
                        args.exit_on_seats,
                        match_file.name,
                    )
                    return 0
                if (
                    args.duration_seconds == 0
                    and not summary
                    and datetime.now(tz_uz).strftime("%Y-%m-%d") > target_date
                ):
                    logger.info("Target date %s has passed with no trains remaining; stopping.", target_date)
                    if not args.dry_run:
                        send_telegram_message(
                            config.bot_token,
                            config.chat_id,
                            f"ℹ️ <b>{escape_html(target_date)}</b> sanasidagi barcha poyezdlar jo'nab ketdi, kuzatuv yakunlandi.",
                        )
                    return 0
            except CheckBlockedError as exc:
                notify_blocked(exc)
                blocked_notified = True
                return 2
            except Exception as exc:
                consecutive_errors += 1
                logger.warning("Check failed (%d): %s", consecutive_errors, exc)
                checker.reset()
                if args.duration_seconds > 0:
                    sleep_for = min(15, 5 * consecutive_errors)
                else:
                    sleep_for = min(60, 10 * consecutive_errors)
            else:
                max_jitter = 3 if config.check_interval_seconds <= 30 else 10
                sleep_for = config.check_interval_seconds + random.uniform(0, max_jitter)

            if args.duration_seconds > 0:
                remaining = args.duration_seconds - (time.monotonic() - started_at)
                if remaining <= 10:
                    if successful_checks == 0:
                        logger.error("Duration limit reached with 0 successful checks.")
                        return 1
                    logger.info("Duration limit reached; exiting cleanly.")
                    return 0
                sleep_for = min(sleep_for, remaining)

            time.sleep(sleep_for)
    except KeyboardInterrupt:
        logger.info("Monitor stopped by user.")
        return 0
    finally:
        checker.close()


if __name__ == "__main__":
    raise SystemExit(main())
