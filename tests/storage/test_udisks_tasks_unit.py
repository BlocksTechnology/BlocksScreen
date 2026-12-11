"""fire_n_forget keeps tasks referenced and logs failures, not cancellations."""

import asyncio
import logging

from tests.storage.test_udisks_symlinks_unit import _udisks2


async def _boom() -> None:
    raise ValueError("boom")


async def _run(caplog) -> set:
    stack: set = set()
    failing = _udisks2.fire_n_forget(_boom(), "failing", stack)
    cancelled = _udisks2.fire_n_forget(asyncio.sleep(10), "cancelled", stack)
    assert stack == {failing, cancelled}
    cancelled.cancel()
    await asyncio.gather(failing, cancelled, return_exceptions=True)
    await asyncio.sleep(0)  # done callbacks run on the next loop iteration
    return stack


def test_failure_logged_and_stack_emptied(caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        stack = asyncio.run(_run(caplog))
    assert stack == set()
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "failing" in errors[0].getMessage()
    assert errors[0].exc_info[0] is ValueError
