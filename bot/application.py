from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Sequence
from contextvars import ContextVar
from datetime import date, datetime, time as day_time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Message,
    MessageEntity,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    BaseUpdateProcessor,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.request import HTTPXRequest

from bot import messages as texts
from bot.access import is_authorized_user
from bot.photo_queue import ReceiptQueue
from bot.receipt_workflow import ReceiptAnalyzer, ReceiptWorkflow, answer_callback
from bot.retry_service import ExpenseRetryService
from bot.daily import daily_ledger_job, local_now
from bot.user_locks import UserLocks
from bot.updates import (
    InstallOutcome,
    RunningVersion,
    UpdateStatusStore,
    UpdateTracking,
    describe_version,
    install_notice,
    pending_notices,
    progress_text,
    resolve_timezone,
    update_available,
)
from bot.summary import (
    format_ledger_summary,
    reference_date_for,
    scout_year_name,
    scout_year_start,
)
from bilancio.client import (
    BilancioClient,
    BilancioClientError,
    TransactionDirection,
)
from bilancio.playwright_client import ManualPortalLoginRequired
from config import Settings
from db.database import Database, StoredExpense
from db.ledger_snapshot import compact_ledgers
from db.gemini_quota import GeminiQuotaStore, day_window
from storage.archive import FileArchive
from storage.pending import MAX_PENDING_RECEIPT_BYTES, PendingReceiptStore

logger = logging.getLogger(__name__)

USER_HELP_TEXT = texts.MENU_HELP
ADMIN_HELP_TEXT = texts.MENU_HELP + texts.MENU_ADMIN_HELP

USER_COMMANDS = (
    BotCommand("start", texts.COMMAND_START),
    BotCommand("help", texts.COMMAND_HELP),
    BotCommand("ultime", texts.COMMAND_LATEST),
    BotCommand("riepilogo", texts.COMMAND_SUMMARY),
    BotCommand("annulla", texts.COMMAND_CANCEL),
    BotCommand("coda", texts.COMMAND_QUEUE),
    BotCommand("riprova", texts.COMMAND_RETRY),
    BotCommand("entrata", texts.COMMAND_INCOME),
)
ADMIN_COMMANDS = (
    *USER_COMMANDS,
    BotCommand("manual", texts.COMMAND_MANUAL),
    BotCommand("testbilancio", texts.COMMAND_HEALTH),
    BotCommand("aggiornaopzioni", texts.COMMAND_REFRESH),
    BotCommand("aggiorna", texts.COMMAND_UPDATE),
    BotCommand("pulisci", texts.COMMAND_CLEAN),
    BotCommand("apistatus", texts.COMMAND_API_STATUS),
)


_LOCK_WAIT_SECONDS = 1.5
_user_is_busy: ContextVar[bool] = ContextVar("user_is_busy", default=False)

# These never change the operation in progress, so they are answered immediately.
_UNLOCKED_ACTIONS = {
    "home", "help", "receipt", "admin", "version", "apistatus", "hide_keyboard", "more",
    "latest", "queue", "summary", "health", "options", "retry", "update",
}
_UNLOCKED_COMMANDS = {
    "/start", "/help", "/apistatus", "/ultime", "/coda", "/riepilogo", "/riprova",
    "/testbilancio", "/aggiornaopzioni", "/aggiorna",
}


def _user_to_lock(update: object) -> int | None:
    """Return the user whose operation this update can change, if any."""
    if not isinstance(update, Update) or update.effective_user is None:
        return None
    user_id = update.effective_user.id
    query = update.callback_query
    if query is not None:
        data = str(query.data)
        unlocked = data == "receipt:noop" or data.startswith(("summary:", "admin:update:")) or (
            data.startswith("menu:") and data.removeprefix("menu:") in _UNLOCKED_ACTIONS
        )
        return None if unlocked else user_id
    # Edited messages run commands too, so they need the same lock.
    message = update.effective_message
    if message is None or not message.text:
        # Files are only saved in the queue; other content is refused.
        return None
    if message.entities:
        entity = message.entities[0]
        if entity.type == MessageEntity.BOT_COMMAND and entity.offset == 0:
            command = message.text.split(maxsplit=1)[0].split("@", 1)[0].lower()
            return None if command in _UNLOCKED_COMMANDS else user_id
    elif MENU_LABELS.get(message.text.strip()) in _UNLOCKED_ACTIONS:
        return None
    return user_id


class ResponsiveUpdateProcessor(BaseUpdateProcessor):
    """Run updates concurrently, keeping only each user's own changes in sequence."""

    def __init__(self, locks: UserLocks | None = None) -> None:
        super().__init__(max_concurrent_updates=32)
        self._locks = locks or UserLocks()

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def do_process_update(
        self, update: object, coroutine: Awaitable[object]
    ) -> None:
        user_id = _user_to_lock(update)
        if user_id is None:
            await coroutine
            return
        lock = self._locks.get(user_id)
        try:
            await asyncio.wait_for(lock.acquire(), _LOCK_WAIT_SECONDS)
        except TimeoutError:
            # Without the lock, authorize_update only answers that the bot is busy.
            token = _user_is_busy.set(True)
            try:
                await coroutine
            finally:
                _user_is_busy.reset(token)
            return
        try:
            await coroutine
        finally:
            lock.release()


async def configure_bot_menu(application: Application) -> None:
    try:
        await application.bot.set_my_commands(USER_COMMANDS)
        await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except TelegramError as error:
        # The menu is only a convenience: the bot must start anyway.
        logger.warning("Could not configure the bot menu: %s", type(error).__name__)


async def recover_interrupted_work(application: Application) -> None:
    """Resume what a restart interrupted, without ever saving to the portal."""
    settings: Settings = application.bot_data["settings"]
    database: Database = application.bot_data["database"]
    workflow: ReceiptWorkflow = application.bot_data["receipt_workflow"]
    queue: ReceiptQueue = application.bot_data["receipt_queue"]
    interrupted = await asyncio.to_thread(
        database.list_users_in_state, "analyzing", "submitting"
    )
    for user_id, state in interrupted:
        if not is_authorized_user(user_id, settings.allowed_user_ids):
            continue
        try:
            if state == "submitting":
                await workflow.recover_submission(user_id, application.bot)
                continue
            await workflow.cancel_current(user_id)
            # A receipt still in the queue is simply read again.
            if await asyncio.to_thread(database.count_queued_album_photos, user_id) == 0:
                await application.bot.send_message(user_id, texts.RESTART_RECEIPT_LOST)
        except (TelegramError, sqlite3.Error, OSError, ValueError) as error:
            logger.error("Could not recover interrupted work: %s", type(error).__name__)
    for user_id in await asyncio.to_thread(database.list_users_with_queued_photos):
        if is_authorized_user(user_id, settings.allowed_user_ids):
            queue.kick(user_id, application.bot)


async def _on_startup(application: Application) -> None:
    await configure_bot_menu(application)
    await recover_interrupted_work(application)


async def _on_stop(application: Application) -> None:
    await application.bot_data["receipt_queue"].shutdown()
    client: BilancioClient | None = application.bot_data["bilancio_client"]
    if client is not None:
        await client.close()


def _ipv4_telegram_request() -> HTTPXRequest:
    transport = httpx.AsyncHTTPTransport(
        local_address="0.0.0.0",
        limits=httpx.Limits(max_connections=256),
    )
    return HTTPXRequest(httpx_kwargs={"transport": transport})


def create_application(
    settings: Settings,
    database: Database,
    *,
    analyzer: ReceiptAnalyzer | None = None,
    bilancio_client: BilancioClient | None = None,
) -> Application:
    user_locks = UserLocks()
    application = (
        Application.builder()
        .token(settings.bot_token)
        .request(_ipv4_telegram_request())
        .get_updates_request(_ipv4_telegram_request())
        .concurrent_updates(ResponsiveUpdateProcessor(user_locks))
        .post_init(_on_startup)
        .post_stop(_on_stop)
        .build()
    )
    workflow = ReceiptWorkflow(
        settings=settings,
        database=database,
        analyzer=analyzer,
        pending_store=PendingReceiptStore(Path(settings.data_path) / "pending"),
        archive=FileArchive(settings.storage_path),
        bilancio_client=bilancio_client,
    )
    application.bot_data["settings"] = settings
    application.bot_data["database"] = database
    application.bot_data["receipt_workflow"] = workflow
    application.bot_data["receipt_queue"] = ReceiptQueue(workflow, database, user_locks)
    application.bot_data["intake_locks"] = UserLocks()
    application.bot_data["bilancio_client"] = bilancio_client
    application.bot_data["retry_service"] = None
    application.bot_data["update_store"] = UpdateStatusStore(
        Path(settings.data_path) / "update"
    )
    application.bot_data["running_version"] = RunningVersion.from_env()
    if application.job_queue is None:
        raise RuntimeError("python-telegram-bot job queue is not available")
    if application.job_queue is not None:
        application.job_queue.run_daily(
            daily_ledger_job,
            time=day_time(hour=0, minute=0, tzinfo=ZoneInfo(settings.timezone)),
            name="portal-balances-daily",
        )
        application.job_queue.run_repeating(
            update_status_job,
            interval=60,
            first=20,
            name="nas-update-status",
        )
        application.job_queue.run_repeating(
            update_progress_job,
            interval=3,
            first=3,
            name="nas-update-progress",
        )
    if bilancio_client is not None:
        retry_service = ExpenseRetryService(
            settings=settings,
            database=database,
            bilancio_client=bilancio_client,
            archive=FileArchive(settings.storage_path),
            pending_store=PendingReceiptStore(Path(settings.data_path) / "pending"),
        )
        application.bot_data["retry_service"] = retry_service
        if application.job_queue is None:
            raise RuntimeError("python-telegram-bot job queue is not available")
        application.job_queue.run_repeating(
            retry_queue_job,
            interval=300,
            first=30,
            name="expense-retry-queue",
        )
        application.job_queue.run_once(
            preload_options_job,
            when=10,
            name="portal-options-preload",
        )
        application.job_queue.run_daily(
            preload_options_job,
            time=day_time(hour=2, minute=30, tzinfo=timezone.utc),
            name="portal-options-nightly-refresh",
            data={"refresh": True},
        )
    application.add_handler(TypeHandler(Update, authorize_update), group=-1)
    application.add_handler(TypeHandler(Update, offer_compact_menu), group=1)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^menu:"))
    application.add_handler(CommandHandler("annulla", cancel_command))
    application.add_handler(CommandHandler("ultime", latest_expenses_command))
    application.add_handler(CommandHandler("riepilogo", summary_command))
    application.add_handler(
        CallbackQueryHandler(summary_callback, pattern=r"^summary:")
    )
    application.add_handler(CommandHandler("coda", queue_command))
    application.add_handler(CommandHandler("riprova", retry_command))
    application.add_handler(CommandHandler("entrata", manual_income_command))
    application.add_handler(CommandHandler("manual", manual_expense_command))
    application.add_handler(CommandHandler("testbilancio", test_bilancio_command))
    application.add_handler(CommandHandler("aggiornaopzioni", refresh_options_command))
    application.add_handler(CommandHandler("aggiorna", update_command))
    application.add_handler(
        CallbackQueryHandler(update_callback, pattern=r"^admin:update:")
    )
    application.add_handler(CommandHandler("pulisci", clean_command))
    application.add_handler(CommandHandler("apistatus", api_status_command))
    application.add_handler(
        CallbackQueryHandler(clean_callback, pattern=r"^admin:clean:")
    )
    application.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.PDF,
            receive_receipt,
        )
    )
    application.add_handler(
        CallbackQueryHandler(receipt_callback, pattern=r"^receipt:")
    )
    application.add_handler(MessageHandler(filters.Text(list(MENU_LABELS)), menu_text))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, receipt_text)
    )
    application.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE
            & ~filters.TEXT
            & ~filters.PHOTO
            & ~filters.Document.PDF,
            unsupported_message,
        )
    )
    application.add_handler(
        TypeHandler(Update, kick_receipt_queue),
        group=2,
    )
    application.add_error_handler(telegram_error_handler)
    return application


async def authorize_update(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    user = update.effective_user
    user_id = user.id if user is not None else None
    if not is_authorized_user(user_id, settings.allowed_user_ids):
        logger.warning("Ignored unauthorized Telegram update")
        raise ApplicationHandlerStop
    if _user_is_busy.get():
        if update.callback_query is not None:
            await answer_callback(update.callback_query, texts.BUSY)
        elif update.message is not None:
            try:
                await update.message.reply_text(texts.BUSY_MESSAGE)
            except TelegramError as error:
                logger.warning("Could not send busy notice: %s", type(error).__name__)
        raise ApplicationHandlerStop


async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if update.message is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    await _send_home(update.message, update, context)
    if _is_admin(update, settings):
        try:
            await context.bot.set_my_commands(
                ADMIN_COMMANDS,
                scope=BotCommandScopeChat(chat_id=settings.admin_user_id),
            )
        except TelegramError as error:
            logger.warning("Could not set admin commands: %s", type(error).__name__)


async def _send_home(
    message: Message, update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    await message.reply_text(
        _home_text(await _test_mode(context, settings), admin=_is_admin(update, settings)),
        reply_markup=_menu_keyboard(),
    )
    await _record_menu_version(update, context)


async def _test_mode(context: ContextTypes.DEFAULT_TYPE, settings: Settings) -> bool:
    database: Database = context.application.bot_data["database"]
    return await asyncio.to_thread(database.get_test_mode, default=settings.dry_run)


def _home_text(test_mode: bool, *, admin: bool = False) -> str:
    return texts.HOME_TEXT + (f"\n\n{texts.MODE_TRIAL}" if test_mode and admin else "")


def _navigation_rows(*, admin: bool = False) -> list[list[InlineKeyboardButton]]:
    if admin:
        return [[InlineKeyboardButton(texts.BACK_BUTTON, callback_data="menu:admin")]]
    return []


def _navigation_keyboard(*, admin: bool = False) -> InlineKeyboardMarkup | None:
    rows = _navigation_rows(admin=admin)
    return InlineKeyboardMarkup(rows) if rows else None


# Increase it whenever the reply keyboard changes, so that every user receives the new one.
_MENU_VERSION = 1


def _menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [texts.MENU_RECEIPT_BUTTON, texts.MENU_INCOME_BUTTON],
            [texts.MENU_SUMMARY_BUTTON, texts.MENU_MORE_BUTTON],
        ],
        resize_keyboard=True,
        is_persistent=False,
        input_field_placeholder=texts.MENU_PLACEHOLDER,
    )


def _more_keyboard(admin: bool, *, pending: bool = False) -> InlineKeyboardMarkup:
    def button(text: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text, callback_data=f"menu:{action}")

    rows = [
        [button(texts.MENU_LATEST_BUTTON, "latest")],
        [button(texts.MENU_QUEUE_BUTTON, "queue")],
        [button(texts.MENU_HELP_BUTTON, "help"), button(texts.MENU_HIDE_BUTTON, "hide_keyboard")],
    ]
    if admin:
        rows.append([button(texts.MENU_ADMIN_BUTTON, "admin")])
    if pending:
        rows.append([button(texts.MENU_CANCEL_BUTTON, "cancel")])
    return InlineKeyboardMarkup(rows)


async def _record_menu_version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None:
        return
    database: Database = context.application.bot_data["database"]
    try:
        await asyncio.to_thread(database.set_menu_version, user.id, _MENU_VERSION)
    except sqlite3.Error as error:
        logger.warning("Could not store menu version: %s", type(error).__name__)


async def offer_compact_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Replace once the larger keyboard that older versions left in the user's chat."""
    user = update.effective_user
    message = getattr(update, "effective_message", None) or update.message
    if user is None or message is None:
        return
    checked: set[int] = context.application.bot_data.setdefault("menu_checked", set())
    if user.id in checked:
        return
    checked.add(user.id)
    database: Database = context.application.bot_data["database"]
    try:
        if await asyncio.to_thread(database.get_menu_version, user.id) >= _MENU_VERSION:
            return
        await message.reply_text(texts.MENU_COMPACT_NOTICE, reply_markup=_menu_keyboard())
    except (sqlite3.Error, TelegramError) as error:
        checked.discard(user.id)
        logger.warning("Could not offer the compact menu: %s", type(error).__name__)
        return
    await _record_menu_version(update, context)


# Labels of older keyboards stay here: they may still be visible in some chats.
MENU_LABELS = {
    texts.MENU_RECEIPT_BUTTON: "receipt",
    texts.MENU_INCOME_BUTTON: "income",
    texts.MENU_SUMMARY_BUTTON: "summary",
    texts.MENU_LATEST_BUTTON: "latest",
    texts.MENU_QUEUE_BUTTON: "queue",
    texts.MENU_HELP_BUTTON: "help",
    texts.MENU_CANCEL_BUTTON: "cancel",
    texts.MENU_ADMIN_BUTTON: "admin",
    texts.HOME_BUTTON: "home",
    texts.MENU_MANUAL_BUTTON: "manual",
    texts.MENU_TEST_ON_BUTTON: "test_on",
    texts.MENU_TEST_OFF_BUTTON: "test_off",
    texts.MENU_HEALTH_BUTTON: "health",
    texts.MENU_OPTIONS_BUTTON: "options",
    texts.MENU_VERSION_BUTTON: "version",
    texts.MENU_UPDATE_BUTTON: "update",
    texts.MENU_CLEAN_BUTTON: "clean",
    texts.MENU_API_STATUS_BUTTON: "apistatus",
    texts.MENU_HIDE_BUTTON: "hide_keyboard",
    texts.MENU_MORE_BUTTON: "more",
}
_ADMIN_ACTIONS = {
    "admin", "manual", "health", "options", "version", "update", "clean", "test_on", "test_off", "apistatus",
}


def _admin_keyboard(test_mode: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [(texts.MENU_MANUAL_BUTTON, "manual"), (texts.MENU_API_STATUS_BUTTON, "apistatus")],
        [(texts.MENU_TEST_OFF_BUTTON, "test_off") if test_mode else (texts.MENU_TEST_ON_BUTTON, "test_on")],
        [(texts.MENU_VERSION_BUTTON, "version")],
        [(texts.MENU_HEALTH_BUTTON, "health")],
        [(texts.MENU_OPTIONS_BUTTON, "options")],
        [(texts.MENU_CLEAN_BUTTON, "clean"), (texts.BACK_BUTTON, "more")],
    ]
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(text, callback_data=f"menu:{action}") for text, action in row]
        for row in rows
    ])


async def _edit_menu_screen(
    query: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup | None
) -> None:
    if (
        getattr(query.message, "text", None) == text
        and getattr(query.message, "reply_markup", None) == keyboard
    ):
        return
    try:
        await query.edit_message_text(text, reply_markup=keyboard)
    except BadRequest as error:
        if "not modified" not in str(error).lower():
            raise


def _with_back(keyboard: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup:
    rows = list(keyboard.inline_keyboard) if keyboard is not None else []
    if not any(button.callback_data in {"menu:more", "menu:admin"} for row in rows for button in row):
        rows.append((InlineKeyboardButton(texts.BACK_BUTTON, callback_data="menu:more"),))
    return InlineKeyboardMarkup(rows)


async def _show_command_screen(
    update: Update, text: str, keyboard: InlineKeyboardMarkup | None, *, back: bool = True
) -> None:
    query = getattr(update, "callback_query", None)
    if query is not None:
        await _edit_menu_screen(query, text, _with_back(keyboard) if back else keyboard)
        return
    if update.message is not None:
        await update.message.reply_text(text, reply_markup=keyboard)


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    admin = _is_admin(update, settings)
    action = str(query.data).removeprefix("menu:")
    if action in _ADMIN_ACTIONS and not admin:
        await answer_callback(query, texts.ADMIN_ONLY)
        return
    await answer_callback(query)
    await _run_menu_action(update, context, action, admin)


async def menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or message.text is None:
        return
    action = MENU_LABELS.get(message.text.strip())
    if action is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    admin = _is_admin(update, settings)
    if action in _ADMIN_ACTIONS and not admin:
        await message.reply_text(texts.ADMIN_ONLY)
        return
    await _run_menu_action(update, context, action, admin)


async def _run_menu_action(
    update: Update, context: ContextTypes.DEFAULT_TYPE, action: str, admin: bool
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if action == "hide_keyboard":
        message = getattr(update, "effective_message", None) or update.message
        if message is not None:
            await message.reply_text(
                texts.MENU_HIDDEN,
                reply_markup=ReplyKeyboardRemove(),
            )
            await _record_menu_version(update, context)
    elif action == "home":
        # Old inline menus point here: answer with a new message that restores the keyboard.
        message = getattr(update, "effective_message", None) or update.message
        if message is not None:
            await _send_home(message, update, context)
    elif action == "more":
        user = update.effective_user
        database: Database = context.application.bot_data["database"]
        pending = user is not None and await asyncio.to_thread(
            database.get_conversation_state, user.id
        ) is not None
        await _show_command_screen(
            update, texts.MENU_MORE, _more_keyboard(admin, pending=pending), back=False
        )
    elif action == "help":
        await _show_command_screen(
            update, ADMIN_HELP_TEXT if admin else USER_HELP_TEXT, None
        )
    elif action == "receipt":
        await _show_command_screen(update, texts.MENU_RECEIPT, None)
    elif action == "admin":
        test_mode = await _test_mode(context, settings)
        await _show_command_screen(
            update,
            texts.MENU_ADMIN + (f"\n\n{texts.MODE_TRIAL}" if test_mode else ""),
            _admin_keyboard(test_mode),
        )
    elif action in {"test_on", "test_off"}:
        database = context.application.bot_data["database"]
        enabled = action == "test_on"
        try:
            await asyncio.to_thread(database.set_test_mode, enabled)
        except sqlite3.Error as error:
            logger.error("Could not change test mode: %s", type(error).__name__)
            await _show_command_screen(
                update, texts.MODE_CHANGE_FAILED, _navigation_keyboard(admin=True)
            )
            return
        logger.info("Test mode changed: enabled=%s", enabled)
        await _show_command_screen(
            update,
            texts.MODE_CHANGED.format(mode=texts.MODE_TRIAL) if enabled else texts.TEST_DISABLED,
            _admin_keyboard(enabled),
        )
    elif action == "version":
        status = await asyncio.to_thread(_version_status, context, settings)
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(texts.MENU_UPDATE_BUTTON, callback_data="menu:update")],
            *_navigation_rows(admin=True),
        ])
        await _show_command_screen(
            update,
            status.replace("/aggiorna", "premi «Installa aggiornamento»"),
            keyboard,
        )
    else:
        handlers = {
            "manual": manual_expense_command, "income": manual_income_command,
            "latest": latest_expenses_command, "summary": summary_command,
            "queue": queue_command, "retry": retry_command,
            "cancel": cancel_command, "health": test_bilancio_command,
            "options": refresh_options_command, "update": update_command,
            "clean": clean_command,
            "apistatus": api_status_command, "drop_photos": drop_photos_command,
        }
        handler = handlers.get(action)
        if handler is None:
            await _show_command_screen(update, texts.MENU_UNKNOWN, None)
            return
        await handler(update, context)


def _is_admin(update: Update, settings: Settings) -> bool:
    user = update.effective_user
    return user is not None and user.id == settings.admin_user_id


def _api_status(settings: Settings) -> list[str]:
    if not settings.gemini_api_key:
        return [texts.API_STATUS_NOT_CONFIGURED]
    if not settings.gemini_models:
        return [texts.API_STATUS_LEGACY.format(model=settings.gemini_model)]
    now = datetime.now(timezone.utc).timestamp()
    zone = ZoneInfo(settings.timezone)

    def clock(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp, zone).strftime("%d/%m/%Y %H:%M:%S %Z")

    store = GeminiQuotaStore(Path(settings.data_path) / "gemini.sqlite3")
    statuses = store.status(
        settings.gemini_models, settings.gemini_rpm_limits, settings.gemini_rpd_limits, now
    )
    chunks = [texts.API_STATUS_HEADER.format(
        checked=clock(now), reset=clock(day_window(now)[1]),
        warning=settings.gemini_quota_warn_percent,
    )]
    for status in statuses:
        block = texts.API_STATUS_MODEL.format(
            model=status.model, minute=status.minute_requests, rpm=status.rpm_limit,
            daily=status.daily_requests, rpd=status.rpd_limit,
            minute_percent=status.minute_requests * 100 / status.rpm_limit,
            daily_percent=status.daily_requests * 100 / status.rpd_limit,
        )
        if status.local_retry_at is not None:
            block += "\n" + texts.API_STATUS_LOCAL_BLOCK.format(retry=clock(status.local_retry_at))
        if status.remote_until_at is not None:
            template = texts.API_STATUS_REMOTE_BLOCK if status.remote_retry_known else texts.API_STATUS_REMOTE_UNKNOWN
            block += "\n" + template.format(retry=clock(status.remote_until_at))
        if status.local_retry_at is None and status.remote_until_at is None:
            block += "\n" + texts.API_STATUS_AVAILABLE
        if len(chunks[-1]) + len(block) + 2 > 3800:
            chunks.append(block)
        else:
            chunks[-1] += "\n\n" + block
    return chunks


async def api_status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    user = update.effective_user
    if user is None or not is_authorized_user(user.id, settings.allowed_user_ids):
        return
    message = getattr(update, "effective_message", None) or update.message
    if message is None:
        return
    if not _is_admin(update, settings):
        await message.reply_text(texts.ADMIN_ONLY)
        return
    try:
        chunks = await asyncio.to_thread(_api_status, settings)
    except sqlite3.Error as error:
        logger.error("Could not read Gemini quota status: %s", type(error).__name__)
        chunks = [texts.API_STATUS_FAILED]
    for chunk in chunks:
        await message.reply_text(chunk, reply_markup=_navigation_keyboard(admin=True))


def _update_store(context: ContextTypes.DEFAULT_TYPE, settings: Settings) -> UpdateStatusStore:
    store = context.application.bot_data.get("update_store")
    if isinstance(store, UpdateStatusStore):
        return store
    return UpdateStatusStore(Path(settings.data_path) / "update")


def _running_version(context: ContextTypes.DEFAULT_TYPE) -> RunningVersion:
    running = context.application.bot_data.get("running_version")
    return running if isinstance(running, RunningVersion) else RunningVersion.from_env()


def _version_status(context: ContextTypes.DEFAULT_TYPE, settings: Settings) -> str:
    store = _update_store(context, settings)
    return describe_version(
        _running_version(context),
        store.read_check(),
        store.read_install(),
        request_pending=store.has_request(),
        zone=resolve_timezone(settings.timezone),
    )


async def update_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    if not _is_admin(update, settings):
        await message.reply_text(texts.ADMIN_ONLY)
        return
    store = _update_store(context, settings)
    if await asyncio.to_thread(store.read_check) is None:
        await message.reply_text(texts.UPDATE_NOT_CONFIGURED, reply_markup=_navigation_keyboard(admin=True))
        return
    if await asyncio.to_thread(store.has_request):
        await message.reply_text(texts.UPDATE_ALREADY_REQUESTED, reply_markup=_navigation_keyboard(admin=True))
        return
    status = await asyncio.to_thread(_version_status, context, settings)
    await message.reply_text(
        texts.UPDATE_PROMPT.format(status=status),
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(texts.UPDATE_YES, callback_data="admin:update:yes")],
                [InlineKeyboardButton(texts.UPDATE_NO, callback_data="admin:update:no")],
                *_navigation_rows(admin=True),
            ]
        ),
    )


async def update_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    if query is None:
        return
    await answer_callback(query)
    settings: Settings = context.application.bot_data["settings"]
    if not _is_admin(update, settings):
        return
    if query.data != "admin:update:yes":
        await query.edit_message_text(texts.UPDATE_CANCELLED, reply_markup=_navigation_keyboard(admin=True))
        return
    store = _update_store(context, settings)
    message = getattr(query, "message", None)
    chat_id = getattr(message, "chat_id", None)
    message_id = getattr(message, "message_id", None)
    now = datetime.now(timezone.utc)
    try:
        # Track the message before the request exists, so the NAS always sees it.
        if isinstance(chat_id, int) and isinstance(message_id, int):
            await asyncio.to_thread(
                store.write_tracking,
                UpdateTracking(chat_id=chat_id, message_id=message_id, requested_at=now, shown=""),
            )
        await asyncio.to_thread(store.request_install, now)
    except OSError as error:
        logger.error("Could not record update request: %s", type(error).__name__)
        await asyncio.to_thread(_clear_tracking_quietly, store)
        await query.edit_message_text(texts.UPDATE_REQUEST_FAILED, reply_markup=_navigation_keyboard(admin=True))
        return
    logger.info("Update installation requested by the administrator")
    await query.edit_message_text(texts.UPDATE_REQUESTED, reply_markup=_navigation_keyboard(admin=True))


def _clear_tracking_quietly(store: UpdateStatusStore) -> None:
    try:
        store.clear_tracking()
    except OSError as error:
        logger.error("Could not clear update tracking: %s", type(error).__name__)


async def _edit_tracked_message(
    context: ContextTypes.DEFAULT_TYPE,
    tracking: UpdateTracking,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool | None:
    """Return True if edited, False if the message cannot be edited, None to retry."""
    try:
        await context.bot.edit_message_text(
            chat_id=tracking.chat_id,
            message_id=tracking.message_id,
            text=text,
            reply_markup=reply_markup,
        )
    except BadRequest as error:
        if "not modified" in str(error).lower():
            return True
        logger.info("Update progress message can no longer be edited")
        return False
    except TelegramError:
        logger.warning("Could not edit update progress message, retrying later")
        return None
    return True


async def _finish_tracked_update(
    context: ContextTypes.DEFAULT_TYPE,
    store: UpdateStatusStore,
    tracking: UpdateTracking,
    install: InstallOutcome,
) -> None:
    text = install_notice(install)
    keyboard = _navigation_keyboard(admin=True)
    edited = await _edit_tracked_message(context, tracking, text, keyboard)
    if edited is None:
        return
    if not edited:
        try:
            await context.bot.send_message(chat_id=tracking.chat_id, text=text, reply_markup=keyboard)
        except TelegramError:
            logger.error("Could not send update outcome")
            return
    try:
        notified = await asyncio.to_thread(store.read_notified)
        marker = {**notified, "install_finished_at": install.finished_at_raw}
        if install.revision:
            # The admin already knows this version: do not announce it again.
            marker["available_revision"] = install.revision
        await asyncio.to_thread(store.write_notified, marker)
        await asyncio.to_thread(store.clear_tracking)
    except OSError as error:
        logger.error("Could not store update outcome marker: %s", type(error).__name__)


async def update_progress_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Follow a requested installation by editing the admin's request message."""
    settings: Settings = context.application.bot_data["settings"]
    store = _update_store(context, settings)
    tracking = await asyncio.to_thread(store.read_tracking)
    if tracking is None:
        return
    install = await asyncio.to_thread(store.read_install)
    if install is not None and install.finished_at >= tracking.requested_at:
        await _finish_tracked_update(context, store, tracking, install)
        return
    progress = await asyncio.to_thread(store.read_progress)
    if (
        progress is None
        or progress.updated_at < tracking.requested_at
        or progress.updated_at_raw == tracking.shown
    ):
        return
    if await _edit_tracked_message(context, tracking, progress_text(progress)) is None:
        return
    logger.info("Update progress shown to the administrator: %s", progress.stage)
    try:
        await asyncio.to_thread(
            store.write_tracking,
            UpdateTracking(
                chat_id=tracking.chat_id,
                message_id=tracking.message_id,
                requested_at=tracking.requested_at,
                shown=progress.updated_at_raw,
            ),
        )
        await asyncio.to_thread(store.acknowledge_progress, progress)
    except OSError as error:
        logger.error("Could not store update progress marker: %s", type(error).__name__)


async def update_status_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    store = _update_store(context, settings)
    if await asyncio.to_thread(store.read_tracking) is not None:
        # update_progress_job reports the outcome in the request message.
        return
    notices, marker = await asyncio.to_thread(
        pending_notices, store, _running_version(context)
    )
    if not notices:
        return
    check = await asyncio.to_thread(store.read_check)
    keyboard = (
        InlineKeyboardMarkup([
            [InlineKeyboardButton(texts.MENU_UPDATE_BUTTON, callback_data="menu:update")],
            [InlineKeyboardButton(texts.MENU_VERSION_BUTTON, callback_data="menu:version")],
        ])
        if update_available(_running_version(context), check)
        else None
    )
    try:
        await context.bot.send_message(
            chat_id=settings.admin_user_id,
            text="\n\n".join(notices),
            reply_markup=keyboard,
        )
    except TelegramError:
        logger.error("Could not send update status notification")
        return
    try:
        await asyncio.to_thread(store.write_notified, marker)
    except OSError as error:
        logger.error("Could not store update notification marker: %s", type(error).__name__)


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    if update.message is None:
        return
    settings: Settings | None = context.application.bot_data.get("settings")
    is_admin = settings is not None and _is_admin(update, settings)
    await update.message.reply_text(
        ADMIN_HELP_TEXT if is_admin else USER_HELP_TEXT,
        reply_markup=_navigation_keyboard(),
    )


async def cancel_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None or update.effective_user is None:
        return
    workflow: ReceiptWorkflow = context.application.bot_data["receipt_workflow"]
    was_cancelled = await workflow.cancel_current(update.effective_user.id)
    if was_cancelled:
        await message.reply_text(texts.CANCELLED)
    else:
        await message.reply_text(texts.NOTHING_TO_CANCEL)


async def receive_receipt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Save the file reference at once; ReceiptQueue reads the receipts in order."""
    message = update.message
    user = update.effective_user
    if message is None or user is None:
        return
    size = message.photo[-1].file_size if message.photo else getattr(message.document, "file_size", None)
    if size is not None and size > MAX_PENDING_RECEIPT_BYTES:
        await message.reply_text(texts.FILE_TOO_LARGE)
        return
    database: Database = context.application.bot_data["database"]
    update_data = update.to_dict()
    message_data = update_data.get("message")
    if isinstance(message_data, dict):
        message_data.pop("caption", None)
        message_data.pop("caption_entities", None)
    intake_locks: UserLocks = context.application.bot_data["intake_locks"]
    # Updates run concurrently: this lock keeps the files in the order they were sent.
    async with intake_locks.get(user.id):
        first_in_group = await asyncio.to_thread(
            database.enqueue_album_photo,
            user.id,
            message.media_group_id or f"single:{message.message_id}",
            update_data,
        )
        queued = await asyncio.to_thread(database.count_queued_album_photos, user.id)
        state = await asyncio.to_thread(database.get_conversation_state, user.id)
    if message.media_group_id is not None:
        notice = texts.RECEIPT_ALBUM_QUEUED if first_in_group else None
    else:
        # The receipt being read is still in the queue, but it is not waiting.
        waiting = queued - (1 if state is None or state[0] == "analyzing" else 0)
        notice = texts.RECEIPT_QUEUED.format(count=waiting) if waiting > 0 else None
    if notice is None:
        return
    try:
        await message.reply_text(notice)
    except TelegramError as error:
        logger.warning("Could not acknowledge queued receipt: %s", type(error).__name__)


async def kick_receipt_queue(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    user = update.effective_user
    if user is not None:
        context.application.bot_data["receipt_queue"].kick(user.id, context.bot)


async def drop_photos_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    user = update.effective_user
    if user is None:
        return
    database: Database = context.application.bot_data["database"]
    queue: ReceiptQueue = context.application.bot_data["receipt_queue"]
    removed = await asyncio.to_thread(
        database.clear_queued_album_photos, user.id, keep_first=queue.is_reading(user.id)
    )
    queue.discard_prepared(user.id)
    await _show_command_screen(update, texts.PHOTOS_CLEARED.format(count=removed), None)


async def receipt_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    workflow: ReceiptWorkflow = context.application.bot_data["receipt_workflow"]
    await workflow.handle_text(update, context)


async def unsupported_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.message
    if message is None:
        return
    try:
        await message.delete()
    except TelegramError as error:
        logger.info("Could not delete unsupported message: %s", type(error).__name__)
    await context.bot.send_message(
        chat_id=message.chat_id,
        text=texts.UNSUPPORTED_MESSAGE,
        reply_markup=_navigation_keyboard(),
    )


async def receipt_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    workflow: ReceiptWorkflow = context.application.bot_data["receipt_workflow"]
    await workflow.handle_callback(update, context)


async def latest_expenses_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None or update.effective_user is None:
        return
    database: Database = context.application.bot_data["database"]
    expenses = [
        expense
        for expense in await asyncio.to_thread(
            database.list_recent_expenses,
            update.effective_user.id,
            30,
        )
        if expense.status in _STATUS_LABELS
    ][:10]
    if not expenses:
        await _show_command_screen(update, texts.LATEST_EMPTY, _navigation_keyboard())
        return
    await _show_command_screen(update, _format_recent_expenses(expenses), _navigation_keyboard())


async def queue_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None or update.effective_user is None:
        return
    database: Database = context.application.bot_data["database"]
    expenses = await asyncio.to_thread(
        database.list_retryable_expenses,
        update.effective_user.id,
    )
    queue: ReceiptQueue = context.application.bot_data["receipt_queue"]
    user_id = update.effective_user.id
    waiting = await asyncio.to_thread(database.count_queued_album_photos, user_id)
    waiting -= 1 if waiting and queue.is_reading(user_id) else 0
    sections: list[str] = []
    rows: list[list[InlineKeyboardButton]] = []
    if waiting:
        sections.append(texts.PHOTOS_WAITING.format(count=waiting))
        rows.append([InlineKeyboardButton(
            texts.CLEAR_PHOTOS_BUTTON, callback_data="menu:drop_photos"
        )])
    if expenses:
        lines = [texts.QUEUE_HEADER]
        for expense in expenses:
            lines.append(texts.expense_row(expense.payload, expense.status, queued=True))
        lines.extend(("", texts.QUEUE_FOOTER))
        sections.append("\n".join(lines))
        rows.append([InlineKeyboardButton(texts.MENU_RETRY, callback_data="menu:retry")])
    await _show_command_screen(
        update,
        "\n\n".join(sections) or texts.QUEUE_EMPTY,
        InlineKeyboardMarkup(rows) if rows else None,
    )


async def retry_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None or update.effective_user is None:
        return
    service: ExpenseRetryService | None = context.application.bot_data["retry_service"]
    if service is None:
        await message.reply_text(
            texts.PORTAL_UNAVAILABLE, reply_markup=_navigation_keyboard()
        )
        return
    database: Database = context.application.bot_data["database"]
    requested = await asyncio.to_thread(
        database.request_retry_for_user,
        update.effective_user.id,
    )
    if requested == 0:
        await message.reply_text(texts.NOTHING_TO_RETRY, reply_markup=_navigation_keyboard())
        return
    await message.reply_text(texts.RETRY_PROGRESS)
    summary = await service.process_due(
        context.bot,
        telegram_user_id=update.effective_user.id,
    )
    await message.reply_text(
        texts.RETRY_DONE_WITH_TRIALS.format(
            saved=summary.succeeded - summary.trials, trials=summary.trials,
            pending=summary.pending, failed=summary.failed,
        ) if summary.trials else texts.RETRY_DONE.format(
            saved=summary.succeeded, pending=summary.pending, failed=summary.failed,
        ),
        reply_markup=_navigation_keyboard(),
    )


async def manual_expense_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    workflow: ReceiptWorkflow = context.application.bot_data["receipt_workflow"]
    await workflow.start_manual_expense(
        update, context, collect_data=True, direction=None
    )


async def manual_income_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    workflow: ReceiptWorkflow = context.application.bot_data["receipt_workflow"]
    await workflow.start_manual_expense(update, context, collect_data=True)


async def refresh_options_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None or update.effective_user is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    if update.effective_user.id != settings.admin_user_id:
        await message.reply_text(texts.ADMIN_ONLY)
        return
    client: BilancioClient | None = context.application.bot_data["bilancio_client"]
    if client is None:
        await message.reply_text(texts.PORTAL_UNAVAILABLE, reply_markup=_navigation_keyboard(admin=True))
        return
    await client.clear_options_cache()
    job_queue = getattr(context.application, "job_queue", None)
    if job_queue is not None:
        job_queue.run_once(
            preload_options_job,
            when=1,
            name="portal-options-manual-preload",
            data={"notify_chat_id": update.effective_user.id},
        )
    await message.reply_text(
        texts.REFRESH_PROGRESS, reply_markup=_navigation_keyboard(admin=True)
    )


_SUMMARY_RUNNING_KEY = "ledger_summary_running"
_SUMMARY_FAILED_TEXT = (
    texts.SUMMARY_FAILED
)


def _summary_progress_text(start_year: int) -> str:
    return texts.SUMMARY_PROGRESS


def _summary_keyboard(start_year: int, today: date) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            texts.PREVIOUS_YEAR.format(year=scout_year_name(start_year - 1)),
            callback_data=f"summary:{start_year - 1}",
        )
    ]
    if start_year < scout_year_start(today):
        buttons.append(
            InlineKeyboardButton(
                texts.NEXT_YEAR.format(year=scout_year_name(start_year + 1)),
                callback_data=f"summary:{start_year + 1}",
            )
        )
    return InlineKeyboardMarkup(
        [
            buttons,
            [InlineKeyboardButton(texts.REFRESH_BUTTON, callback_data=f"summary:{start_year}")],
            [InlineKeyboardButton(texts.DETAILS_BUTTON, callback_data=f"summary:details:{start_year}")],
            *_navigation_rows(),
        ]
    )


def _schedule_summary(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    message_id: int,
    start_year: int,
    details: bool = False,
) -> None:
    context.application.bot_data[_SUMMARY_RUNNING_KEY] = True
    context.application.job_queue.run_once(
        ledger_summary_job,
        when=0,
        name="ledger-summary",
        data={
            "chat_id": chat_id, "message_id": message_id, "start_year": start_year,
            **({"details": True} if details else {}),
        },
    )


async def summary_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None:
        return
    if context.application.bot_data.get(_SUMMARY_RUNNING_KEY):
        await message.reply_text(texts.SUMMARY_BUSY, reply_markup=_navigation_keyboard())
        return
    settings: Settings = context.application.bot_data["settings"]
    start_year = scout_year_start(local_now(settings.timezone).date())
    # Set before waiting for Telegram: a second tap must not start another read.
    context.application.bot_data[_SUMMARY_RUNNING_KEY] = True
    try:
        progress = await message.reply_text(
            _summary_progress_text(start_year), reply_markup=_navigation_keyboard()
        )
    except BaseException:
        context.application.bot_data[_SUMMARY_RUNNING_KEY] = False
        raise
    _schedule_summary(
        context,
        chat_id=progress.chat_id,
        message_id=progress.message_id,
        start_year=start_year,
    )


async def summary_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    if query is None or query.message is None:
        return
    settings = context.application.bot_data.get("settings")
    current_start = scout_year_start(local_now(settings.timezone if settings else "Europe/Rome").date())
    try:
        parts = str(query.data).split(":")
        details = len(parts) == 3 and parts[1] == "details"
        if not (len(parts) == 2 or details):
            raise ValueError("Invalid summary callback")
        start_year = int(parts[-1])
    except (IndexError, ValueError):
        await answer_callback(query)
        return
    if not current_start - 20 <= start_year <= current_start:
        await answer_callback(query)
        return
    if context.application.bot_data.get(_SUMMARY_RUNNING_KEY):
        await answer_callback(query, texts.SUMMARY_BUSY)
        return
    context.application.bot_data[_SUMMARY_RUNNING_KEY] = True
    await answer_callback(query)
    try:
        await query.edit_message_text(_summary_progress_text(start_year))
    except BaseException:
        context.application.bot_data[_SUMMARY_RUNNING_KEY] = False
        raise
    _schedule_summary(
        context,
        chat_id=query.message.chat_id,
        message_id=query.message.message_id,
        start_year=start_year,
        details=details,
    )


async def ledger_summary_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data
    chat_id: int = data["chat_id"]
    message_id: int = data["message_id"]
    start_year: int = data["start_year"]
    settings = context.application.bot_data.get("settings")
    zone_name = settings.timezone if settings else "Europe/Rome"
    today = local_now(zone_name).date()
    database: Database = context.application.bot_data["database"]
    keyboard = _summary_keyboard(start_year, today)
    try:
        client: BilancioClient | None = context.application.bot_data.get("bilancio_client")
        try:
            if client is None:
                raise BilancioClientError("Portal client unavailable")
            ledgers = await client.read_ledgers(
                transaction_date=reference_date_for(start_year, today),
                include_entries=data.get("details", False),
            )
            compact = compact_ledgers(ledgers)
        except (BilancioClientError, ValueError, TypeError, OSError) as error:
            logger.warning("Ledger summary failed: %s", type(error).__name__)
            messages = [_SUMMARY_FAILED_TEXT]
            try:
                snapshot = await asyncio.to_thread(database.get_ledger_snapshot, start_year)
            except (sqlite3.Error, ValueError, KeyError, TypeError) as cache_error:
                logger.warning("Ledger snapshot unavailable: %s", type(cache_error).__name__)
                snapshot = None
            if snapshot is not None:
                read_at = snapshot.read_at.astimezone(ZoneInfo(zone_name))
                messages[0] += "\n\n" + texts.SUMMARY_CACHED.format(
                    day=read_at, clock=read_at, zone=zone_name,
                )
                messages.extend(format_ledger_summary(
                    snapshot.ledgers, start_year,
                    include_totals=bool(settings and chat_id == settings.admin_user_id),
                ))
        else:
            messages = format_ledger_summary(
                ledgers, start_year, details=data.get("details", False),
                include_totals=bool(settings and chat_id == settings.admin_user_id),
            )
            try:
                await asyncio.to_thread(
                    database.save_ledger_snapshot, start_year, local_now(zone_name), compact,
                )
            except (sqlite3.Error, OSError, ValueError) as error:
                logger.warning("Could not save ledger snapshot: %s", type(error).__name__)
                messages.append(texts.SUMMARY_CACHE_SAVE_FAILED)
        for index, text in enumerate(messages):
            markup = keyboard if index == len(messages) - 1 else None
            if index == 0:
                await context.bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=markup,
                )
            else:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=markup,
                )
    except TelegramError:
        logger.error("Could not send ledger summary")
    finally:
        context.application.bot_data[_SUMMARY_RUNNING_KEY] = False

async def test_bilancio_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None or update.effective_user is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    if update.effective_user.id != settings.admin_user_id:
        await message.reply_text(texts.ADMIN_ONLY)
        return
    client: BilancioClient | None = context.application.bot_data["bilancio_client"]
    if client is None:
        await message.reply_text(
            texts.PORTAL_UNAVAILABLE, reply_markup=_navigation_keyboard(admin=True)
        )
        return
    await message.reply_text(texts.HEALTH_PROGRESS)
    try:
        await client.health_check()
    except ManualPortalLoginRequired as error:
        logger.error("AGESCI manual login is required")
        debug_path = Path(settings.data_path) / "debug"
        await message.reply_text(
            texts.HEALTH_MANUAL.format(
                folder=debug_path,
                diagnostic_file=f" ({Path(error.diagnostic_path).name})" if error.diagnostic_path else "",
            ),
            reply_markup=_navigation_keyboard(admin=True),
        )
        return
    except BilancioClientError as error:
        logger.error("AGESCI health check failed: %s", type(error).__name__)
        debug_path = Path(settings.data_path) / "debug"
        await message.reply_text(
            texts.with_portal_reason(texts.HEALTH_FAILED.format(folder=debug_path), error),
            reply_markup=_navigation_keyboard(admin=True),
        )
        return
    await message.reply_text(
        texts.HEALTH_OK, reply_markup=_navigation_keyboard(admin=True)
    )


async def retry_queue_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    service: ExpenseRetryService | None = context.application.bot_data["retry_service"]
    if service is not None:
        await service.process_due(context.bot)


async def preload_options_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    client: BilancioClient | None = context.application.bot_data["bilancio_client"]
    if client is None:
        return
    job = getattr(context, "job", None)
    data = getattr(job, "data", None)
    if isinstance(data, dict) and data.get("refresh") is True:
        await client.clear_options_cache()
    summary = await preload_portal_options(client)
    chat_id = data.get("notify_chat_id") if isinstance(data, dict) else None
    if isinstance(chat_id, int):
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=_format_preload_summary(summary),
            )
        except TelegramError:
            logger.error("Could not send options refresh summary")


async def preload_portal_options(
    client: BilancioClient,
) -> list[tuple[str, TransactionDirection, int | None]] | None:
    """Read accounts and Voci Scout types so Telegram menus open from cache."""
    try:
        accounts = await client.list_accounts()
    except BilancioClientError as error:
        logger.warning("Portal options preload failed: %s", type(error).__name__)
        return None
    summary: list[tuple[str, TransactionDirection, int | None]] = []
    for account in accounts:
        for direction in TransactionDirection:
            try:
                types = await client.list_transaction_types(account, direction)
            except BilancioClientError as error:
                logger.warning(
                    "Portal transaction types preload failed: %s",
                    type(error).__name__,
                )
                summary.append((account.label, direction, None))
                continue
            summary.append((account.label, direction, len(types)))
    logger.info(
        "Portal options preloaded for %d account directions",
        sum(1 for item in summary if item[2] is not None),
    )
    return summary


def _format_preload_summary(
    summary: list[tuple[str, TransactionDirection, int | None]] | None,
) -> str:
    if summary is None:
        return (
            texts.REFRESH_FAILED
        )
    accounts: dict[str, dict[TransactionDirection, int | None]] = {}
    for label, direction, count in summary:
        accounts.setdefault(label, {})[direction] = count

    def describe(count: int | None) -> str:
        return texts.UNREAD_COUNT if count is None else str(count)

    lines = [texts.REFRESH_DONE.format(count=len(accounts))]
    for label, directions in accounts.items():
        lines.append(
            texts.REFRESH_ROW.format(account=texts.account_text(label), income=describe(directions.get(TransactionDirection.INCOME)), expense=describe(directions.get(TransactionDirection.EXPENSE)))
        )
    if any(count is None for _, _, count in summary):
        lines.append(texts.REFRESH_PARTIAL)
    return "\n".join(lines)


async def clean_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = getattr(update, "effective_message", None) or update.message
    if message is None:
        return
    settings: Settings = context.application.bot_data["settings"]
    if not _is_admin(update, settings):
        await message.reply_text(texts.ADMIN_ONLY)
        return
    await message.reply_text(
        texts.CLEAN_PROMPT,
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(texts.CLEAN_YES, callback_data="admin:clean:yes")],
                [InlineKeyboardButton(texts.CLEAN_NO, callback_data="admin:clean:no")],
                *_navigation_rows(admin=True),
            ]
        ),
    )


async def clean_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    if query is None:
        return
    await answer_callback(query)
    settings: Settings = context.application.bot_data["settings"]
    if not _is_admin(update, settings):
        return
    if query.data != "admin:clean:yes":
        await query.edit_message_text(texts.CLEAN_CANCELLED, reply_markup=_navigation_keyboard(admin=True))
        return
    database: Database = context.application.bot_data["database"]
    workflow: ReceiptWorkflow = context.application.bot_data["receipt_workflow"]
    if workflow.is_busy:
        await query.edit_message_text(
            texts.CLEAN_BUSY, reply_markup=_navigation_keyboard(admin=True)
        )
        return
    context.application.bot_data["receipt_queue"].discard_prepared()
    counts = await asyncio.to_thread(database.clear_history)
    data_path = Path(settings.data_path)
    removed_files = await asyncio.to_thread(
        _clear_runtime_files,
        data_path / "pending",
        data_path / "debug",
    )
    await asyncio.to_thread(_truncate_logs, data_path / "logs")
    logger.info("Local history cleared by the administrator")
    await query.edit_message_text(
        texts.CLEAN_DONE.format(expenses=counts['expenses'], pending=counts['retries'], files=removed_files),
        reply_markup=_navigation_keyboard(admin=True),
    )


def _clear_runtime_files(*directories: Path) -> int:
    removed = 0
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if path.is_file():
                path.unlink()
                removed += 1
    return removed


def _truncate_logs(log_directory: Path) -> None:
    if not log_directory.is_dir():
        return
    for path in log_directory.glob("bot.log*"):
        if path.name == "bot.log":
            # The rotating handler keeps this file open, so empty it in place.
            with path.open("r+", encoding="utf-8") as handle:
                handle.truncate(0)
        elif path.is_file():
            path.unlink()


async def telegram_error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    error = context.error
    if error is None:
        return
    if isinstance(error, NetworkError):
        logger.warning("Telegram network error during update: %s", type(error).__name__)
        return
    if not isinstance(update, Update) or update.effective_message is None:
        job = getattr(context, "job", None)
        if job is not None:
            logger.error(
                "Unhandled scheduled job error (%s): %s",
                job.name,
                type(error).__name__,
            )
        else:
            logger.error(
                "Unhandled Telegram error without an incoming message: %s",
                type(error).__name__,
            )
        return
    logger.error("Unhandled Telegram update error: %s", type(error).__name__)
    settings: Settings = context.application.bot_data["settings"]
    user = update.effective_user
    if user is None or not is_authorized_user(user.id, settings.allowed_user_ids):
        return
    await notify_admin(
        context,
        settings,
        texts.UNEXPECTED_ERROR,
    )


def _format_recent_expenses(expenses: Sequence[StoredExpense]) -> str:
    lines = [texts.LATEST_HEADER]
    for expense in expenses:
        lines.append(texts.expense_row(expense.payload, expense.status))
    return "\n".join(lines)


_STATUS_LABELS = {
    "submitted": texts.STATUS_SAVED,
    "dry_run": texts.STATUS_TRIAL,
    "queued": texts.STATUS_QUEUED,
    "failed": texts.STATUS_REVIEW,
    "confirmed": texts.STATUS_WORKING,
}


async def notify_admin(
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    message: str,
) -> None:
    try:
        await context.bot.send_message(
            chat_id=settings.admin_user_id,
            text=message,
        )
    except TelegramError:
        logger.error("Failed to send Telegram admin notification")
