"""Короткий отчёт о ночной работе робота — вам в Telegram («Избранное»).
Покупатели в канале его не видят. Настройки — REPORT_* в settings.py."""
import os
from datetime import date

import settings as S


def _list(arts, limit=15):
    arts = list(arts)
    s = ", ".join(arts[:limit])
    return s + (f" и ещё {len(arts) - limit}" if len(arts) > limit else "")


def _feed_report():
    try:
        import feed
        return feed.FEED_REPORT
    except Exception:  # noqa: BLE001
        return {}


def _site_source_report():
    try:
        import site_source
        return site_source.REPORT
    except Exception:  # noqa: BLE001
        return {}


def build(new_count, upd_count, site, feed_count, error=""):
    lines = [f"Отчёт робота, {date.today():%d.%m.%Y}"]
    if error:
        lines.append(f"⚠️ ОШИБКА: {error}")
    lines.append(f"Новых товаров из канала поставщика: {new_count}, обновлено: {upd_count}")
    ss = _site_source_report()
    if ss.get("added") or ss.get("error") or ss.get("skipped_manual"):
        lines.append(f"🌐 Новых товаров с сайта поставщика («Новинки»/категории): {len(ss.get('added') or [])}"
                     + (f" — {_list(ss['added'])}" if ss.get("added") else ""))
        if ss.get("skipped_manual"):
            lines.append(f"   пропущено (артикул уже есть среди ваших ручных товаров): {_list(ss['skipped_manual'])}")
        if ss.get("error"):
            lines.append(f"⚠️ Сбор новых товаров с сайта: {ss['error']}")
    lines.append(f"Товаров в файле для Prom: {feed_count}")
    lines.append(f"Проверено на сайте поставщика: {site.get('checked', 0)}")
    if site.get("first_found"):
        lines.append(f"🆕 Впервые найдено на сайте (добавлено описание и фото): {len(site['first_found'])} — {_list(site['first_found'])}")
    if site.get("changed"):
        lines.append(f"✏️ Изменилось (название/описание/фото): {len(site['changed'])} — {_list(site['changed'])}")
    if site.get("out_of_stock"):
        lines.append(f"❌ Нет в наличии: {len(site['out_of_stock'])} — {_list(site['out_of_stock'])}")
    if site.get("back_in_stock"):
        lines.append(f"✅ Снова в наличии: {len(site['back_in_stock'])} — {_list(site['back_in_stock'])}")
    if site.get("not_found"):
        lines.append(f"🔍 Не нашлись на сайте: {len(site['not_found'])} — {_list(site['not_found'])}")
    fr = _feed_report()
    if fr.get("dropped"):
        lines.append(f"🗑 Убраны из файла для Prom (нет в наличии {getattr(S, 'OUT_OF_STOCK_DROP_DAYS', 0)}+ дней): "
                     f"{len(fr['dropped'])} — {_list(fr['dropped'])}")
    if fr.get("returned"):
        lines.append(f"♻️ Вернулись в файл для Prom: {len(fr['returned'])} — {_list(fr['returned'])}")
    if fr.get("guard"):
        lines.append(f"🛑 ЗАЩИТА ФИДА: {fr['guard']}")
    if site.get("blocked"):
        lines.append(f"⚠️ Сайт поставщика не пустил робота ({site['blocked']}). Повторим следующей ночью.")
    if site.get("errors"):
        lines.append(f"⚠️ Ошибки при проверке: {len(site['errors'])} — {_list(site['errors'], 5)}")
    return "\n".join(lines)


def is_news(new_count, upd_count, site, error=""):
    return bool(error or new_count or upd_count or site.get("first_found") or _site_source_report().get("added") or site.get("changed")
                or site.get("out_of_stock") or site.get("back_in_stock") or site.get("not_found")
                or site.get("blocked") or site.get("errors")
                or any(_feed_report().get(k) for k in ("dropped", "returned", "guard")))


def is_problem(site, error=""):
    return bool(error or site.get("blocked") or site.get("errors") or _feed_report().get("guard"))


def maybe_send(new_count, upd_count, site, feed_count, error=""):
    mode = getattr(S, "REPORT_MODE", "always")
    if mode == "off":
        return
    if mode == "changes" and not is_news(new_count, upd_count, site, error):
        return
    if mode == "errors" and not is_problem(site, error):
        return
    text = build(new_count, upd_count, site, feed_count, error)
    print("\n--- Отчёт ---\n" + text)
    if not os.environ.get("TG_SESSION"):
        return
    try:
        from telethon.sessions import StringSession
        from telethon.sync import TelegramClient
        from telegram_fetch import _resolve_channel
        target = getattr(S, "REPORT_CHAT", "me") or "me"
        with TelegramClient(StringSession(os.environ["TG_SESSION"]), int(os.environ["TG_API_ID"]),
                            os.environ["TG_API_HASH"]) as client:
            entity = "me" if target == "me" else _resolve_channel(client, target)
            client.send_message(entity, text)
        print("Отчёт отправлен в Telegram.")
    except Exception as e:  # noqa: BLE001 — отчёт не должен ломать основной запуск
        print(f"! Отчёт в Telegram не отправился: {e}")
