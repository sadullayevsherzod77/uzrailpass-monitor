"""Browser-backed availability checker for eticket.uzrailpass.uz."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait

logger = logging.getLogger(__name__)

TRAINS_PAGE_URL = "https://eticket.uzrailpass.uz/uz/pages/trains-page"

# Map normalized API car type keywords to canonical class keys and display labels.
CLASS_ALIASES: dict[str, tuple[str, str]] = {
    "плацкарт": ("plaskartli", "Plaskartli"),
    "plaskart": ("plaskartli", "Plaskartli"),
    "купе": ("kupe", "Kupe"),
    "kupe": ("kupe", "Kupe"),
    "св": ("sv", "SV"),
    "sv": ("sv", "SV"),
    "сидяч": ("sedentary", "O'rindiqli"),
    "o'rind": ("sedentary", "O'rindiqli"),
}


@dataclass(frozen=True)
class CarAvailability:
    """Available seats summary for one wagon class on a train."""

    class_key: str
    class_label: str
    raw_type: str
    free_seats: int
    down_seats: int
    up_seats: int
    lateral_down: int
    lateral_up: int
    tariff_uzs: int | None


@dataclass(frozen=True)
class TrainSummary:
    """Parsed train entry from UzRailPass search API."""

    number: str
    train_type: str
    brand: str
    departure_date: str
    arrival_date: str
    time_on_way: str
    origin_from: str
    origin_to: str
    cars: tuple[CarAvailability, ...]


class CheckBlockedError(RuntimeError):
    """Raised when the site returns an unexpected block, CAPTCHA, or HTTP 403."""


def normalize_car_class(raw_type: str) -> tuple[str, str]:
    """Normalize Russian or Uzbek wagon type strings to (key, display_label)."""
    lowered = (raw_type or "").strip().lower()
    for needle, mapped in CLASS_ALIASES.items():
        if needle in lowered:
            return mapped
    return (lowered or "unknown", raw_type or "Noma'lum")


def _parse_trains(payload: dict[str, Any]) -> list[TrainSummary]:
    """Parse raw API JSON into a list of TrainSummary objects."""
    trains_raw = (
        payload.get("data", {})
        .get("directions", {})
        .get("forward", {})
        .get("trains", [])
    )
    results: list[TrainSummary] = []
    for item in trains_raw:
        parsed_cars: list[CarAvailability] = []
        for car in item.get("cars") or []:
            raw_type = str(car.get("type") or "")
            class_key, class_label = normalize_car_class(raw_type)
            detail = car.get("seatDetail") or {}
            tariffs = car.get("tariffs") or []
            tariff_val = tariffs[0].get("tariff") if tariffs else None
            parsed_cars.append(
                CarAvailability(
                    class_key=class_key,
                    class_label=class_label,
                    raw_type=raw_type,
                    free_seats=int(car.get("freeSeats") or 0),
                    down_seats=int(detail.get("down") or 0),
                    up_seats=int(detail.get("up") or 0),
                    lateral_down=int(detail.get("lateralDn") or 0),
                    lateral_up=int(detail.get("lateralUp") or 0),
                    tariff_uzs=int(tariff_val) if tariff_val is not None else None,
                )
            )
        origin = item.get("originRoute") or {}
        results.append(
            TrainSummary(
                number=str(item.get("number") or ""),
                train_type=str(item.get("type") or ""),
                brand=str(item.get("brand") or ""),
                departure_date=str(item.get("departureDate") or ""),
                arrival_date=str(item.get("arrivalDate") or ""),
                time_on_way=str(item.get("timeOnWay") or ""),
                origin_from=str(origin.get("depStationName") or ""),
                origin_to=str(origin.get("arvStationName") or ""),
                cars=tuple(parsed_cars),
            )
        )
    return results


class UzRailPassChecker:
    """Maintains a headless Chrome page session to query public train availability."""

    def __init__(self, page_timeout: int = 40) -> None:
        self._page_timeout = page_timeout
        self._driver: webdriver.Chrome | None = None

    def _create_driver(self) -> webdriver.Chrome:
        opts = Options()
        opts.add_argument("--headless=new")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-gpu")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--window-size=1280,900")
        driver = webdriver.Chrome(options=opts)
        driver.set_page_load_timeout(self._page_timeout)
        return driver

    def _load_trains_page_once(self) -> None:
        """Load the trains page in the current browser session and validate it."""
        if self._driver is None:
            self._driver = self._create_driver()
        assert self._driver is not None
        self._driver.get(TRAINS_PAGE_URL)
        WebDriverWait(self._driver, 30).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
        time.sleep(2)
        body_text = self._driver.execute_script("return document.body.innerText || ''")
        if "ERR_CONNECTION_RESET" in body_text or "ERR_TIMED_OUT" in body_text:
            raise WebDriverException("Site returned browser network error page")
        lowered = body_text.lower()
        if "captcha" in lowered or "verify you are human" in lowered:
            raise CheckBlockedError("CAPTCHA or anti-bot verification detected on page")

    def _ensure_page_loaded(self) -> None:
        """Load the trains page with one immediate retry on transient browser/network errors."""
        for attempt in range(2):
            try:
                self._load_trains_page_once()
                return
            except CheckBlockedError:
                raise
            except WebDriverException as exc:
                if attempt == 1:
                    raise
                logger.warning("Initial page load failed (%s); retrying in 3s...", exc)
                self.reset()
                time.sleep(3)

    def _query_batch_in_page(
        self, target_date: str, dep_code: str, arv_codes: list[str]
    ) -> dict[str, Any]:
        """Run CSRF refresh and polite sequential trains/list fetches inside the browser page."""
        assert self._driver is not None
        return self._driver.execute_async_script(
            """
            const [targetDate, depCode, arvCodes, done] = arguments;
            const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
            (async () => {
                try {
                    const csrfResp = await fetch('/api/v1/csrf-token', {
                        method: 'GET',
                        credentials: 'include'
                    });
                    const match = document.cookie.match(/XSRF-TOKEN=([^;]+)/);
                    const xsrf = match ? decodeURIComponent(match[1]) : '';
                    const headers = {
                        'Content-Type': 'application/json',
                        'Accept': 'application/json'
                    };
                    if (xsrf) headers['X-XSRF-TOKEN'] = xsrf;

                    const items = {};
                    for (let i = 0; i < arvCodes.length; i++) {
                        const arvCode = arvCodes[i];
                        if (i > 0) await sleep(400);
                        const resp = await fetch('/api/v3/handbook/trains/list', {
                            method: 'POST',
                            credentials: 'include',
                            headers,
                            body: JSON.stringify({
                                directions: {
                                    forward: {
                                        date: targetDate,
                                        depStationCode: depCode,
                                        arvStationCode: arvCode
                                    }
                                },
                                routeType: 'INTERCITY'
                            })
                        });
                        const text = await resp.text();
                        let body = null;
                        try { body = JSON.parse(text); } catch (_) {}
                        items[arvCode] = {
                            status: resp.status,
                            body,
                            rawSnippet: body ? '' : text.slice(0, 300)
                        };
                    }
                    done({
                        csrfStatus: csrfResp.status,
                        items
                    });
                } catch (err) {
                    done({error: String(err), items: {}});
                }
            })();
            """,
            target_date,
            dep_code,
            arv_codes,
        )

    def fetch_trains_batch(
        self, target_date: str, dep_code: str, arv_codes: list[str]
    ) -> dict[str, list[TrainSummary]]:
        """Fetch train availability for multiple destination codes in parallel."""
        if self._driver is None:
            self._ensure_page_loaded()

        res = self._query_batch_in_page(target_date, dep_code, arv_codes)
        items = res.get("items") or {}
        needs_refresh = res.get("error") or len(items) != len(arv_codes) or any(
            item.get("status") != 200 or not item.get("body")
            for item in items.values()
        )
        if needs_refresh:
            logger.info("Refreshing browser page before retrying batch...")
            self._ensure_page_loaded()
            res = self._query_batch_in_page(target_date, dep_code, arv_codes)
            items = res.get("items") or {}

        if res.get("error"):
            raise RuntimeError(f"Batch fetch error: {res.get('error')}")

        parsed: dict[str, list[TrainSummary]] = {}
        for code in arv_codes:
            item = items.get(code) or {}
            status = item.get("status")
            if status in (401, 403, 429):
                raise CheckBlockedError(f"API returned HTTP {status}: {item.get('rawSnippet')}")
            if status != 200 or not item.get("body"):
                raise RuntimeError(f"Unexpected response status={status} for {code}: {item}")
            body = item["body"]
            if body.get("error"):
                raise RuntimeError(f"API error payload for {code}: {body.get('error')}")
            parsed[code] = _parse_trains(body)
        return parsed

    def fetch_trains(
        self, target_date: str, dep_code: str, arv_code: str
    ) -> list[TrainSummary]:
        """Fetch train availability for one destination date, recovering session if stale."""
        return self.fetch_trains_batch(target_date, dep_code, [arv_code])[arv_code]

    def reset(self) -> None:
        """Close and clear the underlying browser instance."""
        if self._driver is not None:
            try:
                self._driver.quit()
            except Exception:
                pass
            self._driver = None

    def close(self) -> None:
        """Alias for reset()."""
        self.reset()
