"""Один раз на вашем компьютере: вход в Telegram и получение «ключа сессии»."""
from telethon.sessions import StringSession
from telethon.sync import TelegramClient

print("Нужны api_id и api_hash с https://my.telegram.org (раздел API development tools).\n")
api_id = int(input("Вставьте api_id (число) и нажмите Enter: ").strip())
api_hash = input("Вставьте api_hash и нажмите Enter: ").strip()

with TelegramClient(StringSession(), api_id, api_hash) as client:
    # Telethon сам спросит номер телефона и код из Telegram
    print("\n===== ВАШ КЛЮЧ СЕССИИ (скопируйте ВСЮ длинную строку ниже) =====\n")
    print(client.session.save())
    print("\n===== конец ключа. Никому его не показывайте! =====\n")
    print("Ваши каналы и чаты (для TG_CHANNEL можно взять @имя или число-ID):\n")
    for d in client.iter_dialogs():
        if d.is_channel:
            uname = getattr(d.entity, "username", None)
            print(f"  {d.name}  |  {'@' + uname if uname else 'ID: ' + str(d.id)}")
input("\nНажмите Enter, чтобы закрыть окно...")
