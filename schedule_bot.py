#!/usr/bin/env python3
"""
Графік відключень для Вінниці (черга 4.2) з кількох джерел.

Пріоритет джерел (для кожного дня окремо):
  1. kolybude.com API: головне, але ПОРОЖНІЙ результат не вважається істиною,
     якщо його не позначено як опублікований;
  2. chaichuk -> wattlo -> vn-progr: резерв.

Що робить:
  * шле графік, коли бачить новий день;
  * шле «було -> стало», коли графік змінився (порівнює лише майбутні інтервали);
  * попереджає за ~15 хв до вимкнення/увімкнення.

Якщо джерело зі зниженим пріоритетом (наприклад, kolybude дав 429, а відповідає
резерв), збережений стан не чіпаємо і повідомлень не шлемо: це не зміна графіка.

Змінні середовища:
  TG_TOKEN, TG_CHAT                      Telegram (chat id можна кілька через кому)
  KOLYBUDE_CLIENT_ID, KOLYBUDE_CLIENT_SECRET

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
KOLYBUDE_TOKEN_URL = "https://kolybude.com/api/partners/oauth2/token"
KOLYBUDE_SCHEDULE_URL = "https://kolybude.com/api/partners/v1/schedules/vinnytsia"
CHAICHUK_URL = (
    "https://raw.githubusercontent.com/chaichuk/UA-power-outages-monitor/"
    "main/artifacts/last-message.json"
)
WATTLO_URL = "https://wattlo.poltorak.family/v1/regions/vinnytska-oblast.json"
VNPROGR_URL = (
    "https://raw.githubusercontent.com/vn-progr/gpv-voe-vinnytsia/"
    "main/data/Vinnytsiaoblenerho.json"
)

QUEUE = "4.2"
VNPROGR_QUEUE = "GPV4.2"
STATE_FILE = Path(__file__).with_name("state.json")

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")
KOLYBUDE_CLIENT_ID = os.environ.get("KOLYBUDE_CLIENT_ID", "")
KOLYBUDE_CLIENT_SECRET = os.environ.get("KOLYBUDE_CLIENT_SECRET", "")

TZ = ZoneInfo("Europe/Kyiv")
ALERT_WINDOW = 15   # хв: за скільки до події шлемо попередження
KEEP_DAYS = 3       # скільки днів історії тримати в state.json
MAX_RETRIES = 3
MAX_RETRY_WAIT = 60  # с: стеля очікування при 429

SOURCE_ORDER = ["kolybude", "chaichuk", "wattlo", "vnprogr"]  # від кращого до гіршого
BACKUPS = SOURCE_ORDER[1:]

# vn-progr: статус години -> (немає світла в 1-й половині, у 2-й). Година N = слот (N-1):00-N:00
STATUS_HALVES = {
    "yes": (False, False),
    "no": (True, True),
    "first": (True, False),
    "second": (False, True),
    "maybe": (True, True),
    "mfirst": (True, False),
    "msecond": (False, True),
}


def log(msg: str):
    print(msg, file=sys.stderr)


# --- Час --------------------------------------------------------------------
def fmt_min(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"  # 1440 -> "24:00"


def to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def day_start(iso: str) -> datetime:
    return datetime.combine(date.fromisoformat(iso), datetime.min.time(), tzinfo=TZ)


def disp(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{d}.{m}.{y[2:]}"


def norm_iso(s: str):
    try:
        return date.fromisoformat(str(s)[:10]).isoformat()
    except ValueError:
        return None


def label_for(iso: str, now: datetime) -> str:
    delta = (date.fromisoformat(iso) - now.date()).days
    return {0: "сьогодні", 1: "завтра", -1: "вчора"}.get(delta, disp(iso))


# --- Інтервали --------------------------------------------------------------
def merge_intervals(intervals):
    """Сортує й склеює інтервали, що перетинаються або дотикаються."""
    parsed = []
    for iv in intervals:
        a, b = iv.split("-")
        s, e = to_min(a), to_min(b)
        if e > s:
            parsed.append((s, e))
    parsed.sort()
    merged = []
    for s, e in parsed:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return [f"{fmt_min(s)}-{fmt_min(e)}" for s, e in merged]


def future_only(intervals, iso: str, now: datetime):
    """Інтервали, що ще не закінчились (минулі зникають із фактичних даних)."""
    base = day_start(iso)
    return [
        iv for iv in intervals
        if base + timedelta(minutes=to_min(iv.split("-")[1])) > now
    ]


def total_hours(intervals) -> float:
    return sum(
        (to_min(b) - to_min(a)) / 60
        for a, b in (iv.split("-") for iv in intervals)
    )


def fmt_intervals(intervals) -> str:
    return "\n".join(f"• {i}" for i in intervals) or "• відключень немає"


# --- HTTP -------------------------------------------------------------------
def retry_after(r, default: int) -> int:
    try:
        return min(int(r.headers.get("Retry-After", default)), MAX_RETRY_WAIT)
    except (TypeError, ValueError):
        return default


def request_with_retry(method: str, url: str, **kw):
    """requests із повторами при 429 і мережевих помилках. Response або None."""
    where = url.split("?")[0]
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            r = requests.request(method, url, timeout=30, **kw)
        except requests.RequestException as e:
            log(f"[!] {type(e).__name__} ({where}), спроба {attempt}/{MAX_RETRIES}")
            if attempt < MAX_RETRIES:
                time.sleep(5 * attempt)
                continue
            return None
        if r.status_code == 429 and attempt < MAX_RETRIES:
            wait = retry_after(r, 20 * attempt)
            log(f"[!] 429 ({where}), чекаю {wait}с (спроба {attempt}/{MAX_RETRIES})")
            time.sleep(wait)
            continue
        return r
    return None


def get_json(url: str, name: str):
    r = request_with_retry("GET", url)
    if r is None or r.status_code != 200:
        log(f"[!] {name}: {'немає відповіді' if r is None else 'HTTP ' + str(r.status_code)}")
        return None
    try:
        return r.json()
    except ValueError:
        log(f"[!] {name}: некоректний JSON")
        return None


# --- Джерело 1: kolybude ----------------------------------------------------
def fetch_kolybude():
    """{"days": {iso: [інтервали]}, "published": {iso: bool}} або None."""
    if not KOLYBUDE_CLIENT_ID or not KOLYBUDE_CLIENT_SECRET:
        log("[!] KOLYBUDE_CLIENT_ID/SECRET не задано")
        return None

    r = request_with_retry(
        "POST", KOLYBUDE_TOKEN_URL,
        auth=(KOLYBUDE_CLIENT_ID, KOLYBUDE_CLIENT_SECRET),
        data={"grant_type": "client_credentials"},
    )
    if r is None or r.status_code != 200:
        log(f"[!] kolybude token: {'немає відповіді' if r is None else r.status_code}")
        return None
    try:
        token = r.json().get("access_token")
    except ValueError:
        token = None
    if not token:
        log("[!] kolybude: токен не отримано")
        return None

    r = request_with_retry(
        "GET", KOLYBUDE_SCHEDULE_URL,
        params={"queue": QUEUE},
        headers={"Authorization": f"Bearer {token}"},
    )
    if r is None or r.status_code != 200:
        log(f"[!] kolybude schedules: {'немає відповіді' if r is None else r.status_code}")
        return None
    try:
        data = r.json()
    except ValueError:
        log("[!] kolybude: некоректний JSON")
        return None

    schedules = data.get("schedules", {}).get(QUEUE, {})
    if not schedules:
        return None

    published = data.get("published", {})
    result = {"days": {}, "published": {}}
    for key, iso_key in (("today", "todayDate"), ("tomorrow", "tomorrowDate")):
        iso = norm_iso(data.get(iso_key))
        if not iso:
            continue
        pairs = schedules.get(key, [])
        result["days"][iso] = merge_intervals([f"{a}-{b}" for a, b in pairs])
        result["published"][iso] = bool(published.get(key, False))
    log(f"[i] kolybude опубліковано: {sorted(i for i, p in result['published'].items() if p)}")
    return result


# --- Джерело 2: chaichuk ----------------------------------------------------
def fetch_chaichuk():
    data = get_json(CHAICHUK_URL, "chaichuk")
    if not data:
        return None
    region = next(
        (r for r in data.get("regions", []) if "vinnyts" in r.get("cpu", "").lower()),
        None,
    )
    if not region:
        return None
    queue_data = region.get("schedule", {}).get(QUEUE, {})
    if not queue_data:
        return None

    out = {}
    for date_iso, slots in queue_data.items():
        iso = norm_iso(date_iso)
        if not iso:
            continue
        intervals, cur = [], None
        for time_str in sorted(slots):
            h, mi = map(int, time_str.split(":"))
            idx = h * 2 + mi // 30
            if slots[time_str] == 2:  # 2 = немає світла
                if cur is None:
                    cur = idx
            elif cur is not None:
                intervals.append(f"{fmt_min(cur * 30)}-{fmt_min(idx * 30)}")
                cur = None
        if cur is not None:
            intervals.append(f"{fmt_min(cur * 30)}-24:00")
        out[iso] = merge_intervals(intervals)
    return out


# --- Джерело 3: wattlo ------------------------------------------------------
def fetch_wattlo():
    data = get_json(WATTLO_URL, "wattlo")
    if not data:
        return None
    out = {}
    for date_iso, queues in data.get("days", {}).items():
        bits = queues.get(QUEUE)
        iso = norm_iso(date_iso)
        if not bits or not iso:
            continue
        step = 1440 // len(bits)  # 48 символів -> 30 хв, 24 -> 60 хв
        intervals = []
        for i, ch in enumerate(bits):
            if ch == "1":
                intervals.append(f"{fmt_min(i * step)}-{fmt_min((i + 1) * step)}")
        out[iso] = merge_intervals(intervals)
    return out


# --- Джерело 4: vn-progr ----------------------------------------------------
def parse_vnprogr(data: dict, ts: int):
    queue = data.get("fact", {}).get("data", {}).get(str(ts), {}).get(VNPROGR_QUEUE)
    if not queue:
        return None
    slots = []
    for hour in range(1, 25):
        status = queue.get(str(hour), "yes")
        halves = STATUS_HALVES.get(status)
        if halves is None:
            log(f"[!] vn-progr: невідомий статус {status!r} (година {hour}), рахую як відключення")
            halves = (True, True)
        slots.extend(halves)
    intervals, start = [], None
    for i, off in enumerate(slots + [False]):
        if off and start is None:
            start = i
        elif not off and start is not None:
            intervals.append(f"{fmt_min(start * 30)}-{fmt_min(i * 30)}")
            start = None
    return intervals


def fetch_vnprogr():
    data = get_json(VNPROGR_URL, "vn-progr")
    if not data:
        return None
    out = {}
    for k in data.get("fact", {}).get("data", {}):
        if not str(k).isdigit():
            continue
        iv = parse_vnprogr(data, int(k))
        if iv is not None:
            out[datetime.fromtimestamp(int(k), TZ).date().isoformat()] = iv
    return out


FETCHERS = {
    "kolybude": fetch_kolybude,
    "chaichuk": fetch_chaichuk,
    "wattlo": fetch_wattlo,
    "vnprogr": fetch_vnprogr,
}


class Sources:
    """Ліниве завантаження: резервні джерела тягнемо, лише якщо вони потрібні."""

    def __init__(self, fetchers=None):
        self._fetchers = fetchers or FETCHERS
        self._cache = {}

    def get(self, name):
        if name not in self._cache:
            log(f"[*] Завантажую {name}...")
            self._cache[name] = self._fetchers[name]()
        return self._cache[name]


# --- Вибір джерела ----------------------------------------------------------
def get_day_data(iso: str, src: Sources):
    """(інтервали, назва джерела) або (None, None), якщо даних немає ніде."""
    kb = src.get("kolybude")
    kb_iv = kb["days"].get(iso) if kb else None
    kb_published = bool(kb["published"].get(iso)) if kb else False

    # 1. kolybude непорожній -> довіряємо
    if kb_iv:
        return kb_iv, "kolybude"

    # 2. kolybude порожній/недоступний -> перший резерв, що має дані
    for name in BACKUPS:
        d = src.get(name)
        if d and d.get(iso):
            reason = "порожній/застарів" if kb_iv is not None else "недоступний"
            log(f"[!] {iso}: kolybude {reason}, беру {name}")
            return d[iso], name

    # 3. kolybude опублікований і порожній, резерв теж порожній -> без відключень
    if kb_published:
        return [], "kolybude"

    # 4. даних немає
    log(f"[!] {iso}: жодне джерело не має даних")
    return None, None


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
                log(f"[✗] {chat_id}: {r.status_code} {r.text}")
        except requests.RequestException as e:
            log(f"[✗] {chat_id}: {type(e).__name__}")  # не e: в ньому URL з токеном
    return delivered


# --- Стан -------------------------------------------------------------------
def rank(src: str) -> int:
    return SOURCE_ORDER.index(src) if src in SOURCE_ORDER else len(SOURCE_ORDER)


def load_state() -> dict:
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    days = {}
    for iso, v in (raw.get("days") or {}).items():
        if isinstance(v, list):  # формат попередньої версії
            v = {"src": "unknown", "iv": v}
        if isinstance(v, dict) and isinstance(v.get("iv"), list):
            days[iso] = {"src": str(v.get("src", "unknown")), "iv": v["iv"]}
    notified = raw.get("notified")
    return {"days": days, "notified": notified if isinstance(notified, list) else []}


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
    if text != old:  # без змін файл не чіпаємо: немає зайвих комітів
        STATE_FILE.write_text(text, encoding="utf-8")
        print("[✓] state.json оновлено")


# --- Логіка -----------------------------------------------------------------
def process_day(state, now, iso, label, intervals, src):
    """Шле повідомлення про новий/змінений графік, оновлює стан.
    Повертає інтервали, за якими треба рахувати нагадування."""
    old = state["days"].get(iso)
    when = f"{label} ({disp(iso)})"
    notify = label in ("сьогодні", "завтра")

    if old is not None and rank(src) > rank(old["src"]):
        log(f"[=] {when}: {src} гірший за {old['src']}, лишаю збережене")
        return old["iv"]

    msg = None
    if old is None:
        # порожній графік на завтра частіше означає «ще не опубліковано»
        if notify and (intervals or label == "сьогодні"):
            msg = (
                f"Черга {QUEUE}, {when}:\n"
                f"{fmt_intervals(intervals)}\n"
                f"Усього: {total_hours(intervals):g} год без світла"
            )
    elif notify:
        old_f = future_only(old["iv"], iso, now)
        new_f = future_only(intervals, iso, now)
        if set(old_f) != set(new_f):
            added = [i for i in new_f if i not in old_f]
            removed = [i for i in old_f if i not in new_f]
            lines = [f"Графік {QUEUE} змінився, {when}"]
            if added:
                lines.append("Додано:\n" + fmt_intervals(added))
            if removed:
                lines.append("Прибрано:\n" + fmt_intervals(removed))
            lines.append("Тепер:\n" + fmt_intervals(intervals))
            lines.append(f"Усього: {total_hours(intervals):g} год")
            msg = "\n".join(lines)

    if msg and not send(msg):
        return old["iv"] if old else intervals  # не доставили: стан не чіпаємо
    state["days"][iso] = {"src": src, "iv": intervals}
    return intervals


def check_alerts(state, now, iso, intervals,
                 skip_start_midnight=False, skip_end_midnight=False):
    """Попередження за ~ALERT_WINDOW хв до вимкнення/увімкнення."""
    base = day_start(iso)
    notified = state["notified"]
    for interval in intervals:
        a, b = interval.split("-")
        s, e = to_min(a), to_min(b)
        events = []
        # відключення, що триває через північ, не є новим вимкненням/увімкненням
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


def main(now: datetime = None, sources: Sources = None):
    now = now or datetime.now(TZ)
    sources = sources or Sources()
    state = load_state()

    isos = [
        now.date().isoformat(),
        (now.date() + timedelta(days=1)).isoformat(),
    ]
    effective = {}
    for iso in isos:
        intervals, src = get_day_data(iso, sources)
        if intervals is None:
            continue
        effective[iso] = process_day(
            state, now, iso, label_for(iso, now), intervals, src
        )

    if not effective:
        log("[!] Жодне джерело не дало даних: state.json не чіпаю")
        return

    today_iso, tomorrow_iso = isos
    today_iv, tomorrow_iv = effective.get(today_iso), effective.get(tomorrow_iso)
    if today_iv is not None:
        check_alerts(
            state, now, today_iso, today_iv,
            skip_end_midnight=bool(tomorrow_iv) and tomorrow_iv[0].startswith("00:00-"),
        )
    if tomorrow_iv is not None:
        check_alerts(
            state, now, tomorrow_iso, tomorrow_iv,
            skip_start_midnight=bool(today_iv) and today_iv[-1].endswith("-24:00"),
        )

    save_state(state, now)


if __name__ == "__main__":
    main()
