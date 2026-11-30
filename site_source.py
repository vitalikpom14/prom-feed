"""Новые товары прямо с сайта поставщика (tec-star.com.ua, украинская версия).

Порядок, как просил Виталий (30.11):
  1) главная страница -> блок «Новинки», жмём «Показати ще», пока товары не закончатся;
  2) потом категории из меню «Каталог товарів» по очереди (страницы ?page=2, 3 …).
Берём только товары с зелёной меткой «В наявності» и ценой больше $0.
Дубли отсекаем по артикулу и по номеру товара на сайте.
Добавляем, пока в фиде не наберётся FEED_MAX_ITEMS товаров (settings.py).

Товары, у которых на Prom уже есть такой же артикул, но которых нет в нашем фиде
(это ваши ручные товары), НЕ добавляем — ручные товары не трогаем.
"""
import html as htmllib
import os
import re
import time
from datetime import date

import enrich
import settings as S

HOME = enrich.SITE + "/"
ART_RE = re.compile(r"-(\d{3,6}(?:-\d)?)-ua(?:-\d+)?/?$")
BOX_RE = re.compile(r"\(\s*(\d+)\s*в\s*ящ", re.I)

# итоги для отчёта
REPORT = {"added": [], "novinki_seen": 0, "categories": 0, "skipped_manual": [], "error": ""}


# ------------------------------------------------------------------ разбор карточек

def parse_cards(html):
    """Карточки товаров со страницы (главная или категория) -> список dict."""
    out = []
    parts = re.split(r'(?=<div class="(?:sc-module-item|product-layout)\b)', html)
    for block in parts[1:]:
        m = re.search(r'<a href="(https://tec-star\.com\.ua/[^"]+)"[^>]*class="sc-module-title[^"]*"[^>]*>(.*?)</a>',
                      block, re.S)
        if not m:
            continue
        url = m.group(1).split("?")[0]
        name = re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(2)))).strip()
        # цена только в долларах ($): если сайт вдруг покажет гривны — товар не берём
        pm = re.search(r'sc-module-price[^"]*"[^>]*>\s*\$\s*(\d[\d,]*(?:\.\d+)?)', block)
        price = None
        if pm:
            try:
                price = float(pm.group(1).replace(",", ""))
            except ValueError:
                price = None
        green = bool(re.search(r'sc-module-sticker-green[^>]*>\s*[^<]*(наявн|наличи)', block, re.I))
        no_stock = "sc-no-stock" in block[:400]
        pid = re.search(r'name="product_id" value="(\d+)"', block)
        am = ART_RE.search(url)
        box = BOX_RE.search(name)
        out.append({
            "url": url,
            "name": name,
            "price": price,
            "in_stock": green and not no_stock and bool(price and price > 0),
            "pid": pid.group(1) if pid else "",
            "article": am.group(1) if am else "",
            "box": box.group(1) if box else None,
        })
    return out


# ------------------------------------------------------------------ «Новинки» на главной

def novinki():
    """Открываем главную в браузере и жмём «Показати ще», пока товары прибавляются.
    Без браузера — только первые товары, что видны сразу."""
    max_clicks = getattr(S, "SITE_SOURCE_MAX_CLICKS", 80)
    if not S.SITE_USE_BROWSER:
        page_html = enrich.get(HOME) or ""
        return parse_cards(_novinki_block(page_html)), page_html
    page = _ctx().new_page()
    try:
        page.goto(HOME, wait_until="domcontentloaded", timeout=60000)
        time.sleep(3)
        # блок «Новинки» = модуль с заголовком «Новинки»; кнопка в нём вызывает octShowMoreModule(…, 'sc-mp_0', …)
        block_id = page.evaluate("""() => {
            const h = [...document.querySelectorAll('.sc-module-header')]
                .find(e => /новинк/i.test(e.textContent));
            const box = h && h.closest('.sc-module');
            return box ? box.id : '';
        }""")
        if not block_id:
            print("  ! на главной не нашёл блок «Новинки»")
            return [], page.content()
        btn_sel = f"button[onclick*=\"'{block_id}'\"]"
        count_js = f"() => document.querySelectorAll('#{block_id} .sc-module-item').length"
        for i in range(max_clicks):
            before = page.evaluate(count_js)
            btn = page.query_selector(btn_sel)
            if not btn or not btn.is_visible():
                print(f"  «Показати ще»: кнопки больше нет (нажато {i} раз)")
                break
            btn.scroll_into_view_if_needed()
            btn.click()
            grew = False
            for _ in range(30):  # ждём до 15 секунд, пока подгрузятся товары
                time.sleep(0.5)
                if page.evaluate(count_js) > before:
                    grew = True
                    break
            if not grew:
                print(f"  «Показати ще»: новых товаров больше нет (нажато {i + 1} раз)")
                break
            time.sleep(S.SITE_DELAY)
        html = page.evaluate(f"() => document.getElementById('{block_id}').outerHTML")
        return parse_cards(html), page.content()
    finally:
        page.close()


def _ctx():
    """Браузер с украинским языком и ценами в долларах (как у Виталия на сайте)."""
    f = enrich.FETCH
    if f._ctx is None:
        f._start_browser()
    if not getattr(f, "_ua_usd", False):
        f._ctx.add_cookies([{"name": "language", "value": "uk-ua", "url": enrich.SITE + "/"},
                            {"name": "currency", "value": "USD", "url": enrich.SITE + "/"}])
        f._ua_usd = True
    return f._ctx


def get_page(url):
    """HTML страницы через браузер (с куками языка и валюты); без браузера — обычный запрос."""
    if not S.SITE_USE_BROWSER:
        return enrich.get(url) or ""
    page = _ctx().new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        return page.content()
    finally:
        page.close()


def _novinki_block(page_html):
    i = page_html.find("Новинки")
    if i < 0:
        return ""
    j = page_html.find("sc-module-showmore", i)
    return page_html[i: j if j > 0 else i + 200000]


# ------------------------------------------------------------------ категории

def category_urls(home_html):
    """Верхние категории из меню «Каталог товарів», по порядку меню."""
    s = home_html.find("sc-megamenu-list")
    e = home_html.find("sc-slideshow", s)
    menu = home_html[s: e if e > s else s + 300000]
    urls = re.findall(r'<li class="sc-megamenu-list-item[^"]*">\s*<a href="(https://tec-star\.com\.ua/[^"]+)"', menu)
    return list(dict.fromkeys(urls))


def category_cards(cat_url, page_no):
    sep = "&" if "?" in cat_url else "?"
    url = f"{cat_url}{sep}limit=100&sort=p.date_added&order=DESC&page={page_no}"
    html = get_page(url)
    time.sleep(S.SITE_DELAY)
    last = 1
    for n in re.findall(r'[?&]page=(\d+)', html[html.find('class="pagination"'):] if 'class="pagination"' in html else ""):
        last = max(last, int(n))
    return parse_cards(html), last


# ------------------------------------------------------------------ главное

def _manual_skus():
    """Артикулы товаров на Prom, которых нет в нашем фиде (ручные) — их не дублируем."""
    token = os.environ.get("PROM_API_TOKEN")
    if not token:
        print("  (PROM_API_TOKEN не задан — проверку ручных товаров пропускаю)")
        return set()
    try:
        import prom_api
        prom = prom_api.fetch_products(token)
    except Exception as e:  # noqa: BLE001
        print(f"  ! Prom API недоступен ({e}) — новые товары с сайта сегодня не добавляю")
        return None
    group = str(getattr(S, "GROUP_ID", "") or "")
    out = set()
    for sku, p in prom.items():
        g = str(((p.get("group") or {}).get("id")) or "")
        if not group or g != group:
            out.add(sku)
    return out


def active_count(catalog):
    return sum(1 for r in catalog.values() if r.get("price") is not None and not r.get("dropped"))


def collect(catalog):
    """Добавляет в catalog новые товары с сайта. Возвращает, сколько добавлено."""
    for k, v in REPORT.items():
        REPORT[k] = 0 if isinstance(v, int) else "" if isinstance(v, str) else []
    if not getattr(S, "SITE_SOURCE", False):
        return 0
    limit = getattr(S, "FEED_MAX_ITEMS", 800)
    need = limit - active_count(catalog)
    print(f"Сайт поставщика (новые товары): в фиде {active_count(catalog)}, лимит {limit}, можно добавить {max(need, 0)}")
    if need <= 0:
        return 0
    manual = _manual_skus()
    if manual is None:
        return 0
    today = date.today().isoformat()
    seen_art = set(catalog)
    seen_pid = {(r.get("site") or {}).get("pid") for r in catalog.values()} - {None, ""}
    added = []

    def take(cards):
        for c in cards:
            if len(added) >= need:
                return True
            art = c["article"]
            if not art:
                continue
            if art in catalog and c["in_stock"]:
                site = catalog[art].get("site") or {}
                if site.get("in_stock") is False:
                    site["checked"] = "2000-01-01"  # снова в наличии — перепроверить сегодня
                if catalog[art].get("source", "").startswith("сайт") and c["price"]:
                    catalog[art]["price"] = c["price"]
                    catalog[art]["last_seen"] = today
            if not c["in_stock"] or art in seen_art or (c["pid"] and c["pid"] in seen_pid):
                continue
            if art in manual:
                REPORT["skipped_manual"].append(art)
                seen_art.add(art)
                continue
            seen_art.add(art)
            if c["pid"]:
                seen_pid.add(c["pid"])
            catalog[art] = {
                "first_seen": today, "last_seen": today, "name": c["name"], "price": c["price"],
                "box": c["box"], "source": f"сайт {today}",
                # found + checked в прошлом -> enrich.py в этот же запуск заберёт фото, описание, наличие
                "site": {"found": True, "checked": "2000-01-01", "url": c["url"], "v": 0, "pid": c["pid"],
                         "images": [], "image_urls": [], "in_stock": True},
            }
            added.append(art)
        return len(added) >= need

    try:
        cards, home_html = novinki()
        REPORT["novinki_seen"] = len(cards)
        print(f"  «Новинки»: товаров {len(cards)}, в наявності {sum(c['in_stock'] for c in cards)}")
        done = take(cards)
        if not done:
            if "sc-megamenu-list" not in home_html:
                home_html = get_page(HOME)
            cats = category_urls(home_html)
            print(f"  категорий в меню: {len(cats)}")
            max_pages = getattr(S, "SITE_SOURCE_MAX_PAGES", 30)
            for cat in cats:
                REPORT["categories"] += 1
                page_no, last = 1, 1
                while page_no <= min(last, max_pages):
                    cards, last = category_cards(cat, page_no)
                    if not cards:
                        break
                    n0 = len(added)
                    done = take(cards)
                    print(f"  {cat.rsplit('/', 1)[-1]} стр.{page_no}/{last}: товаров {len(cards)}, добавлено {len(added) - n0}")
                    if done:
                        break
                    page_no += 1
                if done:
                    break
    except enrich.Blocked as e:
        REPORT["error"] = f"сайт не пускает робота ({e})"
        print("  ! " + REPORT["error"])
    except Exception as e:  # noqa: BLE001
        REPORT["error"] = f"{type(e).__name__}: {e}"[:200]
        print("  ! ошибка: " + REPORT["error"])
    REPORT["added"] = added
    if REPORT["skipped_manual"]:
        print(f"  пропущено (такой артикул уже есть среди ручных товаров на Prom): {len(REPORT['skipped_manual'])}")
    print(f"  добавлено новых товаров с сайта: {len(added)}")
    return len(added)
