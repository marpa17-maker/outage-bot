"""
Следит за каналом t.me/ArmeniaBlackouts и пишет в Telegram,
если в новом посте упоминается ваша улица (и ваш дом или вообще без номеров).

Настройки берутся из переменных окружения (секреты GitHub):
  BOT_TOKEN  — токен бота от @BotFather
  CHAT_ID    — ваш chat id (если пусто — бот сам пришлёт его вам в Telegram)
  STREETS    — варианты названия улицы через запятую, например:
               "Туманян, Թումանյան, Tumanyan"
  HOUSE      — номер дома, например "15" (можно пусто — тогда любая
               новость про улицу)
  MODE       — "check" (по умолчанию) или "test" — проверить последние
               посты канала без учёта того, что уже видели
"""

import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo
import re
import sys
from pathlib import Path

import requests
from bs4 import BeautifulSoup

CHANNEL = "ArmeniaBlackouts"
STATE_FILE = Path(__file__).with_name("state.json")
MAX_PAGES = 5  # сколько страниц истории догружать, если давно не проверяли
TZ = ZoneInfo("Asia/Yerevan")
DATES = {}  # id поста -> дата публикации


# ---------- чтение канала ----------

def fetch_page(before=None):
    url = f"https://t.me/s/{CHANNEL}"
    if before:
        url += f"?before={before}"
    r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    posts = []
    for msg in soup.select("div.tgme_widget_message[data-post]"):
        post_id = int(msg["data-post"].split("/")[-1])
        text_el = msg.select_one("div.tgme_widget_message_text")
        if not text_el:
            continue
        time_el = msg.select_one("a.tgme_widget_message_date time[datetime]")
        if time_el:
            try:
                dt = datetime.fromisoformat(time_el["datetime"]).astimezone(TZ)
                DATES[post_id] = dt.strftime("%d.%m.%Y %H:%M")
            except ValueError:
                pass
        for br in text_el.find_all("br"):
            br.replace_with("\n")
        posts.append((post_id, text_el.get_text()))
    return posts


def fetch_new_posts(last_id):
    """Все посты с id > last_id (догружает страницы назад при необходимости)."""
    collected = {}
    before = None
    for _ in range(MAX_PAGES):
        page = fetch_page(before)
        if not page:
            break
        for pid, text in page:
            collected[pid] = text
        oldest = min(pid for pid, _ in page)
        if last_id is None or oldest <= last_id:
            break
        before = oldest
    return sorted((pid, t) for pid, t in collected.items()
                  if last_id is None or pid > last_id)


# ---------- поиск адреса ----------

def norm(s):
    return s.lower().replace("ё", "е")


# «примерно 5 зданий», «12 домов», время «14:30», даты «19.09.2026» — не номера домов
NOT_HOUSE = re.compile(
    r"\d{1,2}:\d{2}"
    r"|\d{1,2}\.\d{1,2}(\.\d{2,4})?"
    r"|\d+\s*(здан|дом|строен|корп|шенк|շենք|տուն|абонент|человек|час|мин)",
    re.IGNORECASE,
)
HOUSE_TOKEN = re.compile(r"(\d+)\s*[-–]\s*(\d+)|(\d+)\s*([а-яa-zա-ֆ]|/\d+)?",
                         re.IGNORECASE)


def house_status(fragment, house):
    """'yes' — наш дом указан, 'no' — указаны другие дома, 'none' — номеров нет."""
    cleaned = NOT_HOUSE.sub(" ", fragment)
    h = norm(house.replace(" ", ""))
    base = re.match(r"\d+", h).group(0) if re.match(r"\d+", h) else h
    found_any = False
    for m in HOUSE_TOKEN.finditer(cleaned):
        found_any = True
        if m.group(1):  # диапазон 10-20
            lo, hi = int(m.group(1)), int(m.group(2))
            if base.isdigit() and lo <= int(base) <= hi:
                return "yes"
        else:
            num, suffix = m.group(3), (m.group(4) or "")
            token = norm(num + suffix.replace(" ", ""))
            # точное совпадение (49/1) или весь дом без корпуса (49)
            if token == h or (num == base and not suffix):
                return "yes"
    return "no" if found_any else "none"


def match_post(text, streets, house):
    """Возвращает ('exact'|'street', [строки]) или None."""
    best, lines_out = None, []
    t = norm(text)
    for line in t.split("\n"):
        for segment in re.split(r"[;]", line):
            for st in streets:
                pos = segment.find(st)
                if pos == -1:
                    continue
                after = segment[pos + len(st):]
                if not house:
                    kind = "street"
                else:
                    status = house_status(after, house)
                    kind = {"yes": "exact", "none": "street"}.get(status)
                if kind:
                    lines_out.append(segment.strip())
                    if kind == "exact" or best is None:
                        best = kind
                break
    if best:
        return best, list(dict.fromkeys(lines_out))
    return None


# ---------- Telegram ----------

def tg(method, token, **params):
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                      data=params, timeout=30)
    r.raise_for_status()
    return r.json()


def discover_chat_id(token):
    """Если CHAT_ID не задан — находим его по последнему сообщению боту
    и присылаем пользователю прямо в Telegram (в логи не пишем)."""
    updates = tg("getUpdates", token).get("result", [])
    chats = {u["message"]["chat"]["id"] for u in updates if "message" in u}
    if not chats:
        print("CHAT_ID не задан и боту ещё никто не писал. "
              "Напишите боту /start в Telegram и запустите workflow ещё раз.")
        return
    for cid in chats:
        tg("sendMessage", token, chat_id=cid,
           text=f"Ваш CHAT_ID: {cid}\nДобавьте его в секреты GitHub как CHAT_ID.")
    print("CHAT_ID отправлен вам в Telegram.")


def kind_label(kind):
    return ("🚨 Ваш дом в списке отключений" if kind == "exact"
            else "⚠️ Отключение на вашей улице (номера домов не указаны или неточно)")


def main():
    token = os.environ["BOT_TOKEN"].strip()
    chat_id = os.environ.get("CHAT_ID", "").strip()
    streets = [norm(s.strip()) for s in os.environ.get("STREETS", "").split(",") if s.strip()]
    house = os.environ.get("HOUSE", "").strip()
    mode = os.environ.get("MODE", "check").strip() or "check"

    if not chat_id:
        discover_chat_id(token)
        return
    if not streets:
        sys.exit("Секрет STREETS пустой — укажите название улицы.")

    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    last_id = state.get("last_id")

    if mode == "test":
        posts = fetch_new_posts(None)
        hits = [(pid, match_post(t, streets, house)) for pid, t in posts]
        hits = [(pid, m) for pid, m in hits if m]
        tg("sendMessage", chat_id=chat_id, token=token,
           text=f"✅ Бот работает. Проверено последних постов: {len(posts)}, "
                f"совпадений с вашим адресом: {len(hits)}.")
        for pid, (kind, lines) in hits:
            send_hit(token, chat_id, pid, kind, lines)
        print(f"Тест: {len(posts)} постов, совпадений {len(hits)}.")
        return

    posts = fetch_new_posts(last_id)
    if last_id is None:
        # первый запуск: не заваливаем старыми постами
        if posts:
            state["last_id"] = posts[-1][0]
        tg("sendMessage", token=token, chat_id=chat_id,
           text="✅ Бот запущен. Буду писать, когда в канале появится ваша улица.")
    else:
        n = 0
        for pid, text in posts:
            m = match_post(text, streets, house)
            if m:
                send_hit(token, chat_id, pid, *m)
                n += 1
        if posts:
            state["last_id"] = posts[-1][0]
        print(f"Новых постов: {len(posts)}, отправлено уведомлений: {n}.")

    STATE_FILE.write_text(json.dumps(state))


def send_hit(token, chat_id, pid, kind, lines):
    snippet = "\n".join("• " + l for l in lines)[:3000]
    date = DATES.get(pid)
    date_line = f"🕒 Опубликовано: {date}\n" if date else ""
    tg("sendMessage", token=token, chat_id=chat_id,
       text=f"{kind_label(kind)}\n{date_line}\n{snippet}\n\nhttps://t.me/{CHANNEL}/{pid}",
       disable_web_page_preview="true")


if __name__ == "__main__":
    main()
