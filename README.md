# UzRailPass Ticket Monitor

Monitors `https://eticket.uzrailpass.uz/uz/pages/trains-page` for returned or newly released train tickets (`Plaskartli` or `Kupe`) on a target date and sends instant notifications via Telegram.

## Setup

1. Copy `.env.example` to `.env` and fill in `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
2. Ensure Python packages `selenium`, `requests`, and `python-dotenv` are installed, plus Google Chrome.

## Usage

Run a single check:

```powershell
python monitor.py --once
```

Run continuous background monitoring:

```powershell
python monitor.py
```
