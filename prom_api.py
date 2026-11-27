"""Список товаров вашего магазина на Prom.ua через официальный API."""
import json
import os
import urllib.request

BASE = os.environ.get("PROM_API_BASE", "https://my.prom.ua/api/v1")


def fetch_products(token, page=100, max_pages=200):
    """Возвращает {артикул(sku): товар}. Товары без sku пропускаем."""
    out, last_id = {}, None
    for _ in range(max_pages):
        url = f"{BASE}/products/list?limit={page}" + (f"&last_id={last_id}" if last_id else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                                   "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
        products = data.get("products") or []
        for p in products:
            sku = str(p.get("sku") or "").strip()
            if sku:
                out[sku] = p
        if len(products) < page:
            break
        new_last = min(p["id"] for p in products)  # API отдаёт от новых к старым
        if new_last == last_id:
            break
        last_id = new_last
    return out


_TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщыэюяіїєґ",
               ["a","b","v","g","d","e","e","zh","z","i","y","k","l","m","n","o","p","r","s","t",
                "u","f","h","ts","ch","sh","sch","y","e","yu","ya","i","yi","ye","g"]))


def slug(text, limit=50):
    s = "".join(_TR.get(c, c) for c in text.lower())
    s = "".join(c if c.isalnum() else "-" for c in s)
    s = "-".join(x for x in s.split("-") if x)
    return s[:limit].strip("-") or "tovar"


def product_link(p, shop_url, name):
    """Ссылка на товар. Prom сам перенаправит на правильный адрес по номеру товара."""
    for key in ("url", "product_url", "link"):
        if p.get(key):
            return p[key]
    return f"{shop_url.rstrip('/')}/p{p['id']}-{slug(name)}.html"
