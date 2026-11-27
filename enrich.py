"""Дополнительные данные с сайта поставщика (tec-star.com.ua).

Для каждого артикула из каталога: поиск на сайте -> карточка -> описание
(укр. и рус.) и дополнительные фото. Всё складывается в catalog[арт]["site"].
Если сайт недоступен или блокирует робота — просто пропускаем этот шаг,
остальной фид собирается как обычно.
"""
import hashlib
import html as htmllib
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from html.parser import HTMLParser

from PIL import Image

import settings as S

SITE = "https://tec-star.com.ua"
SEARCH = SITE + "/index.php?route=product/search&search={}"
UA = "Mozilla/5.0 (compatible; PromFeedBot/1.0; supplier-permitted)"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
BLOCK_MARKERS = re.compile(r"Just a moment|cf-chl|Attention Required|Access denied|"
                           r"Checking your browser|Підтвердіть, що ви не робот", re.I)


class Blocked(Exception):
    """Сайт отказал в доступе (403/429/капча)."""


def looks_blocked(text):
    return bool(text) and "ld+json" not in text and bool(BLOCK_MARKERS.search(text[:6000]))


class Fetcher:
    """Способ 1 — обычный запрос. Если сайт отказал — способ 2: настоящий браузер
    (Chromium без окна). Оба способа могут идти через прокси из секрета SITE_PROXY."""

    def __init__(self):
        self.mode = "http"
        self.proxy = os.environ.get("SITE_PROXY") or None
        self._pw = self._browser = self._ctx = None

    # --- способ 1
    def _http(self, url, binary):
        handlers = []
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity",
                                                   "Accept-Language": "uk,ru;q=0.8"})
        try:
            with opener.open(req, timeout=30) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 503):
                raise Blocked(f"HTTP {e.code}") from e
            if e.code == 404:
                return None
            raise
        return data if binary else data.decode("utf-8", "replace")

    # --- способ 2
    def _start_browser(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        kw = {"proxy": {"server": self.proxy}} if self.proxy else {}
        self._browser = self._pw.chromium.launch(headless=True, **kw)
        self._ctx = self._browser.new_context(user_agent=BROWSER_UA, locale="uk-UA")

    def _browser_get(self, url, binary):
        if self._ctx is None:
            self._start_browser()
        if binary:
            r = self._ctx.request.get(url, timeout=45000)
            if r.status in (403, 429, 503):
                raise Blocked(f"HTTP {r.status} (браузер)")
            return r.body() if r.ok else None
        page = self._ctx.new_page()
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if resp and resp.status == 404:
                return None
            if resp and resp.status in (403, 429, 503):
                time.sleep(8)  # защитная страница иногда пропускает сама через пару секунд
                html = page.content()
                if looks_blocked(html) or "ld+json" not in html and "product/search" not in url:
                    raise Blocked(f"HTTP {resp.status} (браузер)")
                return html
            html = page.content()
            for _ in range(6):  # ждём, пока пройдёт проверка «Just a moment…»
                if not looks_blocked(html):
                    break
                time.sleep(3)
                html = page.content()
            if looks_blocked(html):
                raise Blocked("защитная страница (браузер)")
            return html
        finally:
            page.close()

    def get(self, url, binary=False):
        # в адресах фото бывают пробелы и кириллица («000/ САЙТА/…») — кодируем
        url = urllib.parse.quote(url, safe=":/?&=%#+,;@!$'()*~[]")
        if self.mode == "http":
            try:
                data = self._http(url, binary)
                if not binary and looks_blocked(data):
                    raise Blocked("защитная страница")
                return data
            except Blocked as e:
                if not S.SITE_USE_BROWSER:
                    raise
                print(f"  сайт отказал обычному запросу ({e}) — переключаюсь на браузер")
                self.mode = "browser"
        return self._browser_get(url, binary)

    def close(self):
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._pw = self._browser = self._ctx = None


FETCH = Fetcher()


def get(url, binary=False):
    return FETCH.get(url, binary)


# ------------------------------------------------------------- разбор HTML

class _Gallery(HTMLParser):
    """Собирает ссылки <a class="oct-gallery" href="...">  — фото карточки."""

    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and "oct-gallery" in (a.get("class") or "") and a.get("href"):
            self.urls.append(a["href"].split("?")[0])


def product_links(search_html, article):
    """Ссылки на товары, у которых артикул есть в адресе (…-33732-ua)."""
    found = []
    for m in re.finditer(r'href="([^"#]+)"', search_html):
        href = htmllib.unescape(m.group(1))
        path = href.split("?")[0]
        if re.search(rf"-{re.escape(article)}(?:-ua)?/?$", path):
            if href.startswith("/"):
                href = SITE + href
            if href not in found:
                found.append(href)
    return found[:5]


SITE_DATA_VERSION = 3  # если меняем, что берём с сайта, — уже найденные товары перечитываются


class _Specs(HTMLParser):
    """Пары «название — значение» из таблиц/списков характеристик на странице:
    <tr><td>Назва</td><td>Значення</td></tr>, <dt>/<dd>, а также блоки шаблона
    (…attr…/…spec… с двумя вложенными span/div)."""

    def __init__(self):
        super().__init__()
        self.pairs, self._row, self._cell, self._depth = [], None, None, 0
        self._dt = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag in ("dt", "dd"):
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            cells = [c for c in self._row if c]
            if len(cells) == 2:
                self.pairs.append((cells[0].rstrip(":"), cells[1]))
            self._row = None
        elif tag == "dt" and self._cell is not None:
            self._dt = " ".join("".join(self._cell).split()).rstrip(":")
            self._cell = None
        elif tag == "dd" and self._cell is not None:
            val = " ".join("".join(self._cell).split())
            if self._dt and val:
                self.pairs.append((self._dt, val))
            self._dt, self._cell = None, None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


_SPEC_LINE = re.compile(r"^\s*([^:\-—–]{2,60}?)\s*(?::|\s[-—–]\s|—|–)\s*(.{1,200}?)\s*[;,.]?\s*$")
_SKIP_NAMES = re.compile(r"^(ціна|цена|наявність|наличие|артикул|код товару|код товара|"
                         r"кількість|количество|валюта)$", re.I)


def specs_from_text(text):
    """«Довжина - 140 см», «Потужність: 54 Вт» из описания -> пары."""
    pairs = []
    t = htmllib.unescape(text or "")
    t = re.sub(r"<[^>]+>", "\n", t)
    t = re.sub(r"(?<=[;:.!?])\s*-\s*(?=\S)", "\n", t)
    for line in t.replace(";", "\n").split("\n"):
        m = _SPEC_LINE.match(line)
        if not m:
            continue
        name, val = m.group(1).strip(" -•*"), m.group(2).strip()
        if len(name.split()) > 6 or not val or name.lower().startswith(("http", "www")):
            continue
        pairs.append((name[:1].upper() + name[1:], val))
    return pairs


def merge_specs(*lists, limit=40):
    out, seen = [], set()
    for lst in lists:
        for name, val in lst:
            key = name.lower().strip()
            if not key or key in seen or _SKIP_NAMES.match(key) or len(val) > 255:
                continue
            seen.add(key)
            out.append([name, val])
    return out[:limit]


def videos_from_page(page):
    """ID роликов YouTube со страницы (iframe, ссылки youtu.be / watch?v=)."""
    ids = re.findall(r"(?:youtube(?:-nocookie)?\.com/(?:embed/|watch\?v=|shorts/)|youtu\.be/)"
                     r"([A-Za-z0-9_-]{11})", page)
    return list(dict.fromkeys(ids))


def _ld_value(v):
    if isinstance(v, dict):
        return str(v.get("name") or v.get("value") or "").strip()
    if isinstance(v, list):
        return _ld_value(v[0]) if v else ""
    return str(v or "").strip()


_DESC_START = re.compile(r'<div[^>]+class="[^"]*sc-product-content-text[^"]*"[^>]*>', re.I)
_DESC_END = re.compile(r'<p[^>]+class="[^"]*sc-product-tags|<div[^>]+class="[^"]*sc-product-content-title', re.I)
_SPEC_HEAD = re.compile(r"^(характеристики|технічні характеристики|технические характеристики|"
                        r"параметри|параметры|специфікація|спецификация)\b", re.I)


_KEEP_TAGS = {"p", "br", "ul", "ol", "li", "strong", "b", "em", "i", "u", "h2", "h3", "h4", "h5", "h6",
              "table", "tr", "td", "th", "tbody", "thead", "iframe", "a"}


def _clean_tag(m):
    close, tag = m.group(1), m.group(2).lower()
    if tag not in _KEEP_TAGS:
        return ""
    if tag in ("h5", "h6"):
        tag = "h4"
    if close:
        return f"</{tag}>"
    if tag == "iframe":
        src = re.search(r'src="([^"]+)"', m.group(0))
        if not src or "youtu" not in src.group(1):
            return ""
        return (f'<iframe width="560" height="315" src="{src.group(1)}" frameborder="0" '
                f'allowfullscreen="allowfullscreen">')
    if tag == "a":
        return "<a>"
    return f"<{tag}>"


def description_block(page):
    """HTML описания из карточки (блок «Опис/Описание»), без стилей."""
    m = _DESC_START.search(page)
    if not m:
        return ""
    rest = page[m.end():]
    e = _DESC_END.search(rest)
    h = rest[: e.start()] if e else rest[:100000]
    h = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", h, flags=re.S | re.I)
    h = re.sub(r"</?(span|font|div|section|article)[^>]*>", "", h, flags=re.I)
    h = re.sub(r"<(/?)(\w+)\b[^>]*>", _clean_tag, h)  # все атрибуты (стили и т.п.) — прочь
    h = re.sub(r"<p>\s*(&nbsp;|<br\s*/?>)?\s*</p>", "", h, flags=re.I)
    h = re.sub(r"\s+", " ", h).strip()
    # убираем незакрытые хвосты от обрезки
    h = re.sub(r"</div>\s*$", "", h).strip()
    return h


_SECTION_WORDS = re.compile(r"^(комплектація|комплектация|комплект поставки|переваги|преимущества|"
                            r"опис|описание|особливості|особенности|застосування|применение)\b", re.I)


def specs_from_block(h):
    """Строки после заголовка «Характеристики» (абзацы или пункты списка):
    «Вага - 1,5 кг.» -> (Вага, 1,5 кг). Заканчиваются на следующем заголовке."""
    pairs, in_specs = [], False
    for m in re.finditer(r"<(p|h\d|li|tr)>(.*?)</\1>", h, re.S | re.I):
        tag = m.group(1).lower()
        text = " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).split())
        if not text:
            continue
        head = text.rstrip(": ")
        if _SPEC_HEAD.match(head) and len(head) < 40:
            in_specs = True
            continue
        if tag.startswith("h") or _SECTION_WORDS.match(head) or (len(text) < 40 and text.endswith(":")):
            in_specs = False
            continue
        if in_specs:
            sm = _SPEC_LINE.match(text)
            if sm:
                name, val = sm.group(1).strip(" -•*"), sm.group(2).strip().rstrip(".")
                if val and len(name.split()) <= 6:
                    pairs.append((name[:1].upper() + name[1:], val))
    return pairs


def tags_from_page(page):
    m = re.search(r'class="sc-product-tags"(.*?)</p>', page, re.S)
    if not m:
        return []
    return list(dict.fromkeys(htmllib.unescape(re.sub(r"<[^>]+>", "", a)).strip()
                              for a in re.findall(r"<a[^>]*>(.*?)</a>", m.group(1), re.S) if a.strip()))


def stock_from(data, page):
    """True = в наличии, False = нет (на сайте тогда нет зелёной плашки), None = не удалось понять.
    Основной признак — availability в JSON-LD (проверено: совпадает с зелёной плашкой)."""
    offers = data.get("offers")
    offers = offers if isinstance(offers, list) else [offers]
    for o in offers:
        if isinstance(o, dict) and o.get("availability"):
            a = str(o["availability"]).lower()
            if a.endswith("instock") or a.endswith("limitedavailability"):
                return True
            if a.endswith("outofstock") or a.endswith("soldout") or a.endswith("discontinued"):
                return False
    if re.search(r'sc-module-sticker-green[^>]*>\s*[^<]*(наявн|наличи)', page, re.I):
        return True
    return None


def parse_product(page, article):
    """Всё, что есть о товаре на странице, либо None, если это не тот товар."""
    data = None
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            obj = json.loads(m.group(1))
        except ValueError:
            continue
        cands = obj.get("@graph", [obj]) if isinstance(obj, dict) else obj if isinstance(obj, list) else []
        for o in cands:
            if isinstance(o, dict) and o.get("@type") == "Product":
                data = o
                break
        if data:
            break
    if not data or str(data.get("sku", "")).strip() != str(article):
        return None
    g = _Gallery()
    g.feed(page)
    imgs = list(dict.fromkeys(g.urls))  # slick-карусель дублирует слайды
    for jl in (data.get("image") if isinstance(data.get("image"), list) else [data.get("image")]):
        if isinstance(jl, str) and jl and jl not in imgs:
            imgs.append(jl)
    block = description_block(page)
    sp = _Specs()
    try:
        sp.feed(block)
    except Exception:  # noqa: BLE001
        pass
    ld_desc = (data.get("description") or "").strip()
    ld_props = [(_ld_value(p.get("name")), _ld_value(p.get("value")))
                for p in (data.get("additionalProperty") or []) if isinstance(p, dict)]
    from_block = specs_from_block(block) if block else []
    m = re.search(r'<h1[^>]*>(.*?)</h1>', page, re.S)
    return {
        "name": htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else _ld_value(data.get("name")),
        "description": ld_desc,
        "desc_html": block,
        "images": imgs,
        "specs": merge_specs(ld_props, sp.pairs, from_block or specs_from_text(ld_desc)),
        "videos": videos_from_page(block or page),
        "tags": tags_from_page(page),
        "category": _ld_value(data.get("category")),
        "brand": _ld_value(data.get("brand")) or _ld_value(data.get("manufacturer")),
        "gtin": _ld_value(data.get("gtin13") or data.get("gtin") or data.get("gtin8") or data.get("ean")),
        "mpn": _ld_value(data.get("mpn")),
        "in_stock": stock_from(data, page),
    }


def desc_to_html(text):
    """Описание из JSON-LD приходит одной строкой: '...:- пункт;- пункт'. Возвращаем HTML."""
    if not text:
        return ""
    t = htmllib.unescape(text).replace("\r", "")
    t = re.sub(r"[ \t]+", " ", t)
    # «…гелю.Характеристики» — предложение склеено со следующим: разрываем
    t = re.sub(r"(?<=[a-zа-яіїєґ0-9)])([.;!?])(?=[A-ZА-ЯІЇЄҐ])", r"\1\n", t)
    # пункты списка: «;- », «:- », «.- », «;-Слово», но не дефис внутри слова
    t = re.sub(r"(?<=[;:.!?])\s*-\s*(?=\S)", "\n- ", t)
    t = re.sub(r"\n\s*\n+", "\n", t)
    parts, out, lst = [p.strip() for p in t.split("\n") if p.strip()], [], False
    for p in parts:
        if p.startswith("- "):
            if not lst:
                out.append("<ul>")
                lst = True
            out.append(f"<li>{htmllib.escape(p[2:].rstrip(';,'))}</li>")
        else:
            if lst:
                out.append("</ul>")
                lst = False
            out.append(f"<p>{htmllib.escape(p)}</p>")
    if lst:
        out.append("</ul>")
    return "".join(out)


# --------------------------------------------------------------- картинки

def ahash(im):
    g = im.convert("L").resize((8, 8))
    px = list(g.getdata())
    avg = sum(px) / 64
    return sum((1 << i) for i, v in enumerate(px) if v > avg)


def image_hash_of(path):
    try:
        return ahash(Image.open(path))
    except Exception:  # noqa: BLE001
        return None


def similar(h1, h2):
    return bin(h1 ^ h2).count("1") <= 5


# ------------------------------------------------------------------ основное

def fetch_article(article, known_url=None):
    """Ищем товар на сайте. Возвращает dict или None (не найден).
    known_url — адрес карточки с прошлой проверки: сначала открываем его напрямую
    (на 1 запрос меньше), и только если не подошёл — ищем по артикулу."""
    tried = []
    if known_url:
        res = _fetch_from_urls(article, [known_url])
        if res:
            return res
        tried.append(known_url)
    uk_urls = [u for u in product_links(get(SEARCH.format(article)) or "", article) if u not in tried]
    time.sleep(S.SITE_DELAY)
    return _fetch_from_urls(article, uk_urls)


def _fetch_from_urls(article, uk_urls):
    for url in uk_urls:
        page = get(url)
        time.sleep(S.SITE_DELAY)
        if not page:
            continue
        uk = parse_product(page, article)
        if not uk:
            continue
        ru = None
        ru_url = re.sub(r"-ua(?=([?#]|$))", "", url.split("?")[0])
        if ru_url != url.split("?")[0]:
            rp = get(ru_url)
            time.sleep(S.SITE_DELAY)
            if rp:
                ru = parse_product(rp, article)
        imgs = list(uk["images"]) + [u for u in (ru["images"] if ru else []) if u not in uk["images"]]
        return {
            "url": url.split("?")[0],
            "name_uk": uk["name"],
            "name_ru": ru["name"] if ru else "",
            "desc_uk": uk["desc_html"] or desc_to_html(uk["description"]),
            "desc_ru": (ru["desc_html"] or desc_to_html(ru["description"])) if ru else "",
            "tags_uk": uk["tags"],
            "tags_ru": ru["tags"] if ru else [],
            "image_urls": imgs,
            "specs": uk["specs"] or (ru["specs"] if ru else []),
            "specs_ru": ru["specs"] if ru else [],
            "videos": list(dict.fromkeys(uk["videos"] + (ru["videos"] if ru else []))),
            "brand": uk["brand"] or (ru["brand"] if ru else ""),
            "gtin": uk["gtin"] or (ru["gtin"] if ru else ""),
            "mpn": uk["mpn"] or (ru["mpn"] if ru else ""),
            "in_stock": uk["in_stock"] if uk["in_stock"] is not None else (ru["in_stock"] if ru else None),
        }
    return None


def original_image_url(u):
    """…/image/cache/webp/catalog/X-600x600.webp -> …/image/catalog/X.jpg (оригинал, крупнее).
    Если оригинала нет (404) — берём то фото, что на странице."""
    m = re.match(r"^(.*?/image/)cache/(?:webp/)?(catalog/.+?)-\d+x\d+\.\w+$", u)
    return f"{m.group(1)}{m.group(2)}.jpg" if m else None


def save_site_images(article, urls, existing_files, img_dir, to_jpeg, safe_name):
    """Скачиваем фото сайта, конвертируем в JPG, убираем дубли своих фото."""
    img_dir.mkdir(parents=True, exist_ok=True)
    known = [h for h in (image_hash_of(img_dir / f) for f in existing_files) if h is not None]
    files = []
    for i, u in enumerate(urls, 1):
        if len(existing_files) + len(files) >= S.MAX_IMAGES:
            break
        if u.startswith("/"):
            u = SITE + u
        try:
            raw = None
            big = original_image_url(u)
            if big:
                try:
                    raw = get(big, binary=True)
                except Blocked:
                    raise
                except Exception:  # noqa: BLE001
                    raw = None
            if not raw:
                raw = get(u, binary=True)
            time.sleep(S.SITE_DELAY / 2)
            if not raw:
                continue
            jpg, _ = to_jpeg(raw)
            h = ahash(Image.open(io.BytesIO(jpg)))
        except Blocked:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"    ! фото не скачалось ({e})")
            continue
        if any(similar(h, k) for k in known):
            continue  # то же фото, что уже есть
        known.append(h)
        fn = f"{safe_name(article)}-s{i}-{hashlib.md5(jpg).hexdigest()[:6]}.jpg"
        (img_dir / fn).write_bytes(jpg)
        files.append(fn)
    return files


def _due(rec, today):
    """Когда проверять товар на сайте.
    - Первый раз — на SITE_FIRST_CHECK_DAYS-й день после появления в Telegram-канале.
    - Не нашли — повторяем каждый день, до SITE_MAX_ATTEMPTS раз.
    - Нашли — перепроверяем раз в SITE_REFRESH_DAYS дней (0 = не перепроверять):
      новое название, фото, описание, характеристики, наличие."""
    site = rec.get("site")
    if not site:
        added = datetime.strptime(rec["first_seen"], "%Y-%m-%d").date()
        return (today - added).days >= S.SITE_FIRST_CHECK_DAYS
    last = datetime.strptime(site["checked"], "%Y-%m-%d").date()
    age = (today - last).days
    if site.get("found"):
        if site.get("v", 1) < SITE_DATA_VERSION:
            return True  # найден раньше, но тогда брали меньше данных — перечитать
        return bool(S.SITE_REFRESH_DAYS) and age >= S.SITE_REFRESH_DAYS
    return age >= 1 and site.get("attempts", 0) < S.SITE_MAX_ATTEMPTS


def run(catalog, img_dir, to_jpeg, safe_name):
    try:
        _run(catalog, img_dir, to_jpeg, safe_name)
    finally:
        FETCH.close()


# Итоги последнего запуска — для отчёта вам в Telegram (см. report.py)
REPORT = {"checked": 0, "first_found": [], "changed": [], "out_of_stock": [], "back_in_stock": [],
          "not_found": [], "errors": [], "blocked": ""}


def _run(catalog, img_dir, to_jpeg, safe_name):
    for k, v in REPORT.items():
        REPORT[k] = 0 if isinstance(v, int) else "" if isinstance(v, str) else []
    if not S.ENRICH_FROM_SITE:
        return
    today = date.today()
    todo = [a for a, r in catalog.items() if _due(r, today)]
    # сначала то, что ещё ни разу не проверяли
    todo.sort(key=lambda a: (bool(catalog[a].get("site")),
                             (catalog[a].get("site") or {}).get("checked", ""), a))
    todo = todo[: S.SITE_MAX_PER_RUN]
    if not todo:
        print("Сайт поставщика: проверять нечего.")
        return
    print(f"Сайт поставщика: проверяю артикулов — {len(todo)}")
    REPORT["checked"] = len(todo)
    found = 0
    for art in todo:
        rec = catalog[art]
        old = rec.get("site") or {}
        try:
            res = fetch_article(art, old.get("url") if old.get("found") else None)
        except Blocked as e:
            print(f"  ! Сайт не пускает робота ({e}). Шаг пропущен, повторим завтра.")
            REPORT["blocked"] = str(e)
            return
        except Exception as e:  # noqa: BLE001
            print(f"  ! {art}: ошибка {e}")
            REPORT["errors"].append(f"{art}: {e}")
            continue
        if res is None:
            if old.get("found"):
                # раньше находили, сейчас поиск ничего не дал: данные не трогаем,
                # после двух промахов подряд считаем, что товара больше нет в наличии
                miss = old.get("missing", 0) + 1
                rec["site"] = {**old, "checked": today.isoformat(), "missing": miss,
                               "in_stock": False if miss >= 2 else old.get("in_stock")}
                print(f"  {art}: не найден при перепроверке (подряд {miss})")
                REPORT["not_found"].append(art)
                if miss >= 2 and old.get("in_stock") is not False:
                    REPORT["out_of_stock"].append(art)
                continue
            rec["site"] = {**old, "found": False, "checked": today.isoformat(),
                           "attempts": old.get("attempts", 0) + 1}
            print(f"  {art}: на сайте не найден")
            REPORT["not_found"].append(art)
            continue
        if old.get("found") and old.get("image_urls") == res["image_urls"] and old.get("v") == SITE_DATA_VERSION:
            files = old.get("images", [])  # фото не менялись — заново не качаем
        else:
            for fn in old.get("images", []):
                (img_dir / fn).unlink(missing_ok=True)
            try:
                files = save_site_images(art, res["image_urls"], rec.get("images", []),
                                         img_dir, to_jpeg, safe_name)
            except Blocked as e:
                print(f"  ! Сайт не пускает робота при загрузке фото ({e}).")
                REPORT["blocked"] = str(e)
                return
        changed = [k for k in ("name_uk", "desc_uk", "in_stock") if old.get(k) != res.get(k)] if old.get("found") else []
        rec["site"] = {"found": True, "checked": today.isoformat(), "url": res["url"],
                       "v": SITE_DATA_VERSION, "images": files, "image_urls": res["image_urls"],
                       "missing": 0,
                       **{k: res[k] for k in ("name_uk", "name_ru", "desc_uk", "desc_ru", "specs",
                                              "specs_ru", "videos", "brand", "gtin", "mpn",
                                              "tags_uk", "tags_ru", "in_stock")}}
        if old.get("found"):
            if old.get("in_stock") is not False and res.get("in_stock") is False:
                REPORT["out_of_stock"].append(art)
            elif old.get("in_stock") is False and res.get("in_stock") is True:
                REPORT["back_in_stock"].append(art)
            if [k for k in changed if k != "in_stock"] or old.get("image_urls") != res["image_urls"]:
                REPORT["changed"].append(art)
        else:
            REPORT["first_found"].append(art)
            if res.get("in_stock") is False:
                REPORT["out_of_stock"].append(art)
        if changed:
            print(f"  {art}: изменилось: {', '.join(changed)}")
        found += 1
        print(f"  {art}: найден, фото {len(files)}, характеристик {len(res['specs'])}, "
              f"видео {len(res['videos'])}, описание {'есть' if res['desc_uk'] else 'нет'}")
    print(f"Сайт поставщика: найдено {found} из {len(todo)}")
