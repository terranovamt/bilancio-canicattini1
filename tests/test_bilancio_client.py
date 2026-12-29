import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from bilancio.client import (
    PortalExpense,
    PortalOption,
    TransactionDirection,
    scout_year_label,
)


class BilancioClientModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.account = PortalOption("cassa-co-ca", "Cassa Co.ca")
        self.transaction_type = PortalOption("type-a1", "A.1 Quota")
        self.unit = PortalOption("unit-lc", "Cacce LC")

    def test_builds_valid_portal_expense(self) -> None:
        expense = PortalExpense(
            transaction_date=date(2026, 10, 26),
            description="Receipt",
            amount=Decimal("12.50"),
            direction=TransactionDirection.EXPENSE,
            account=self.account,
            transaction_type=self.transaction_type,
            unit=self.unit,
            category=None,
            notes=None,
        )

        self.assertEqual(expense.account.label, "Cassa Co.ca")
        self.assertEqual(expense.direction.value, "uscita")

    def test_rejects_empty_portal_option(self) -> None:
        with self.assertRaisesRegex(ValueError, "must not be empty"):
            PortalOption("", "Cassa Co.ca")

    def test_rejects_empty_description(self) -> None:
        with self.assertRaisesRegex(ValueError, "description"):
            PortalExpense(
                transaction_date=date(2026, 10, 26),
                description=" ",
                amount=Decimal("12.50"),
                direction=TransactionDirection.INCOME,
                account=self.account,
                transaction_type=self.transaction_type,
                unit=self.unit,
                category=None,
                notes=None,
            )

    def test_rejects_non_positive_amount(self) -> None:
        with self.assertRaisesRegex(ValueError, "amount"):
            PortalExpense(
                transaction_date=date(2026, 10, 26),
                description="Receipt",
                amount=Decimal("0"),
                direction=TransactionDirection.EXPENSE,
                account=self.account,
                transaction_type=self.transaction_type,
                unit=self.unit,
                category=None,
                notes=None,
            )

    def test_normalizes_and_limits_description_and_amount(self) -> None:
        def build(description: str = "Receipt", amount: str = "12.50") -> PortalExpense:
            return PortalExpense(
                transaction_date=date(2026, 10, 26),
                description=description,
                amount=Decimal(amount),
                direction=TransactionDirection.EXPENSE,
                account=self.account,
                transaction_type=self.transaction_type,
                unit=self.unit,
                category=None,
                notes=None,
            )

        expense = build("Pane \n e\u200b latte", "0.006")
        self.assertEqual((expense.description, str(expense.amount)), ("Pane e latte", "0.01"))
        self.assertEqual(len(build("x" * 150).description), 150)
        with self.assertRaisesRegex(ValueError, "150"):
            build("x" * 151)
        for amount in ("0.004", "-1", "10000.01", "NaN", "Infinity"):
            with self.subTest(amount=amount), self.assertRaisesRegex(ValueError, "amount"):
                build(amount=amount)
        with patch.dict("os.environ", {"MAX_AMOUNT_EUR": "20000"}):
            self.assertEqual(build(amount="10000.01").amount, Decimal("10000.01"))

    def test_scout_year_changes_on_first_of_october(self) -> None:
        self.assertEqual(scout_year_label(date(2026, 9, 30)), "25-26")
        self.assertEqual(scout_year_label(date(2026, 10, 1)), "26-27")
        self.assertEqual(scout_year_label(date(2027, 1, 10)), "26-27")


if __name__ == "__main__":
    unittest.main()
