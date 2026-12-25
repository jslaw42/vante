"""Ctrl-C while container cleanups run: all of them finish before it is raised."""

import asyncio
import signal
from collections.abc import Iterator

import pytest

from vante.container_runner._interrupts import uninterruptible


@pytest.fixture(autouse=True)
def sigint_handler() -> Iterator[None]:
    before = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGINT, before)


def test_an_interrupt_waits_for_the_last_of_several_cleanups() -> None:
    finished: list[str] = []

    async def cleanup(name: str, seconds: float) -> None:
        await asyncio.sleep(seconds)
        finished.append(name)

    async def main() -> None:
        first = asyncio.create_task(uninterruptible(cleanup("first", 0.02)))
        last = asyncio.create_task(uninterruptible(cleanup("last", 0.06)))
        await asyncio.sleep(0)
        signal.raise_signal(signal.SIGINT)
        await first
        finished.append("first returned")
        await last

    before = signal.getsignal(signal.SIGINT)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(main())

    assert finished == ["first", "first returned", "last"]
    assert signal.getsignal(signal.SIGINT) is before


def test_a_cleanup_joins_the_others_even_if_something_replaced_the_handler() -> None:
    finished: list[str] = []

    async def cleanup(name: str, seconds: float) -> None:
        await asyncio.sleep(seconds)
        finished.append(name)

    async def main() -> None:
        first = asyncio.create_task(uninterruptible(cleanup("first", 0.02)))
        await asyncio.sleep(0)
        deferring = signal.signal(signal.SIGINT, signal.default_int_handler)
        last = asyncio.create_task(uninterruptible(cleanup("last", 0.06)))
        await asyncio.sleep(0)
        signal.signal(signal.SIGINT, deferring)
        signal.raise_signal(signal.SIGINT)
        await asyncio.gather(first, last)

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(main())

    assert finished == ["first", "last"]


def test_an_ignored_interrupt_stays_ignored_during_a_cleanup() -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    handlers: list[object] = []

    async def cleanup() -> None:
        handlers.append(signal.getsignal(signal.SIGINT))

    asyncio.run(uninterruptible(cleanup()))

    assert handlers == [signal.SIG_IGN]


def test_an_interrupt_already_raised_isnt_raised_again_by_a_later_cleanup() -> None:
    """Something that saved the handler during a cleanup, as prompt_toolkit does while it asks,
    may put it back after the cleanup has ended."""
    saved: list[signal.Handlers] = []

    async def interrupted() -> None:
        saved.append(signal.getsignal(signal.SIGINT))  # ty: ignore[invalid-argument-type]
        signal.raise_signal(signal.SIGINT)

    async def cleanup() -> None:
        pass

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(uninterruptible(interrupted()))
    signal.signal(signal.SIGINT, saved[0])

    asyncio.run(uninterruptible(cleanup()))
