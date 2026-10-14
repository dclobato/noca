#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""The in-memory hold registry that keeps the loop from spinning on one grouper."""

from __future__ import annotations

from similarity.cooldown import MAX_COOLDOWN_SECONDS, Cooldown


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_hold_expires_after_its_delay() -> None:
    clock = Clock()
    cooldown = Cooldown(10, clock=clock)

    assert cooldown.hold("a") == 10
    assert cooldown.is_cooling("a")
    clock.now = 10.0
    assert not cooldown.is_cooling("a")


def test_repeated_holds_double_up_to_the_cap() -> None:
    clock = Clock()
    cooldown = Cooldown(60, clock=clock)

    delays = []
    for _ in range(8):
        delays.append(cooldown.hold("a"))
        clock.now += delays[-1]

    assert delays[:4] == [60, 120, 240, 480]
    assert delays[-1] == MAX_COOLDOWN_SECONDS


def test_an_expired_entry_keeps_its_strikes() -> None:
    clock = Clock()
    cooldown = Cooldown(10, clock=clock)
    cooldown.hold("a")
    clock.now = 100.0

    assert cooldown.hold("a") == 20


def test_a_non_escalating_hold_uses_the_base_and_keeps_the_strikes() -> None:
    cooldown = Cooldown(10, clock=Clock())
    cooldown.hold("a")
    cooldown.hold("a")

    assert cooldown.hold("a", escalate=False) == 10
    assert cooldown.hold("a") == 40


def test_release_forgets_a_key() -> None:
    cooldown = Cooldown(10, clock=Clock())
    cooldown.hold("a")
    cooldown.hold("a")
    cooldown.release("a")

    assert not cooldown.is_cooling("a")
    assert cooldown.hold("a") == 10


def test_counting_by_prefix_ignores_expired_and_other_sources() -> None:
    clock = Clock()
    cooldown = Cooldown(10, clock=clock)
    cooldown.hold("s1\x00g1")
    cooldown.hold("s1\x00g2")
    cooldown.hold("s2\x00g1")
    clock.now = 5.0
    cooldown.hold("s1\x00g3")
    clock.now = 11.0

    assert cooldown.count_with_prefix("s1\x00") == 1
