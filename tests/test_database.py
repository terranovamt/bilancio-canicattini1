import tempfile
import unittest
from pathlib import Path

from db.database import Database


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "bot.sqlite3"
        self.database = Database(self.database_path)
        self.database.initialize()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def create_expense(
        self,
        expense_id: str = "expense-1",
        sha256: str = "a" * 64,
        user_id: int = 12345,
    ) -> bool:
        return self.database.create_expense(
            expense_id=expense_id,
            telegram_user_id=user_id,
            sha256=sha256,
            payload={"merchant": "Test Shop", "amount": "12.50"},
            archive_path="/scontrini/2026/10/test.jpg",
        )

    def test_create_expense_persists_record_and_hash(self) -> None:
        self.assertTrue(self.create_expense())

        stored = self.database.get_expense("expense-1")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.payload["merchant"], "Test Shop")
        self.assertEqual(stored.status, "received")
        self.assertEqual(stored.archive_path, "/scontrini/2026/10/test.jpg")
        self.assertTrue(self.database.contains_file_hash("a" * 64))

    def test_create_manual_expense_has_no_receipt_hash_or_archive(self) -> None:
        self.database.create_manual_expense(
            expense_id="manual-1",
            telegram_user_id=12345,
            payload={"manual_entry": True},
        )

        stored = self.database.get_expense("manual-1")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.status, "received")
        self.assertIsNone(stored.archive_path)
        self.assertTrue(stored.payload["manual_entry"])

    def test_duplicate_hash_is_rejected(self) -> None:
        self.assertTrue(self.create_expense())

        self.assertFalse(
            self.create_expense(expense_id="expense-2", sha256="a" * 64)
        )
        self.assertIsNone(self.database.get_expense("expense-2"))

    def test_invalid_file_hash_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "sha256"):
            self.create_expense(sha256="not-a-hash")

    def test_retry_queue_increments_attempts_and_returns_due_items(self) -> None:
        self.create_expense()
        first = self.database.enqueue_retry(
            "expense-1",
            next_attempt_at="2026-10-26T10:00:00+00:00",
            error_code="portal_timeout",
        )
        second = self.database.enqueue_retry(
            "expense-1",
            next_attempt_at="2026-10-26T12:00:00+00:00",
            error_code="portal_timeout",
        )

        self.assertEqual(first.attempts, 1)
        self.assertEqual(second.attempts, 2)
        self.assertEqual(
            [item.expense_id for item in self.database.get_due_retries(
                "2026-10-26T11:00:00+00:00"
            )],
            [],
        )
        due = self.database.get_due_retries("2026-10-26T13:00:00+00:00")
        self.assertEqual([item.expense_id for item in due], ["expense-1"])
        stored = self.database.get_expense("expense-1")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.status, "queued")

    def test_remove_retry_is_idempotent(self) -> None:
        self.create_expense()
        self.database.enqueue_retry(
            "expense-1",
            next_attempt_at="2026-10-26T10:00:00+00:00",
            error_code="portal_timeout",
        )

        self.assertTrue(self.database.remove_retry("expense-1"))
        self.assertFalse(self.database.remove_retry("expense-1"))

    def test_conversation_state_round_trips(self) -> None:
        self.database.save_conversation_state(
            12345, "awaiting_amount", {"expense_id": "expense-1"}
        )

        self.assertEqual(
            self.database.get_conversation_state(12345),
            ("awaiting_amount", {"expense_id": "expense-1"}),
        )
        self.assertTrue(self.database.delete_conversation_state(12345))
        self.assertIsNone(self.database.get_conversation_state(12345))

    def test_album_photo_queue_is_fifo_persistent_and_notifies_once_per_group(self) -> None:
        first_update = {"update_id": 1, "message": {"message_id": 1}}
        second_update = {"update_id": 2, "message": {"message_id": 2}}
        self.assertTrue(
            self.database.enqueue_album_photo(12345, "album-1", first_update)
        )
        self.assertFalse(
            self.database.enqueue_album_photo(12345, "album-1", second_update)
        )

        reopened = Database(self.database_path)
        reopened.initialize()
        first = reopened.get_next_queued_album_photo(12345)
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first.update_data, first_update)
        self.assertTrue(reopened.remove_queued_album_photo(first.queue_id, 12345))

        second = reopened.get_next_queued_album_photo(12345)
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.update_data, second_update)
        self.assertTrue(reopened.remove_queued_album_photo(second.queue_id, 12345))
        self.assertIsNone(reopened.get_next_queued_album_photo(12345))

    def test_recent_expenses_are_scoped_to_user(self) -> None:
        self.create_expense(expense_id="expense-a", sha256="a" * 64, user_id=12345)
        self.create_expense(expense_id="expense-b", sha256="b" * 64, user_id=67890)

        recent = self.database.list_recent_expenses(12345)

        self.assertEqual([expense.expense_id for expense in recent], ["expense-a"])

    def test_transaction_type_usage_counts_completed_entries_only(self) -> None:
        payload = {
            "account": {"value": "a", "label": "Cassa Co.ca"},
            "direction": "uscita",
            "transaction_type": {"value": "t", "label": "Tipo A"},
        }
        for index, status in enumerate(("submitted", "dry_run", "queued")):
            self.database.create_manual_expense(
                expense_id=f"manual-{index}", telegram_user_id=12345, payload=payload
            )
            self.database.update_expense_status(f"manual-{index}", status)
        self.database.create_manual_expense(
            expense_id="other",
            telegram_user_id=12345,
            payload={**payload, "direction": "entrata"},
        )
        self.database.update_expense_status("other", "submitted")

        self.assertEqual(
            self.database.transaction_type_usage("Cassa Co.ca", "uscita"),
            {"Tipo A": 2},
        )

    def test_clear_history_removes_expenses_queue_and_states(self) -> None:
        self.create_expense()
        self.database.enqueue_retry(
            "expense-1",
            next_attempt_at="2026-10-26T10:00:00+00:00",
            error_code="portal_timeout",
        )
        self.database.save_conversation_state(12345, "awaiting", {"expense_id": "expense-1"})
        self.database.enqueue_album_photo(
            12345,
            "album-1",
            {"update_id": 1, "message": {"message_id": 1}},
        )

        counts = self.database.clear_history()

        self.assertEqual(counts, {"expenses": 1, "retries": 1})
        self.assertEqual(self.database.list_recent_expenses(12345), [])
        self.assertIsNone(self.database.get_conversation_state(12345))
        self.assertIsNone(self.database.get_next_queued_album_photo(12345))
        self.assertFalse(self.database.contains_file_hash("a" * 64))

    def test_invalid_expense_status_is_rejected(self) -> None:
        self.create_expense()

        with self.assertRaisesRegex(ValueError, "status"):
            self.database.update_expense_status("expense-1", "unknown")

    def test_updates_expense_payload(self) -> None:
        self.create_expense()

        self.database.update_expense_payload(
            "expense-1",
            {"merchant": "Updated Shop", "total_amount": "15.00"},
        )

        stored = self.database.get_expense("expense-1")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.payload["merchant"], "Updated Shop")
        self.assertEqual(stored.payload["total_amount"], "15.00")

    def test_deleting_received_expense_releases_duplicate_hash(self) -> None:
        self.create_expense()

        self.assertTrue(self.database.delete_expense("expense-1"))
        self.assertFalse(self.database.contains_file_hash("a" * 64))
        self.assertFalse(self.database.delete_expense("expense-1"))

    def test_cannot_delete_submitted_expense(self) -> None:
        self.create_expense()
        self.database.update_expense_status("expense-1", "submitted")

        self.assertFalse(self.database.delete_expense("expense-1"))

    def test_lists_only_user_retryable_expenses(self) -> None:
        self.create_expense(expense_id="expense-a", sha256="a" * 64, user_id=12345)
        self.create_expense(expense_id="expense-b", sha256="b" * 64, user_id=67890)
        self.database.update_expense_status("expense-a", "queued")
        self.database.update_expense_status("expense-b", "failed")

        retryable = self.database.list_retryable_expenses(12345)

        self.assertEqual([item.expense_id for item in retryable], ["expense-a"])

    def test_manual_retry_resets_attempt_count_and_makes_expense_due(self) -> None:
        self.create_expense()
        self.database.enqueue_retry(
            "expense-1",
            next_attempt_at="2099-01-01T00:00:00+00:00",
            error_code="portal_timeout",
        )
        self.database.enqueue_retry(
            "expense-1",
            next_attempt_at="2099-01-01T00:00:00+00:00",
            error_code="portal_timeout",
        )

        requested = self.database.request_retry_for_user(12345)
        state = self.database.get_due_retries("2999-01-01T00:00:00+00:00")

        self.assertEqual(requested, 1)
        self.assertEqual(state[0].attempts, 1)
        self.assertEqual(state[0].last_error_code, "manual_retry")

    def test_accepts_dry_run_status(self) -> None:
        self.create_expense()

        self.database.update_expense_status("expense-1", "dry_run")

        stored = self.database.get_expense("expense-1")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.status, "dry_run")


if __name__ == "__main__":
    unittest.main()
