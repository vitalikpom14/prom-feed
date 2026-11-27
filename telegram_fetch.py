"""Скачивает новые xlsx-файлы из Telegram-канала поставщика в папку inbox/."""
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon.sessions import StringSession
from telethon.sync import TelegramClient

import settings as S

INBOX = Path(__file__).parent / "inbox"


def _is_xlsx(msg):
    if not msg.document:
        return False
    name = (msg.file.name or "").lower() if msg.file else ""
    mime = (msg.document.mime_type or "").lower()
    return name.endswith((".xlsx", ".xlsm")) or "spreadsheetml" in mime


def _resolve_channel(client, channel):
    """Канал можно указать как @имя, ссылку t.me/..., число-ID или точное название."""
    channel = channel.strip()
    if re.fullmatch(r"-?\d+", channel):
        channel = int(channel)
    client.get_dialogs()  # подгружаем список чатов, чтобы находились и закрытые каналы
    try:
        return client.get_entity(channel)
    except Exception:  # noqa: BLE001
        pass
    for d in client.iter_dialogs():
        if d.name.strip().lower() == str(channel).strip().lower():
            return d.entity
    raise SystemExit(
        f"Не нашёл канал «{channel}». Проверьте, что вы подписаны на него "
        "в этом аккаунте Telegram, и что TG_CHANNEL указан верно."
    )


def fetch(state):
    """Возвращает список путей к скачанным файлам. state['last_msg_id'] обновляется."""
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session = os.environ["TG_SESSION"]
    channel = os.environ["TG_CHANNEL"]

    INBOX.mkdir(exist_ok=True)
    files = []
    with TelegramClient(StringSession(session), api_id, api_hash) as client:
        if not client.is_user_authorized():
            raise SystemExit("Сессия Telegram недействительна — получите её заново (get_session.py).")
        entity = _resolve_channel(client, channel)
        last_id = state.get("last_msg_id", 0)
        kwargs = {"reverse": True}
        if last_id:
            kwargs["min_id"] = last_id
        else:
            since = datetime.now(timezone.utc) - timedelta(days=S.BACKFILL_DAYS)
            kwargs["offset_date"] = since
        max_id = last_id
        for msg in client.iter_messages(entity, **kwargs):
            max_id = max(max_id, msg.id)
            if not _is_xlsx(msg):
                continue
            name = re.sub(r"[^\w.\-]+", "_", msg.file.name or f"{msg.id}.xlsx")
            dest = INBOX / f"{msg.id}_{name}"
            print(f"- скачиваю {name} (сообщение {msg.id}, {msg.date:%Y-%m-%d})")
            client.download_media(msg, file=str(dest))
            ts = msg.date.timestamp()
            os.utime(dest, (ts, ts))  # дата файла = дата поста в канале (нужна для «7-го дня»)
            files.append(dest)
        state["last_msg_id"] = max_id
    return files
