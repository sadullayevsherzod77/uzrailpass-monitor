"""Unit tests for monitor and checker retry/failure handling."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from selenium.common.exceptions import WebDriverException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import checker as checker_mod  # noqa: E402
import monitor as monitor_mod  # noqa: E402


class CheckerRetryTests(unittest.TestCase):
    def test_ensure_page_loaded_retries_once_on_webdriver_error(self) -> None:
        chk = checker_mod.UzRailPassChecker()
        with patch.object(
            chk, "_load_trains_page_once", side_effect=[WebDriverException("timeout"), None]
        ) as load_mock, patch.object(chk, "reset") as reset_mock, patch("checker.time.sleep"):
            chk._ensure_page_loaded()
        self.assertEqual(load_mock.call_count, 2)
        reset_mock.assert_called_once()

    def test_ensure_page_loaded_does_not_retry_block_error(self) -> None:
        chk = checker_mod.UzRailPassChecker()
        with patch.object(
            chk, "_load_trains_page_once", side_effect=checker_mod.CheckBlockedError("captcha")
        ) as load_mock:
            with self.assertRaises(checker_mod.CheckBlockedError):
                chk._ensure_page_loaded()
        self.assertEqual(load_mock.call_count, 1)


class MonitorResilienceTests(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        return {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_CHAT_ID": "12345",
            "TARGET_DATE": "2026-12-27",
        }

    def test_once_retries_transient_error_and_succeeds(self) -> None:
        fake_checker = MagicMock()
        with patch.dict("os.environ", self._env(), clear=False), patch.object(
            sys, "argv", ["monitor.py", "--once", "--dry-run"]
        ), patch.object(
            monitor_mod, "UzRailPassChecker", return_value=fake_checker
        ), patch.object(
            monitor_mod,
            "run_once",
            side_effect=[RuntimeError("net glitch"), (0, "124Ф:[0]")],
        ) as run_mock, patch("monitor.time.sleep"):
            code = monitor_mod.main()
        self.assertEqual(code, 0)
        self.assertEqual(run_mock.call_count, 2)
        fake_checker.reset.assert_called_once()

    def test_once_returns_2_and_alerts_on_block(self) -> None:
        fake_checker = MagicMock()
        with patch.dict("os.environ", self._env(), clear=False), patch.object(
            sys, "argv", ["monitor.py", "--once"]
        ), patch.object(
            monitor_mod, "UzRailPassChecker", return_value=fake_checker
        ), patch.object(
            monitor_mod,
            "run_once",
            side_effect=checker_mod.CheckBlockedError("403"),
        ), patch.object(
            monitor_mod, "send_telegram_message", return_value=True
        ) as tg_mock:
            code = monitor_mod.main()
        self.assertEqual(code, 2)
        tg_mock.assert_called_once()

    def test_duration_exits_1_when_all_checks_fail(self) -> None:
        fake_checker = MagicMock()
        with patch.dict("os.environ", self._env(), clear=False), patch.object(
            sys, "argv", ["monitor.py", "--duration-seconds", "30", "--dry-run"]
        ), patch.object(
            monitor_mod, "UzRailPassChecker", return_value=fake_checker
        ), patch.object(
            monitor_mod, "run_once", side_effect=RuntimeError("always down")
        ), patch(
            "monitor.time.monotonic", side_effect=[0.0, 25.0]
        ), patch("monitor.time.sleep"):
            code = monitor_mod.main()
        self.assertEqual(code, 1)

    def test_continuous_mode_stops_cleanly_after_target_date_passes(self) -> None:
        fake_checker = MagicMock()
        fake_now = MagicMock()
        fake_now.strftime.return_value = "2026-12-28"
        with patch.dict("os.environ", self._env(), clear=False), patch.object(
            sys, "argv", ["monitor.py", "--dry-run"]
        ), patch.object(
            monitor_mod, "UzRailPassChecker", return_value=fake_checker
        ), patch.object(
            monitor_mod, "run_once", return_value=(0, "")
        ), patch.object(monitor_mod, "datetime") as dt_mock:
            dt_mock.now.return_value = fake_now
            code = monitor_mod.main()
        self.assertEqual(code, 0)

    def test_exit_on_seats_triggers_clean_exit_and_writes_match_file(self) -> None:
        fake_checker = MagicMock()
        fake_checker.fetch_trains.side_effect = [
            [],
            [
                checker_mod.TrainSummary(
                    number="752Ж",
                    train_type="В-СКОР",
                    brand="Jaloliddin Manguberdi",
                    departure_date="27.12.2026 06:55",
                    arrival_date="27.12.2026 14:58",
                    time_on_way="08:03",
                    origin_from="Toshkent Shimoliy",
                    origin_to="Xiva",
                    cars=(
                        checker_mod.CarAvailability(
                            class_key="kupe",
                            class_label="Kupe",
                            raw_type="Купе",
                            free_seats=1,
                            down_seats=1,
                            up_seats=0,
                            lateral_down=0,
                            lateral_up=0,
                            tariff_uzs=348550,
                        ),
                    ),
                )
            ],
        ]
        env = {
            **self._env(),
            "TO_STATIONS": "2900790:URGENCH,2900172:XIVA",
        }
        match_path = Path(__file__).resolve().parents[1] / "match_found.json"
        if match_path.exists():
            match_path.unlink()
        try:
            with patch.dict("os.environ", env, clear=False), patch.object(
                sys, "argv", ["monitor.py", "--dry-run", "--exit-on-seats", "1"]
            ), patch.object(monitor_mod, "UzRailPassChecker", return_value=fake_checker):
                code = monitor_mod.main()
            self.assertEqual(code, 0)
            self.assertTrue(match_path.exists())
            content = match_path.read_text(encoding="utf-8")
            self.assertIn('"station_name": "XIVA"', content)
        finally:
            if match_path.exists():
                match_path.unlink()

    def test_periodic_status_report_uses_configured_interval(self) -> None:
        fake_checker = MagicMock()
        env = {**self._env(), "STATUS_REPORT_SECONDS": "120"}
        with patch.dict("os.environ", env, clear=False), patch.object(
            sys, "argv", ["monitor.py"]
        ), patch.object(
            monitor_mod, "UzRailPassChecker", return_value=fake_checker
        ), patch.object(
            monitor_mod,
            "run_once",
            side_effect=[(0, "URGENCH[124Ф:0]"), KeyboardInterrupt()],
        ), patch.object(
            monitor_mod, "send_telegram_message", return_value=True
        ) as tg_mock, patch(
            "monitor.time.monotonic", side_effect=[0.0, 125.0]
        ), patch("monitor.time.sleep"):
            code = monitor_mod.main()
        self.assertEqual(code, 0)
        # Startup message + periodic status report after 125s >= 120s.
        self.assertEqual(tg_mock.call_count, 2)

    def test_zero_status_report_seconds_disables_empty_reports(self) -> None:
        fake_checker = MagicMock()
        env = {**self._env(), "STATUS_REPORT_SECONDS": "0"}
        with patch.dict("os.environ", env, clear=False), patch.object(
            sys, "argv", ["monitor.py", "--quiet-start"]
        ), patch.object(
            monitor_mod, "UzRailPassChecker", return_value=fake_checker
        ), patch.object(
            monitor_mod,
            "run_once",
            side_effect=[(0, "URGENCH[058З:0]"), KeyboardInterrupt()],
        ), patch.object(
            monitor_mod, "send_telegram_message", return_value=True
        ) as tg_mock, patch(
            "monitor.time.monotonic", side_effect=[0.0, 5000.0]
        ), patch("monitor.time.sleep"):
            code = monitor_mod.main()
        self.assertEqual(code, 0)
        tg_mock.assert_not_called()

    def test_batch_checker_queries_multiple_destinations_together(self) -> None:
        chk = checker_mod.UzRailPassChecker()
        chk._driver = MagicMock()
        with patch.object(
            chk,
            "_query_batch_in_page",
            return_value={
                "csrfStatus": 200,
                "items": {
                    "2900790": {"status": 200, "body": {"data": {"directions": {"forward": {"trains": []}}}}},
                    "2900845": {"status": 200, "body": {"data": {"directions": {"forward": {"trains": []}}}}},
                },
            },
        ) as batch_mock:
            res = chk.fetch_trains_batch("2026-12-27", "2900000", ["2900790", "2900845"])
        batch_mock.assert_called_once_with("2026-12-27", "2900000", ["2900790", "2900845"])
        self.assertEqual(res, {"2900790": [], "2900845": []})


if __name__ == "__main__":
    unittest.main()
