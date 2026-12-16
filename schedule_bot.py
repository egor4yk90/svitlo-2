#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2) через JSON від vn-progr.
Джерело: https://github.com/vn-progr/gpv-voe-vinnytsia

Що робить:
  * шле в Telegram графік, коли бачить новий день;
  * шле «було -> стало», коли графік змінився;
  * попереджає за ~15 хв до вимкнення/увімкнення (точність залежить від
    того, як часто запускається скрипт).

Змінні середовища:
  TG_TOKEN  токен бота
  TG_CHAT   chat id (можна кілька через кому: "111,222")

Залежності: pip install requests tzdata
"""
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# --- Налаштування -----------------------------------------------------------
JSON_URL = (
    "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/"
    "main/data/Vinnytsiaoblenerho.json"
)
QUEUE = "GPV4.2"
QUEUE_TITLE = "4.2"
STATE_FILE = Path(__file__).with_name("state.json")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")

TZ = ZoneInfo("Europe/Kyiv")
ALERT_WINDOW = 15  # хв: за скільки до події шлемо попередження
KEEP_DAYS = 3      # скільки днів історії тримати в state.json

# Статус години -> (немає світла в 1-й половині, немає світла у 2-й половині).
# Година N у JSON = слот (N-1):00-N:00.
STATUS_HALVES = {
    "yes": (False, False),
    "no": (True, True),
    "first": (True, False),
    "second": (False, True),
    # «можливі» відключення сайт теж рахує як відключення
    "maybe": (True, True),
    "mfirst": (True, False),
    "msecond": (False, True),
}


# --- Допоміжне: час ---------------------------------------------------------
def fmt_min(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"  # 1440 -> "24:00"


def to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def day_start(ts: int) -> datetime:
    """Північ (за Києвом) того дня, до якого належить timestamp."""
    d = datetime.fromtimestamp(ts, TZ).date()
    return datetime.combine(d, datetime.min.time(), tzinfo=TZ)


def iso_of(ts: int) -> str:
    return day_start(ts).strftime("%Y-%m-%d")


def disp(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{d}.{m}.{y[2:]}"


def label_for(iso: str, now: datetime) -> str:
    delta = (date.fromisoformat(iso) - now.date()).days
    return {0: "сьогодні", 1: "завтра", -1: "вчора"}.get(delta, disp(iso))


# --- Завантаження JSON ------------------------------------------------------
def fetch_json(retries: int = 3):
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(JSON_URL, timeout=30)
            if r.status_code != 200:
                print(f"[!] HTTP {r.status_code}", file=sys.stderr)
                return None
            return r.json()
        except Exception as e:
            print(f"[!] Спроба {attempt}/{retries}: {e}", file=sys.stderr)
            if attempt < retries:
                time.sleep(5 * attempt)
    return None


# --- Парсинг графіка --------------------------------------------------------
def parse_schedule(data: dict, ts: int):
    """Список інтервалів без світла ('04:30-06:00', ...) або None, якщо даних немає."""
    queue = data.get("fact", {}).get("data", {}).get(str(ts), {}).get(QUEUE)
    if not queue:
        return None

    # 48 півгодинних слотів: True = світла немає
    slots = []
    for hour in range(1, 25):
        status = queue.get(str(hour), "yes")
        halves = STATUS_HALVES.get(status)
        if halves is None:
            print(f"[!] Невідомий статус {status!r} (година {hour}), "
                  f"рахую як відключення", file=sys.stderr)
            halves = (True, True)
        slots.extend(halves)

    # Склеюємо сусідні слоти в інтервали
    intervals, start = [], None
    for i, off in enumerate(slots + [False]):  # False в кінці закриває останній
        if off and start is None:
            start = i
        elif not off and start is not None:
            intervals.append(f"{fmt_min(start * 30)}-{fmt_min(i * 30)}")
            start = None
    return intervals


def get_timestamps(data: dict):
    """(сьогодні, наступний день) за даними JSON; наступний день може бути None."""
    fact = data.get("fact", {})
    today = fact.get("today")
    if today is None:
        return None, None
    today = int(today)
    later = sorted(
        int(k) for k in fact.get("data", {}) if str(k).isdigit() and int(k) > today
    )
    return today, (later[0] if later else None)


# --- Telegram ---------------------------------------------------------------
def send(text: str) -> bool:
    """True, якщо доставлено хоча б в один чат (або TG не налаштовано)."""
    if not TG_TOKEN or not TG_CHAT:
        print("[TG не налаштовано] " + text)
        return True

    delivered = False
    for chat_id in (c.strip() for c in TG_CHAT.split(",") if c.strip()):
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                data={"chat_id": chat_id, "text": text},
                timeout=30,
            )
            if r.ok:
                delivered = True
                print(f"[✓] Надіслано до {chat_id}")
            else:
                print(f"[✗] {chat_id}: {r.status_code} {r.text}", file=sys.stderr)
        except requests.RequestException as e:
            # не друкуємо сам e: у ньому є URL з токеном
            print(f"[✗] {chat_id}: {type(e).__name__}", file=sys.stderr)
    return delivered


# --- Форматування -----------------------------------------------------------
def total_hours(intervals) -> float:
    total = 0
    for interval in intervals:
        a, b = interval.split("-")
        total += (to_min(b) - to_min(a)) / 60
    return total


def fmt_intervals(intervals) -> str:
    return "\n".join(f"• {i}" for i in intervals) or "• відключень немає"


# --- Стан -------------------------------------------------------------------
def load_state() -> dict:
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    days, notified = raw.get("days"), raw.get("notified")
    return {
        "days": days if isinstance(days, dict) else {},
        "notified": notified if isinstance(notified, list) else [],
    }


def save_state(state: dict, now: datetime):
    keep = {
        (now.date() + timedelta(days=d)).isoformat()
        for d in range(-KEEP_DAYS, KEEP_DAYS + 1)
    }
    state["days"] = {k: v for k, v in state["days"].items() if k in keep}
    state["notified"] = [k for k in state["notified"] if k.split("|")[0] in keep]

    text = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        old = STATE_FILE.read_text(encoding="utf-8")
    except OSError:
        old = None
    if text != old:  # не чіпаємо файл без потреби, щоб не було зайвих комітів
        STATE_FILE.write_text(text, encoding="utf-8")
        print("[✓] state.json оновлено")


# --- Логіка -----------------------------------------------------------------
def process_day(state: dict, iso: str, label: str, intervals) -> None:
    """Шле повідомлення про новий/змінений графік і оновлює стан."""
    old = state["days"].get(iso)
    when = f"{label} ({disp(iso)})"
    notify = label in ("сьогодні", "завтра")
    msg = None

    if old is None:
        # Порожній графік на завтра часто означає «ще не опубліковано»
        if notify and (intervals or label == "сьогодні"):
            msg = (
                f"Черга {QUEUE_TITLE}, {when}:\n"
                f"{fmt_intervals(intervals)}\n"
                f"Усього: {total_hours(intervals):g} год без світла"
            )
    elif old != intervals and notify:
        added = [i for i in intervals if i not in old]
        removed = [i for i in old if i not in intervals]
        lines = [f"Графік {QUEUE_TITLE} змінився, {when}"]
        if added:
            lines.append("Додано:\n" + fmt_intervals(added))
        if removed:
            lines.append("Прибрано:\n" + fmt_intervals(removed))
        lines.append("Тепер:\n" + fmt_intervals(intervals))
        lines.append(f"Усього: {total_hours(intervals):g} год")
        msg = "\n".join(lines)

    if msg and not send(msg):
        return  # не доставили: стан не оновлюємо, спробуємо наступного разу
    state["days"][iso] = intervals


def check_alerts(state, now, iso, ts, intervals,
                 skip_start_midnight=False, skip_end_midnight=False):
    """Попередження за ~ALERT_WINDOW хв до вимкнення/увімкнення."""
    base = day_start(ts)
    notified = state["notified"]

    for interval in intervals:
        a, b = interval.split("-")
        s, e = to_min(a), to_min(b)

        events = []
        # Відключення, що триває через північ, не вважаємо новим вимкненням/увімкненням
        if not (s == 0 and skip_start_midnight):
            events.append(("start", base + timedelta(minutes=s), "⚡", "вимкнуть"))
        if not (e == 1440 and skip_end_midnight):
            events.append(("end", base + timedelta(minutes=e), "💡", "увімкнуть"))

        for kind, moment, emoji, verb in events:
            delta = (moment - now).total_seconds() / 60
            key = f"{iso}|{interval}|{kind}"
            if 0.5 < delta <= ALERT_WINDOW and key not in notified:
                text = f"{emoji} Через ~{round(delta)} хв {verb} світло ({interval}, {disp(iso)})"
                if send(text):
                    notified.append(key)


def main(now: datetime = None):
    now = now or datetime.now(TZ)
    state = load_state()

    data = fetch_json()
    if data is None:
        print("[!] Не вдалось завантажити JSON", file=sys.stderr)
        return

    today_ts, next_ts = get_timestamps(data)
    if today_ts is None:
        print("[!] Немає даних про сьогодні", file=sys.stderr)
        return

    # Дати беремо з самих даних, а не з годинника: якщо джерело відстає
    # після півночі, ми не видамо вчорашній графік за сьогоднішній.
    entries = []
    for ts in (today_ts, next_ts):
        if ts is None:
            continue
        intervals = parse_schedule(data, ts)
        if intervals is not None:
            entries.append((iso_of(ts), ts, intervals))

    for idx, (iso, ts, intervals) in enumerate(entries):
        process_day(state, iso, label_for(iso, now), intervals)

        prev_iv = entries[idx - 1][2] if idx > 0 else None
        next_iv = entries[idx + 1][2] if idx + 1 < len(entries) else None
        check_alerts(
            state, now, iso, ts, intervals,
            skip_start_midnight=bool(prev_iv) and prev_iv[-1].endswith("-24:00"),
            skip_end_midnight=bool(next_iv) and next_iv[0].startswith("00:00-"),
        )

    save_state(state, now)


if __name__ == "__main__":
    main()
