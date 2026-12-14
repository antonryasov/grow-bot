"""Telegram-бот «Insta Grow»: набор подписчиков БЕЗ подписок с вашей стороны.

Как это работает: бот ставит лайки свежим постам по вашим целевым хэштегам
(и лайкает активные сторис их авторов). Авторы видят уведомления, заходят на
ваш профиль и часть из них подписывается. С вашей стороны НИКАКИХ подписок нет.

Возможности:
  • вход по sessionid (рекомендуется) или логин/пароль с 2FA;
  • целевые хэштеги (добавление/удаление);
  • дневной лимит действий и интервал между ними;
  • опция «лайкать сторис авторов»;
  • статистика роста подписчиков (+N за день);
  • фоновый планировщик с уведомлениями о каждом действии.

Запуск: python bot.py
"""
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import db
from instagram_client import (
    ChallengeNeeded,
    FeedbackRequired,
    InstagramService,
    LoginFailed,
    LoginRequired,
    PleaseWaitFewMinutes,
    TwoFactorNeeded,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

HELP_TEXT = (
    "🤖 Бот набирает вам подписчиков БЕЗ подписок с вашей стороны.\n\n"
    "Как это работает:\n"
    "Бот ставит лайки свежим постам по вашим целевым хэштегам и лайкает\n"
    "сторис их авторов. Люди видят уведомления, заходят к вам на профиль\n"
    "и подписываются. Никого вы не подписываете — привлечение только через\n"
    "внимание к вашему аккаунту.\n\n"
    "Важно понимать: подписчиков нельзя «накрутить» мгновенно и гарантированно.\n"
    "Обычная конверсия — примерно 1–5 подписок на 100 лайков; она сильно зависит\n"
    "от качества вашего профиля, контента и био. Настройте профиль красиво,\n"
    "разместите несколько хороших постов — и результат будет заметно выше.\n\n"
    "Команды:\n"
    "/start — меню\n"
    "/status — статус и рост подписчиков\n"
    "/run — запустить привлечение\n"
    "/stop — остановить\n"
    "/login — вход в Instagram\n"
    "/settings — настройки\n"
    "/tags — целевые хэштеги\n\n"
    "⚠️ Рекомендуемые безопасные значения: 30–50 действий в день\n"
    "с интервалом 15–30 минут. Агрессивные значения повышают риск\n"
    "временной блокировки действий в Instagram."
)


# ============================================================ вспомогательное

def is_owner(user_id: int) -> bool:
    if config.ALLOWED_TELEGRAM_ID:
        if user_id == config.ALLOWED_TELEGRAM_ID:
            # запоминаем владельца — по этому id шлются служебные уведомления
            db.set_setting("owner_id", user_id)
            return True
        return False
    owner = db.get_setting("owner_id")
    if not owner:
        db.set_setting("owner_id", user_id)  # первый, кто написал, становится владельцем
        return True
    return int(owner) == user_id


def owner_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user = update.effective_user
        if user is None or not is_owner(user.id):
            return
        return await func(update, context, *args, **kwargs)

    return wrapper


def owner_chat_id():
    """Куда слать служебные уведомления."""
    owner = db.get_setting("owner_id")
    if owner:
        return int(owner)
    return config.ALLOWED_TELEGRAM_ID or None


async def notify(context: ContextTypes.DEFAULT_TYPE, text: str):
    owner = owner_chat_id()
    if not owner:
        log.warning("Уведомление не отправлено (неизвестен владелец): %s", text)
        return
    try:
        await context.bot.send_message(owner, text)
    except TelegramError as e:
        log.warning("Не отправилось уведомление: %s", e)


async def safe_answer(query):
    """Подтвердить нажатие кнопки, не падая при устаревшем запросе."""
    try:
        await query.answer()
    except TelegramError:
        pass


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Глобальный обработчик: любая ошибка обработчика попадает сюда."""
    err = context.error
    if isinstance(err, BadRequest) and "message is not modified" in str(err).lower():
        return  # повторное нажатие той же кнопки — не ошибка
    log.error("Ошибка обработчика: %s", err, exc_info=err)
    chat_id = None
    if isinstance(update, Update) and update.effective_chat:
        chat_id = update.effective_chat.id
    else:
        chat_id = owner_chat_id()
    if chat_id:
        try:
            await context.bot.send_message(
                chat_id,
                "⚠️ Произошла ошибка при обработке действия. Попробуйте ещё раз. "
                "Если повторяется — смотрите логи сервиса.",
            )
        except TelegramError:
            pass


def get_rt(context: ContextTypes.DEFAULT_TYPE):
    return context.bot_data["rt"]


class Runtime:
    """Рантайм-состояние: клиент Instagram и расписание следующего действия."""

    def __init__(self):
        self.ig = InstagramService(config.SESSION_PATH)
        self.next_at = 0.0
        self.lock = asyncio.Lock()


# ======================================================================= меню

def menu_kb():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔑 Вход в Instagram", callback_data="login")],
            [
                InlineKeyboardButton("📊 Статистика", callback_data="stats"),
                InlineKeyboardButton("⚙️ Настройки", callback_data="settings"),
            ],
            [InlineKeyboardButton("🏷 Целевые хэштеги", callback_data="tags")],
            [
                InlineKeyboardButton("▶️ Запустить привлечение", callback_data="run"),
                InlineKeyboardButton("⏸ Остановить", callback_data="stop"),
            ],
            [InlineKeyboardButton("❓ Помощь", callback_data="help")],
        ]
    )


def settings_text():
    limit = db.get_setting("daily_limit", "50")
    interval = db.get_setting("interval_min", "15")
    stories = "включены" if db.get_setting("stories", "1") == "1" else "выключены"
    status = "▶️ запущено" if db.get_setting("enabled") == "1" else "⏸ остановлено"
    return (
        "⚙️ Настройки\n\n"
        f"Дневной лимит: {limit} действий/день\n"
        f"Интервал: {interval} мин между действиями\n"
        f"Лайки сторис авторов: {stories}\n"
        f"Статус: {status}\n\n"
        "⚠️ Не ставьте слишком большие значения — Instagram может "
        "временно заблокировать действия."
    )


def settings_kb():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"Лимит {n}", callback_data=f"limit:{n}")
                for n in (25, 50, 100, 150)
            ],
            [InlineKeyboardButton("Свой лимит…", callback_data="limit:custom")],
            [
                InlineKeyboardButton(f"{n} мин", callback_data=f"interval:{n}")
                for n in (5, 10, 20, 30, 60)
            ],
            [InlineKeyboardButton("Свой интервал…", callback_data="interval:custom")],
            [
                InlineKeyboardButton("🔁 Лайки сторис: вкл/выкл", callback_data="stories:toggle")
            ],
            [InlineKeyboardButton("⬅️ В меню", callback_data="menu")],
        ]
    )


def tags_text():
    rows = db.tags_list()
    if rows:
        text = "🏷 Целевые хэштеги:\n\n" + "\n".join(f"#{t}" for t in rows)
        text += "\n\nПосты по этим тегам бот будет лайкать, привлекая авторов к вашему профилю."
    else:
        text = (
            "🏷 Хэштегов пока нет.\n\n"
            "Добавьте 3–10 тегов, по которым сидит ваша целевая аудитория "
            "(например, для фотографа: фотография, портрет, фотосессия)."
        )
    return text


def tags_kb():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➕ Добавить", callback_data="tags:add"),
                InlineKeyboardButton("➖ Удалить", callback_data="tags:del"),
            ],
            [
                InlineKeyboardButton("🗑 Очистить", callback_data="tags:clear"),
                InlineKeyboardButton("📋 Показать", callback_data="tags:list"),
            ],
            [InlineKeyboardButton("⬅️ В меню", callback_data="menu")],
        ]
    )


# ================================================================== обработчики

@owner_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.init()
    await update.message.reply_text(
        "👋 Привет! Я наберу вам подписчиков — без подписок с вашей стороны.\n\n"
        "1. Войдите в Instagram (кнопка «🔑 Вход»).\n"
        "2. Добавьте целевые хэштеги (кнопка «🏷»).\n"
        "3. Нажмите «▶️ Запустить привлечение».",
        reply_markup=menu_kb(),
    )


@owner_only
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, reply_markup=menu_kb())


@owner_only
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(await build_status(get_rt(context)), reply_markup=menu_kb())


async def build_status(rt: Runtime) -> str:
    db.ensure_today()
    limit = db.get_setting("daily_limit", "50")
    interval = db.get_setting("interval_min", "15")
    done = int(db.get_setting("today_count", "0"))
    try:
        queue_left = len(json.loads(db.get_setting("queue", "[]")))
    except (ValueError, TypeError):
        queue_left = 0
    status = "▶️ запущено" if db.get_setting("enabled") == "1" else "⏸ остановлено"
    lines = [
        "📊 Статус",
        "",
        f"Instagram: {'вход выполнен (@' + str(rt.ig.username) + ')' if rt.ig.logged_in else 'не выполнен'}",
        f"Привлечение: {status}",
        f"Сегодня: {done}/{limit} действий",
        f"Интервал: {interval} мин",
        f"В очереди постов: {queue_left}",
        f"Целевых хэштегов: {len(db.tags_list())}",
        f"Всего действий за всё время: {db.action_count()}",
    ]
    if rt.ig.logged_in:
        followers, gained = follower_snapshot(rt)
        if followers is not None:
            sign = "+" if gained >= 0 else ""
            lines.append(f"Подписчиков: {followers} (сегодня {sign}{gained})")
    return "\n".join(lines)


def follower_snapshot(rt: Runtime):
    """(подписчики сейчас, прирост за день). Один запрос user_info за вызов."""
    try:
        followers, _ = rt.ig.counts()
    except Exception:  # noqa: BLE001
        return None, None
    start = db.get_setting("day_start_followers", "")
    if not start:
        db.set_setting("day_start_followers", followers)
        start = str(followers)
    try:
        gained = followers - int(start)
    except ValueError:
        gained = 0
    return followers, gained


@owner_only
async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ask_login(update, context)


@owner_only
async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(settings_text(), reply_markup=settings_kb())


@owner_only
async def cmd_tags(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(tags_text(), reply_markup=tags_kb())


@owner_only
async def cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Используйте кнопку ▶️ «Запустить привлечение» в меню (/start)."
    )


@owner_only
async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.set_setting("enabled", "0")
    await update.message.reply_text("⏸ Привлечение остановлено.")


# -------------------------------------------------------------------- вход

@owner_only
async def ask_login(update: Update, context: ContextTypes.DEFAULT_TYPE, edit=False):
    rt = get_rt(context)
    if rt.ig.logged_in:
        text = f"✅ Вы уже вошли как @{rt.ig.username}.\nХотите сменить аккаунт?"
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔁 Сменить аккаунт", callback_data="login:reenter")],
                [InlineKeyboardButton("🚪 Выйти", callback_data="login:logout")],
                [InlineKeyboardButton("⬅️ В меню", callback_data="menu")],
            ]
        )
    else:
        creds = db.get_credentials()
        text = (
            "🔐 Вход в Instagram. Два способа:\n\n"
            "🍪 По sessionid — рекомендуется для Render/облака: обходит ограничения "
            "Instagram («версия устарела», проверки, 2FA), пароль не нужен.\n\n"
            "🔑 Логин и пароль — обычный вход с поддержкой 2FA.\n\n"
            "🔒 Данные хранятся только на вашем сервере. Сообщение с паролем или "
            "sessionid удаляется из чата автоматически."
        )
        rows = [
            [InlineKeyboardButton("🍪 Войти по sessionid", callback_data="login:session")],
            [InlineKeyboardButton("🔑 Логин и пароль", callback_data="login:password")],
        ]
        if creds:
            text += "\n\nНайдены сохранённые данные входа — можно просто повторить вход:"
            rows.insert(0, [InlineKeyboardButton("🔁 Повторить вход", callback_data="login:retry")])
        rows.append([InlineKeyboardButton("⬅️ В меню", callback_data="menu")])
        kb = InlineKeyboardMarkup(rows)
    if edit:
        await update.callback_query.edit_message_text(text, reply_markup=kb)
    else:
        await update.message.reply_text(text, reply_markup=kb)


async def try_login(context: ContextTypes.DEFAULT_TYPE, username, password, code=None):
    """Выполнить вход в отдельном потоке и разобрать исход."""
    rt = get_rt(context)
    pending = context.bot_data["pending"]
    try:
        await asyncio.wait_for(
            asyncio.to_thread(rt.ig.login, username, password, code),
            timeout=120,
        )
    except TwoFactorNeeded:
        pending["state"] = "2fa"
        pending["data"] = {"username": username, "password": password}
        await notify(
            context,
            "🔑 Instagram запросил код двухфакторной аутентификации.\n"
            "Отправьте мне код из SMS или приложения-аутентификатора.",
        )
        return
    except ChallengeNeeded:
        pending["state"] = "challenge"
        pending["data"] = {"username": username, "password": password}
        await notify(
            context,
            "🛡 Instagram запросил подтверждение входа.\n"
            "1. Откройте Instagram с телефона/почты и подтвердите вход.\n"
            "2. Затем нажмите «🔁 Повторить вход» в меню.",
        )
        return
    except LoginFailed as e:
        pending["state"] = None
        await notify(context, f"❌ Не удалось войти: {e}\nПроверьте логин/пароль и попробуйте снова.")
        return
    except asyncio.TimeoutError:
        pending["state"] = None
        await notify(
            context,
            "⚠️ Instagram не отвечает больше 2 минут — вход прерван.\n"
            "Попробуйте ещё раз позже (/login).",
        )
        return
    except Exception as e:  # noqa: BLE001 — любая другая ошибка должна быть видна
        pending["state"] = None
        await notify(
            context,
            f"⚠️ Непредвиденная ошибка входа: {type(e).__name__}: {e}\n"
            f"Попробуйте ещё раз (/login).",
        )
        return
    pending["state"] = None
    pending["data"] = {}
    db.set_credentials(username, password)
    await notify(context, f"✅ Вход выполнен: @{rt.ig.username}\nТеперь можно запускать привлечение.")


async def try_login_sessionid(context: ContextTypes.DEFAULT_TYPE, sessionid):
    """Вход по sessionid из браузера — обходит гейт версии, не требует пароль."""
    rt = get_rt(context)
    pending = context.bot_data["pending"]
    try:
        await asyncio.wait_for(
            asyncio.to_thread(rt.ig.login_by_sessionid, sessionid), timeout=120
        )
    except asyncio.TimeoutError:
        pending["state"] = None
        await notify(context, "⚠️ Instagram не отвечает больше 2 минут — попробуйте позже.")
        return
    except LoginFailed as e:
        pending["state"] = None
        await notify(context, f"❌ {e}")
        return
    except Exception as e:  # noqa: BLE001
        pending["state"] = None
        await notify(context, f"⚠️ Непредвиденная ошибка: {type(e).__name__}: {e}")
        return
    pending["state"] = None
    pending["data"] = {}
    db.set_credentials(rt.ig.username or "", "")  # пароль не нужен — сессия сохранена
    await notify(
        context,
        f"✅ Вход по sessionid выполнен: @{rt.ig.username}\nТеперь можно запускать привлечение.",
    )


# ------------------------------------------------------------------ статистика

@owner_only
async def cb_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    rt = get_rt(context)
    if not rt.ig.logged_in:
        await query.edit_message_text(
            "Сначала выполните вход в Instagram.", reply_markup=menu_kb()
        )
        return
    await query.edit_message_text("⏳ Загружаю статистику…")
    await query.edit_message_text(await build_status(rt), reply_markup=menu_kb())


# ------------------------------------------------------------------ настройки

@owner_only
async def cb_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.edit_message_text(settings_text(), reply_markup=settings_kb())


@owner_only
async def cb_set_limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    value = query.data.split(":", 1)[1]
    if value == "custom":
        context.bot_data["pending"] = {"state": "custom_limit", "data": {}}
        await query.edit_message_text(
            "Введите дневной лимит действий (число от 1 до 200):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="settings")]]
            ),
        )
        return
    db.set_setting("daily_limit", int(value))
    await query.edit_message_text(settings_text(), reply_markup=settings_kb())


@owner_only
async def cb_set_interval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    value = query.data.split(":", 1)[1]
    if value == "custom":
        context.bot_data["pending"] = {"state": "custom_interval", "data": {}}
        await query.edit_message_text(
            "Введите интервал в минутах между действиями (от 1 до 1440):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="settings")]]
            ),
        )
        return
    db.set_setting("interval_min", float(value))
    await query.edit_message_text(settings_text(), reply_markup=settings_kb())


@owner_only
async def cb_stories_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    current = db.get_setting("stories", "1")
    db.set_setting("stories", "0" if current == "1" else "1")
    await query.edit_message_text(settings_text(), reply_markup=settings_kb())


# ------------------------------------------------------------------ хэштеги

@owner_only
async def cb_tags(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    action = query.data.split(":", 1)[1] if ":" in query.data else "list"
    pending = context.bot_data["pending"]
    if action == "add":
        pending["state"] = "tag_add"
        await query.edit_message_text(
            "Отправьте хэштег одним сообщением (например: путешествия\n"
            "или #travel — можно несколько через пробел):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="tags")]]
            ),
        )
    elif action == "del":
        pending["state"] = "tag_del"
        await query.edit_message_text(
            "Отправьте хэштег, который нужно убрать:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="tags")]]
            ),
        )
    elif action == "clear":
        db.tags_clear()
        await query.edit_message_text("🗑 Хэштеги очищены.", reply_markup=tags_kb())
    else:
        await query.edit_message_text(tags_text(), reply_markup=tags_kb())


# ---------------------------------------------------------------- запуск/стоп

@owner_only
async def cb_run(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    rt = get_rt(context)
    if not rt.ig.logged_in:
        creds = db.get_credentials()
        if creds and rt.ig.restore(*creds):
            pass  # сессия восстановлена
        else:
            await query.edit_message_text(
                "Сначала выполните вход в Instagram.", reply_markup=menu_kb()
            )
            return
    if not db.tags_list():
        await query.edit_message_text(
            "Сначала добавьте целевые хэштеги (кнопка «🏷 Целевые хэштеги»).",
            reply_markup=menu_kb(),
        )
        return
    await query.edit_message_text("⏳ Собираю свежие посты по вашим хэштегам…")
    items = await asyncio.to_thread(collect_items, rt)
    if not items:
        await query.edit_message_text(
            "⚠️ Не удалось найти посты по вашим хэштегам. "
            "Проверьте теги (кнопка «🏷») и попробуйте снова.",
            reply_markup=menu_kb(),
        )
        return
    db.set_setting("queue", json.dumps(items))
    db.ensure_today()
    db.set_setting("enabled", "1")
    follower_snapshot(rt)  # фиксируем точку отсчёта подписчиков на момент запуска
    rt.next_at = time.time()  # первое действие сразу
    limit = db.get_setting("daily_limit", "50")
    interval = db.get_setting("interval_min", "15")
    await query.edit_message_text(
        f"▶️ Запущено!\n\n"
        f"В очереди: {len(items)} постов\n"
        f"Лимит: {limit} действий/день\n"
        f"Интервал: ~{interval} мин (±30%)\n\n"
        f"Бот будет присылать отчёт о каждом действии и росте подписчиков.",
        reply_markup=menu_kb(),
    )


@owner_only
async def cb_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    db.set_setting("enabled", "0")
    await query.edit_message_text(
        "⏸ Привлечение остановлено. Очередь сохранена — можно продолжить в любой момент.",
        reply_markup=menu_kb(),
    )


# ------------------------------------------------------------------ меню/помощь

@owner_only
async def cb_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    context.bot_data["pending"] = {"state": None, "data": {}}
    await query.edit_message_text("Главное меню:", reply_markup=menu_kb())


@owner_only
async def cb_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.edit_message_text(HELP_TEXT, reply_markup=menu_kb())


# ------------------------------------------------------------- текстовые вводы

TAG_RE = re.compile(r"^[\w\d_.]{1,50}$", re.UNICODE)


@owner_only
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pending = context.bot_data["pending"]
    state = pending.get("state")
    text = (update.message.text or "").strip()

    if state == "login":
        if ":" in text:
            username, _, password = text.partition(":")
            try:
                await update.message.delete()
            except TelegramError:
                pass
            await update.message.reply_text("⏳ Выполняю вход… Это может занять до минуты — дождитесь результата.")
            await try_login(context, username.strip(), password)
        else:
            pending["state"] = "password"
            pending["data"] = {"username": text}
            await update.message.reply_text(
                "Теперь отправьте пароль от Instagram "
                "(сообщение можно удалить после отправки)."
            )
        return

    if state == "password":
        try:
            await update.message.delete()
        except TelegramError:
            pass
        username = pending["data"].get("username", "")
        await update.message.reply_text("⏳ Выполняю вход… Это может занять до минуты — дождитесь результата.")
        await try_login(context, username, text)
        return

    if state == "2fa":
        data = pending.get("data", {})
        await update.message.reply_text("⏳ Проверяю код…")
        await try_login(context, data.get("username", ""), data.get("password", ""), code=text)
        return

    if state == "sessionid":
        try:
            await update.message.delete()
        except TelegramError:
            pass
        await update.message.reply_text("⏳ Вхожу по sessionid… Это может занять до минуты.")
        await try_login_sessionid(context, text)
        return

    if state == "challenge":
        await update.message.reply_text(
            "Подтвердите вход в приложении Instagram, затем нажмите «🔁 Повторить вход»."
        )
        return

    if state == "custom_limit":
        try:
            value = int(text)
            if not 1 <= value <= 200:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите число от 1 до 200.")
            return
        pending["state"] = None
        db.set_setting("daily_limit", value)
        await update.message.reply_text(settings_text(), reply_markup=settings_kb())
        return

    if state == "custom_interval":
        try:
            value = float(text.replace(",", "."))
            if not 1 <= value <= 1440:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите число минут от 1 до 1440.")
            return
        pending["state"] = None
        db.set_setting("interval_min", value)
        await update.message.reply_text(settings_text(), reply_markup=settings_kb())
        return

    if state == "tag_add":
        added, bad = [], []
        for chunk in text.replace(",", " ").split():
            tag = chunk.strip().lstrip("#")
            if TAG_RE.match(tag):
                db.tag_add(tag)
                added.append(tag)
            else:
                bad.append(chunk)
        pending["state"] = None
        msg = "✅ Добавлено: " + ", ".join(f"#{t}" for t in added) if added else "⚠️ Ничего не добавлено."
        if bad:
            msg += f"\nПропущено (некорректные): {', '.join(bad)}"
        await update.message.reply_text(msg, reply_markup=tags_kb())
        return

    if state == "tag_del":
        tag = text.strip().lstrip("#")
        db.tag_remove(tag)
        pending["state"] = None
        await update.message.reply_text(f"✅ Хэштег #{tag} убран.", reply_markup=tags_kb())
        return

    await update.message.reply_text("Используйте меню или /help 🙂", reply_markup=menu_kb())


@owner_only
async def cb_generic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопки login:*/run/stop/stats/settings/help."""
    query = update.callback_query
    await safe_answer(query)
    data = query.data
    rt = get_rt(context)
    if data == "login":
        await ask_login(update, context, edit=True)
    elif data == "login:password":
        context.bot_data["pending"] = {"state": "login", "data": {}}
        await query.edit_message_text(
            "🔑 Отправьте логин одним сообщением\n"
            "(или одним сообщением в формате логин:пароль).",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="login")]]
            ),
        )
    elif data == "login:session":
        context.bot_data["pending"] = {"state": "sessionid", "data": {}}
        await query.edit_message_text(
            "🍪 Вход по sessionid:\n\n"
            "1. Откройте instagram.com в браузере на компьютере (где вы залогинены).\n"
            "2. Нажмите F12 → вкладка Application → Cookies → https://www.instagram.com\n"
            "(в Firefox: F12 → Storage → Cookies; в Safari на Mac: ⌥⌘I → «Хранилище»).\n"
            "3. Найдите cookie «sessionid» и скопируйте её значение целиком.\n"
            "4. Отправьте его мне одним сообщением — сообщение будет удалено.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Назад", callback_data="login")]]
            ),
        )
    elif data == "login:retry":
        creds = db.get_credentials()
        if not creds:
            await query.edit_message_text("Сохранённых данных нет — войдите заново.",
                                          reply_markup=menu_kb())
            return
        await query.edit_message_text("⏳ Выполняю вход… Это может занять до минуты — дождитесь результата.")
        if creds[1]:
            await try_login(context, creds[0], creds[1])
        else:
            ok = await asyncio.to_thread(rt.ig.restore, creds[0], creds[1])
            if ok:
                await notify(context, f"✅ Сессия восстановлена: @{rt.ig.username}\nМожно запускать привлечение.")
            else:
                await notify(context, "❌ Сессия устарела — войдите заново (sessionid или пароль).")
    elif data == "login:logout":
        rt.ig.logout()
        db.clear_credentials()
        await query.edit_message_text("🚪 Вы вышли из Instagram.", reply_markup=menu_kb())
    elif data == "login:reenter":
        db.clear_credentials()
        context.bot_data["pending"] = {"state": "login", "data": {}}
        await query.edit_message_text(
            "Отправьте логин нового аккаунта (или `логин:пароль` одним сообщением)."
        )
    elif data == "run":
        await cb_run(update, context)
    elif data == "stop":
        await cb_stop(update, context)
    elif data == "stats":
        await cb_stats(update, context)
    elif data == "settings":
        await cb_settings(update, context)
    elif data == "help":
        await cb_help(update, context)


# ============================================================== планировщик

def collect_items(rt: Runtime):
    """Собрать кандидатов из всех хэштегов (без повторов и уже отработанных)."""
    tags = db.tags_list()
    seen = db.action_pks()
    items, keys = [], set()
    for tag in tags:
        try:
            medias = rt.ig.hashtag_medias(tag, amount=40)
        except Exception:  # noqa: BLE001
            log.warning("Не удалось получить посты по #%s", tag, exc_info=True)
            continue
        for m in medias:
            if m["pk"] in seen or m["pk"] in keys:
                continue
            keys.add(m["pk"])
            items.append(m)
    random.shuffle(items)
    return items[:200]


async def scheduler_tick(application: Application):
    rt: Runtime = application.bot_data["rt"]
    if db.get_setting("enabled") != "1":
        return
    if time.time() < rt.next_at:
        return
    async with rt.lock:
        db.ensure_today()
        limit = int(db.get_setting("daily_limit", "50"))
        interval = float(db.get_setting("interval_min", "15"))
        stories_on = db.get_setting("stories", "1") == "1"
        done = int(db.get_setting("today_count", "0"))

        if done >= limit:
            if db.get_setting("notified_limit") != date.today().isoformat():
                db.set_setting("notified_limit", date.today().isoformat())
                await notify(
                    application,
                    f"✅ Дневной лимит ({limit}) достигнут. Продолжу завтра автоматически.",
                )
            rt.next_at = time.time() + 60 * 30
            return

        try:
            queue = json.loads(db.get_setting("queue", "[]"))
        except (ValueError, TypeError):
            queue = []
        if not queue:
            queue = await asyncio.to_thread(collect_items, rt)
            if not queue:
                await notify(
                    application,
                    "ℹ️ Посты по хэштегам закончились или теги не заданы. "
                    "Привлечение приостановлено — проверьте «🏷 Целевые хэштеги».",
                )
                db.set_setting("enabled", "0")
                return
            db.set_setting("queue", json.dumps(queue))

        item = queue.pop(0)
        if not rt.ig.logged_in:
            creds = db.get_credentials()
            if not (creds and rt.ig.restore(*creds)):
                db.set_setting("enabled", "0")
                await notify(application, "⚠️ Сессия Instagram истекла. Выполните /login и запустите снова.")
                return

        try:
            await asyncio.to_thread(rt.ig.like_media, item["id"])
        except PleaseWaitFewMinutes:
            rt.next_at = time.time() + 30 * 60
            queue.insert(0, item)
            db.set_setting("queue", json.dumps(queue))
            await notify(application, "⏸ Instagram просит подождать — пауза 30 минут.")
            return
        except (FeedbackRequired, LoginRequired) as e:
            db.set_setting("enabled", "0")
            await notify(
                application,
                f"⚠️ Instagram ограничил действия ({type(e).__name__}). Привлечение остановлено.\n"
                f"Попробуйте позже и уменьшите лимит/увеличьте интервал.",
            )
            return
        except Exception as e:  # noqa: BLE001
            db.set_setting("enabled", "0")
            await notify(application, f"⚠️ Ошибка: {e}. Привлечение остановлено.")
            return

        done += 1
        db.set_setting("today_count", done)
        db.set_setting("queue", json.dumps(queue))
        db.action_add(item["pk"], item.get("username", ""), "like")

        story_note = ""
        if stories_on and item.get("username"):
            result = await asyncio.to_thread(rt.ig.engage_story, item["username"])
            if result:
                db.action_add(f"story:{item['username']}", item["username"], "story")
                story_note = " · +лайк сторис" if result == "like" else " · +просмотр сторис"

        followers, gained = follower_snapshot(rt)
        stats_line = ""
        if followers is not None:
            sign = "+" if gained >= 0 else ""
            stats_line = f"\nПодписчиков: {followers} (сегодня {sign}{gained})"

        jitter = interval * random.uniform(0.85, 1.35)
        rt.next_at = time.time() + jitter * 60
        await notify(
            application,
            f"❤️ Лайкнул пост @{item.get('username') or '—'} по #{item['tag']}{story_note}\n"
            f"Прогресс: {done}/{limit} сегодня, в очереди {len(queue)}.{stats_line}\n"
            f"Следующее действие через ~{int(jitter)} мин.",
        )


async def scheduler_loop(application: Application):
    while True:
        try:
            await scheduler_tick(application)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка планировщика")
        await asyncio.sleep(20)


async def post_init(application: Application):
    application.bot_data["rt"] = Runtime()
    application.bot_data["pending"] = {"state": None, "data": {}}
    tasks = []
    creds = db.get_credentials()
    if creds:
        rt: Runtime = application.bot_data["rt"]

        async def _restore():
            try:
                ok = await asyncio.to_thread(rt.ig.restore, *creds)
                log.info("Восстановление сессии: %s", "успех" if ok else "неудача")
            except Exception:  # noqa: BLE001
                log.exception("Не удалось восстановить сессию")

        # не блокируем старт бота сетевым запросом
        tasks.append(asyncio.create_task(_restore()))
    tasks.append(asyncio.create_task(scheduler_loop(application)))
    application.bot_data["bg_tasks"] = tasks


async def post_shutdown(application: Application):
    for task in application.bot_data.get("bg_tasks", []):
        task.cancel()


# ============================================================ health-сервер

class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def run_health_server():
    try:
        server = HTTPServer(("0.0.0.0", config.PORT), _HealthHandler)
        log.info("Health-сервер на порту %s", config.PORT)
        server.serve_forever()
    except Exception:  # noqa: BLE001
        log.exception("Health-сервер не запустился")


def main():
    db.init()

    # Python 3.12+ / 3.14: asyncio.get_event_loop() больше не создаёт цикл
    # автоматически. Создаём и назначаем сами.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    builder = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
    )
    api_base = os.environ.get("TELEGRAM_API_BASE", "").strip()
    if api_base:
        builder = builder.base_url(api_base)
    app = builder.build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("tags", cmd_tags))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("stop", cmd_stop))

    app.add_handler(CallbackQueryHandler(cb_generic, pattern=r"^(login|login:|run|stop|stats|settings|help)"))
    app.add_handler(CallbackQueryHandler(cb_set_limit, pattern=r"^limit:"))
    app.add_handler(CallbackQueryHandler(cb_set_interval, pattern=r"^interval:"))
    app.add_handler(CallbackQueryHandler(cb_stories_toggle, pattern=r"^stories:"))
    app.add_handler(CallbackQueryHandler(cb_tags, pattern=r"^tags"))
    app.add_handler(CallbackQueryHandler(cb_menu, pattern=r"^menu$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    # Webhook-режим включается автоматически на Render (RENDER_EXTERNAL_URL)
    # или вручную через WEBHOOK_URL. Иначе — long polling.
    webhook_base = (
        os.environ.get("WEBHOOK_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip().rstrip("/")

    if webhook_base:
        url_path = config.BOT_TOKEN  # секретный путь — по нему Telegram шлёт обновления
        secret = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(
            config.BOT_TOKEN.encode()
        ).hexdigest()[:32]
        log.info("Бот запускается в webhook-режиме…")
        app.run_webhook(
            listen="0.0.0.0",
            port=config.PORT,
            url_path=url_path,
            webhook_url=f"{webhook_base}/{url_path}",
            secret_token=secret,
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        threading.Thread(target=run_health_server, daemon=True).start()
        log.info("Бот запускается в polling-режиме…")
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
