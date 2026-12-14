@echo off
chcp 65001 >nul
title Insta Grow Bot
cd /d "%~dp0"

echo ============================================
echo   Insta Grow Bot - запуск
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ОШИБКА] Python не найден.
    echo Установите Python с https://www.python.org/downloads/
    echo и поставьте галочку "Add Python to PATH" при установке.
    pause
    exit /b 1
)

if not exist ".env" (
    echo [ОШИБКА] Файл .env не найден.
    echo Скопируйте .env.example в .env и заполните BOT_TOKEN и ALLOWED_TELEGRAM_ID.
    pause
    exit /b 1
)

if not exist "venv\" (
    echo Создаю виртуальное окружение и устанавливаю зависимости (первый раз)...
    python -m venv venv
    call venv\Scripts\activate.bat
    pip install -r requirements.txt
) else (
    call venv\Scripts\activate.bat
)

echo.
echo Запускаю бота (режим long polling). Окно можно свернуть, но не закрывать.
echo Для остановки закройте это окно.
echo.
python bot.py

pause
