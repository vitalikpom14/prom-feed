@echo off
chcp 65001 >nul
echo Устанавливаю нужные компоненты (1-2 минуты)...
python -m pip install telethon
echo.
python get_session.py
pause
