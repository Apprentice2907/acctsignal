"""Python mirror of the intent score in sql/intent.sql, used by tests and the eval.
If you change one, change the other; tests/test_e2e.py checks they agree.

Uses Decimal, not float: Postgres NUMERIC is exact, and a float like 63.4999... would
round differently from Postgres's 63.5 -> 64."""

from decimal import ROUND_HALF_UP, Decimal

IN_MARKET_THRESHOLD = 50


def intent_score(surge_ratio, pricing_7d: int, sessions_7d: int) -> int:
    surge = Decimal(str(surge_ratio or 0))
    raw = (Decimal("0.5") * min(surge / 3, Decimal(1))
           + Decimal("0.3") * min(Decimal(pricing_7d) / 10, Decimal(1))
           + Decimal("0.2") * min(Decimal(sessions_7d) / 30, Decimal(1)))
    return int((100 * raw).quantize(Decimal(1), rounding=ROUND_HALF_UP))
