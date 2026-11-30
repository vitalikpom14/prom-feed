"""Разбор xlsx поставщика -> каталог -> файл импорта для Prom.ua.

Запуск вручную:  python feed.py путь/к/файлу.xlsx [ещё_файл.xlsx ...]
Обычно вызывается из run.py.
"""
import hashlib
import io
import json
import os
import re
import sys
import zipfile
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from xml.etree import ElementTree as ET

import openpyxl
from openpyxl import Workbook
from PIL import Image

import settings as S

ROOT = Path(__file__).parent
DATA = ROOT / "data"
DOCS = ROOT / "docs"
IMG_DIR = DOCS / "img"
CATALOG_FILE = DATA / "catalog.json"
STATE_FILE = DATA / "state.json"

FEED_NAME = "prom_import.xlsx"
LAST_FEED_COUNT = 0  # сколько товаров в последнем собранном файле (для отчёта)
# Итоги автоочистки за запуск (для отчёта): убраны из фида / вернулись / защита не дала опубликовать
FEED_REPORT = {"dropped": [], "returned": [], "guard": ""}


def base_url():
    """Адрес, по которому файлы будут доступны в интернете (GitHub Pages)."""
    env = os.environ.get("BASE_URL")
    if env:
        return env.rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY")  # "владелец/репозиторий"
    if repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}"
    return "https://ВАШ-ЛОГИН.github.io/ВАШ-РЕПОЗИТОРИЙ"


# ---------------------------------------------------------------- чтение xlsx

def clean(text):
    if text is None:
        return ""
    text = str(text).replace("\xa0", " ").replace("​", "")
    return re.sub(r"\s+", " ", text).strip()


def parse_price(raw):
    """'5,5$' -> 5.5 ; 9 -> 9.0 ; '12 $' -> 12.0"""
    if raw is None:
        return None
    s = str(raw).replace("\xa0", " ").replace(",", ".")
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group()) if m else None


def parse_int(raw):
    m = re.search(r"\d+", str(raw)) if raw is not None else None
    return int(m.group()) if m else None


def _cell_images_map(path):
    """Картинки WPS, вставленные формулой DISPIMG: ID -> байты."""
    out = {}
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if "xl/cellimages.xml" not in names:
                return out
            rels = ET.fromstring(z.read("xl/_rels/cellimages.xml.rels"))
            rid_to_target = {r.get("Id"): r.get("Target") for r in rels}
            tree = ET.fromstring(z.read("xl/cellimages.xml"))
            embed = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
            for ci in tree:  # каждый <cellImage>
                cid = blip = None
                for el in ci.iter():
                    if el.tag.endswith("}cNvPr"):
                        cid = el.get("name")
                    elif el.tag.endswith("}blip"):
                        blip = el.get(embed)
                target = rid_to_target.get(blip)
                if cid and target:
                    p = "xl/" + target.replace("xl/", "").lstrip("/")
                    if p in names:
                        out[cid] = z.read(p)
    except Exception as e:  # noqa: BLE001
        print(f"  ! не удалось прочитать вшитые картинки WPS: {e}")
    return out


def _find_columns(ws):
    """Ищем колонки по заголовкам; если не нашли — берём позиции по умолчанию."""
    want = {
        "article": ("артикул", "арт"),
        "name": ("название", "наименование", "назва", "товар"),
        "photo": ("фото", "foto", "картинка"),
        "box": ("в ящ", "ящ", "в ящике"),
        "price": ("цена", "ціна", "price"),
    }
    cols = {}
    header_row = 1
    for r in range(1, 6):
        for c in range(1, 12):
            v = clean(ws.cell(r, c).value).lower()
            if not v:
                continue
            for key, variants in want.items():
                if key not in cols and any(v == x or v.startswith(x) for x in variants):
                    cols[key] = c - 1
                    header_row = r
    default = {"article": 0, "name": 1, "photo": 2, "box": 3, "price": 4}
    for k, v in default.items():
        cols.setdefault(k, v)
    return cols, header_row


def _to_jpeg(raw):
    """Любой формат (png/webp/jpg) -> JPEG на белом фоне, не шире 1200 px."""
    im = Image.open(io.BytesIO(raw))
    im.load()
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    im.thumbnail((1200, 1200))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88, optimize=True)
    return buf.getvalue(), im.size


def parse_xlsx(path):
    """Возвращает список товаров: article, name, box, price, images=[(bytes,(w,h))]"""
    wb = openpyxl.load_workbook(path)
    ws = wb.active
    cols, header_row = _find_columns(ws)
    cell_imgs = _cell_images_map(path)

    # картинки, лежащие поверх ячеек: строка -> список
    row_imgs = {}
    for im in getattr(ws, "_images", []):
        try:
            a = im.anchor._from
            row_imgs.setdefault(a.row + 1, []).append((a.col, a.colOff, a.rowOff, im._data()))
        except Exception as e:  # noqa: BLE001
            print(f"  ! пропущена картинка: {e}")

    items = []
    for r in range(header_row + 1, ws.max_row + 1):
        art = ws.cell(r, cols["article"] + 1).value
        name = clean(ws.cell(r, cols["name"] + 1).value)
        if art is None or not name:
            continue
        article = clean(art)
        if article.endswith(".0"):
            article = article[:-2]

        blobs = [b for *_, b in sorted(row_imgs.get(r, []), key=lambda t: t[:3])]
        photo_cell = ws.cell(r, cols["photo"] + 1).value
        if isinstance(photo_cell, str):
            m = re.search(r'DISPIMG\("(ID_[0-9A-F]+)"', photo_cell)
            if m and m.group(1) in cell_imgs:
                blobs.append(cell_imgs[m.group(1)])

        imgs, seen = [], set()
        for b in blobs:
            try:
                jpg, size = _to_jpeg(b)
            except Exception as e:  # noqa: BLE001
                print(f"  ! артикул {article}: картинка не открылась ({e})")
                continue
            h = hashlib.md5(jpg).hexdigest()
            if h in seen:
                continue
            seen.add(h)
            imgs.append((jpg, size))
        # Первым ставим самое «квадратное» фото — оно лучше смотрится в каталоге Prom
        imgs.sort(key=lambda t: abs(t[1][0] / t[1][1] - 1))

        items.append(
            {
                "article": article,
                "name": name,
                "box": parse_int(ws.cell(r, cols["box"] + 1).value),
                "price": parse_price(ws.cell(r, cols["price"] + 1).value),
                "images": imgs[: S.MAX_IMAGES],
            }
        )
    return items


# ----------------------------------------------------------------- каталог

def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def safe_name(article):
    return re.sub(r"[^0-9A-Za-zА-Яа-я_-]", "_", article)


def update_catalog(catalog, items, source, added=None):
    today = date.today().isoformat()
    added = added or today
    new = upd = 0
    for it in items:
        art = it["article"]
        rec = catalog.get(art)
        if rec is None:
            rec = {"first_seen": added}
            catalog[art] = rec
            new += 1
        else:
            if rec.get("name") != it["name"] or rec.get("price") != it["price"]:
                upd += 1
        if rec.get("name") != it["name"]:
            rec["name_uk"] = None  # название изменилось — перевести заново
            rec["name_ru"] = None
        site = rec.get("site")
        if site and site.get("found") and site.get("in_stock") is False:
            # товар снова в файле поставщика, а на сайте был «нет в наличии» —
            # проверить сайт в этот же запуск, не дожидаясь обычных 3 дней
            site["checked"] = "2000-01-01"
        rec.update(name=it["name"], price=it["price"], box=it["box"],
                   last_seen=today, source=source)
        if it["images"]:  # новые фото заменяют старые; нет фото — оставляем прежние
            for old in rec.get("images", []):
                (IMG_DIR / old).unlink(missing_ok=True)
            files = []
            IMG_DIR.mkdir(parents=True, exist_ok=True)
            for i, (jpg, _size) in enumerate(it["images"], 1):
                fn = f"{safe_name(art)}-{i}-{hashlib.md5(jpg).hexdigest()[:6]}.jpg"
                (IMG_DIR / fn).write_bytes(jpg)
                files.append(fn)
            rec["images"] = files
    return new, upd


# ---------------------------------------------------------------- перевод

_UK_LETTERS = re.compile(r"[іїєґІЇЄҐ]")


def is_uk(text):
    """Название написано по-украински (есть буквы і, ї, є, ґ)."""
    return bool(_UK_LETTERS.search(text or ""))


try:  # ручные названия: names_manual.py рядом с feed.py (артикул -> (рус, укр))
    from names_manual import NAMES as MANUAL_NAMES
except Exception:  # noqa: BLE001
    MANUAL_NAMES = {}


def names_for(art, rec):
    """Полные названия (рус, укр). Порядок: ручные -> сайт поставщика -> перевод -> как у поставщика.
    Украинского может не быть (None), если перевод ещё не удался."""
    man_ru, man_uk = MANUAL_NAMES.get(art, ("", ""))
    site = rec.get("site") or {}
    src = rec["name"]
    ru = man_ru or rec.get("name_ru") or src
    uk = man_uk or site.get("name_uk") or rec.get("name_uk") or (src if is_uk(src) else None)
    return ru, uk


class _Translator:
    """Перевод названий: сначала Google, если не пускает — MyMemory. С паузой между запросами."""

    def __init__(self, src, dst):
        from deep_translator import GoogleTranslator, MyMemoryTranslator
        codes = {"ru": "ru-RU", "uk": "uk-UA"}
        self.engines = [lambda: GoogleTranslator(source=src, target=dst),
                        lambda: MyMemoryTranslator(source=codes[src], target=codes[dst])]
        self.tr = self.engines.pop(0)()
        self.fails = 0

    def __call__(self, text):
        import time
        while True:
            try:
                time.sleep(0.7)
                res = self.tr.translate(text)
                if res and res.strip() and res.strip() != text.strip():
                    return res.strip()
                raise ValueError("пустой перевод")
            except Exception as e:  # noqa: BLE001
                self.fails += 1
                if self.engines:  # пробуем другой сервис
                    print(f"  ! {type(self.tr).__name__} не перевёл ({str(e)[:80]}), пробую другой сервис")
                    self.tr = self.engines.pop(0)()
                    continue
                raise


def translate_missing(catalog):
    if not S.TRANSLATE_UK:
        return
    # переводим только то, чего нет ни в ручных названиях, ни на сайте поставщика
    todo = [(a, r) for a, r in catalog.items() if names_for(a, r)[1] is None]
    todo_ru = [(a, r) for a, r in catalog.items()
               if is_uk(r["name"]) and not r.get("name_ru") and not MANUAL_NAMES.get(a, ("",))[0]]
    if not todo and not todo_ru:
        return
    ok = ok_ru = 0
    for jobs, src, dst, key in ((todo, "ru", "uk", "name_uk"), (todo_ru, "uk", "ru", "name_ru")):
        if not jobs:
            continue
        try:
            tr = _Translator(src, dst)
        except Exception as e:  # noqa: BLE001
            print(f"  ! перевод недоступен: {e}")
            return
        for art, rec in jobs:
            try:
                rec[key] = tr(short_name(rec["name"]))
                if key == "name_uk":
                    ok += 1
                else:
                    ok_ru += 1
            except Exception as e:  # noqa: BLE001
                print(f"  ! не перевёл «{rec['name'][:30]}…» ({src}->{dst}): {str(e)[:120]}")
                break  # все сервисы не пускают — попробуем следующей ночью
    left = [a for a, r in catalog.items() if names_for(a, r)[1] is None]
    print(f"  переведено названий: на укр. {ok}, на рус. {ok_ru}")
    if left:
        print(f"  ВНИМАНИЕ: без украинского названия {len(left)} товаров (впишите в names_manual.py): "
              + ", ".join(left[:20]))


# ----------------------------------------------------------- файл для Prom

# Заголовки — точно как в выгрузке из вашего кабинета Prom (украинские)
BASE_COLUMNS = [
    "Код_товару",
    "Назва_позиції",
    "Назва_позиції_укр",
    "Пошукові_запити",
    "Пошукові_запити_укр",
    "Опис",
    "Опис_укр",
    "Тип_товару",
    "Ціна",
    "Валюта",
    "Одиниця_виміру",
    "Мінімальний_обсяг_замовлення",
    "Посилання_зображення",
    "Наявність",
    "Номер_групи",
    "Назва_групи",
    "Виробник",
    "Країна_виробник",
    "Код_маркування_(GTIN)",
    "Номер_пристрою_(MPN)",
    "Вага,кг",
    "Ширина,см",
    "Висота,см",
    "Довжина,см",
    "Особисті_нотатки",
    "Ідентифікатор_товару",  # ваш постоянный ID товара для Prom = артикул поставщика
]
SPEC_TRIPLE = ["Назва_Характеристики", "Одиниця_виміру_Характеристики", "Значення_Характеристики"]
COLUMNS = BASE_COLUMNS + SPEC_TRIPLE * S.MAX_SPECS


def short_name(name):
    """Убираем служебные '(60 в ящ)' и обрезаем до NAME_MAX по границе слова."""
    n = re.sub(r"[\(（]\s*\d+\s*в\s*ящ\.?\s*[\)）]", "", name, flags=re.I)
    n = re.sub(r"\s+", " ", n).strip(" ,.-–")
    if len(n) <= S.NAME_MAX:
        return n
    cut = n[: S.NAME_MAX]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(" ,.-–(（")


def sell_price(cost):
    """Цена на Prom в грн: цена поставщика ($) × курс × (1 + наценка/100) из settings.py."""
    return money(cost * S.USD_RATE * (1 + S.MARKUP_PCT / 100))


def money(x):
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _num(text):
    m = re.search(r"\d+(?:[.,]\d+)?", text or "")
    return float(m.group(0).replace(",", ".")) if m else None


def _spec(specs, *patterns):
    for name, val in specs:
        if any(re.search(p, name, re.I) for p in patterns):
            return val
    return ""


def _size_cm(val):
    n = _num(val)
    if n is None:
        return ""
    if re.search(r"\bмм\b|mm", val, re.I):
        n = n / 10
    elif re.search(r"(?<![смк])\bм\b", val):
        n = n * 100
    return round(n, 1)


def _weight_kg(val):
    n = _num(val)
    if n is None:
        return ""
    if re.search(r"\bг\b|\bгр|\bg\b", val, re.I) and not re.search(r"кг|kg", val, re.I):
        n = n / 1000
    return round(n, 3)


def _dims(specs):
    """Ширина, Висота, Довжина (см): из отдельных характеристик или из «Розміри 24 Х 20 Х 9 см»
    (порядок в «Розміри» считаем Д × Ш × В)."""
    w = _size_cm(_spec(specs, r"^ширина$"))
    h = _size_cm(_spec(specs, r"^(висота|высота)$"))
    ln = _size_cm(_spec(specs, r"^(довжина|длина)$"))
    sz = _spec(specs, r"^(розміри|размеры|габарити|габариты)")
    nums = re.findall(r"\d+(?:[.,]\d+)?", sz)
    if len(nums) == 3:
        unit = " мм" if re.search(r"мм|mm", sz, re.I) else " м" if re.search(r"(?<![смк])\bм\b", sz) else " см"
        d3 = [_size_cm(n + unit) for n in nums]
        ln, w, h = ln or d3[0], w or d3[1], h or d3[2]
    return [w, h, ln]


def _video_html(ids):
    return "".join(
        f'<p><iframe width="560" height="315" src="//www.youtube.com/embed/{v}?rel=0" '
        f'frameborder="0" allowfullscreen="allowfullscreen"></iframe></p>' for v in ids[: S.MAX_VIDEOS])


def _keywords(*names):
    words = []
    for n in names:
        n = short_name(n or "")
        if n and n.lower() not in [w.lower() for w in words]:
            words.append(n)
    return ", ".join(words)[:1024]


def _min_note(text):
    """Отдельная жирная строка в начале описания про минимальную сумму заказа."""
    return f"<p><strong>{text}</strong></p>" if text else ""


def _out_of_stock_drop(r, art, unavailable, today):
    """Автоочистка. Запоминает, с какого дня товара нет в наличии (out_since).
    True = товара нет дольше OUT_OF_STOCK_DROP_DAYS дней подряд -> в фид не включать.
    Товар снова в наличии -> дата стирается, отсчёт при следующем отсутствии начнётся заново."""
    if not unavailable:
        if r.pop("out_since", None) and r.pop("dropped", None):
            FEED_REPORT["returned"].append(art)
        return False
    r.setdefault("out_since", today.isoformat())
    days = getattr(S, "OUT_OF_STOCK_DROP_DAYS", 0)
    if not days:
        r.pop("dropped", None)
        return False
    since = datetime.strptime(r["out_since"], "%Y-%m-%d").date()
    if (today - since).days < days:
        return False
    if not r.get("dropped"):
        r["dropped"] = today.isoformat()
        FEED_REPORT["dropped"].append(art)
    return True


def build_rows(catalog):
    base = base_url()
    today = date.today()
    rows = []
    FEED_REPORT["dropped"], FEED_REPORT["returned"] = [], []
    for art in sorted(catalog, key=lambda a: (-int(re.sub(r"\D", "", a) or 0), a)):
        r = catalog[art]
        if r.get("price") is None:
            continue  # без цены на Prom товар не создать
        # дата первого попадания в файл для Prom — не меняется при следующих запусках
        r.setdefault("feed_date", today.isoformat())
        stale = False
        if S.STALE_DAYS:
            seen = datetime.strptime(r["last_seen"], "%Y-%m-%d").date()
            stale = (today - seen).days > S.STALE_DAYS
        site = r.get("site") or {}
        if _out_of_stock_drop(r, art, stale or site.get("in_stock") is False, today):
            continue  # давно нет в наличии — убираем из файла для Prom
        name_ru, full_uk = names_for(art, r)  # ручные -> сайт -> перевод
        name = short_name(name_ru)
        full_uk = full_uk or name_ru  # перевода пока нет — временно русское (повтор следующей ночью)
        name_uk = short_name(full_uk)
        specs = site.get("specs") or []
        box = f"<p>В ящике: {r['box']} шт.</p>" if r.get("box") else ""
        box_uk = f"<p>В ящику: {r['box']} шт.</p>" if r.get("box") else ""
        d_uk = site.get("desc_uk") or ""
        d_ru = site.get("desc_ru") or d_uk  # русской версии нет — оставляем украинскую
        video = _video_html(site.get("videos") or [])
        pay_ru = getattr(S, "PAY_PARTS_NOTE_RU", "")
        pay_uk = getattr(S, "PAY_PARTS_NOTE_UK", "")
        spec_ru = getattr(S, "SPECIAL_PRICE_NOTE_RU", "")
        spec_uk = getattr(S, "SPECIAL_PRICE_NOTE_UK", "")
        notes_ru = (_min_note(S.MIN_SUM_NOTE_RU) + (f"<p>{pay_ru}</p>" if pay_ru else "")
                    + (f"<p>{spec_ru}</p>" if spec_ru else ""))
        notes_uk = (_min_note(S.MIN_SUM_NOTE_UK) + (f"<p>{pay_uk}</p>" if pay_uk else "")
                    + (f"<p>{spec_uk}</p>" if spec_uk else ""))
        desc = f"{notes_ru}{video}<p>{name_ru}</p>{d_ru}{box}"
        desc_uk = f"{notes_uk}{video}<p>{full_uk}</p>{d_uk}{box_uk}"
        photos = list(r.get("images", [])) + list(site.get("images", []))
        if not photos and str(r.get("source", "")).startswith("сайт"):
            continue  # товар с сайта, фото ещё не скачались — добавим в фид, когда будут
        brand = site.get("brand") or _spec(specs, r"^(виробник|производитель|бренд|торгова марка|торговая марка|brand)$")
        country = _spec(specs, r"країна|страна")
        spec_cells = []
        for sname, sval in specs[: S.MAX_SPECS]:
            spec_cells += [sname, "", sval]
        spec_cells += [""] * (3 * S.MAX_SPECS - len(spec_cells))
        rows.append(
            [
                art,
                name,
                name_uk,
                _keywords(name_ru, site.get("name_ru"), *(site.get("tags_ru") or [])),
                _keywords(full_uk, *(site.get("tags_uk") or [])),
                desc,
                desc_uk,
                S.PRODUCT_TYPE,
                sell_price(r["price"]),
                S.CURRENCY,
                S.UNIT,
                S.MIN_ORDER,
                ",".join(f"{base}/img/{f}" for f in photos[: S.MAX_IMAGES]),
                "-" if (stale or site.get("in_stock") is False) else "+",
                S.GROUP_ID or "",
                "" if S.GROUP_ID else S.GROUP_NAME,
                brand,
                country,
                site.get("gtin") or "",
                site.get("mpn") or "",
                _weight_kg(_spec(specs, r"^(вага|вес)( товару| товара| нетто| брутто)?$")),
                *_dims(specs),
                " ".join(x for x in (getattr(S, "PERSONAL_NOTE", ""), r["feed_date"]) if x),
                re.sub(r"[^0-9A-Za-z_-]", "_", art)[:50],
            ]
            + spec_cells
        )
    limit = getattr(S, "FEED_MAX_ITEMS", 0)
    if limit and len(rows) > limit:
        # больше лимита: сначала убираем «нет в наличии», потом самые старые
        def order(row):
            rec = catalog[row[0]]
            return (row[13] == "-", rec.get("first_seen") or "")
        keep = sorted(rows, key=order)
        kept = {row[0] for row in keep[: limit]}
        keep = [row for row in rows if row[0] in kept]
        print(f"Лимит фида {limit}: не вошло {len(rows) - limit} товаров")
        rows = keep
    return rows


def _published_count(state):
    """Сколько товаров в уже опубликованном файле для Prom."""
    if "feed_count" in state:
        return state["feed_count"]
    target = DOCS / FEED_NAME
    if not target.exists():
        return 0
    try:
        return max(openpyxl.load_workbook(target, read_only=True).active.max_row - 1, 0)
    except Exception:  # noqa: BLE001
        return 0


def guard_ok(rows, state):
    """Защита: новый файл пустой или товаров стало меньше чем FEED_GUARD_PERCENT %
    от прошлого раза — такой файл не публикуем, на Prom остаётся прежний."""
    FEED_REPORT["guard"] = ""
    pct = getattr(S, "FEED_GUARD_PERCENT", 50)
    prev = _published_count(state)
    if not pct or not prev:
        return True
    if len(rows) == 0 or len(rows) * 100 < prev * pct:
        FEED_REPORT["guard"] = (
            f"в новом файле {len(rows)} товаров, а было {prev}. Файл для Prom НЕ обновлён, "
            f"на Prom остался прежний. Если так и должно быть — поставьте FEED_GUARD_PERCENT = 0 "
            f"в settings.py на один запуск, потом верните 50.")
        print("! ЗАЩИТА: " + FEED_REPORT["guard"])
        return False
    return True


def write_feed(rows, state):
    digest = hashlib.md5(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()
    target = DOCS / FEED_NAME
    if state.get("feed_hash") == digest and target.exists():
        return False
    wb = Workbook()
    ws = wb.active
    ws.title = "Export Products Sheet"
    ws.append(COLUMNS)
    for row in rows:
        ws.append(row)
    from openpyxl.utils import get_column_letter
    for i, w in enumerate((12, 50, 50, 30, 30, 60, 60, 8, 10, 8, 8, 10, 60, 8, 14, 16), 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    DOCS.mkdir(exist_ok=True)
    wb.save(target)
    state["feed_hash"] = digest
    state["feed_count"] = len(rows)
    state["feed_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    return True


def write_index(count, state):
    url = f"{base_url()}/{FEED_NAME}"
    (DOCS / "index.html").write_text(
        f"""<!doctype html><meta charset="utf-8"><title>Фид для Prom.ua</title>
<body style="font-family:sans-serif;max-width:640px;margin:40px auto">
<h2>Фид поставщика для Prom.ua</h2>
<p>Ссылка для импорта на Prom: <a href="{url}">{url}</a></p>
<p>Товаров в файле: <b>{count}</b><br>Файл обновлён: {state.get('feed_updated', '—')}</p>
</body>""",
        encoding="utf-8",
    )


# -------------------------------------------------------------------- main

def process_files(paths):
    catalog = load_json(CATALOG_FILE, {})
    state = load_json(STATE_FILE, {})
    done = state.setdefault("processed", [])
    total_new = total_upd = 0
    for p in paths:
        p = Path(p)
        digest = hashlib.md5(p.read_bytes()).hexdigest()
        if digest in done:
            print(f"- {p.name}: уже обработан, пропускаю")
            continue
        print(f"- {p.name}: читаю")
        items = parse_xlsx(p)
        n, u = update_catalog(catalog, items, p.name,
                              date.fromtimestamp(p.stat().st_mtime).isoformat())
        print(f"  товаров в файле: {len(items)}, новых: {n}, изменилось: {u}")
        total_new += n
        total_upd += u
        done.append(digest)
    import enrich
    try:
        import site_source  # новые товары с сайта: «Новинки», потом категории (только «В наявності»)
        site_source.collect(catalog)
    except Exception as e:  # noqa: BLE001 — сбой тут не должен ломать остальной фид
        print(f"! Новые товары с сайта не собраны: {e}")
    enrich.run(catalog, IMG_DIR, _to_jpeg, safe_name)
    translate_missing(catalog)
    rows = build_rows(catalog)
    global LAST_FEED_COUNT
    if guard_ok(rows, state):
        LAST_FEED_COUNT = len(rows)
        changed = write_feed(rows, state)
        state["feed_count"] = len(rows)
        write_index(len(rows), state)
    else:
        LAST_FEED_COUNT = _published_count(state)
        changed = False
        for art in FEED_REPORT["dropped"]:  # файл не опубликован — эти товары на деле не убраны
            catalog[art].pop("dropped", None)
        FEED_REPORT["dropped"] = []
    save_json(CATALOG_FILE, catalog)  # после build_rows: там проставляется feed_date и out_since
    if FEED_REPORT["dropped"]:
        print(f"Убрано из фида (нет в наличии дольше {S.OUT_OF_STOCK_DROP_DAYS} дн.): {len(FEED_REPORT['dropped'])}")
    if FEED_REPORT["returned"]:
        print(f"Вернулись в фид (снова в наличии): {len(FEED_REPORT['returned'])}")
    save_json(STATE_FILE, state)
    print(f"Итого в фиде: {LAST_FEED_COUNT} товаров. Файл {'обновлён' if changed else 'без изменений'}.")
    return total_new, total_upd


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Использование: python feed.py файл.xlsx")
    process_files(sys.argv[1:])
