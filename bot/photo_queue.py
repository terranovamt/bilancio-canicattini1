from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from types import SimpleNamespace

from telegram import Bot, Update
from telegram.error import BadRequest, NetworkError, TelegramError

from bot import messages as texts
from bot.receipt_workflow import PreparedReceipt, ReceiptOutcome, ReceiptWorkflow
from bot.user_locks import UserLocks
from db.database import Database, QueuedAlbumPhoto

logger = logging.getLogger(__name__)

_RETRY_DELAYS_SECONDS = (15, 60, 300)


@dataclass
class _Attempts:
    # Every failure delays the next attempt; only errors not caused by the network can
    # exhaust the attempts, so an outage never removes a receipt.
    failed: int = 0
    errors: int = 0
    retry_at: float = 0.0


class ReceiptQueue:
    """Process each user's saved receipts in order, outside the Telegram handlers.

    While the user completes one receipt, the next one is prepared in advance.
    """

    def __init__(self, workflow: ReceiptWorkflow, database: Database, locks: UserLocks) -> None:
        self._workflow = workflow
        self._database = database
        self._locks = locks
        self._workers: dict[int, asyncio.Task[None]] = {}
        self._wanted: set[int] = set()
        self._prepared: dict[int, tuple[int, asyncio.Task[PreparedReceipt | None]]] = {}
        self._attempts: dict[int, _Attempts] = {}
        self._timers: dict[int, asyncio.TimerHandle] = {}
        self._reading: set[int] = set()
        self._closed = False

    def kick(self, user_id: int, bot: Bot) -> None:
        """Check the user's queue soon; calling it too often is harmless."""
        if self._closed:
            return
        if user_id in self._workers:
            self._wanted.add(user_id)
            return
        worker = asyncio.create_task(self._drain(user_id, bot))
        self._workers[user_id] = worker

        def finished(task: asyncio.Task[None]) -> None:
            del self._workers[user_id]
            if not task.cancelled() and (error := task.exception()) is not None:
                logger.error("Receipt queue stopped: %s", type(error).__name__)
            if user_id in self._wanted:
                self._wanted.discard(user_id)
                self.kick(user_id, bot)

        worker.add_done_callback(finished)

    def is_reading(self, user_id: int) -> bool:
        """Tell whether the first receipt in the user's queue is being processed now."""
        return user_id in self._reading

    def discard_prepared(self, user_id: int | None = None) -> None:
        """Drop work done in advance for one user, or for everybody."""
        for owner in [user_id] if user_id is not None else list(self._prepared):
            entry = self._prepared.pop(owner, None)
            if entry is not None:
                self._discard(entry[1])

    async def shutdown(self) -> None:
        self._closed = True
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        self.discard_prepared()
        workers = list(self._workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    @staticmethod
    def _discard(task: asyncio.Task[PreparedReceipt | None]) -> None:
        if not task.done():
            task.cancel()
        elif not task.cancelled() and task.exception() is None:
            prepared = task.result()
            if prepared is not None:
                prepared.discard()

    async def _drain(self, user_id: int, bot: Bot) -> None:
        while True:
            item = await asyncio.to_thread(self._database.get_next_queued_album_photo, user_id)
            entry = self._prepared.get(user_id)
            if entry is not None and (item is None or entry[0] != item.queue_id):
                self.discard_prepared(user_id)
            if item is None:
                return
            update = Update.de_json(item.update_data, bot)
            if update is None or update.message is None:
                logger.error("Stored receipt update could not be restored")
                await self._remove(item)
                continue
            state = await asyncio.to_thread(self._database.get_conversation_state, user_id)
            if state is not None:
                if user_id not in self._prepared:
                    self._prepared[user_id] = (
                        item.queue_id,
                        asyncio.create_task(self._prepare(update, bot)),
                    )
                return
            attempts = self._attempts.setdefault(item.queue_id, _Attempts())
            wait = attempts.retry_at - asyncio.get_running_loop().time()
            if wait > 0:
                self._kick_later(user_id, bot, wait)
                return
            self._reading.add(user_id)
            try:
                outcome = await self._process(item, update, bot, attempts)
                if outcome is ReceiptOutcome.HANDLED:
                    await self._remove(item)
            finally:
                self._reading.discard(user_id)
            if outcome is ReceiptOutcome.HANDLED:
                continue
            if outcome is ReceiptOutcome.TRANSFER_FAILED:
                if attempts.errors > len(_RETRY_DELAYS_SECONDS):
                    logger.error("Receipt removed from the queue after repeated failures")
                    await self._remove(item)
                    continue
                delay = _RETRY_DELAYS_SECONDS[
                    min(attempts.failed, len(_RETRY_DELAYS_SECONDS) - 1)
                ]
                attempts.retry_at = asyncio.get_running_loop().time() + delay
                attempts.failed += 1

    async def _prepare(self, update: Update, bot: Bot) -> PreparedReceipt | None:
        try:
            return await self._workflow.prepare_receipt(update, bot)
        except Exception as error:
            # Preparation is optional: the receipt is processed normally at its turn.
            logger.warning("Receipt preparation failed: %s", type(error).__name__)
            return None

    async def _process(
        self, item: QueuedAlbumPhoto, update: Update, bot: Bot, attempts: _Attempts
    ) -> ReceiptOutcome:
        user_id = item.telegram_user_id
        entry = self._prepared.pop(user_id, None)
        prepared = await entry[1] if entry is not None else None
        waiting = await asyncio.to_thread(self._database.count_queued_album_photos, user_id)
        lock = self._locks.get(user_id)
        try:
            outcome = await self._workflow.receive_receipt(
                update,
                SimpleNamespace(bot=bot),
                lock=lock,
                prepared=prepared,
                remaining=max(waiting - 1, 0),
                transfer_failure_text=(
                    texts.RECEIPT_TRANSFER_RETRY if attempts.failed == 0 else None
                ),
            )
        except Exception as error:
            logger.error("Queued receipt processing failed: %s", type(error).__name__)
            if prepared is not None:
                prepared.discard()
            if not isinstance(error, NetworkError) or isinstance(error, BadRequest):
                attempts.errors += 1
            async with lock:
                state = await asyncio.to_thread(self._database.get_conversation_state, user_id)
                if state is not None and state[0] != "analyzing":
                    # The data is saved and waits for the user: do not read the file again.
                    return ReceiptOutcome.HANDLED
                if state is not None:
                    await self._workflow.cancel_current(user_id)
            if attempts.errors > len(_RETRY_DELAYS_SECONDS):
                await self._notify_failure(user_id, bot)
            return ReceiptOutcome.TRANSFER_FAILED
        if outcome is not ReceiptOutcome.HANDLED and entry is not None:
            self._prepared[user_id] = entry
        elif prepared is not None:
            prepared.discard()
        return outcome

    @staticmethod
    async def _notify_failure(user_id: int, bot: Bot) -> None:
        try:
            await bot.send_message(user_id, texts.RECEIPT_PROCESSING_FAILED)
        except TelegramError as error:
            logger.warning("Could not notify receipt failure: %s", type(error).__name__)

    async def _remove(self, item: QueuedAlbumPhoto) -> None:
        self._attempts.pop(item.queue_id, None)
        await asyncio.to_thread(
            self._database.remove_queued_album_photo, item.queue_id, item.telegram_user_id
        )

    def _kick_later(self, user_id: int, bot: Bot, delay: float) -> None:
        previous = self._timers.pop(user_id, None)
        if previous is not None:
            previous.cancel()

        def fire() -> None:
            self._timers.pop(user_id, None)
            self.kick(user_id, bot)

        self._timers[user_id] = asyncio.get_running_loop().call_later(delay, fire)
