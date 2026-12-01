"""Отправка в ваш Telegram-канал xlsx с новыми товарами (уже есть на Prom) + ссылки.

Запуск:  python announce.py [--dry-run]
--dry-run: ничего не отправлять и не запоминать, только показать, что бы ушло.
"""
import io
import os
import sys
import urllib.error
import urllib.parse
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Font
from PIL import Image

import feed
import prom_api
import settings as S

ROOT = Path(__file__).parent
ANNOUNCED_FILE = feed.DATA / "announced.json"
OUT_DIR = ROOT / "outbox"


def notes():
    """Строки условий (рус.): мин. сумма, оплата частями, спец. цена — те же, что в описании."""
    return [x for x in (S.MIN_SUM_NOTE_RU, getattr(S, "PAY_PARTS_NOTE_RU", ""),
                        getattr(S, "SPECIAL_PRICE_NOTE_RU", "")) if x]


def build_xlsx(rows, path, small=False):
    """small=True — фото меньше и в JPEG (для большого файла «Весь каталог»)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Новые товары"
    top = 1
    # первые строки файла — условия: мин. сумма (жирным, красным), оплата частями, спец. цена
    for k, text in enumerate(notes()):
        ws.append([text])
        ws.merge_cells(f"A{top}:F{top}")
        ws[f"A{top}"].font = Font(bold=True, size=12, color="C00000") if k == 0 else Font(size=11)
        ws[f"A{top}"].alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[top].height = 30
        top += 1
    ws.append(["Артикул", "Название", "Фото", "В ящ", "Цена, грн" if S.CURRENCY == "UAH" else f"Цена, {S.CURRENCY}", "Ссылка на Prom"])
    for c in ws[top]:
        c.font = Font(bold=True)
    for w, col in zip((11, 50, 18, 8, 12, 60), "ABCDEF"):
        ws.column_dimensions[col].width = w
    for i, r in enumerate(rows, start=top + 1):
        ws.append([r["article"], r["name"], None, r["box"], r["price"], r["link"]])
        ws.row_dimensions[i].height = 90
        for col in "ABDEF":
            ws[f"{col}{i}"].alignment = Alignment(vertical="center", wrap_text=True)
        ws[f"B{i}"].alignment = Alignment(vertical="center", wrap_text=True)
        ws[f"F{i}"].hyperlink = r["link"]
        ws[f"F{i}"].font = Font(color="0563C1", underline="single")
        if r["photo"] and r["photo"].exists():
            im = Image.open(r["photo"])
            im.thumbnail((100, 100) if small else (120, 120))
            buf = io.BytesIO()
            if small:
                im.convert("RGB").save(buf, "JPEG", quality=70)
            else:
                im.save(buf, "PNG")
            buf.seek(0)
            xi = XLImage(buf)
            ws.add_image(xi, f"C{i}")
    wb.save(path)


def check_channel(client):
    """Проверяет до отправки: от какого аккаунта шлём, в какой канал, и есть ли право публиковать."""
    from telegram_fetch import _resolve_channel
    me = client.get_me()
    entity = _resolve_channel(client, os.environ["TG_POST_CHANNEL"])
    title = getattr(entity, "title", None) or getattr(entity, "first_name", "") or "?"
    uname = getattr(entity, "username", None)
    print(f"Аккаунт Telegram (TG_SESSION): {me.first_name or ''} (id {me.id})")
    print(f"Канал (TG_POST_CHANNEL): «{title}»" + (f" @{uname}" if uname else "") + f" (id {entity.id})")
    can_post = True
    try:
        perm = client.get_permissions(entity, "me")
        if getattr(entity, "broadcast", False):
            can_post = bool(perm.is_creator or (perm.is_admin and perm.post_messages))
        print(f"Права в канале: владелец={perm.is_creator}, админ={perm.is_admin}, "
              f"может публиковать={can_post}")
    except Exception as e:  # noqa: BLE001
        can_post = False
        print(f"Не удалось получить права в канале ({type(e).__name__}): аккаунт, скорее всего, не админ.")
    if not can_post:
        raise SystemExit(
            "ОШИБКА: этот аккаунт Telegram не может публиковать в этот канал. "
            "Сделайте его админом канала с правом «Публикация сообщений» "
            "или проверьте, что TG_POST_CHANNEL указан верно.")
    return entity


# ---- Оформление сообщения в канале (отправка через бота, секрет TG_BOT_TOKEN) ----
SITE_URL = "https://vorotila-opt.com.ua"
# Кнопка «Написати менеджеру»: ссылка на Telegram менеджера, например "https://t.me/imya_menedzhera".
# Пусто — кнопки не будет.
MANAGER_URL = "https://t.me/vorotila_opt_ua"
# Кнопка «Весь каталог»: страница со всеми товарами. Пусто — кнопки не будет.
CATALOG_URL = ""

CAPTION_TITLE_UA = "🔥 <b>НОВЕ НАДХОДЖЕННЯ ТОВАРУ</b>"
CAPTION_NOTES_UA = [
    "Мінімальна сума замовлення будь-якого товару в будь-якій кількості має становити не менше 5000 грн",
    # слово «умови» в конце — ссылка на страницу Telegraph «Умови роботи» (когда она создана)
    "Також, оплатити товар ви можете «Оплата частинами» — умови",
    "При замовленні товару на суму від 15 000 грн можлива спеціальна ціна.",
]


def _esc(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def html_caption(count, today):
    """Подпись к файлу (HTML). Дата — день формирования файла. Telegram: до 1024 символов."""
    d = date.fromisoformat(today).strftime("%d.%m.%Y")
    lines = [CAPTION_TITLE_UA, f"📅 Файл від {d} — {count} шт.", ""]
    for k, t in enumerate(CAPTION_NOTES_UA):
        if k == len(CAPTION_NOTES_UA) - 1:  # последний абзац (спец. цена) — с подарками по краям
            lines += [f"🎁 <b>{_esc(t)}</b> 🎁", ""]
        else:
            t = _esc(t)
            if t.endswith(" умови") and terms_url():  # «умови» — кликабельная ссылка на «Умови роботи»
                t = t[: -len("умови")] + f'<a href="{_esc(terms_url())}">умови</a>'
            lines += [f"✅ <b>{t}</b>", ""]
    return "\n".join(lines).strip()[:1024]


def bot_keyboard():
    row1 = [b for b in ({"text": "Написати менеджеру", "url": MANAGER_URL} if MANAGER_URL else None,
                        {"text": "Весь каталог", "url": catalog_url()} if catalog_url() else None) if b]
    rows = [row1] if row1 else []
    row2 = [{"text": "Умови", "url": terms_url()}] if terms_url() else []
    rows.append(row2 + [{"text": "Перейти на сайт", "url": SITE_URL}])
    return {"inline_keyboard": rows}


def _bot_chat_id(channel):
    channel = channel.strip()
    for pre in ("https://t.me/", "http://t.me/", "t.me/"):
        if channel.startswith(pre):
            channel = "@" + channel[len(pre):].strip("/")
    if channel.lstrip("-").isdigit():
        return channel if channel.startswith("-100") else "-100" + channel.lstrip("-")
    return channel if channel.startswith("@") else "@" + channel


def _bot_call(token, method, fields, file_path=None):
    import json
    import urllib.request
    import uuid
    boundary = uuid.uuid4().hex
    body = io.BytesIO()
    for k, v in fields.items():
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n".encode())
        body.write(str(v).encode("utf-8") + b"\r\n")
    if file_path:
        fname = Path(file_path).name
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; "
                   f"filename=\"{fname}\"; filename*=UTF-8''{urllib.parse.quote(fname)}\r\n"
                   "Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n".encode())
        body.write(Path(file_path).read_bytes() + b"\r\n")
    body.write(f"--{boundary}--\r\n".encode())
    if fields or file_path:
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=body.getvalue(),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:  # без полей (getMe) — простой GET: пустую форму Telegram может не принять
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}")
    res = {}
    for attempt in range(3):  # проверки (getMe/getChat) при пустой ошибке Telegram — повторить
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                res = json.load(r)
        except urllib.error.HTTPError as e:
            raw = e.read() or b"{}"
            try:
                res = json.loads(raw)
            except ValueError:
                res = {"description": f"HTTP {e.code}"}
            if not res.get("description"):
                res["description"] = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError) as e:
            res = {"description": f"нет связи: {e}"}
        if res.get("ok") or method not in ("getMe", "getChat") or attempt == 2:  # отправку не повторяем
            break
        import time
        time.sleep(5)
    if not res.get("ok"):
        raise SystemExit(f"ОШИБКА бота Telegram ({method}): {res.get('description')}. "
                         "Проверьте секрет TG_BOT_TOKEN и что бот — админ канала с правом публикации.")
    return res["result"]


def send_bot(files_and_captions):
    """Отправка от имени бота (секрет TG_BOT_TOKEN): красивая подпись + кнопка «Перейти на сайт»."""
    import json
    token = os.environ["TG_BOT_TOKEN"].strip()
    chat = _bot_chat_id(os.environ["TG_POST_CHANNEL"])
    me = _bot_call(token, "getMe", {})
    ch = _bot_call(token, "getChat", {"chat_id": chat})
    print(f"Отправка через бота @{me.get('username')} в канал «{ch.get('title')}»")
    if files_and_captions is None:
        print("Пробный запуск: бот видит канал, в канал ничего не отправлено.")
        return
    keyboard = json.dumps(bot_keyboard())
    for path, caption in files_and_captions:
        _bot_call(token, "sendDocument", {"chat_id": chat, "caption": caption, "parse_mode": "HTML",
                                          "reply_markup": keyboard}, file_path=path)
        print(f"  отправлено: {Path(path).name}")


def send(files_and_captions):
    if os.environ.get("TG_BOT_TOKEN", "").strip():
        return send_bot(files_and_captions)
    from telethon.sessions import StringSession
    from telethon.sync import TelegramClient

    with TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["TG_API_ID"]),
                        os.environ["TG_API_HASH"]) as client:
        entity = check_channel(client)
        if files_and_captions is None:
            print("Пробный запуск: доступ к каналу есть, в канал ничего не отправлено.")
            return
        for path, caption in files_and_captions:
            client.send_file(entity, str(path), caption=caption)
            print(f"  отправлено: {Path(path).name}")


# ---- Страница «Весь каталог» в Telegraph (секрет TG_TELEGRAPH_TOKEN) ----
CATALOG_PAGE_FILE = feed.DATA / "catalog_page.json"
CATALOG_PAGE_TITLE = "VOROTILA — весь каталог"
CATALOG_LINE_UA = "Надходження товару: {date}"
# Баннер вверху страницы «Весь каталог»: файл banner.png в корне репозитория.
# Нет файла — страница без баннера. Можно вписать свою ссылку на картинку в BANNER_URL.
BANNER_FILE = ROOT / "banner.png"
BANNER_URL = ""


def banner_url():
    if BANNER_URL:
        return BANNER_URL
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo or not BANNER_FILE.exists():
        return ""
    import hashlib
    v = hashlib.md5(BANNER_FILE.read_bytes()).hexdigest()[:8]  # новая картинка — новая ссылка
    return f"https://raw.githubusercontent.com/{repo}/main/banner.png?v={v}"


def _telegraph(method, params):
    import json
    import urllib.request
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(f"https://api.telegra.ph/{method}", data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.load(r)
    if not res.get("ok"):
        raise RuntimeError(f"Telegraph {method}: {res.get('error')}")
    return res["result"]


def catalog_url():
    """Ссылка для кнопки «Весь каталог»: CATALOG_URL, иначе страница Telegraph (если уже создана)."""
    if CATALOG_URL:
        return CATALOG_URL
    return feed.load_json(CATALOG_PAGE_FILE, {}).get("url", "")


# ---- Страница «Умови роботи» в Telegraph (секрет TG_TELEGRAPH_TOKEN), кнопка «Умови» ----
# Чтобы поменять текст: правьте TERMS_LINES_UA и запустите «Отправка новых товаров» (dry_run true).
# Ссылка страницы хранится в data/terms_page.json, кнопку «Умови» берут оттуда оба робота.
TERMS_PAGE_FILE = feed.DATA / "terms_page.json"
TERMS_PAGE_TITLE = "VOROTILA — умови роботи"
TERMS_MANAGER_URL = "https://t.me/vorotila_opt_ua"   # ссылка во фразе «Написати менеджеру»
TERMS_HEADER_UA = "УМОВИ РОБОТИ:"
TERMS_LINES_UA = [
    "📋 УМОВИ РОБОТИ",
    "",
    "🤝 Працюємо з ФОП: КАЯФА ДАРІЯ СЕРГІЇВНА, ІПН 3633508502",
    "📦 Тільки гуртові замовлення: мінімальна сума від 5000 грн",
    "💎 Спеціальна ціна: від 15 000 грн",
    "🚚 Доставка по Україні: Нова Пошта",
    "💳 Оплата:",
    "• Пром-оплата",
    "• Оплата частинами:",
    "\u00a0\u00a0\u00a0\u00a0– 2 платежі — 3,4% (тільки ПриватБанк)",
    "\u00a0\u00a0\u00a0\u00a0– 3 платежі — 3,7%",
    "\u00a0\u00a0\u00a0\u00a0– 4 платежі — 4,8%",
    "\u00a0\u00a0\u00a0\u00a0– 5 платежів — 6,5%",
    "\u00a0\u00a0\u00a0\u00a0– 6 платежів — 7,7%",
    "\u00a0\u00a0\u00a0\u00a0– 10 платежів — 12,5%",
    "\u00a0\u00a0\u00a0\u00a0– 12 платежів — 15%",
    "\u00a0\u00a0\u00a0\u00a0– до 24 платежів — 27,6%",
    "• Оплата на рахунок",
    "• Картка Visa/Mastercard (WayForPay)",
    "📝 Актуальна наявність та знижки: у менеджера",
    "✍️ Замовлення: «Написати менеджеру»",
]


def terms_url():
    """Ссылка для кнопки «Умови» (пусто, пока страница не создана — тогда кнопки нет)."""
    return feed.load_json(TERMS_PAGE_FILE, {}).get("url", "")


def _terms_line(t):
    """Строка страницы (список узлов); «Написати менеджеру» — кликабельная ссылка на менеджера."""
    phrase = "Написати менеджеру"
    if phrase in t and TERMS_MANAGER_URL:
        a, b = t.split(phrase, 1)
        return [x for x in (a, {"tag": "a", "attrs": {"href": TERMS_MANAGER_URL}, "children": [phrase]}, b) if x]
    return [t] if t else []


def update_terms_page():
    """Создаёт (первый раз) и обновляет страницу Telegraph «Умови роботи»."""
    token = os.environ.get("TG_TELEGRAPH_TOKEN", "").strip()
    if not token:
        return
    try:
        page = feed.load_json(TERMS_PAGE_FILE, {})
        content = []
        if banner_url():
            content.append({"tag": "figure", "children": [{"tag": "img", "attrs": {"src": banner_url()}}]})
        content.append({"tag": "p", "children": [{"tag": "b", "children": [TERMS_HEADER_UA]}]})
        body = []
        for k, t in enumerate(TERMS_LINES_UA):  # одним блоком, строка под строкой (как в макете)
            if k:
                body.append({"tag": "br"})
            body += _terms_line(t)
        content.append({"tag": "p", "children": body})
        params = {"access_token": token, "title": TERMS_PAGE_TITLE, "author_name": "VOROTILA",
                  "author_url": SITE_URL, "content": content}
        if page.get("path"):
            _telegraph(f"editPage/{page['path']}", params)
        else:
            res = _telegraph("createPage", params)
            page = {"path": res["path"], "url": res["url"]}
            feed.save_json(TERMS_PAGE_FILE, page)
        print(f"Страница «Умови» обновлена: {page['url']}")
    except Exception as e:  # noqa: BLE001  — страница не должна ломать отправку
        print(f"ВНИМАНИЕ: не удалось обновить страницу «Умови»: {e}")


def _channel_file_posts():
    """Все посты канала с нашими xlsx-файлами (через аккаунт TG_SESSION): [(дата, ссылка)], новые сверху."""
    import re
    from telethon.sessions import StringSession
    from telethon.sync import TelegramClient

    from telegram_fetch import _resolve_channel
    out = []
    with TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["TG_API_ID"]),
                        os.environ["TG_API_HASH"]) as client:
        ch = _resolve_channel(client, os.environ["TG_POST_CHANNEL"])
        uname = getattr(ch, "username", None)
        for msg in client.iter_messages(ch, limit=3000):
            name = getattr(getattr(msg, "file", None), "name", None) or ""
            m = re.match(r"(?:Новые_товары|Товары)_(\d{4}-\d{2}-\d{2})", name)
            if not m:
                continue
            link = f"https://t.me/{uname}/{msg.id}" if uname else f"https://t.me/c/{ch.id}/{msg.id}"
            out.append((m.group(1), link))
    return out  # iter_messages идёт от новых к старым


def update_catalog_page():
    """Создаёт (при первом запуске) и обновляет страницу Telegraph со списком всех файлов канала."""
    token = os.environ.get("TG_TELEGRAPH_TOKEN", "").strip()
    if not token or CATALOG_URL:
        return
    try:
        page = feed.load_json(CATALOG_PAGE_FILE, {})
        posts = _channel_file_posts() if os.environ.get("TG_SESSION") else []
        content = []
        if banner_url():
            content.append({"tag": "figure", "children": [{"tag": "img", "attrs": {"src": banner_url()}}]})
        if FULL.get("url"):
            content.append({"tag": "p", "children": [{"tag": "b", "children": [
                {"tag": "a", "attrs": {"href": FULL["url"]},
                 "children": [f"📦 Весь каталог одним файлом — {FULL['count']} товарів у наявності"]}]}]})
        content.append({"tag": "p", "children": ["Усі файли з товарами нашого каналу. Найсвіжіші — зверху."]})
        per_day = {}
        for d, _ in posts:
            per_day[d] = per_day.get(d, 0) + 1
        seen = {}
        for d, link in posts:
            text = CATALOG_LINE_UA.format(date=date.fromisoformat(d).strftime("%d.%m.%Y"))
            if per_day[d] > 1:
                seen[d] = seen.get(d, 0) + 1
                text += f" (файл {per_day[d] - seen[d] + 1} з {per_day[d]})"
            content.append({"tag": "p", "children": [{"tag": "a", "attrs": {"href": link},
                                                      "children": [text]}]})
        params = {"access_token": token, "title": CATALOG_PAGE_TITLE, "author_name": "VOROTILA",
                  "author_url": SITE_URL, "content": content}
        if page.get("path"):
            res = _telegraph(f"editPage/{page['path']}", params)
        else:
            res = _telegraph("createPage", params)
            page = {"path": res["path"], "url": res["url"]}
            feed.save_json(CATALOG_PAGE_FILE, page)
        print(f"Страница «Весь каталог» обновлена ({len(posts)} файлов): {page['url']}")
    except Exception as e:  # noqa: BLE001  — страница не должна ломать отправку
        print(f"ВНИМАНИЕ: не удалось обновить страницу каталога: {e}")


def resend_old(dry):
    """Разовый режим: старые посты с файлами (без кнопок, отправлены с личного аккаунта)
    отправить заново через бота с новой подписью и кнопками, затем удалить старые."""
    import re
    import tempfile
    from telethon.sessions import StringSession
    from telethon.sync import TelegramClient

    from telegram_fetch import _resolve_channel
    if not os.environ.get("TG_BOT_TOKEN", "").strip():
        raise SystemExit("Для повторной отправки нужен секрет TG_BOT_TOKEN (ключ бота).")
    with TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["TG_API_ID"]),
                        os.environ["TG_API_HASH"]) as client:
        ch = _resolve_channel(client, os.environ["TG_POST_CHANNEL"])
        old = []
        for msg in client.iter_messages(ch, limit=3000):
            name = getattr(getattr(msg, "file", None), "name", None) or ""
            m = re.match(r"(?:Новые_товары|Товары)_(\d{4}-\d{2}-\d{2})", name)
            if m and not msg.reply_markup:
                old.append((msg, name, m.group(1)))
        old.sort(key=lambda x: x[0].id)  # от старых к новым, как были в канале
        print(f"Старых постов с файлами (без кнопок): {len(old)}")
        for msg, name, _ in old:
            print(f"  {msg.id}: {name}")
        if not old:
            return
        if dry:
            print("Пробный запуск: ничего не отправлено и не удалено.")
            return
        tmp = Path(tempfile.mkdtemp())
        ready = []
        for msg, name, d in old:
            path = tmp / name
            client.download_media(msg, file=str(path))
            cm = re.search(r"(\d+)\s*шт", msg.message or "")
            if cm:
                count = int(cm.group(1))
            else:
                from openpyxl import load_workbook
                count = sum(1 for r in load_workbook(path).active.iter_rows(min_col=1, max_col=1, values_only=True)
                            if r[0] and str(r[0]).strip() not in ("Артикул",) and len(str(r[0])) < 20)
            ready.append((path, html_caption(count, d)))
        if not feed.load_json(CATALOG_PAGE_FILE, {}).get("url"):
            update_catalog_page()  # чтобы кнопка «Весь каталог» уже была в новых постах
        send_bot(ready)  # сначала новые посты — если что-то сломается, старые останутся
        client.delete_messages(ch, [m.id for m, _, _ in old])
        print(f"Удалено старых постов: {len(old)}")
    update_catalog_page()
    print("Готово: файлы отправлены заново через бота.")


FULL_NAME = "vorotila_catalog.xlsx"   # файл «Весь каталог» на GitHub Pages (папка docs)
FULL = {}  # {"url": …, "count": …} — для страницы «Весь каталог»


def row_for(art, rec, prom):
    photos = list(rec.get("images", [])) + list((rec.get("site") or {}).get("images", []))
    return {
        "article": art,
        "name": feed.short_name(feed.names_for(art, rec)[0]),
        "box": rec.get("box"),
        "price": feed.sell_price(rec["price"]),
        "link": prom_api.product_link(prom[art], S.PROM_SHOP_URL, feed.short_name(rec["name"])),
        "photo": feed.IMG_DIR / photos[0] if photos else None,
        "source": rec.get("source") or "",
        "first_seen": rec.get("first_seen") or "",
    }


def _in_stock(rec):
    site = rec.get("site") or {}
    return not (site.get("in_stock") is False or rec.get("out_since") or rec.get("dropped"))


def write_full_catalog(catalog, prom, dry):
    """Один файл со всеми товарами в наличии, которые уже есть на Prom (свежие сверху).
    Лежит в docs/ (GitHub Pages), ссылка — первой строкой на странице «Весь каталог»."""
    import hashlib
    import json
    arts = [a for a, r in catalog.items() if a in prom and r.get("price") is not None and _in_stock(r)]
    arts.sort(key=lambda a: (catalog[a].get("first_seen") or "",
                             int("".join(ch for ch in a if ch.isdigit()) or 0)), reverse=True)
    rows = [row_for(a, catalog[a], prom) for a in arts]
    FULL.update(url=f"{feed.base_url()}/{FULL_NAME}", count=len(rows))
    print(f"Файл «Весь каталог»: {len(rows)} товаров в наличии")
    if dry or not rows:
        return
    digest = hashlib.md5(json.dumps([(r["article"], r["name"], r["price"], r["link"]) for r in rows],
                                    ensure_ascii=False).encode()).hexdigest()
    state = feed.load_json(CATALOG_PAGE_FILE, {})
    target = feed.DOCS / FULL_NAME
    if state.get("full_hash") == digest and target.exists():
        return  # ничего не поменялось — файл не пересобираем
    feed.DOCS.mkdir(exist_ok=True)
    build_xlsx(rows, target, small=True)
    state = feed.load_json(CATALOG_PAGE_FILE, {})
    state["full_hash"] = digest
    feed.save_json(CATALOG_PAGE_FILE, state)


def main():
    dry = "--dry-run" in sys.argv
    update_terms_page()  # страница «Умови» (и при пробном запуске), чтобы кнопка «Умови» работала
    if "--resend-all" in sys.argv:
        resend_old(dry)
        return
    if not S.ANNOUNCE_TO_TELEGRAM:
        print("Отправка в канал выключена в settings.py")
        return
    catalog = feed.load_json(feed.CATALOG_FILE, {})
    announced = feed.load_json(ANNOUNCED_FILE, {})
    token = os.environ.get("PROM_API_TOKEN")
    if not token:
        sys.exit("Не задан секрет PROM_API_TOKEN (ключ API из кабинета Prom).")

    prom = prom_api.fetch_products(token)
    print(f"Товаров в вашем магазине на Prom (с артикулом): {len(prom)}")

    rows = []
    for art in sorted(catalog, key=lambda a: -int("".join(ch for ch in a if ch.isdigit()) or 0)):
        if art in announced or art not in prom:
            continue
        rec = catalog[art]
        if rec.get("price") is None:
            continue
        since = getattr(S, "ANNOUNCE_FROM_DATE", "")
        if since and (rec.get("first_seen") or "") < since:
            continue
        rows.append(row_for(art, rec, prom))
    since = getattr(S, "ANNOUNCE_FROM_DATE", "")
    if since:
        print(f"Отсечка по дате: только товары, появившиеся в канале с {since}")
    waiting = len([a for a in catalog if a not in announced and a not in prom
                   and (not since or (catalog[a].get("first_seen") or "") >= since)])
    print(f"Новых товаров, уже появившихся на Prom: {len(rows)}. Ещё не появились на Prom: {waiting}")
    write_full_catalog(catalog, prom, dry)
    per_night = getattr(S, "ANNOUNCE_FILES_PER_NIGHT", 0)
    if per_night and announced and len(rows) > per_night * S.ANNOUNCE_MAX_PER_FILE:
        # новинок много (например, сразу сотни с сайта) — в канал по per_night файлов за ночь:
        # сначала товары из Telegram-канала поставщика, потом с сайта; внутри — самые свежие
        rows.sort(key=lambda r: r["first_seen"], reverse=True)
        rows.sort(key=lambda r: r["source"].startswith("сайт"))
        later = len(rows) - per_night * S.ANNOUNCE_MAX_PER_FILE
        rows = rows[: per_night * S.ANNOUNCE_MAX_PER_FILE]
        print(f"Сегодня в канал: {len(rows)}, остальные {later} — в следующие ночи")
    if not dry and not feed.load_json(CATALOG_PAGE_FILE, {}).get("url"):
        update_catalog_page()  # первый раз: создать страницу, чтобы кнопка «Весь каталог» уже работала
    if not rows:
        if not dry:
            update_catalog_page()  # новых нет — всё равно обновить страницу (баннер, тексты)
        return

    OUT_DIR.mkdir(exist_ok=True)
    today = date.today().isoformat()
    n = S.ANNOUNCE_MAX_PER_FILE
    outgoing = []
    if not announced:
        # Первая отправка (накопившиеся товары): файлами по ANNOUNCE_MAX_PER_FILE.
        chunks = [rows[i:i + n] for i in range(0, len(rows), n)]
        for k, chunk in enumerate(chunks, 1):
            suffix = f"_{k}" if len(chunks) > 1 else ""
            outgoing.append((f"Товары_{today}{suffix}", chunk))
    else:
        # Дальше: один файл на каждый новый файл поставщика, как есть.
        groups = {}
        for r in rows:
            groups.setdefault(r["source"], []).append(r)
        if per_night and len(groups) > per_night:
            # файлов было бы больше, чем можно за ночь — собираем всё в файлы по ANNOUNCE_MAX_PER_FILE
            groups = {k: rows[i:i + n] for k, i in enumerate(range(0, len(rows), n))}
        for k, (src, chunk) in enumerate(groups.items(), 1):
            suffix = f"_{k}" if len(groups) > 1 else ""
            outgoing.append((f"Новые_товары_{today}{suffix}", chunk))
    ready = []
    for name, chunk in outgoing:
        path = OUT_DIR / f"{name}.xlsx"
        build_xlsx(chunk, path)
        if os.environ.get("TG_BOT_TOKEN", "").strip():
            caption = html_caption(len(chunk), today)
        else:
            caption = f"Новые товары на Prom: {len(chunk)} шт. ({today})"
            if notes():
                caption += "\n\n" + "\n".join(notes())
        ready.append((path, caption))
    print("Файлов к отправке: " + str(len(ready)) + " (товаров в файлах: "
          + ", ".join(str(len(c)) for _, c in outgoing) + ")")
    outgoing = ready
    for r in rows[:3]:
        print(f"  пример: {r['article']} | {r['name'][:40]} | {r['price']} | {r['link']}")
    if dry:
        if os.environ.get("TG_POST_CHANNEL") and (os.environ.get("TG_SESSION")
                                                  or os.environ.get("TG_BOT_TOKEN", "").strip()):
            send(None)  # только проверка доступа к каналу
        print("Пробный запуск: в канал ничего не отправлено, отметки не сохранены.")
        return
    send(outgoing)
    for r in rows:
        announced[r["article"]] = today
    feed.save_json(ANNOUNCED_FILE, announced)
    update_catalog_page()
    print("Готово.")


if __name__ == "__main__":
    main()
