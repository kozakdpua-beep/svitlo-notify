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
WINDOW_BUFFER_MINUTES = 5
DAEMON_INTERVAL_SECONDS = 60
BOT_COMMANDS = [
    {"command": "today", "description": "График на сегодня"},
    {"command": "tomorrow", "description": "График на завтра"},
    {"command": "next", "description": "Ближайшее событие"},
    {"command": "schedule", "description": "График на сегодня и завтра"},
    {"command": "notify", "description": "Время уведомления (напр. /notify 30)"},
]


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
        notify_before = int(os.environ.get("NOTIFY_BEFORE_MINUTES", "60"))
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


def load_state(state_path: Path) -> dict[str, Any]:
    default_state: dict[str, Any] = {
        "sent": {},
        "last_update_id": None,
        "notify_before_minutes": None,
    }
    if not state_path.is_file():
        return default_state
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default_state
    if not isinstance(payload, dict):
        return default_state
    sent_raw = payload.get("sent")
    sent = (
        {str(k): str(v) for k, v in sent_raw.items()}
        if isinstance(sent_raw, dict)
        else {}
    )
    last_update_raw = payload.get("last_update_id")
    last_update_id = int(last_update_raw) if isinstance(last_update_raw, int) else None
    notify_raw = payload.get("notify_before_minutes")
    notify_before_minutes = (
        int(notify_raw)
        if isinstance(notify_raw, int) and not isinstance(notify_raw, bool) and 1 <= notify_raw <= 240
        else None
    )
    return {
        "sent": sent,
        "last_update_id": last_update_id,
        "notify_before_minutes": notify_before_minutes,
    }


def save_state(state_path: Path, state: dict[str, Any], now: datetime) -> None:
    cutoff = now - timedelta(days=PRUNE_DAYS)
    sent: dict[str, str] = state.get("sent", {})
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

    out_payload: dict[str, Any] = {"sent": pruned}
    if isinstance(state.get("last_update_id"), int):
        out_payload["last_update_id"] = state["last_update_id"]
    if isinstance(state.get("notify_before_minutes"), int):
        out_payload["notify_before_minutes"] = state["notify_before_minutes"]

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def telegram_api_call(
    bot_token: str, method: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not bot_token:
        raise ValueError("TELEGRAM_BOT_TOKEN must be set")
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST" if payload is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error ({method}): {result}")
    return result


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    if not bot_token or not chat_id:
        raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
    telegram_api_call(
        bot_token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    )


def register_bot_commands(bot_token: str) -> None:
    telegram_api_call(bot_token, "setMyCommands", {"commands": BOT_COMMANDS})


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


def format_schedule_summary(
    group_key: str,
    group_data: dict[str, Any],
    header: str,
    include_commands: bool = False,
) -> str:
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
    if include_commands:
        lines.extend(["", format_commands_help()])
    return "\n".join(lines)


def format_single_day_message(
    group_key: str, group_data: dict[str, Any], day_key: str, label: str
) -> str:
    lines = [
        f"<b>📅 График на {label.lower()}</b>",
        f"Адрес: {html.escape(ADDRESS_LABEL)}",
        f"Группа: <code>{html.escape(group_key)}</code>",
        "",
    ]
    lines.extend(format_day_lines(group_data.get(day_key), label))
    updated = group_data.get("updatedOn")
    if updated:
        lines.append("")
        lines.append(f"Обновлено: <code>{html.escape(str(updated))}</code>")
    return "\n".join(lines)


def format_duration_ru(minutes_total: float) -> str:
    mins = max(1, round(minutes_total))
    hours, rem = divmod(mins, 60)
    if hours and rem:
        return f"{hours} ч. {rem} мин."
    if hours:
        return f"{hours} ч."
    return f"{rem} мин."


def format_next_event_message(
    events: list[tuple[str, datetime]], now: datetime, group_key: str
) -> str:
    upcoming = [(etype, edt) for etype, edt in events if edt > now]
    if not upcoming:
        return (
            "<b>ℹ️ Ближайших событий нет</b>\n"
            f"Адрес: {html.escape(ADDRESS_LABEL)}\n"
            f"Группа: <code>{html.escape(group_key)}</code>\n"
            "В доступном графике плановые отключения/включения не найдены."
        )
    event_type, event_dt = upcoming[0]
    minutes_left = (event_dt - now).total_seconds() / 60.0
    time_str = event_dt.strftime("%H:%M")
    date_note = f" ({event_dt.strftime('%d.%m')})" if event_dt.date() != now.date() else ""
    duration_str = format_duration_ru(minutes_left)
    if event_type == "off":
        header = "⚡ <b>Ближайшее событие: отключение</b>"
        action = f"Отключение в <b>{time_str}{date_note}</b> (через ~{duration_str})"
    else:
        header = "💡 <b>Ближайшее событие: включение</b>"
        action = f"Включение в <b>{time_str}{date_note}</b> (через ~{duration_str})"
    return (
        f"{header}\n"
        f"{action}\n"
        f"Адрес: {html.escape(ADDRESS_LABEL)}\n"
        f"Группа: <code>{html.escape(group_key)}</code>"
    )


def format_commands_help() -> str:
    return "\n".join(
        [
            "<b>Быстрые команды:</b>",
            "/today — график на сегодня",
            "/tomorrow — график на завтра",
            "/next — ближайшее событие",
            "/schedule — график на сегодня и завтра",
            "/notify [мин] — настроить время уведомления (напр. /notify 30)",
        ]
    )


def process_telegram_commands(
    cfg: dict[str, Any],
    group_data: dict[str, Any],
    events: list[tuple[str, datetime]],
    now: datetime,
    state: dict[str, Any],
) -> bool:
    bot_token: str = cfg["bot_token"]
    chat_id: str = cfg["chat_id"]
    group_key: str = cfg["group_key"]
    if not bot_token or not chat_id:
        return False

    payload: dict[str, Any] = {"timeout": 0, "allowed_updates": ["message"]}
    last_update_id = state.get("last_update_id")
    if isinstance(last_update_id, int):
        payload["offset"] = last_update_id + 1

    try:
        result = telegram_api_call(bot_token, "getUpdates", payload)
    except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError) as exc:
        print(f"[WARN] Не удалось получить команды Telegram: {exc}", file=sys.stderr)
        return False

    updates = result.get("result") or []
    if not updates:
        return False

    state_changed = False
    max_update_id = last_update_id
    pending_commands: list[tuple[str, list[str]]] = []
    for upd in updates:
        upd_id = upd.get("update_id")
        if isinstance(upd_id, int):
            if max_update_id is None or upd_id > max_update_id:
                max_update_id = upd_id
                state_changed = True
        msg = upd.get("message")
        if not isinstance(msg, dict):
            continue
        chat = msg.get("chat") or {}
        if str(chat.get("id", "")) != chat_id:
            continue
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        if cmd in ("/today", "/tomorrow", "/next", "/schedule", "/start", "/help", "/notify"):
            pending_commands.append((cmd, parts))

    has_other_commands = any(cmd != "/start" for cmd, _ in pending_commands)
    deduped_rev: list[tuple[str, list[str]]] = []
    seen_cmds: set[str] = set()
    for cmd, parts in reversed(pending_commands):
        if cmd == "/start" and has_other_commands:
            continue
        if cmd in seen_cmds:
            continue
        seen_cmds.add(cmd)
        deduped_rev.append((cmd, parts))
    commands_to_run = list(reversed(deduped_rev))

    for cmd, parts in commands_to_run:
        if cmd == "/today":
            reply = format_single_day_message(group_key, group_data, "today", "Сегодня")
        elif cmd == "/tomorrow":
            reply = format_single_day_message(group_key, group_data, "tomorrow", "Завтра")
        elif cmd == "/next":
            reply = format_next_event_message(events, now, group_key)
        elif cmd in ("/schedule", "/start", "/help"):
            reply = format_schedule_summary(
                group_key,
                group_data,
                "📅 График отключений Yasno",
                include_commands=True,
            )
        elif cmd == "/notify":
            current = state.get("notify_before_minutes") or cfg["notify_before"]
            if len(parts) < 2:
                reply = (
                    f"⏱ Сейчас уведомления приходят за <b>{current} мин.</b> до события.\n"
                    "Чтобы изменить, отправьте:\n"
                    "<code>/notify 15</code>\n"
                    "<code>/notify 30</code>\n"
                    "<code>/notify 60</code>"
                )
            else:
                try:
                    minutes = int(parts[1])
                    if not (1 <= minutes <= 240):
                        raise ValueError("out of range")
                except ValueError:
                    reply = "Укажите число от 1 до 240, например: <code>/notify 30</code>"
                else:
                    state["notify_before_minutes"] = minutes
                    state_changed = True
                    reply = (
                        f"✅ Готово! Теперь уведомления будут приходить за "
                        f"<b>{minutes} мин.</b> до отключения и включения."
                    )
        else:
            continue

        send_telegram_message(bot_token, chat_id, reply)
        print(f"[CMD] Ответ на команду {cmd}")

    if max_update_id is not None and max_update_id != last_update_id:
        state["last_update_id"] = max_update_id
        try:
            telegram_api_call(
                bot_token,
                "getUpdates",
                {"offset": max_update_id + 1, "timeout": 0},
            )
        except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError) as exc:
            print(f"[WARN] Не удалось подтвердить update_id в Telegram: {exc}", file=sys.stderr)
    return state_changed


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
    state = load_state(state_path)
    sent: dict[str, str] = state["sent"]

    state_changed = False
    if not dry_run and cfg["bot_token"] and cfg["chat_id"]:
        if process_telegram_commands(cfg, group_data, events, now, state):
            state_changed = True

    notify_before = state.get("notify_before_minutes") or cfg["notify_before"]
    window_max = notify_before + WINDOW_BUFFER_MINUTES

    if dry_run:
        print_console_schedule(group_key, group_data, intervals, now)

    matched = 0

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
            save_state(state_path, state, now)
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


def run_daemon(cfg: dict[str, Any]) -> None:
    group_key = cfg["group_key"]
    state_path: Path = cfg["state_path"]
    cmd_poll_seconds = 3
    print(
        f"Запущен режим --daemon (группа {group_key}, "
        f"за {cfg['notify_before']} мин., "
        f"обновление графика каждые {DAEMON_INTERVAL_SECONDS} сек., "
        f"опрос команд каждые {cmd_poll_seconds} сек.)."
    )
    last_schedule_fetch = 0.0
    group_data: dict[str, Any] | None = None
    intervals: list[tuple[datetime, datetime]] = []
    events: list[tuple[str, datetime]] = []

    while True:
        try:
            now_mono = time.monotonic()
            state = load_state(state_path)
            state_changed = False
            schedule_refreshed = False

            if group_data is None or (now_mono - last_schedule_fetch) >= DAEMON_INTERVAL_SECONDS:
                group_data = fetch_group_schedule(group_key)
                intervals = parse_definite_intervals(group_data)
                events = build_events(intervals)
                last_schedule_fetch = now_mono
                schedule_refreshed = True

            now = get_reference_now(group_data)
            if cfg["bot_token"] and cfg["chat_id"]:
                if process_telegram_commands(cfg, group_data, events, now, state):
                    state_changed = True

            if schedule_refreshed or state_changed:
                notify_before = state.get("notify_before_minutes") or cfg["notify_before"]
                window_max = notify_before + WINDOW_BUFFER_MINUTES
                sent: dict[str, str] = state["sent"]
                matched = 0
                for event_type, event_dt in events:
                    minutes_left = (event_dt - now).total_seconds() / 60.0
                    key = f"{event_type}|{event_dt.isoformat()}"
                    if not (1 <= minutes_left <= window_max):
                        continue
                    matched += 1
                    if key in sent:
                        continue
                    msg = format_event_message(event_type, event_dt, minutes_left, group_key, now)
                    send_telegram_message(cfg["bot_token"], cfg["chat_id"], msg)
                    sent[key] = now.isoformat()
                    state_changed = True
                    print(f"[SENT] {key} (осталось {minutes_left:.1f} мин.)")

                if schedule_refreshed and matched == 0:
                    print(
                        f"[OK] {now.strftime('%Y-%m-%d %H:%M:%S')} — группа {group_key}, "
                        f"событий в окне 1..{window_max} мин. нет."
                    )

            if state_changed or (schedule_refreshed and state_path.is_file()):
                save_state(state_path, state, now)
        except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError, KeyError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
        time.sleep(cmd_poll_seconds)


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
        "--register-commands",
        action="store_true",
        help="Register quick bot commands (/today, /tomorrow, /next, /schedule, /notify) in Telegram menu.",
    )
    mode.add_argument(
        "--daemon",
        action="store_true",
        help=f"Run continuously (schedule every {DAEMON_INTERVAL_SECONDS}s, commands every 3s).",
    )
    args = parser.parse_args()

    try:
        cfg = get_config()
        if args.dry_run:
            run_check(cfg, dry_run=True)
        elif args.test:
            run_test(cfg)
        elif args.register_commands:
            register_bot_commands(cfg["bot_token"])
            print(
                "[OK] Команды Telegram зарегистрированы: "
                "/today, /tomorrow, /next, /schedule, /notify."
            )
        elif args.daemon:
            run_daemon(cfg)
        else:
            run_check(cfg, dry_run=False)
    except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError, KeyError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
