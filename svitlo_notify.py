#!/usr/bin/env python3
"""Monitor Yasno outage schedule and send Telegram alerts before off/on events."""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
YASNO_URL = (
    "https://app.yasno.ua/api/blackout-service/public/shutdowns/"
    "regions/3/dsos/301/planned-outages"
)
ADDRESS_LABEL = "Дніпро, вул. Терещенківська, 26 (ДнЕМ)"
STATUS_LABELS = {
    "ScheduleApplies": "действует график",
    "WaitingForSchedule": "ожидается график",
    "EmergencyShutdowns": "экстренные отключения",
}
PRUNE_DAYS = 3
WINDOW_BUFFER_MINUTES = 2
DAEMON_INTERVAL_SECONDS = 60


def load_dotenv(path: Path) -> None:
    """Load simple KEY=VALUE pairs from .env without overriding existing env vars."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def get_config() -> dict[str, Any]:
    load_dotenv(SCRIPT_DIR / ".env")
    state_raw = os.environ.get("STATE_FILE", "state.json").strip() or "state.json"
    state_path = Path(state_raw)
    if not state_path.is_absolute():
        state_path = SCRIPT_DIR / state_path
    try:
        notify_before = int(os.environ.get("NOTIFY_BEFORE_MINUTES", "15"))
    except ValueError as exc:
        raise ValueError("NOTIFY_BEFORE_MINUTES must be an integer") from exc
    return {
        "bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        "chat_id": os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        "group_key": os.environ.get("GROUP_KEY", "14.1").strip() or "14.1",
        "notify_before": notify_before,
        "state_path": state_path,
    }


def fetch_group_schedule(group_key: str) -> dict[str, Any]:
    req = urllib.request.Request(
        YASNO_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": "svitlo-notify/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, dict) or group_key not in data:
        available = ", ".join(sorted(data.keys())) if isinstance(data, dict) else "n/a"
        raise KeyError(
            f"Group '{group_key}' not found in Yasno response. Available: {available}"
        )
    return data[group_key]


def parse_definite_intervals(group_data: dict[str, Any]) -> list[tuple[datetime, datetime]]:
    """Parse and merge contiguous Definite outage intervals across today and tomorrow."""
    raw_intervals: list[tuple[datetime, datetime]] = []
    for day_key in ("today", "tomorrow"):
        day = group_data.get(day_key)
        if not isinstance(day, dict):
            continue
        if day.get("status") != "ScheduleApplies":
            continue
        date_str = day.get("date")
        if not date_str:
            continue
        base_dt = datetime.fromisoformat(date_str)
        for slot in day.get("slots") or []:
            if slot.get("type") != "Definite":
                continue
            start_min = int(slot["start"])
            end_min = int(slot["end"])
            if end_min <= start_min:
                continue
            raw_intervals.append(
                (base_dt + timedelta(minutes=start_min), base_dt + timedelta(minutes=end_min))
            )

    if not raw_intervals:
        return []

    raw_intervals.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[datetime, datetime]] = [raw_intervals[0]]
    for start_dt, end_dt in raw_intervals[1:]:
        prev_start, prev_end = merged[-1]
        if start_dt <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end_dt))
        else:
            merged.append((start_dt, end_dt))
    return merged


def build_events(intervals: list[tuple[datetime, datetime]]) -> list[tuple[str, datetime]]:
    events: list[tuple[str, datetime]] = []
    for start_dt, end_dt in intervals:
        events.append(("off", start_dt))
        events.append(("on", end_dt))
    events.sort(key=lambda pair: pair[1])
    return events


def get_reference_now(group_data: dict[str, Any]) -> datetime:
    for day_key in ("today", "tomorrow"):
        day = group_data.get(day_key)
        if isinstance(day, dict) and day.get("date"):
            tz = datetime.fromisoformat(day["date"]).tzinfo
            if tz is not None:
                return datetime.now(tz=tz)
    return datetime.now(tz=timezone.utc)


def load_state(state_path: Path) -> dict[str, str]:
    if not state_path.is_file():
        return {}
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(payload, dict) and isinstance(payload.get("sent"), dict):
        return {str(k): str(v) for k, v in payload["sent"].items()}
    return {}


def save_state(state_path: Path, sent: dict[str, str], now: datetime) -> None:
    cutoff = now - timedelta(days=PRUNE_DAYS)
    pruned: dict[str, str] = {}
    for key, sent_at_str in sent.items():
        keep = True
        ts_str = key.split("|", 1)[1] if "|" in key else sent_at_str
        try:
            dt = datetime.fromisoformat(ts_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=now.tzinfo)
            if dt < cutoff:
                keep = False
        except ValueError:
            keep = False
        if keep:
            pruned[key] = sent_at_str

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"sent": pruned}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    if not bot_token or not chat_id:
        raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    body = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")


def format_event_message(
    event_type: str, event_dt: datetime, minutes_left: float, group_key: str, now: datetime
) -> str:
    mins = max(1, round(minutes_left))
    time_str = event_dt.strftime("%H:%M")
    date_note = ""
    if event_dt.date() != now.date():
        date_note = f" ({event_dt.strftime('%d.%m')})"
    if event_type == "off":
        header = "⚡ <b>Скоро отключение света</b>"
        action = f"Отключение в <b>{time_str}{date_note}</b> (через ~{mins} мин.)"
    else:
        header = "💡 <b>Скоро включение света</b>"
        action = f"Включение в <b>{time_str}{date_note}</b> (через ~{mins} мин.)"
    return (
        f"{header}\n"
        f"{action}\n"
        f"Адрес: {html.escape(ADDRESS_LABEL)}\n"
        f"Группа: <code>{html.escape(group_key)}</code>"
    )


def format_day_lines(day: dict[str, Any] | None, label: str) -> list[str]:
    if not isinstance(day, dict):
        return [f"<b>{label}:</b> нет данных"]
    date_str = day.get("date")
    date_label = ""
    base_dt = None
    if date_str:
        base_dt = datetime.fromisoformat(date_str)
        date_label = f" ({base_dt.strftime('%d.%m')})"
    status = day.get("status", "unknown")
    status_ru = STATUS_LABELS.get(status, status)
    if status != "ScheduleApplies" or base_dt is None:
        return [f"<b>{label}{date_label}:</b> {html.escape(status_ru)}"]

    slots: list[tuple[datetime, datetime]] = []
    for slot in day.get("slots") or []:
        if slot.get("type") != "Definite":
            continue
        start_min = int(slot["start"])
        end_min = int(slot["end"])
        if end_min <= start_min:
            continue
        slots.append(
            (base_dt + timedelta(minutes=start_min), base_dt + timedelta(minutes=end_min))
        )
    slots.sort(key=lambda pair: pair[0])
    merged: list[tuple[datetime, datetime]] = []
    for start_dt, end_dt in slots:
        if merged and start_dt <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end_dt))
        else:
            merged.append((start_dt, end_dt))

    if not merged:
        return [f"<b>{label}{date_label}:</b> отключений не запланировано"]
    lines = [f"<b>{label}{date_label}:</b> {html.escape(status_ru)}"]
    for start_dt, end_dt in merged:
        end_fmt = "24:00" if end_dt.date() > base_dt.date() and end_dt.hour == 0 and end_dt.minute == 0 else end_dt.strftime("%H:%M")
        lines.append(f"  • {start_dt.strftime('%H:%M')}–{end_fmt}")
    return lines


def format_schedule_summary(group_key: str, group_data: dict[str, Any], header: str) -> str:
    lines = [
        f"<b>{html.escape(header)}</b>",
        f"Адрес: {html.escape(ADDRESS_LABEL)}",
        f"Группа: <code>{html.escape(group_key)}</code>",
        "",
    ]
    lines.extend(format_day_lines(group_data.get("today"), "Сегодня"))
    lines.extend(format_day_lines(group_data.get("tomorrow"), "Завтра"))
    updated = group_data.get("updatedOn")
    if updated:
        lines.append("")
        lines.append(f"Обновлено: <code>{html.escape(str(updated))}</code>")
    return "\n".join(lines)


def print_console_schedule(
    group_key: str,
    group_data: dict[str, Any],
    intervals: list[tuple[datetime, datetime]],
    now: datetime,
) -> None:
    print(f"Группа: {group_key} | {ADDRESS_LABEL}")
    print(f"Текущее время: {now.strftime('%Y-%m-%d %H:%M:%S %Z')}")
    print(f"Обновлено в Yasno: {group_data.get('updatedOn', 'n/a')}")
    for day_key, label in (("today", "Сегодня"), ("tomorrow", "Завтра")):
        day = group_data.get(day_key) or {}
        status = day.get("status", "unknown")
        date_str = day.get("date", "")
        date_part = datetime.fromisoformat(date_str).strftime("%d.%m.%Y") if date_str else "n/a"
        print(f"  {label} ({date_part}): {STATUS_LABELS.get(status, status)}")
    if intervals:
        print("Объединенные интервалы отключений (Definite):")
        for start_dt, end_dt in intervals:
            print(f"  • {start_dt.strftime('%d.%m %H:%M')} -> {end_dt.strftime('%d.%m %H:%M')}")
    else:
        print("Объединенные интервалы отключений (Definite): нет")


def run_check(cfg: dict[str, Any], dry_run: bool = False) -> None:
    group_key = cfg["group_key"]
    notify_before = cfg["notify_before"]
    state_path: Path = cfg["state_path"]

    group_data = fetch_group_schedule(group_key)
    now = get_reference_now(group_data)
    intervals = parse_definite_intervals(group_data)
    events = build_events(intervals)
    sent = load_state(state_path)

    if dry_run:
        print_console_schedule(group_key, group_data, intervals, now)

    window_max = notify_before + WINDOW_BUFFER_MINUTES
    matched = 0
    state_changed = False

    for event_type, event_dt in events:
        minutes_left = (event_dt - now).total_seconds() / 60.0
        key = f"{event_type}|{event_dt.isoformat()}"
        if not (1 <= minutes_left <= window_max):
            continue
        matched += 1
        if key in sent:
            print(f"[SKIP] Уже отправлено: {key}")
            continue
        msg = format_event_message(event_type, event_dt, minutes_left, group_key, now)
        if dry_run:
            print(f"\n[DRY-RUN] Было бы отправлено уведомление ({key}, осталось {minutes_left:.1f} мин.):")
            print(msg)
        else:
            send_telegram_message(cfg["bot_token"], cfg["chat_id"], msg)
            sent[key] = now.isoformat()
            state_changed = True
            print(f"[SENT] {key} (осталось {minutes_left:.1f} мин.)")

    if dry_run:
        if matched == 0:
            print(
                f"\nНет событий в окне уведомления (1..{window_max} мин. до события)."
            )
    else:
        if state_changed or state_path.is_file():
            save_state(state_path, sent, now)
        if matched == 0:
            print(
                f"[OK] {now.strftime('%Y-%m-%d %H:%M:%S')} — группа {group_key}, "
                f"событий в окне 1..{window_max} мин. нет."
            )


def run_test(cfg: dict[str, Any]) -> None:
    group_key = cfg["group_key"]
    group_data = fetch_group_schedule(group_key)
    msg = format_schedule_summary(
        group_key, group_data, "🔔 Тест уведомлений Yasno"
    )
    send_telegram_message(cfg["bot_token"], cfg["chat_id"], msg)
    print(f"[OK] Тестовое сообщение отправлено в чат {cfg['chat_id']}.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Telegram notifications before Yasno power outages/restorations."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch schedule and show notifications that would be sent without calling Telegram.",
    )
    mode.add_argument(
        "--test",
        action="store_true",
        help="Send a test Telegram message with today's schedule.",
    )
    mode.add_argument(
        "--daemon",
        action="store_true",
        help=f"Run continuously, checking every {DAEMON_INTERVAL_SECONDS} seconds.",
    )
    args = parser.parse_args()

    try:
        cfg = get_config()
        if args.dry_run:
            run_check(cfg, dry_run=True)
        elif args.test:
            run_test(cfg)
        elif args.daemon:
            print(
                f"Запущен режим --daemon (группа {cfg['group_key']}, "
                f"за {cfg['notify_before']} мин., интервал {DAEMON_INTERVAL_SECONDS} сек.)."
            )
            while True:
                try:
                    run_check(cfg, dry_run=False)
                except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError, KeyError) as exc:
                    print(f"[ERROR] {exc}", file=sys.stderr)
                time.sleep(DAEMON_INTERVAL_SECONDS)
        else:
            run_check(cfg, dry_run=False)
    except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError, KeyError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
