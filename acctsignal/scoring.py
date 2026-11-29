"""Python mirror of the intent score in sql/intent.sql, used by tests and the evals.
If you change one, change the other; tests/test_e2e.py checks they agree.

Uses Decimal, not float: Postgres NUMERIC is exact, and a float like 63.4999... would
round differently from Postgres's 63.5 -> 64.

v2 (current), chosen with evals/score_calibration.py:
    0.5 * clamp((surge - 1) / 2)          a surge of 1.0 is normal and earns nothing
  + 0.3 * clamp(pricing_share / 0.3)      share of views on pricing, not a raw count
  + 0.2 * clamp(sessions_7d / 50)         breadth of the buying group
v1 used raw pricing counts capped at 10 and gave credit for normal traffic, so busy
accounts with ordinary behaviour crossed the threshold (precision 62% over 12 seeds).
"""

from decimal import ROUND_HALF_UP, Decimal

IN_MARKET_THRESHOLD = 50
_ZERO, _ONE = Decimal(0), Decimal(1)


def _clamp(x: Decimal) -> Decimal:
    return max(_ZERO, min(x, _ONE))


def _round(raw: Decimal) -> int:
    return int((100 * raw).quantize(_ONE, rounding=ROUND_HALF_UP))


def intent_score(surge_ratio, pricing_7d: int, sessions_7d: int, visits_7d: int) -> int:
    surge = Decimal(str(surge_ratio or 0))
    share = Decimal(pricing_7d) / Decimal(visits_7d) if visits_7d else _ZERO
    raw = (Decimal("0.5") * _clamp((surge - 1) / 2)
           + Decimal("0.3") * _clamp(share / Decimal("0.3"))
           + Decimal("0.2") * _clamp(Decimal(sessions_7d) / 50))
    return _round(raw)


def intent_score_v1(surge_ratio, pricing_7d: int, sessions_7d: int, visits_7d: int = 0) -> int:
    """Previous formula, kept so the calibration report can show the before/after."""
    surge = Decimal(str(surge_ratio or 0))
    raw = (Decimal("0.5") * min(surge / 3, _ONE)
           + Decimal("0.3") * min(Decimal(pricing_7d) / 10, _ONE)
           + Decimal("0.2") * min(Decimal(sessions_7d) / 30, _ONE))
    return _round(raw)
