#!/usr/bin/env python3
"""Check exact VINs on NHTSA's recall website with Selenium.

This is a human-in-the-loop browser workflow. Selenium enters each VIN and
clicks Search. If NHTSA presents reCAPTCHA, blocks the automated submission,
or returns a transient page error, the script pauses so the user can complete
the verification or retry the Search button in the visible browser.

The script does not bypass, solve, disable, or outsource reCAPTCHA.

Install:
    python -m pip install "selenium>=4.20,<5"

Examples:
    python nhtsa_vin_recalls.py 1M8GDM9AXKP042788
    python nhtsa_vin_recalls.py --input vins.txt --output recalls.json
    python nhtsa_vin_recalls.py --input fleet.csv --vin-column VIN

Input formats:
    .txt: one VIN per line; blank lines and lines beginning with # are ignored.
    .csv: a header row containing the column selected with --vin-column.

The browser must remain visible. Chrome or Edge and an internet connection are
required. Selenium Manager normally obtains the matching browser driver.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


NHTSA_RECALLS_URL = "https://www.nhtsa.gov/recalls"
VIN_INPUT_ID = "ymm-vin-recalls-search-input"
RESULT_CONTAINER_ID = "js-teleport-results-vehicle"
VIN_PATTERN = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
SITE_ERROR_PATTERNS = (
    "an unknown error occurred",
    "unable to complete your request",
    "please try again later",
    "request could not be completed",
)

FIELD_LABELS = (
    ("manufacturer_recall_number", "Manufacturer Recall Number"),
    ("nhtsa_recall_number", "NHTSA Recall Number"),
    ("recall_status", "Recall Status"),
    ("recall_date", "Recall Date"),
    ("summary", "Summary"),
    ("safety_risk", "Safety Risk"),
    ("remedy", "Remedy"),
    ("manufacturer_notes", "Manufacturer's Notes"),
    ("manufacturer_notes", "Manufacturer’s Notes"),
)


class UserStopped(RuntimeError):
    """Raised when the user elects to stop the VIN loop."""


def normalize_vin(value: str | None) -> str:
    return re.sub(r"[\s-]+", "", value or "").upper()


def validate_vin(vin: str) -> str | None:
    if len(vin) != 17:
        return "VIN must contain exactly 17 characters"
    if not VIN_PATTERN.fullmatch(vin):
        return "VIN may contain letters and digits, but not I, O, or Q"
    return None


def unique_in_order(values: Iterable[str | None]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        vin = normalize_vin(value)
        if vin and vin not in seen:
            seen.add(vin)
            result.append(vin)
    return result


def read_vins(path: Path, vin_column: str) -> list[str]:
    if not path.exists():
        raise ValueError(f"Input file does not exist: {path}")

    if path.suffix.casefold() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise ValueError("CSV input has no header row")

            exact = {name: name for name in reader.fieldnames}
            folded = {name.casefold(): name for name in reader.fieldnames}
            actual_column = exact.get(vin_column) or folded.get(vin_column.casefold())
            if actual_column is None:
                available = ", ".join(reader.fieldnames)
                raise ValueError(
                    f"CSV column {vin_column!r} was not found. Available: {available}"
                )
            return unique_in_order(row.get(actual_column, "") for row in reader)

    with path.open("r", encoding="utf-8-sig") as handle:
        return unique_in_order(
            line for line in handle if line.strip() and not line.lstrip().startswith("#")
        )


def clean_lines(text: str) -> list[str]:
    return [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]


def match_label(line: str) -> tuple[str, str] | None:
    """Return (field key, same-line value) when a result label is found."""
    folded = line.casefold()
    for key, label in FIELD_LABELS:
        label_folded = label.casefold()
        if folded == label_folded:
            return key, ""
        for separator in (":", " - "):
            prefix = label_folded + separator
            if folded.startswith(prefix):
                return key, line[len(label) + len(separator) :].strip()
        if folded.startswith(label_folded + " "):
            return key, line[len(label) :].strip()
    return None


def append_field(record: dict[str, str], key: str, value: str) -> None:
    if not value:
        return
    if record.get(key):
        record[key] = f"{record[key]} {value}".strip()
    else:
        record[key] = value


def parse_recall_cards(text: str) -> list[dict[str, str]]:
    """Parse NHTSA's visible labeled recall cards into dictionaries.

    The raw result text is also retained in the outer result, so a future NHTSA
    markup change does not discard the returned information.
    """
    records: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    current_key: str | None = None
    pending_date: str | None = None
    date_pattern = re.compile(
        r"^(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|"
        r"Dec(?:ember)?)\s+\d{1,2},?\s+\d{4}$",
        re.IGNORECASE,
    )

    for line in clean_lines(text):
        label_match = match_label(line)
        if label_match:
            key, value = label_match
            if key == "manufacturer_recall_number" and current:
                if current.get("manufacturer_recall_number") or current.get(
                    "nhtsa_recall_number"
                ):
                    records.append(current)
                    current = None
            if current is None:
                current = {}
                if pending_date:
                    current["recall_date"] = pending_date
                    pending_date = None
            current_key = key
            append_field(current, key, value)
            continue

        if date_pattern.fullmatch(line):
            if current is None:
                pending_date = line
            elif "recall_date" not in current:
                current["recall_date"] = line
            continue

        if current is not None and current_key is not None:
            append_field(current, current_key, line)

    if current and (
        current.get("manufacturer_recall_number") or current.get("nhtsa_recall_number")
    ):
        records.append(current)

    return records


def parse_open_recall_count(text: str, parsed_count: int) -> int:
    patterns = (
        r"(\d+)\s+unrepaired\s+recalls?\s+associated\s+with\s+this\s+vin",
        r"(\d+)\s+open\s+recalls?",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return parsed_count


def is_site_error(text: str) -> bool:
    lowered = text.casefold()
    return any(pattern in lowered for pattern in SITE_ERROR_PATTERNS)


def parse_result(vin: str, text: str) -> dict[str, Any]:
    recalls = parse_recall_cards(text)
    open_count = parse_open_recall_count(text, len(recalls))
    result: dict[str, Any] = {
        "vin": vin,
        "status": "ok",
        "lookup_scope": "exact_vin_open_unrepaired",
        "vin_specific": True,
        "source": "NHTSA VIN recall website",
        "open_recall_count": open_count,
        "recalls": recalls,
        "raw_result_text": text.strip(),
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
    }
    if is_site_error(text):
        result["status"] = "site_error"
        result["error"] = text.strip()
    elif open_count > len(recalls):
        result["parse_warning"] = (
            f"NHTSA reported {open_count} open recall(s), but only {len(recalls)} "
            "structured card(s) could be parsed. See raw_result_text."
        )
    return result


def load_selenium() -> dict[str, Any]:
    try:
        from selenium import webdriver
        from selenium.common.exceptions import (
            ElementClickInterceptedException,
            TimeoutException,
            WebDriverException,
        )
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait
    except ModuleNotFoundError as error:
        raise RuntimeError(
            'Selenium is not installed. Run: python -m pip install "selenium>=4.20,<5"'
        ) from error

    return {
        "webdriver": webdriver,
        "By": By,
        "EC": EC,
        "WebDriverWait": WebDriverWait,
        "TimeoutException": TimeoutException,
        "ElementClickInterceptedException": ElementClickInterceptedException,
        "WebDriverException": WebDriverException,
    }


def build_driver(browser_name: str, profile_dir: Path | None, deps: dict[str, Any]) -> Any:
    webdriver = deps["webdriver"]
    if browser_name == "edge":
        options = webdriver.EdgeOptions()
        if profile_dir:
            options.add_argument(f"--user-data-dir={profile_dir.resolve()}")
        options.add_argument("--start-maximized")
        return webdriver.Edge(options=options)

    options = webdriver.ChromeOptions()
    if profile_dir:
        options.add_argument(f"--user-data-dir={profile_dir.resolve()}")
    options.add_argument("--start-maximized")
    return webdriver.Chrome(options=options)


def wait_for_nonempty_result(
    driver: Any, timeout: float, deps: dict[str, Any]
) -> str | None:
    By = deps["By"]
    WebDriverWait = deps["WebDriverWait"]
    TimeoutException = deps["TimeoutException"]

    def result_text_if_present(active_driver: Any) -> str | bool:
        try:
            text = active_driver.find_element(By.ID, RESULT_CONTAINER_ID).text.strip()
            return text if text else False
        except Exception:
            return False

    try:
        value = WebDriverWait(driver, timeout).until(result_text_if_present)
        return str(value).strip()
    except TimeoutException:
        return None


def manual_action(vin: str, reason: str) -> str:
    print("\nAction required in the browser", file=sys.stderr)
    print(f"VIN: {vin}", file=sys.stderr)
    print(reason, file=sys.stderr)
    print(
        "Complete any reCAPTCHA and click Search. Wait until the recall result is "
        "visible, then return here.",
        file=sys.stderr,
    )
    try:
        return input("Press Enter to capture, type s to skip, or q to stop: ").strip().lower()
    except EOFError as error:
        raise UserStopped("Interactive input is unavailable") from error


def lookup_one_vin(
    driver: Any,
    vin: str,
    deps: dict[str, Any],
    *,
    automatic_wait: float,
    result_timeout: float,
    manual_submit: bool,
    attempts: int,
) -> dict[str, Any]:
    By = deps["By"]
    EC = deps["EC"]
    WebDriverWait = deps["WebDriverWait"]
    ElementClickInterceptedException = deps["ElementClickInterceptedException"]

    last_text = ""
    for attempt in range(1, attempts + 1):
        driver.get(NHTSA_RECALLS_URL)
        vin_input = WebDriverWait(driver, result_timeout).until(
            EC.element_to_be_clickable((By.ID, VIN_INPUT_ID))
        )
        vin_input.clear()
        vin_input.send_keys(vin)
        driver.execute_script(
            "arguments[0].scrollIntoView({block: 'center'});", vin_input
        )

        if manual_submit:
            choice = manual_action(vin, "The VIN has been entered for you.")
            if choice == "q":
                raise UserStopped("Stopped by user")
            if choice == "s":
                return {
                    "vin": vin,
                    "status": "skipped",
                    "lookup_scope": "exact_vin_open_unrepaired",
                    "vin_specific": True,
                    "open_recall_count": 0,
                    "recalls": [],
                }
        else:
            search_button = vin_input.find_element(
                By.XPATH,
                "./ancestor::form[1]//button[contains(@class, 'recaptcha-btn')]",
            )
            try:
                WebDriverWait(driver, result_timeout).until(
                    lambda _: search_button.is_enabled()
                )
                search_button.click()
            except ElementClickInterceptedException:
                pass

            text = wait_for_nonempty_result(driver, automatic_wait, deps)
            if text and not is_site_error(text):
                return parse_result(vin, text)
            last_text = text or ""

            reason = (
                f"NHTSA returned: {last_text}"
                if last_text
                else "The automated Search did not produce a result."
            )
            choice = manual_action(vin, reason)
            if choice == "q":
                raise UserStopped("Stopped by user")
            if choice == "s":
                return {
                    "vin": vin,
                    "status": "skipped",
                    "lookup_scope": "exact_vin_open_unrepaired",
                    "vin_specific": True,
                    "open_recall_count": 0,
                    "recalls": [],
                }

        text = wait_for_nonempty_result(driver, result_timeout, deps)
        if text and not is_site_error(text):
            return parse_result(vin, text)
        last_text = text or last_text
        print(
            f"Attempt {attempt}/{attempts} did not produce a usable result.",
            file=sys.stderr,
        )

    return {
        "vin": vin,
        "status": "site_error" if last_text else "timeout",
        "lookup_scope": "exact_vin_open_unrepaired",
        "vin_specific": True,
        "open_recall_count": 0,
        "recalls": [],
        "raw_result_text": last_text,
        "error": last_text or "No NHTSA result appeared before the timeout",
    }


def lookup_vins(
    driver: Any, vins: list[str], deps: dict[str, Any], args: argparse.Namespace
) -> tuple[list[dict[str, Any]], bool]:
    results: list[dict[str, Any]] = []
    stopped_early = False
    total = len(vins)

    for index, vin in enumerate(vins, start=1):
        print(f"[{index}/{total}] {vin}", file=sys.stderr)
        validation_error = validate_vin(vin)
        if validation_error:
            results.append(
                {
                    "vin": vin,
                    "status": "invalid_vin",
                    "lookup_scope": "exact_vin_open_unrepaired",
                    "vin_specific": True,
                    "open_recall_count": 0,
                    "recalls": [],
                    "error": validation_error,
                }
            )
            continue

        try:
            results.append(
                lookup_one_vin(
                    driver,
                    vin,
                    deps,
                    automatic_wait=args.automatic_wait,
                    result_timeout=args.result_timeout,
                    manual_submit=args.manual_submit,
                    attempts=args.attempts,
                )
            )
        except UserStopped:
            stopped_early = True
            break
        except deps["WebDriverException"] as error:
            results.append(
                {
                    "vin": vin,
                    "status": "browser_error",
                    "lookup_scope": "exact_vin_open_unrepaired",
                    "vin_specific": True,
                    "open_recall_count": 0,
                    "recalls": [],
                    "error": str(error),
                }
            )

        if index < total and args.delay:
            time.sleep(args.delay)

    return results, stopped_early


def write_results(results: list[dict[str, Any]], output: Path | None) -> None:
    rendered = json.dumps(results, indent=2, ensure_ascii=False) + "\n"
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
        print(f"Wrote {len(results)} result(s) to {output}", file=sys.stderr)
    else:
        sys.stdout.write(rendered)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Enter exact VINs on NHTSA's recall website with Selenium and save "
            "the displayed open-recall results."
        )
    )
    parser.add_argument("vins", nargs="*", help="One or more 17-character VINs")
    parser.add_argument("--input", type=Path, help="A .txt or .csv file of VINs")
    parser.add_argument(
        "--vin-column",
        default="vin",
        help="VIN column name for CSV input (default: vin)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Write the JSON array to this file; otherwise print it to stdout",
    )
    parser.add_argument(
        "--browser",
        choices=("chrome", "edge"),
        default="chrome",
        help="Visible browser to control (default: chrome)",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        help="Optional dedicated Chrome/Edge profile directory",
    )
    parser.add_argument(
        "--manual-submit",
        action="store_true",
        help="Enter each VIN but always let you complete verification and click Search",
    )
    parser.add_argument(
        "--automatic-wait",
        type=float,
        default=10.0,
        help="Seconds to wait for an automatic result before prompting (default: 10)",
    )
    parser.add_argument(
        "--result-timeout",
        type=float,
        default=45.0,
        help="Seconds to wait for the page/form after user confirmation (default: 45)",
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=2,
        help="Maximum page attempts per VIN (default: 2)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help="Seconds between VINs (default: 2)",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    vin_values = list(args.vins)
    if args.input:
        try:
            vin_values.extend(read_vins(args.input, args.vin_column))
        except (OSError, ValueError) as error:
            parser.error(str(error))

    vins = unique_in_order(vin_values)
    if not vins:
        parser.error("provide at least one VIN or use --input")
    if (
        args.automatic_wait <= 0
        or args.result_timeout <= 0
        or args.attempts <= 0
        or args.delay < 0
    ):
        parser.error("waits/attempts must be positive and --delay cannot be negative")

    try:
        deps = load_selenium()
        driver = build_driver(args.browser, args.profile_dir, deps)
    except Exception as error:
        # The broad startup handler gives a useful message for Selenium Manager,
        # browser installation, profile locking, and driver startup failures.
        print(f"Could not start Selenium: {error}", file=sys.stderr)
        return 2

    results: list[dict[str, Any]] = []
    stopped_early = False
    try:
        results, stopped_early = lookup_vins(driver, vins, deps, args)
    except KeyboardInterrupt:
        stopped_early = True
        print("\nStopped by keyboard interrupt; saving completed results.", file=sys.stderr)
    finally:
        try:
            driver.quit()
        except Exception as error:
            print(f"Browser did not close cleanly: {error}", file=sys.stderr)

    try:
        write_results(results, args.output)
    except OSError as error:
        print(f"Could not write results: {error}", file=sys.stderr)
        return 2

    all_ok = len(results) == len(vins) and all(
        item["status"] == "ok" for item in results
    )
    return 0 if all_ok and not stopped_early else 1


if __name__ == "__main__":
    raise SystemExit(main())
