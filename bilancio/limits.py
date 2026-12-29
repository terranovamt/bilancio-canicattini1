"""Rules shared by every path that proposes, confirms or sends an operation."""

from __future__ import annotations

import textwrap
import unicodedata
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

from config import max_amount_eur

# Same limit as the note field of the portal form.
DESCRIPTION_MAX_LENGTH = 150
MIN_AMOUNT = Decimal("0.01")


class AmountOutOfRange(ValueError):
    """Raised when an amount is not between one cent and the configured maximum."""


class DescriptionTooLong(ValueError):
    """Raised when a description does not fit in the portal field."""


def clean_text(value: str) -> str:
    """Return the text on one line, without characters that a reader cannot see."""
    visible = "".join(
        " " if category == "Cc" else character
        for character in value
        if (category := unicodedata.category(character)) not in {"Cf", "Cs"}
    )
    return " ".join(visible.split())


def check_description(value: str) -> str:
    """Return the text exactly as it must be shown and sent, or refuse it."""
    text = clean_text(value)
    if not text:
        raise ValueError("description must not be empty")
    if len(text) > DESCRIPTION_MAX_LENGTH:
        raise DescriptionTooLong(
            f"description must have at most {DESCRIPTION_MAX_LENGTH} characters"
        )
    return text


def shorten_description(value: str) -> str:
    """Cut a text read by the AI after the last whole word that fits."""
    text = clean_text(value)
    if len(text) <= DESCRIPTION_MAX_LENGTH:
        return text
    return (
        textwrap.shorten(text, DESCRIPTION_MAX_LENGTH, placeholder="")
        or text[:DESCRIPTION_MAX_LENGTH]
    )


def check_amount(value: Decimal) -> Decimal:
    """Round to cents like the amounts shown to the user, then check the range."""
    try:
        # A non-finite or huge value cannot be expressed in cents.
        amount = value.quantize(MIN_AMOUNT, rounding=ROUND_HALF_EVEN)
    except InvalidOperation:
        amount = None
    maximum = max_amount_eur()
    if amount is None or not amount.is_finite() or not MIN_AMOUNT <= amount <= maximum:
        raise AmountOutOfRange(f"amount must be between {MIN_AMOUNT} and {maximum}")
    return amount
