"""Ежедневные посты с НОВИНКАМИ в ваш Telegram-канал: фото, название (укр.), цена.

6 постов в день, по одному товару, в часы из DAILY_TIMES (по Киеву).
Каждый товар публикуется только один раз (список — data/daily_posted.json).
Ночная отправка файлов (announce.py) этим скриптом НЕ затрагивается.

Запуск:
  python post_daily.py             — по расписанию: опубликовать товар, если сейчас время слота
  python post_daily.py --now       — опубликовать один товар сразу (ручной запуск)
  python post_daily.py --dry-run   — ничего не отправлять и не запоминать, только показать пост
"""
import html
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import feed
import prom_api
import settings as S

# ===================== НАСТРОЙКИ (менять только справа от «=») =====================
DAILY_POSTS_ENABLED = True                     # False — выключить ежедневные посты
# Время постов по Киеву. Если меняете — поменяйте и строки cron в daily_posts.yml.
DAILY_TIMES = ["08:00", "10:24", "12:48", "15:12", "17:36", "20:00"]
# «Новинка» = товар появился у поставщика не раньше, чем столько дней назад.
NEW_DAYS = 30
# Если новинок нет: False — не постить; True — взять любой товар в наличии (ещё не постили).
FALLBACK_ANY_IN_STOCK = False
ORDER_URL = "https://t.me/vorotila_opt_ua"     # кнопка «Написати менеджеру»
SITE_URL = "https://vorotila-opt.com.ua"       # кнопка «Перейти на сайт» (если ссылки на товар нет)
# кнопка «Весь каталог» (запасная ссылка; обычно берётся из data/catalog_page.json)
CATALOG_URL = "https://telegra.ph/VOROTILA--ves-katalog-11-29"
# кнопка «Умови» (запасная ссылка; обычно берётся из data/terms_page.json). Пусто — пока нет страницы.
TERMS_URL = ""
# ================================================================================

KYIV = ZoneInfo("Europe/Kyiv")
POSTED_FILE = feed.DATA / "daily_posted.json"
# GitHub часто опаздывает с запуском по расписанию на часы или пропускает запуски.
# Поэтому робот запускается каждые 20 минут и «догоняет» пропущенные слоты:
# публикует 1 пост за запуск, не чаще, чем раз в MIN_GAP_MINUTES, и не позже LAST_POST_TIME.
MIN_GAP_MINUTES = 45
LAST_POST_TIME = "21:30"


def esc(t):
    return html.escape(str(t), quote=False)


def due_slot(now, done=(), last_post=None):
    """Самый ранний слот сегодня, время которого уже наступило, а пост за него ещё не вышел; иначе None."""
    h, m = map(int, LAST_POST_TIME.split(":"))
    if now > now.replace(hour=h, minute=m, second=0, microsecond=0):
        return None
    if last_post and now - last_post < timedelta(minutes=MIN_GAP_MINUTES):
        return None
    for t in DAILY_TIMES:
        h, m = map(int, t.split(":"))
        if t not in done and now.replace(hour=h, minute=m, second=0, microsecond=0) <= now:
            return t
    return None


def last_post_today(posted, today):
    times = []
    for k, v in posted.items():
        if k != "_slots" and isinstance(v, str) and v.startswith(today):
            try:
                times.append(datetime.fromisoformat(v))
            except ValueError:
                pass
    return max(times) if times else None


_TR_FAILED = []

def name_uk(rec, art=""):
    """Украинское название: ручное/с сайта поставщика -> уже переведённое -> перевод сейчас. Нет — None."""
    n = feed.names_for(art, rec)[1]
    if n:
        return feed.short_name(n)
    if _TR_FAILED:
        return None
    try:
        from deep_translator import GoogleTranslator
        n = GoogleTranslator(source="ru", target="uk").translate(feed.short_name(rec["name"]))
        rec["name_uk"] = n  # только в памяти; catalog.json не трогаем
        return feed.short_name(n) if n else None
    except Exception as e:  # noqa: BLE001
        _TR_FAILED.append(1)  # сервис перевода недоступен — больше не пробуем в этот запуск
        print(f"  ! перевод недоступен ({type(e).__name__}) — берём товары с готовым укр. названием")
        return None


def in_stock(rec):
    site = rec.get("site") or {}
    if site.get("in_stock") is False or rec.get("out_since") or rec.get("dropped"):
        return False
    if S.STALE_DAYS and rec.get("last_seen"):
        seen = date.fromisoformat(rec["last_seen"])
        if (date.today() - seen).days > S.STALE_DAYS:
            return False
    return True


def photo_of(rec):
    site = rec.get("site") or {}
    for fn in list(rec.get("images", [])) + list(site.get("images", [])):
        p = feed.IMG_DIR / fn
        if p.exists():
            return p
    return None


def candidates(catalog, posted, prom, only_new=True):
    since = (date.today() - timedelta(days=NEW_DAYS)).isoformat()
    out = []
    for art, rec in catalog.items():
        if art in posted or rec.get("price") is None or not in_stock(rec) or not photo_of(rec):
            continue
        if prom is not None and art not in prom:
            continue  # товара (ещё) нет на Prom — подождём
        if only_new and (rec.get("first_seen") or "") < since:
            continue
        out.append(art)
    # самые свежие — первыми; в один день — по артикулу (большие = новее)
    out.sort(key=lambda a: (catalog[a].get("first_seen") or "", int(re.sub(r"\D", "", a) or 0)),
             reverse=True)
    return out


def price_text(rec):
    p = feed.sell_price(rec["price"])
    return f"{p:.2f}".replace(".", ",") + " грн"


# Призывы внизу поста: по одному на каждый пост дня (1-й — в 08:00, 2-й — в 10:24 и т.д.)
CALLS_UA = [
    "🎁 Збирайте будь-які товари в кошик по ОПТ ціні: головне, щоб сума від 5000 грн 🎁",
    "🎯 Мікс-замовлення по ОПТ ціні: обирайте будь-які товари, разом від 5000 грн 🎯",
    "✅ Лише 5000 грн на весь кошик по ОПТ ціні: комбінуйте будь-які товари з каталогу ✅",
    "🔥 Замовляйте що завгодно по ОПТ цінам: будь-які товари в кошику на суму від 5000 грн 🔥",
    "⚡ Не обов'язково багато одного товару: збирайте мікс з будь-яких позицій, головне від 5000 грн в кошику ⚡",
    "💥 Беріть різне в одне замовлення по ОПТ цінам: будь-які товари, головне від 5000 грн у кошику 💥",
]


def caption(art, rec, title, n=0):
    """Пост: только название (укр.), цена и призыв №n. Описания нет."""
    lines = ["🆕 <b>НОВИНКА</b>", "", f"<b>{esc(title)}</b>", "",
             f"💰 <b>Ціна: {price_text(rec)}</b> (опт, за 1 шт.)", "",
             f"<b>{esc(CALLS_UA[n % len(CALLS_UA)])}</b>"]
    return "\n".join(lines)[:1024]


def catalog_url():
    """Кнопка «Весь каталог»: та же страница Telegraph, что и в ночных постах (data/catalog_page.json)."""
    return feed.load_json(feed.DATA / "catalog_page.json", {}).get("url") or CATALOG_URL


def terms_url():
    """Кнопка «Умови»: страница Telegraph «Умови роботи» (создаёт announce.py, data/terms_page.json)."""
    return feed.load_json(feed.DATA / "terms_page.json", {}).get("url") or TERMS_URL


def keyboard(link):
    rows = [[{"text": "✍️ Написати менеджеру", "url": ORDER_URL},
             {"text": "🌐 Перейти на сайт", "url": link or SITE_URL}]]
    row2 = []
    if catalog_url():
        row2.append({"text": "📚 Весь каталог", "url": catalog_url()})
    if terms_url():
        row2.append({"text": "📋 Умови", "url": terms_url()})
    if row2:
        rows.append(row2)
    return {"inline_keyboard": rows}


def bot_call(token, method, fields, photo=None):
    import io
    import urllib.error
    import urllib.request
    import uuid
    boundary = uuid.uuid4().hex
    body = io.BytesIO()
    for k, v in fields.items():
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode())
        body.write(str(v).encode("utf-8") + b"\r\n")
    if photo:
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
                   f"filename=\"{photo.name}\"\r\nContent-Type: image/jpeg\r\n\r\n".encode())
        body.write(photo.read_bytes() + b"\r\n")
    body.write(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=body.getvalue(),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        res = json.loads(e.read() or b"{}")
    if not res.get("ok"):
        raise SystemExit(f"ОШИБКА бота Telegram ({method}): {res.get('description')}. "
                         "Проверьте секрет TG_BOT_TOKEN и что бот — админ канала с правом публикации.")
    return res["result"]


def chat_id(channel):
    channel = channel.strip()
    for pre in ("https://t.me/", "http://t.me/", "t.me/"):
        if channel.startswith(pre):
            channel = "@" + channel[len(pre):].strip("/")
    if channel.lstrip("-").isdigit():
        return channel if channel.startswith("-100") else "-100" + channel.lstrip("-")
    return channel if channel.startswith("@") else "@" + channel


def main():
    dry = "--dry-run" in sys.argv
    now_mode = "--now" in sys.argv or dry
    if not DAILY_POSTS_ENABLED:
        print("Ежедневные посты выключены (DAILY_POSTS_ENABLED = False в post_daily.py)")
        return
    now = datetime.now(KYIV)
    today = now.date().isoformat()
    posted = feed.load_json(POSTED_FILE, {})
    slots_done = posted.get("_slots", {}).get(today, [])
    last = last_post_today(posted, today)
    slot = due_slot(now, slots_done, last)
    print(f"Сейчас по Киеву: {now:%d.%m.%Y %H:%M}. Сегодня уже вышли слоты: {', '.join(slots_done) or 'нет'}")
    if not now_mode:
        if not slot:
            print("Сейчас публиковать нечего (слоты: " + ", ".join(DAILY_TIMES)
                  + f"; между постами не меньше {MIN_GAP_MINUTES} мин; не позже {LAST_POST_TIME}). Выходим.")
            return
        print(f"Публикуем пост за слот {slot}.")

    catalog = feed.load_json(feed.CATALOG_FILE, {})
    token = os.environ.get("PROM_API_TOKEN", "").strip()
    prom = None
    if token:
        try:
            prom = prom_api.fetch_products(token)
            print(f"Товаров на Prom (с артикулом): {len(prom)}")
        except Exception as e:  # noqa: BLE001
            print(f"ВНИМАНИЕ: Prom API недоступен ({e}) — берём товары из ночных файлов канала.")
    if prom is None:  # запасной вариант: уже отправленные ночью = уже есть на Prom
        announced = feed.load_json(feed.DATA / "announced.json", {})
        prom = {a: {} for a in announced}

    goods = candidates(catalog, posted, prom)
    print(f"Новинок в очереди (последние {NEW_DAYS} дн., в наличии, с фото, ещё не постили): {len(goods)}")
    if not goods and FALLBACK_ANY_IN_STOCK:
        goods = candidates(catalog, posted, prom, only_new=False)
        print(f"Новинок нет — запасной вариант, товаров в наличии: {len(goods)}")
    if not goods:
        print("Новинок нет — сегодня в этот слот ничего не публикуем.")
        return

    art = rec = title = None
    for a in goods:
        title = name_uk(catalog[a], a)
        if title:
            art, rec = a, catalog[a]
            break
    if not art:
        print("Нет новинок с украинским названием (перевод недоступен) — попробуем в следующий слот.")
        return
    p = prom.get(art) or {}
    link = prom_api.product_link(p, S.PROM_SHOP_URL, feed.short_name(rec["name"])) if p.get("id") else ""
    n = DAILY_TIMES.index(slot) if (slot and not now_mode) else len(slots_done)
    text = caption(art, rec, title, n)
    photo = photo_of(rec)
    print("\n----- ПОСТ -----")
    print(f"Фото: {photo.name}")
    print(text)
    print(f"Кнопки: [✍️ Написати менеджеру → {ORDER_URL}]  [🌐 Перейти на сайт → {link or SITE_URL}]"
          f"\n        [📚 Весь каталог → {catalog_url()}]")
    print("----------------\n")
    if len(goods) > 1:
        print("Следующие в очереди: " + ", ".join(goods[1:6]))

    bot = os.environ.get("TG_BOT_TOKEN", "").strip()
    channel = os.environ.get("TG_POST_CHANNEL", "").strip()
    if dry:
        if bot and channel:
            ch = bot_call(bot, "getChat", {"chat_id": chat_id(channel)})
            print(f"Бот видит канал «{ch.get('title')}».")
        print("Пробный запуск: в канал ничего не отправлено, отметки не сохранены.")
        return
    if not bot or not channel:
        sys.exit("Не заданы секреты TG_BOT_TOKEN и/или TG_POST_CHANNEL.")
    bot_call(bot, "sendPhoto", {"chat_id": chat_id(channel), "caption": text, "parse_mode": "HTML",
                                "reply_markup": json.dumps(keyboard(link))}, photo=photo)
    print(f"Опубликовано: {art}")
    posted[art] = now.isoformat(timespec="minutes")
    if slot and not ("--now" in sys.argv):
        posted.setdefault("_slots", {})[today] = slots_done + [slot]
    # чистим старые отметки слотов (старше 7 дней)
    week_ago = (now.date() - timedelta(days=7)).isoformat()
    posted["_slots"] = {d: v for d, v in posted.get("_slots", {}).items() if d >= week_ago}
    feed.save_json(POSTED_FILE, posted)


if __name__ == "__main__":
    main()
