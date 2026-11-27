"""Пробный заход на сайт поставщика: какой способ доступа работает."""
import sys

import enrich
import settings as S

art = sys.argv[1] if len(sys.argv) > 1 else "33732"
S.SITE_DELAY = 0.5
print(f"## Проверка сайта поставщика, артикул {art}\n")


def attempt(title, use_browser):
    enrich.FETCH.close()
    enrich.FETCH.mode = "browser" if use_browser else "http"
    S.SITE_USE_BROWSER = False if not use_browser else True
    try:
        res = enrich.fetch_article(art)
    except enrich.Blocked as e:
        print(f"- {title}: ❌ сайт не пустил ({e})")
        return False
    except Exception as e:  # noqa: BLE001
        print(f"- {title}: ❌ ошибка: {e}")
        return False
    if res is None:
        print(f"- {title}: ⚠️ сайт открылся, но товар не найден")
        return True
    print(f"- {title}: ✅ работает. Описание: {'есть' if res['desc_uk'] else 'нет'}, "
          f"фото: {len(res['image_urls'])}")
    return True


ok1 = attempt("Способ 1 — обычный запрос", False)
ok2 = attempt("Способ 2 — настоящий браузер", True)
enrich.FETCH.close()
print()
if ok1 or ok2:
    print("**Итог: доступ есть. Ежедневный запуск будет работать.**")
else:
    print("**Итог: сайт не пускает ни одним способом. Нужен прокси (секрет SITE_PROXY) "
          "или разрешение от поставщика для IP/робота.**")
