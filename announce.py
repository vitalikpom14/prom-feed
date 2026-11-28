"""Отправка в ваш Telegram-канал xlsx с новыми товарами (уже есть на Prom) + ссылки.

Запуск:  python announce.py [--dry-run]
--dry-run: ничего не отправлять и не запоминать, только показать, что бы ушло.
"""
import io
import os
import sys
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


def build_xlsx(rows, path):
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
    ws.append(["Артикул", "Название", "Фото", "В ящ", f"Цена, {S.CURRENCY}", "Ссылка на Prom"])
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
            im.thumbnail((120, 120))
            buf = io.BytesIO()
            im.save(buf, "PNG")
            buf.seek(0)
            xi = XLImage(buf)
            ws.add_image(xi, f"C{i}")
    wb.save(path)


def send(files_and_captions):
    from telethon.sessions import StringSession
    from telethon.sync import TelegramClient

    from telegram_fetch import _resolve_channel
    with TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["TG_API_ID"]),
                        os.environ["TG_API_HASH"]) as client:
        entity = _resolve_channel(client, os.environ["TG_POST_CHANNEL"])
        for path, caption in files_and_captions:
            client.send_file(entity, str(path), caption=caption)
            print(f"  отправлено: {Path(path).name}")


def main():
    dry = "--dry-run" in sys.argv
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
        photos = list(rec.get("images", [])) + list((rec.get("site") or {}).get("images", []))
        rows.append({
            "article": art,
            "name": feed.short_name(rec["name"]),
            "box": rec.get("box"),
            "price": feed.sell_price(rec["price"]),
            "link": prom_api.product_link(prom[art], S.PROM_SHOP_URL, feed.short_name(rec["name"])),
            "photo": feed.IMG_DIR / photos[0] if photos else None,
            "source": rec.get("source") or "",
        })
    since = getattr(S, "ANNOUNCE_FROM_DATE", "")
    if since:
        print(f"Отсечка по дате: только товары, появившиеся в канале с {since}")
    waiting = len([a for a in catalog if a not in announced and a not in prom
                   and (not since or (catalog[a].get("first_seen") or "") >= since)])
    print(f"Новых товаров, уже появившихся на Prom: {len(rows)}. Ещё не появились на Prom: {waiting}")
    if not rows:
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
        for k, (src, chunk) in enumerate(groups.items(), 1):
            suffix = f"_{k}" if len(groups) > 1 else ""
            outgoing.append((f"Новые_товары_{today}{suffix}", chunk))
    ready = []
    for name, chunk in outgoing:
        path = OUT_DIR / f"{name}.xlsx"
        build_xlsx(chunk, path)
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
        print("Пробный запуск: в канал ничего не отправлено, отметки не сохранены.")
        return
    send(outgoing)
    for r in rows:
        announced[r["article"]] = today
    feed.save_json(ANNOUNCED_FILE, announced)
    print("Готово.")


if __name__ == "__main__":
    main()
