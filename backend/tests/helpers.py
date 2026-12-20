"""Shared test helpers.

Lives in its own module so pytest's conftest plugin instance and the test
modules' explicit imports share ONE counter instance (importing conftest
directly would create a second module instance with a separate counter,
causing telegram_id collisions).
"""

import itertools

_tg_counter = itertools.count(100000)
_plan_counter = itertools.count(1)


def next_telegram_id() -> int:
    return next(_tg_counter)


def next_plan_code() -> str:
    """Unique plan code per test (plans persist across tests in the
    session-scoped test database)."""
    return f"TEST{next(_plan_counter)}"