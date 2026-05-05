from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.calendar_client import GoogleCalendarClient
from app.config import get_settings
from app.crypto import TokenCipher
from app.db import Database

LOGGER = logging.getLogger(__name__)

CALENDAR_ALL = "all"

BTN_CONNECT = "🔗 Подключить Google"
BTN_CALENDARS = "📅 Выбрать календарь"
BTN_MEETINGS = "🗂 Все встречи"
BTN_HISTORY = "📜 История"
BTN_DISCONNECT = "❌ Отключить"
BTN_SET_REMINDER = "⏱ Установить напоминание"

RU_MONTHS_GENITIVE = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]


@dataclass
class ReminderItem:
    item_id: str
    title: str
    start_utc: datetime
    end_utc: datetime | None
    link: str | None
    calendar_id: str
    calendar_name: str
    all_day: bool = False


def parse_google_datetime(
    payload: dict[str, Any] | None,
    local_tz: ZoneInfo,
    *,
    as_end: bool = False,
) -> tuple[datetime | None, bool]:
    if not payload:
        return None, False

    dt_value = payload.get("dateTime")
    if dt_value:
        parsed = datetime.fromisoformat(dt_value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc), False

    date_value = payload.get("date")
    if not date_value:
        return None, False

    day = date.fromisoformat(date_value)
    if as_end:
        local_dt = datetime.combine(day - timedelta(days=1), time(hour=23, minute=59), tzinfo=local_tz)
    else:
        local_dt = datetime.combine(day, time(hour=9, minute=0), tzinfo=local_tz)
    return local_dt.astimezone(timezone.utc), True


class MeetingReminderBot:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.poll_step_minutes = 1
        self.db = Database(self.settings.database_path)
        self.cipher = TokenCipher(self.settings.token_encryption_key)
        self.calendar = GoogleCalendarClient(self.settings)
        self.output_tz = ZoneInfo(self.settings.default_timezone)
        self.scheduler = AsyncIOScheduler(timezone=timezone.utc)
        self.app = (
            Application.builder()
            .token(self.settings.telegram_bot_token)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        self.db.migrate_primary_to_all()
        self._register_handlers()

    async def _post_init(self, _: Application) -> None:
        if self.scheduler.get_job("poll-calendar") is None:
            self.scheduler.add_job(
                self._poll_and_notify,
                trigger="interval",
                minutes=self.poll_step_minutes,
                id="poll-calendar",
                max_instances=1,
                replace_existing=True,
                next_run_time=datetime.now(timezone.utc) + timedelta(seconds=5),
            )
        self.scheduler.start()
        LOGGER.info(
            "Scheduler started with interval: %s minute(s), configured=%s minute(s)",
            self.poll_step_minutes,
            self.settings.poll_interval_minutes,
        )

    async def _post_shutdown(self, _: Application) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    def _register_handlers(self) -> None:
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("help", self.help))
        self.app.add_handler(CommandHandler("menu", self.start))

        self.app.add_handler(CommandHandler("connect", self.connect))
        self.app.add_handler(CommandHandler("oauth_code", self.oauth_code))
        self.app.add_handler(CommandHandler("set_refresh_token", self.set_refresh_token))
        self.app.add_handler(CommandHandler("set_reminder", self.set_reminder))
        self.app.add_handler(CommandHandler("calendars", self.calendars))
        self.app.add_handler(CommandHandler("set_calendar", self.set_calendar))
        self.app.add_handler(CommandHandler("meetings", self.meetings))
        self.app.add_handler(CommandHandler("history", self.history))
        self.app.add_handler(CommandHandler("disconnect", self.disconnect))

        self.app.add_handler(CallbackQueryHandler(self._on_calendar_callback, pattern=r"^cal\|"))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._on_text_message))

    @staticmethod
    def _extract_code(raw: str) -> str:
        value = raw.strip()
        if value.startswith("http://") or value.startswith("https://"):
            parsed = urlparse(value)
            code_values = parse_qs(parsed.query).get("code", [])
            if code_values:
                return code_values[0]
        if "code=" in value:
            parsed = urlparse(value if "://" in value else f"https://dummy.local/?{value}")
            code_values = parse_qs(parsed.query).get("code", [])
            if code_values:
                return code_values[0]
        return value

    def _main_keyboard(self) -> ReplyKeyboardMarkup:
        return ReplyKeyboardMarkup(
            [
                [BTN_CONNECT, BTN_CALENDARS],
                [BTN_MEETINGS, BTN_HISTORY],
                [BTN_SET_REMINDER],
                [BTN_DISCONNECT],
            ],
            resize_keyboard=True,
            is_persistent=True,
        )

    def _ensure_user_and_get_id(self, update: Update) -> int | None:
        user = update.effective_user
        if not user:
            return None
        user_id = user.id
        self.db.ensure_user(user_id)
        return user_id

    def _load_credentials(self, user_id: int):
        encrypted = self.db.get_user_value(user_id, "token_encrypted")
        if not encrypted:
            return None
        token_json = self.cipher.decrypt(encrypted)
        return self.calendar.credentials_from_token_json(token_json)

    def _save_credentials(self, user_id: int, credentials: Any) -> None:
        token_json = self.calendar.credentials_to_json(credentials)
        encrypted = self.cipher.encrypt(token_json)
        self.db.save_user_token(user_id, encrypted)

    def _format_history_dt(self, value: datetime) -> str:
        return value.astimezone(self.output_tz).strftime("%d.%m.%Y %H:%M")

    def _format_notification_dt(self, value: datetime) -> str:
        local = value.astimezone(self.output_tz)
        month = RU_MONTHS_GENITIVE[local.month - 1]
        return f"{local.day} {month} {local.year}, {local:%H:%M}"

    def _timezone_label(self) -> str:
        if self.settings.default_timezone == "Europe/Moscow":
            return "МСК"
        return self.output_tz.tzname(datetime.now()) or self.settings.default_timezone

    @staticmethod
    def _resolve_primary_calendar_id(calendars: list[dict[str, Any]]) -> str | None:
        for item in calendars:
            if item.get("primary") and item.get("id"):
                return str(item["id"])
        for item in calendars:
            if item.get("accessRole") == "owner" and item.get("id"):
                return str(item["id"])
        return None

    @staticmethod
    def _is_holiday_calendar(calendar_id: str) -> bool:
        return "#holiday@group.v.calendar.google.com" in calendar_id

    @staticmethod
    def _looks_like_oauth_payload(text: str) -> bool:
        cleaned = text.strip()
        if cleaned.startswith("http://") or cleaned.startswith("https://"):
            return True
        if "code=" in cleaned:
            return True
        return bool(re.fullmatch(r"[A-Za-z0-9\-_./]{20,}", cleaned))

    def _event_title(self, event: dict[str, Any]) -> str:
        title = (event.get("summary") or "").strip()
        if title:
            return title
        event_type = event.get("eventType", "default")
        if event_type == "focusTime":
            return "Слот расписания встреч"
        if event_type == "outOfOffice":
            return "Нет на месте"
        if event_type == "workingLocation":
            return "Рабочее местоположение"
        if event_type == "birthday":
            return "День рождения"
        return "Без названия"

    def _normalize_history_summary(self, summary: str) -> str:
        text = summary.strip()
        text = re.sub(r"\s+\[[^\]]+@[^]]+\]$", "", text)
        return text or "Без названия"

    async def _resolve_calendar_targets(
        self,
        credentials: Any,
        selected_calendar: str,
    ) -> list[tuple[str, str]]:
        calendars = await asyncio.to_thread(self.calendar.list_calendars, credentials)
        if selected_calendar.lower() != CALENDAR_ALL:
            name = selected_calendar
            for c in calendars:
                if c.get("id") == selected_calendar:
                    name = c.get("summary", selected_calendar)
                    break
            return [(selected_calendar, name)]

        targets: list[tuple[str, str]] = []
        seen: set[str] = set()
        for item in calendars:
            calendar_id = item.get("id")
            if not calendar_id or calendar_id in seen:
                continue
            if self._is_holiday_calendar(calendar_id):
                continue
            seen.add(calendar_id)
            targets.append((calendar_id, item.get("summary", calendar_id)))
        return targets

    async def _collect_upcoming_items(
        self,
        *,
        credentials: Any,
        selected_calendar: str,
        time_min: datetime,
        time_max: datetime,
    ) -> list[ReminderItem]:
        targets = await self._resolve_calendar_targets(credentials, selected_calendar)
        items: list[ReminderItem] = []

        for calendar_id, calendar_name in targets:
            try:
                events_raw = await asyncio.to_thread(
                    self.calendar.list_events,
                    credentials,
                    calendar_id,
                    time_min,
                    time_max,
                )
            except HttpError:
                LOGGER.exception("Failed reading events for calendar=%s", calendar_id)
                continue

            for event in events_raw:
                if event.get("status") == "cancelled":
                    continue
                start_dt, all_day = parse_google_datetime(event.get("start"), self.output_tz, as_end=False)
                end_dt, _ = parse_google_datetime(event.get("end"), self.output_tz, as_end=True)
                event_id = event.get("id")
                if not event_id or start_dt is None:
                    continue

                items.append(
                    ReminderItem(
                        item_id=f"{calendar_id}:{event_id}",
                        title=self._event_title(event),
                        start_utc=start_dt,
                        end_utc=end_dt,
                        link=event.get("hangoutLink") or event.get("htmlLink"),
                        calendar_id=calendar_id,
                        calendar_name=calendar_name,
                        all_day=all_day,
                    )
                )

        items.sort(key=lambda i: i.start_utc)
        return items

    async def _complete_oauth_by_text(self, user_id: int, raw_text: str) -> tuple[bool, str]:
        state = self.db.get_oauth_state(user_id)
        if not state:
            return False, "Сначала нажмите «Подключить Google»."

        code = self._extract_code(raw_text)
        if not code:
            return False, "Не удалось извлечь code. Пришлите полную ссылку после редиректа."

        try:
            credentials = await asyncio.to_thread(self.calendar.exchange_code, code, state)
            await asyncio.to_thread(self.calendar.ensure_valid_credentials, credentials)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("OAuth code exchange failed for user %s", user_id)
            return False, f"Ошибка авторизации: {exc}"

        self._save_credentials(user_id, credentials)
        self.db.set_user_calendar(user_id, CALENDAR_ALL)
        self.db.clear_oauth_state(user_id)
        self.db.set_last_history_sync(user_id, datetime.now(timezone.utc).isoformat())
        return True, "Календарь подключен. Готово."

    async def start(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return

        await update.message.reply_text(
            "Бот напоминаний Google Calendar.\nВыберите действие кнопками ниже.",
            reply_markup=self._main_keyboard(),
        )

    async def help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.start(update, context)
    async def _on_text_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.message.text:
            return

        text = update.message.text.strip()
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None:
            return

        pending_state = self.db.get_oauth_state(user_id)
        if pending_state and self._looks_like_oauth_payload(text):
            ok, result_text = await self._complete_oauth_by_text(user_id, text)
            await update.message.reply_text(result_text, reply_markup=self._main_keyboard())
            return

        awaiting_reminder = bool(context.user_data.get("awaiting_reminder_minutes"))
        menu_buttons = {
            BTN_CONNECT,
            BTN_CALENDARS,
            BTN_MEETINGS,
            BTN_HISTORY,
            BTN_DISCONNECT,
            BTN_SET_REMINDER,
        }
        if awaiting_reminder and text in menu_buttons:
            context.user_data["awaiting_reminder_minutes"] = False

        if awaiting_reminder:
            if not re.fullmatch(r"\d{1,4}", text):
                await update.message.reply_text(
                    "Введите число минут (например: 30, 15, 5).",
                    reply_markup=self._main_keyboard(),
                )
                return
            minutes = int(text)
            if minutes < 1 or minutes > 1440:
                await update.message.reply_text(
                    "Допустимый диапазон: 1..1440 минут.",
                    reply_markup=self._main_keyboard(),
                )
                return
            self.db.set_user_reminder(user_id, minutes)
            context.user_data["awaiting_reminder_minutes"] = False
            await update.message.reply_text(
                f"Напоминание установлено: за {minutes} минут.",
                reply_markup=self._main_keyboard(),
            )
            return

        if text == BTN_CONNECT:
            await self.connect(update, context)
            return
        if text == BTN_CALENDARS:
            await self.calendars(update, context)
            return
        if text == BTN_MEETINGS:
            await self.meetings(update, context)
            return
        if text == BTN_HISTORY:
            await self.history(update, context)
            return
        if text == BTN_DISCONNECT:
            await self.disconnect(update, context)
            return
        if text == BTN_SET_REMINDER:
            context.user_data["awaiting_reminder_minutes"] = True
            await update.message.reply_text(
                "Введите число минут, за сколько напоминать до встречи.\nПример: 30",
                reply_markup=self._main_keyboard(),
            )
            return

        if pending_state:
            await update.message.reply_text(
                "Сейчас ожидаю ссылку после Google-авторизации. "
                "Просто вставьте полную ссылку из браузера.",
                reply_markup=self._main_keyboard(),
            )
            return

        await update.message.reply_text("Используйте кнопки меню или /start.", reply_markup=self._main_keyboard())

    async def connect(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return

        self.db.clear_user_token(user_id)
        auth_url, state = await asyncio.to_thread(self.calendar.get_authorization_url)
        self.db.save_oauth_state(user_id, state)
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Авторизоваться в Google", url=auth_url)]]
        )
        await update.message.reply_text(
            "1) Нажмите кнопку «Авторизоваться в Google».\n"
            "2) После редиректа просто отправьте сюда всю ссылку из адресной строки.\n"
            "Команда /oauth_code не обязательна.",
            reply_markup=markup,
        )
        await update.message.reply_text(
            "Меню остаётся доступным ниже.",
            reply_markup=self._main_keyboard(),
        )

    async def oauth_code(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return

        if not context.args:
            await update.message.reply_text(
                "Использование: /oauth_code <code или URL>",
                reply_markup=self._main_keyboard(),
            )
            return
        raw_code = " ".join(context.args).strip()
        ok, result_text = await self._complete_oauth_by_text(user_id, raw_code)
        await update.message.reply_text(result_text, reply_markup=self._main_keyboard())
        if not ok:
            return

    async def set_refresh_token(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return

        if not context.args:
            await update.message.reply_text(
                "Использование: /set_refresh_token <refresh_token>",
                reply_markup=self._main_keyboard(),
            )
            return

        refresh_token = context.args[0].strip()
        try:
            credentials = self.calendar.credentials_from_refresh_token(refresh_token)
            await asyncio.to_thread(self.calendar.ensure_valid_credentials, credentials)
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Manual refresh token validation failed for user %s", user_id)
            await update.message.reply_text(
                f"Не удалось проверить refresh token: {exc}",
                reply_markup=self._main_keyboard(),
            )
            return

        self._save_credentials(user_id, credentials)
        self.db.set_user_calendar(user_id, CALENDAR_ALL)
        self.db.set_last_history_sync(user_id, datetime.now(timezone.utc).isoformat())
        await update.message.reply_text("Refresh token сохранён.", reply_markup=self._main_keyboard())

    async def set_reminder(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return

        if not context.args or not re.fullmatch(r"\d{1,4}", context.args[0]):
            await update.message.reply_text(
                "Использование: /set_reminder <минуты>",
                reply_markup=self._main_keyboard(),
            )
            return

        minutes = int(context.args[0])
        if minutes < 1 or minutes > 1440:
            await update.message.reply_text(
                "Допустимый диапазон: 1..1440 минут.",
                reply_markup=self._main_keyboard(),
            )
            return

        self.db.set_user_reminder(user_id, minutes)
        context.user_data["awaiting_reminder_minutes"] = False
        await update.message.reply_text(
            f"Напоминание установлено: за {minutes} минут.",
            reply_markup=self._main_keyboard(),
        )

    async def calendars(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None:
            return

        message = update.message or (update.callback_query.message if update.callback_query else None)
        if message is None:
            return

        credentials = self._load_credentials(user_id)
        if credentials is None:
            await message.reply_text("Сначала подключите Google: /connect")
            return

        try:
            calendars = await asyncio.to_thread(self.calendar.list_calendars, credentials)
        except RefreshError:
            LOGGER.exception("Google credentials are invalid for user %s", user_id)
            self.db.clear_user_token(user_id)
            await message.reply_text(
                "Google-авторизация устарела или была отозвана. "
                "Нажмите /connect и после входа отправьте сюда полную ссылку из адресной строки.",
                reply_markup=self._main_keyboard(),
            )
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Failed to list calendars for user %s", user_id)
            await message.reply_text(f"Ошибка получения календарей: {exc}")
            return

        self._save_credentials(user_id, credentials)
        selected_id = str(self.db.get_user_value(user_id, "calendar_id"))

        options: list[tuple[str, str]] = []
        buttons: list[list[InlineKeyboardButton]] = [
            [InlineKeyboardButton("🌐 Все календари", callback_data="cal|all")],
            [InlineKeyboardButton("⭐ Основной календарь", callback_data="cal|primary")],
        ]

        for item in calendars:
            calendar_id = item.get("id")
            if not calendar_id:
                continue
            title = item.get("summary", calendar_id)
            options.append((calendar_id, title))
            idx = len(options) - 1
            marker = "✅ " if calendar_id == selected_id else ""
            hidden = "🙈 " if item.get("hidden") else ""
            btn_text = f"{marker}{hidden}{title}"
            if len(btn_text) > 50:
                btn_text = btn_text[:47] + "..."
            buttons.append([InlineKeyboardButton(btn_text, callback_data=f"cal|idx|{idx}")])

        context.user_data["calendar_options"] = options
        await message.reply_text(
            f"Выберите календарь.\nТекущий режим: {selected_id}",
            reply_markup=InlineKeyboardMarkup(buttons),
        )

    async def _on_calendar_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        await query.answer()

        user = query.from_user
        if user is None:
            return
        user_id = user.id
        self.db.ensure_user(user_id)

        data = query.data or ""
        if data == "cal|all":
            self.db.set_user_calendar(user_id, CALENDAR_ALL)
            await query.edit_message_text("Календарь выбран: all (все календари).")
            return

        credentials = self._load_credentials(user_id)
        if credentials is None:
            await query.edit_message_text("Сначала подключите Google: /connect")
            return

        if data == "cal|primary":
            try:
                calendars = await asyncio.to_thread(self.calendar.list_calendars, credentials)
            except RefreshError:
                LOGGER.exception("Google credentials are invalid for user %s", user_id)
                self.db.clear_user_token(user_id)
                await query.edit_message_text(
                    "Google-авторизация устарела или была отозвана. Выполните /connect повторно."
                )
                return
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception("Failed to resolve primary calendar for user %s", user_id)
                await query.edit_message_text(f"Ошибка получения календарей: {exc}")
                return

            primary_id = self._resolve_primary_calendar_id(calendars)
            if not primary_id:
                await query.edit_message_text("Не удалось определить основной календарь.")
                return
            self.db.set_user_calendar(user_id, primary_id)
            await query.edit_message_text(f"Календарь выбран: {primary_id}")
            return

        if data.startswith("cal|idx|"):
            try:
                idx = int(data.split("|")[2])
            except (ValueError, IndexError):
                await query.edit_message_text("Некорректный выбор календаря.")
                return

            options = context.user_data.get("calendar_options", [])
            if idx < 0 or idx >= len(options):
                await query.edit_message_text("Список календарей устарел. Откройте выбор снова.")
                return

            calendar_id, calendar_title = options[idx]
            self.db.set_user_calendar(user_id, calendar_id)
            await query.edit_message_text(f"Календарь выбран: {calendar_title} ({calendar_id})")
            return

        await query.edit_message_text("Неизвестное действие.")

    async def set_calendar(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return

        if not context.args:
            await update.message.reply_text("Использование: /set_calendar <calendar_id|primary|all>")
            return

        requested = " ".join(context.args).strip()
        credentials = self._load_credentials(user_id)
        if credentials is None:
            await update.message.reply_text("Сначала подключите Google: /connect")
            return

        if requested.lower() == CALENDAR_ALL:
            self.db.set_user_calendar(user_id, CALENDAR_ALL)
            await update.message.reply_text("Режим установлен: all (все календари).")
            return

        try:
            calendars = await asyncio.to_thread(self.calendar.list_calendars, credentials)
        except RefreshError:
            LOGGER.exception("Google credentials are invalid for user %s", user_id)
            self.db.clear_user_token(user_id)
            await update.message.reply_text(
                "Google-авторизация устарела или была отозвана. Выполните /connect повторно.",
                reply_markup=self._main_keyboard(),
            )
            return
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Failed to validate calendar for user %s", user_id)
            await update.message.reply_text(f"Ошибка проверки календаря: {exc}")
            return

        primary_id = self._resolve_primary_calendar_id(calendars)
        if requested.lower() == "primary":
            if not primary_id:
                await update.message.reply_text("Не удалось определить основной календарь. Список: /calendars")
                return
            calendar_id = primary_id
        else:
            calendar_id = requested
            valid_ids = {item.get("id") for item in calendars}
            if calendar_id not in valid_ids:
                await update.message.reply_text("Такого calendar_id нет. Список: /calendars")
                return

        self.db.set_user_calendar(user_id, calendar_id)
        self._save_credentials(user_id, credentials)
        await update.message.reply_text(f"Календарь выбран: {calendar_id}")

    async def meetings(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return

        credentials = self._load_credentials(user_id)
        if credentials is None:
            await update.message.reply_text("Сначала подключите Google: /connect", reply_markup=self._main_keyboard())
            return

        selected_calendar = str(self.db.get_user_value(user_id, "calendar_id"))
        now_utc = datetime.now(timezone.utc)
        try:
            await self._sync_history(
                user_id=user_id,
                selected_calendar=selected_calendar,
                now_utc=now_utc,
                credentials=credentials,
            )
            until = now_utc + timedelta(days=30)
            raw_items = await self._collect_upcoming_items(
                credentials=credentials,
                selected_calendar=selected_calendar,
                time_min=now_utc,
                time_max=until,
            )
        except RefreshError:
            LOGGER.exception("Google credentials are invalid for user %s", user_id)
            self.db.clear_user_token(user_id)
            await update.message.reply_text(
                "Google-авторизация устарела или была отозвана. "
                "Нажмите /connect и после входа отправьте сюда полную ссылку из адресной строки.",
                reply_markup=self._main_keyboard(),
            )
            return
        items = [
            i for i in raw_items
            if i.start_utc >= now_utc and (i.end_utc is None or i.end_utc > now_utc)
        ]
        self._save_credentials(user_id, credentials)

        if not items:
            await update.message.reply_text("Ближайшие встречи не найдены.", reply_markup=self._main_keyboard())
            return

        lines = ["Ближайшие встречи:"]
        for idx, item in enumerate(items[:30], start=1):
            title = item.title.replace("\n", " ").strip() or "Без названия"
            lines.append(f"{idx}. [{self._format_history_dt(item.start_utc)}] {title}")
        await update.message.reply_text("\n".join(lines), reply_markup=self._main_keyboard())

    async def history(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return

        rows = self.db.get_history(user_id, limit=10)
        if not rows:
            await update.message.reply_text("История встреч пока пуста.", reply_markup=self._main_keyboard())
            return

        lines = ["Последние 10 встреч:"]
        for idx, row in enumerate(rows, start=1):
            start_dt = datetime.fromisoformat(row["start_time"])
            summary = self._normalize_history_summary(str(row["summary"]))
            lines.append(f"{idx}. [{self._format_history_dt(start_dt)}] {summary}")
        await update.message.reply_text("\n".join(lines), reply_markup=self._main_keyboard())

    async def disconnect(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._ensure_user_and_get_id(update)
        if user_id is None or not update.message:
            return
        self.db.clear_user_token(user_id)
        await update.message.reply_text("Подключение календаря удалено.", reply_markup=self._main_keyboard())
    async def _poll_and_notify(self) -> None:
        users = self.db.get_connected_users()
        if not users:
            return

        now_utc = datetime.now(timezone.utc)
        LOGGER.info("Polling users: %s", len(users))
        for user in users:
            user_id = int(user["telegram_user_id"])
            reminder_minutes = int(user["reminder_minutes"])
            selected_calendar = str(user["calendar_id"])

            try:
                credentials = self._load_credentials(user_id)
                if credentials is None:
                    continue

                await self._send_due_notifications(
                    user_id=user_id,
                    selected_calendar=selected_calendar,
                    reminder_minutes=reminder_minutes,
                    now_utc=now_utc,
                    credentials=credentials,
                )
                await self._sync_history(
                    user_id=user_id,
                    selected_calendar=selected_calendar,
                    now_utc=now_utc,
                    credentials=credentials,
                )
                self._save_credentials(user_id, credentials)
            except RefreshError:
                LOGGER.exception("Google credentials are invalid for user %s", user_id)
                self.db.clear_user_token(user_id)
                await self.app.bot.send_message(
                    chat_id=user_id,
                    text=(
                        "Google-авторизация устарела или была отозвана. "
                        "Выполните /connect повторно."
                    ),
                )
            except HttpError as exc:
                LOGGER.exception("Google API error for user %s", user_id)
                await self.app.bot.send_message(
                    chat_id=user_id,
                    text=f"Ошибка доступа к Google Calendar: {exc}. Выполните /connect повторно.",
                )
            except Exception:  # noqa: BLE001
                LOGGER.exception("Unexpected scheduler error for user %s", user_id)

    async def _send_due_notifications(
        self,
        user_id: int,
        selected_calendar: str,
        reminder_minutes: int,
        now_utc: datetime,
        credentials: Any,
    ) -> None:
        poll_minutes = self.poll_step_minutes
        lower = now_utc - timedelta(seconds=30)
        upper = now_utc + timedelta(minutes=reminder_minutes + poll_minutes, seconds=30)

        items = await self._collect_upcoming_items(
            credentials=credentials,
            selected_calendar=selected_calendar,
            time_min=lower,
            time_max=upper,
        )
        LOGGER.info(
            "User %s mode=%s: fetched %s event(s) in window %s..%s",
            user_id,
            selected_calendar,
            len(items),
            lower.isoformat(),
            upper.isoformat(),
        )

        lower_bound = reminder_minutes - (poll_minutes + 0.25)
        upper_bound = reminder_minutes + 0.25
        for item in items:
            delta_minutes = (item.start_utc - now_utc).total_seconds() / 60
            if delta_minutes < lower_bound or delta_minutes > upper_bound:
                continue

            item_start_key = item.start_utc.isoformat()
            if self.db.was_event_notified(user_id, item.item_id, item_start_key, reminder_minutes):
                continue

            safe_title = item.title.replace('"', "'")
            link = item.link or "-"
            message = (
                "⏰ Напоминание!\n"
                f'Встреча: "{safe_title}"\n'
                f"Время: {self._format_notification_dt(item.start_utc)} ({self._timezone_label()})\n"
                f"Ссылка: {link}"
            )
            await self.app.bot.send_message(chat_id=user_id, text=message)
            self.db.mark_event_notified(user_id, item.item_id, item_start_key, reminder_minutes)
            LOGGER.info("User %s notified %s (%s)", user_id, item.item_id, item.title)

    async def _sync_history(
        self,
        user_id: int,
        selected_calendar: str,
        now_utc: datetime,
        credentials: Any,
    ) -> None:
        last_sync_raw = self.db.get_last_history_sync(user_id)
        if last_sync_raw:
            start = datetime.fromisoformat(last_sync_raw)
        else:
            start = now_utc - timedelta(days=1)

        if start > now_utc:
            start = now_utc - timedelta(hours=1)

        targets = await self._resolve_calendar_targets(credentials, selected_calendar)
        for calendar_id, _calendar_name in targets:
            events = await asyncio.to_thread(
                self.calendar.list_events,
                credentials,
                calendar_id,
                start,
                now_utc,
            )
            for event in events:
                if event.get("status") == "cancelled":
                    continue
                event_id = event.get("id")
                if not event_id:
                    continue

                start_dt, _ = parse_google_datetime(event.get("start"), self.output_tz, as_end=False)
                end_dt, _ = parse_google_datetime(event.get("end"), self.output_tz, as_end=True)
                if start_dt is None or end_dt is None or end_dt > now_utc:
                    continue

                self.db.add_history_item(
                    telegram_user_id=user_id,
                    event_id=f"{calendar_id}:{event_id}",
                    summary=self._event_title(event),
                    start_time=start_dt.isoformat(),
                    end_time=end_dt.isoformat(),
                    link=event.get("hangoutLink") or event.get("htmlLink"),
                )

        self.db.prune_history(user_id, keep_last=10)
        self.db.set_last_history_sync(user_id, now_utc.isoformat())

    def run(self) -> None:
        self.app.run_polling(drop_pending_updates=False)
