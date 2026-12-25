"""Drive the real portal client with a real browser against a local stand-in page."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from bilancio.client import (
    BilancioClientError,
    PortalExpense,
    PortalLoginRejected,
    PortalOperationsBlocked,
    PortalOption,
    PortalOptionsUnavailable,
    PortalRejected,
    PortalSubmissionResult,
    TransactionDirection,
)
from bilancio.playwright_client import PlaywrightBilancioClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CHANNEL = os.environ.get("PLAYWRIGHT_BROWSER_CHANNEL") or None
EXPENSE = PortalExpense(
    transaction_date=date(2026, 12, 20),
    description="Pane e latte",
    amount=Decimal("12.50"),
    direction=TransactionDirection.EXPENSE,
    account=PortalOption("Cassa LC", "Cassa LC"),
    transaction_type=PortalOption("A.1 Materiale", "A.1 Materiale"),
    unit=PortalOption("Gruppo G1", "Gruppo G1"),
    category=None,
    notes=None,
)


def entry(description: str, day: int = 20, amount: str = "12.50") -> dict[str, str]:
    return {
        "account": "Cassa LC", "date": f"{day:02d}/12/2026", "description": description,
        "amount": amount, "type": "A.1 Materiale", "unit": "G1",
    }


class PortalBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        try:
            async with async_playwright() as playwright:
                await (await playwright.chromium.launch(channel=CHANNEL)).close()
        except PlaywrightError:
            self.skipTest("Chromium is not installed: run 'playwright install chromium'")
        self.settings: dict[str, object] = {}
        self.ledger_failure: tuple[int, bytes] | None = None
        # Other operations fill the first page of the ledger, which shows ten rows.
        self.entries = [entry(f"Altra spesa {number}", number) for number in range(1, 13)]
        test = self

        class Portal(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                ledger = "/api/vocecassa/listbyparams"
                data = {"/settings": test.settings, ledger: test.entries}.get(self.path)
                if self.path == ledger and test.ledger_failure is not None:
                    status, body = test.ledger_failure
                    self.reply(body, "application/json", status)
                elif data is not None:
                    self.reply(json.dumps(data).encode(), "application/json")
                else:
                    page = PROJECT_ROOT / "tests" / "fixtures" / "mini_portal.html"
                    self.reply(page.read_bytes(), "text/html; charset=utf-8")

            def do_POST(self) -> None:
                length = int(self.headers["Content-Length"])
                test.entries.append(json.loads(self.rfile.read(length)))
                self.reply(b"{}", "application/json")

            def reply(self, body: bytes, content_type: str, status: int = 200) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Portal)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.url = f"http://127.0.0.1:{server.server_port}/login"

    def client(self, password: str = "segreta", **options: float) -> PlaywrightBilancioClient:
        client = PlaywrightBilancioClient(
            base_url=self.url,
            username="utente",
            password=password,
            selectors_path=PROJECT_ROOT / "bilancio" / "selectors.yaml",
            session_state_path=self.root / "session.json",
            debug_path=self.root / "debug",
            browser_channel=CHANNEL,
            **options,
        )
        self.addAsyncCleanup(client.close)
        return client

    async def save(self) -> PortalSubmissionResult:
        return await self.client().create_expense(EXPENSE, dry_run=False)

    async def test_saves_the_exact_amount_once(self) -> None:
        before = len(self.entries)
        result = await self.save()
        self.assertTrue(result.verified)
        self.assertEqual(len(self.entries), before + 1)
        self.assertEqual(self.entries[-1]["amount"], "12.50")

    async def test_first_operation_of_an_empty_account(self) -> None:
        self.entries.clear()
        self.assertTrue((await self.save()).verified)
        self.assertEqual(len(self.entries), 1)

    async def test_ledger_that_did_not_load_is_not_an_empty_account(self) -> None:
        self.entries = [entry("Pane e latte")]
        for failure in ((503, b""), (200, b'"Servizio non disponibile"')):
            with self.subTest(failure=failure):
                self.ledger_failure = failure
                with self.assertRaises(PortalOptionsUnavailable):
                    await self.save()
                self.assertEqual(len(self.entries), 1)

    async def test_expense_after_the_first_page_is_not_saved_twice(self) -> None:
        # Earlier versions stored repeated spaces as they were typed.
        for description in ("Pane e latte", "Pane  e latte"):
            with self.subTest(description=description):
                self.entries[12:] = [entry(description)]
                result = await self.save()
                self.assertEqual(result.confirmation_id, "existing-entry")
                self.assertEqual(len(self.entries), 13)

    async def test_existing_expense_is_found_while_the_search_moves_the_rows(self) -> None:
        # The first page already matches the search, which is applied a moment later.
        self.entries = [
            *(entry(f"Latte {number}", number) for number in range(1, 11)),
            *(entry(f"Altra spesa {number}", number % 28 + 1) for number in range(60)),
            entry("Pane e latte"),
        ]
        self.assertEqual((await self.save()).confirmation_id, "existing-entry")
        self.assertEqual(len(self.entries), 71)

    async def test_finds_the_new_row_among_many_with_the_same_description(self) -> None:
        self.entries = [entry("Pane e latte", day, "3.00") for day in range(1, 13)]
        self.assertTrue((await self.save()).verified)
        self.assertEqual(len(self.entries), 13)

    async def test_long_menu_is_read_to_the_end_and_missing_unit_is_left_empty(self) -> None:
        self.settings["types"] = 40
        client = self.client()
        types = await client.list_transaction_types(
            EXPENSE.account, EXPENSE.direction, transaction_date=EXPENSE.transaction_date
        )
        self.assertEqual([option.label for option in types][::39], ["A.1 Materiale", "A.40 Materiale"])
        self.assertEqual(len(types), 40)
        result = await client.create_expense(
            replace(EXPENSE, transaction_type=types[-1], unit=PortalOption("L1", "L1")),
            dry_run=False,
        )
        self.assertTrue(result.verified and result.unit_left_empty)
        self.assertEqual(self.entries[-1]["type"], "A.40 Materiale")

    async def test_balances_are_up_to_date_at_every_reading(self) -> None:
        client = self.client()
        for balance in ("-150.00", "-162.50"):
            ledgers = await client.read_ledgers(
                transaction_date=EXPENSE.transaction_date, include_entries=False
            )
            self.assertEqual(str(ledgers[0].balance), balance)
            self.entries.append(entry("Pane e latte"))

    async def test_simulations_in_a_row_with_the_visible_browser(self) -> None:
        client = self.client(headless=False)
        client._launch_options = lambda **_options: {"channel": CHANNEL, "headless": True}
        for _ in range(2):
            self.assertTrue((await client.create_expense(EXPENSE, dry_run=True)).verified)
        # The last form stays open: the user checks it by eye.
        amount = client._visible_page.get_by_label("Importo Uscita")
        self.assertEqual(await amount.input_value(), "12.50")
        self.assertEqual(len(self.entries), 12)

    async def test_closed_year_is_reported_without_retrying(self) -> None:
        self.settings["closed"] = True
        with self.assertRaises(PortalOperationsBlocked):
            await self.client().list_transaction_types(
                EXPENSE.account, EXPENSE.direction, transaction_date=EXPENSE.transaction_date
            )

    async def test_refusals_carry_the_portal_message(self) -> None:
        self.settings["refusal"] = "Conto non modificabile"
        with self.assertRaises(PortalRejected) as refused:
            await self.save()
        self.assertEqual(refused.exception.reason, "Conto non modificabile")
        with self.assertRaises(PortalLoginRejected) as login:
            await self.client(password="sbagliata").list_accounts(
                transaction_date=EXPENSE.transaction_date
            )
        self.assertEqual(login.exception.reason, "Credenziali errate")

    async def test_frozen_page_does_not_block_the_next_operation(self) -> None:
        client = self.client(attempt_timeout_seconds=5)
        self.settings["frozen"] = True
        with self.assertRaises(BilancioClientError):
            await client.list_accounts(transaction_date=EXPENSE.transaction_date)
        self.settings["frozen"] = False
        accounts = await client.list_accounts(transaction_date=EXPENSE.transaction_date)
        self.assertEqual([account.label for account in accounts], ["Cassa LC", "Cassa EG"])


if __name__ == "__main__":
    unittest.main()
