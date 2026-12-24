import asyncio
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Update
from telegram.error import BadRequest, NetworkError

from bot import application, messages as texts
from bot.photo_queue import ReceiptQueue
from bot.receipt_workflow import ReceiptWorkflow
from bot.user_locks import UserLocks
from config import Settings
from db.database import Database
from storage.archive import FileArchive
from storage.pending import PendingReceiptStore
from vision.receipt_schema import ReceiptData

USER = 12345


class FakeBot:
    """Record outgoing messages; each file contains its own identifier."""

    defaults = None

    def __init__(self) -> None:
        self.messages: list[SimpleNamespace] = []
        self.get_file = AsyncMock(side_effect=self._file)
        self.send_photo = AsyncMock()
        self.send_document = AsyncMock()

    async def _file(self, file_id: str, **kwargs):
        return SimpleNamespace(
            download_as_bytearray=AsyncMock(return_value=bytearray(file_id.encode()))
        )

    async def send_message(self, chat_id: int, text: str, **kwargs):
        message = SimpleNamespace(
            chat_id=chat_id, message_id=1000 + len(self.messages), text=text,
            reply_markup=kwargs.get("reply_markup"),
        )

        async def edit_text(new_text: str, **edit) -> None:
            message.text, message.reply_markup = new_text, edit.get("reply_markup")

        async def delete() -> None:
            self.messages.remove(message)

        message.edit_text, message.delete = edit_text, delete
        self.messages.append(message)
        return message

    @property
    def texts(self) -> list[str]:
        return [message.text for message in self.messages]


class ReceiptQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.settings = Settings.from_env({
            "BOT_TOKEN": "test-token-placeholder", "ALLOWED_USER_IDS": str(USER),
            "ADMIN_USER_ID": str(USER), "DATA_PATH": str(self.root),
        })
        self.database = Database(self.root / "test.sqlite3")
        self.database.initialize()
        self.analyzed: list[str] = []
        self.release = asyncio.Event()
        self.release.set()
        self.portal = SimpleNamespace(create_expense=AsyncMock())
        self.bot = FakeBot()
        self.start_bot()

    def start_bot(self) -> None:
        self.locks = UserLocks()
        self.workflow = ReceiptWorkflow(
            settings=self.settings, database=self.database,
            analyzer=SimpleNamespace(analyze=self.analyze),
            pending_store=PendingReceiptStore(self.root / "pending"),
            archive=FileArchive(self.root / "archive"), bilancio_client=self.portal,
        )
        self.queue = ReceiptQueue(self.workflow, self.database, self.locks)
        self.addAsyncCleanup(self.queue.shutdown)
        self.context = SimpleNamespace(bot=self.bot, application=SimpleNamespace(
            bot=self.bot,
            bot_data={
                "settings": self.settings, "database": self.database,
                "receipt_workflow": self.workflow, "receipt_queue": self.queue,
                "intake_locks": UserLocks(),
            },
        ))

    async def analyze(self, file_bytes: bytes, file_name: str) -> ReceiptData:
        self.analyzed.append(file_bytes.decode())
        await self.release.wait()
        return ReceiptData(
            date=date(2026, 10, 26), merchant=f"Negozio {file_bytes.decode()}",
            total_amount=Decimal("12.50"), confidence=0.9,
        )

    async def send_photo(self, name: str, album: str | None = None, size: int = 10) -> None:
        message: dict[str, object] = {
            "message_id": len(self.bot.messages) + 1, "date": 0,
            "chat": {"id": USER, "type": "private"},
            "from": {"id": USER, "is_bot": False, "first_name": "Test"},
            "photo": [{
                "file_id": name, "file_unique_id": name, "width": 1, "height": 1,
                "file_size": size,
            }],
        }
        if album is not None:
            message["media_group_id"] = album
        update = Update.de_json({"update_id": 1, "message": message}, self.bot)
        await application.receive_receipt(update, self.context)
        await application.kick_receipt_queue(update, self.context)

    async def press(self, data: str, message_id: int | None = None) -> SimpleNamespace:
        query = SimpleNamespace(
            data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
            message=SimpleNamespace(message_id=message_id) if message_id is not None else None,
        )
        update = SimpleNamespace(
            callback_query=query, effective_user=SimpleNamespace(id=USER), message=None,
            effective_message=None,
        )
        async with self.locks.get(USER):
            await self.workflow.handle_callback(update, self.context)
            self.queue.kick(USER, self.bot)
        return query

    async def until(self, condition) -> None:
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.005)

    def state(self) -> str | None:
        saved = self.database.get_conversation_state(USER)
        return saved[0] if saved is not None else None

    async def test_album_is_read_in_order_and_the_next_receipt_is_already_prepared(self) -> None:
        for name in ("a", "b", "c"):
            await self.send_photo(name, album="album")
        self.assertEqual(self.bot.texts.count(texts.RECEIPT_ALBUM_QUEUED), 1)
        await self.until(lambda: self.state() == "awaiting_confirmation")
        # While the user checks the first receipt, only the second one is read in advance.
        await self.until(lambda: self.analyzed == ["a", "b"])
        await asyncio.sleep(0.03)
        self.assertEqual(self.analyzed, ["a", "b"])

        await self.press("receipt:cancel")
        await self.until(lambda: "Negozio b" in self.bot.texts[-1])
        self.assertTrue(any(text.startswith(texts.RECEIPT_NEXT_READY) for text in self.bot.texts))
        await self.until(lambda: self.analyzed == ["a", "b", "c"])
        await self.press("receipt:cancel")
        await self.until(lambda: "Negozio c" in self.bot.texts[-1])
        await self.until(lambda: self.database.count_queued_album_photos(USER) == 0)
        self.assertEqual(self.analyzed, ["a", "b", "c"])

    async def test_old_cancel_button_does_not_cancel_the_next_receipt(self) -> None:
        await self.send_photo("a")
        await self.until(lambda: self.state() == "awaiting_confirmation")
        await self.send_photo("b")
        old = self.bot.messages[-2].message_id
        await self.press("receipt:cancel", old)
        await self.until(lambda: "Negozio b" in self.bot.texts[-1])
        query = await self.press("receipt:cancel", old)
        query.answer.assert_awaited_once_with(texts.STALE_BUTTON)
        self.assertEqual(self.state(), "awaiting_confirmation")
        await self.press("receipt:cancel", self.bot.messages[-1].message_id)
        self.assertIsNone(self.state())

    async def test_old_cancel_button_does_not_cancel_a_manual_entry(self) -> None:
        old = await self.bot.send_message(USER, "old prompt")
        update = Update.de_json({"update_id": 1, "message": {
            "message_id": 1, "date": 0, "text": "/entrata",
            "chat": {"id": USER, "type": "private"},
            "from": {"id": USER, "is_bot": False, "first_name": "Test"},
        }}, self.bot)
        await application.manual_income_command(update, self.context)
        query = await self.press("receipt:cancel", old.message_id)
        query.answer.assert_awaited_once_with(texts.STALE_BUTTON)
        self.assertEqual(self.state(), "awaiting_receipt_data")
        await self.press("receipt:cancel", self.bot.messages[-1].message_id)
        self.assertIsNone(self.state())

    async def test_advance_reading_is_reused_when_it_ends_at_the_last_moment(self) -> None:
        await self.send_photo("a")
        await self.until(lambda: self.state() == "awaiting_confirmation")
        self.release.clear()
        await self.send_photo("b")
        await self.until(lambda: self.analyzed == ["a", "b"])
        store = self.workflow._store_receipt

        async def slow_store(*args):
            self.release.set()
            await asyncio.sleep(0.02)
            return await store(*args)

        with patch.object(self.workflow, "_store_receipt", side_effect=slow_store):
            await self.press("receipt:cancel")
            await self.until(lambda: "Negozio b" in self.bot.texts[-1])
        self.assertEqual(self.analyzed, ["a", "b"])

    async def test_single_photo_sent_during_an_operation_waits_its_turn(self) -> None:
        await self.send_photo("a")
        self.assertNotIn(texts.RECEIPT_QUEUED.format(count=1), self.bot.texts)
        await self.until(lambda: self.state() == "awaiting_confirmation")
        await self.until(lambda: self.database.count_queued_album_photos(USER) == 0)
        await self.send_photo("b")
        self.assertIn(texts.RECEIPT_QUEUED.format(count=1), self.bot.texts)
        self.assertNotIn(texts.RECEIPT_ALREADY_ACTIVE, self.bot.texts)
        await self.press("receipt:cancel")
        await self.until(lambda: "Negozio b" in self.bot.texts[-1])

    async def test_oversized_file_is_refused_without_entering_the_queue(self) -> None:
        await self.send_photo("a", size=10**9)
        self.assertEqual(self.bot.texts, [texts.FILE_TOO_LARGE])
        self.assertEqual(self.database.count_queued_album_photos(USER), 0)

    async def test_receipt_can_be_cancelled_during_analysis(self) -> None:
        self.release.clear()
        await self.send_photo("a")
        await self.until(lambda: self.analyzed == ["a"] and self.bot.messages[-1].reply_markup)
        self.assertEqual(self.state(), "analyzing")
        await self.send_photo("b")
        query = await self.press("receipt:cancel")
        self.assertEqual(query.edit_message_text.await_args.args[0], texts.CANCELLED)
        self.release.set()
        await self.until(lambda: "Negozio b" in self.bot.texts[-1])
        self.assertFalse(any("Negozio a" in text for text in self.bot.texts))

    async def test_transfer_failure_keeps_the_photo_and_retries_alone(self) -> None:
        self.bot.get_file.side_effect = NetworkError("synthetic")
        with (
            patch("bot.photo_queue._RETRY_DELAYS_SECONDS", (0.2, 0.2, 0.2)),
            patch("bot.receipt_workflow._TELEGRAM_TRANSFER_RETRY_DELAYS", ()),
        ):
            await self.send_photo("a")
            await self.until(lambda: texts.RECEIPT_TRANSFER_RETRY in self.bot.texts)
            self.assertEqual(self.database.count_queued_album_photos(USER), 1)
            # Other updates must not use up the attempts before their time.
            for _ in range(5):
                self.queue.kick(USER, self.bot)
                await asyncio.sleep(0.01)
            self.assertEqual(self.bot.get_file.await_count, 1)
            self.bot.get_file.side_effect = self.bot._file
            await self.until(lambda: "Negozio a" in self.bot.texts[-1])

    async def test_long_outage_never_removes_the_receipt(self) -> None:
        self.bot.get_file.side_effect = NetworkError("synthetic")
        with (
            patch("bot.photo_queue._RETRY_DELAYS_SECONDS", (0.01, 0.01, 0.01)),
            patch("bot.receipt_workflow._TELEGRAM_TRANSFER_RETRY_DELAYS", ()),
        ):
            await self.send_photo("a")
            await self.until(lambda: self.bot.get_file.await_count > 6)
            self.assertEqual(self.database.count_queued_album_photos(USER), 1)
            self.bot.get_file.side_effect = self.bot._file
            await self.until(lambda: "Negozio a" in self.bot.texts[-1])

    async def test_file_refused_by_telegram_leaves_the_queue_at_once(self) -> None:
        self.bot.get_file.side_effect = BadRequest("synthetic")
        await self.send_photo("a")
        await self.until(lambda: self.database.count_queued_album_photos(USER) == 0)
        self.assertEqual(self.bot.get_file.await_count, 1)
        self.assertEqual(self.bot.texts, [texts.RECEIPT_TRANSFER_FAILED])

    async def test_unexpected_analysis_error_does_not_leave_the_user_stuck(self) -> None:
        with (
            patch("bot.photo_queue._RETRY_DELAYS_SECONDS", (0.01,)),
            patch.object(self, "analyze", side_effect=RuntimeError("synthetic")),
        ):
            self.start_bot()
            await self.send_photo("a")
            await self.until(lambda: texts.RECEIPT_PROCESSING_FAILED in self.bot.texts)
        self.assertIsNone(self.state())
        self.assertFalse([path for path in (self.root / "pending").rglob("*") if path.is_file()])

    async def test_restart_during_analysis_reads_the_receipt_again(self) -> None:
        self.release.clear()
        await self.send_photo("a")
        await self.until(lambda: self.analyzed == ["a"])
        await self.queue.shutdown()
        self.assertEqual(self.state(), "analyzing")

        self.release.set()
        self.start_bot()
        await application.recover_interrupted_work(self.context.application)
        await self.until(lambda: self.state() == "awaiting_confirmation")
        self.assertEqual(self.analyzed, ["a", "a"])
        self.assertNotIn(texts.RESTART_RECEIPT_LOST, self.bot.texts)
        self.assertNotIn(texts.RECEIPT_DUPLICATE, self.bot.texts)

    async def test_restart_during_save_asks_again_without_saving(self) -> None:
        for status, expected in (("confirmed", "awaiting_final_confirmation"), ("submitted", None)):
            with self.subTest(status=status):
                expense_id = f"expense-{status}"
                self.database.create_manual_expense(
                    expense_id=expense_id, telegram_user_id=USER,
                    payload={
                        "manual_entry": True, "date": "2026-10-26", "merchant": "Quota",
                        "total_amount": "12.50", "currency": "EUR", "confidence": 1.0,
                    },
                )
                self.database.update_expense_status(expense_id, status)
                option = {"value": "1", "label": "Cassa"}
                self.database.save_conversation_state(USER, "submitting", {
                    "expense_id": expense_id, "account": option, "transaction_type": option,
                    "direction": "entrata", "transaction_date": "2026-10-26",
                })
                self.bot.messages.clear()
                await application.recover_interrupted_work(self.context.application)
                self.assertEqual(self.state(), expected)
                self.assertEqual(
                    any(text.startswith(texts.SUBMISSION_INTERRUPTED) for text in self.bot.texts),
                    expected is not None,
                )
                if expected is not None:
                    data = [
                        button.callback_data
                        for row in self.bot.messages[-1].reply_markup.inline_keyboard for button in row
                    ]
                    self.assertEqual(data, ["receipt:save", "receipt:cancel"])
        self.portal.create_expense.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
