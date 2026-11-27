"""Ежедневный запуск: Telegram -> inbox -> каталог -> docs/prom_import.xlsx -> отчёт вам"""
import sys
from pathlib import Path

import feed
import report

ROOT = Path(__file__).parent


def main():
    state = feed.load_json(feed.STATE_FILE, {})
    new = upd = 0
    try:
        if "--no-telegram" not in sys.argv:
            import telegram_fetch
            files = telegram_fetch.fetch(state)
            feed.save_json(feed.STATE_FILE, state)  # запомнили, докуда дочитали канал
        else:
            files = sorted((ROOT / "inbox").glob("*.xlsx"))
        if not files:
            print("Новых xlsx-файлов в канале нет.")
        new, upd = feed.process_files(files)
    except BaseException as e:
        import enrich
        report.maybe_send(new, upd, enrich.REPORT, 0, error=f"{type(e).__name__}: {e}"[:300])
        raise
    import enrich
    report.maybe_send(new, upd, enrich.REPORT, feed.LAST_FEED_COUNT)


if __name__ == "__main__":
    main()
