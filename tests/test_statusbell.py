"""The status bell: rung when the status may have changed, heard by every listener."""

from jarvis import statusbell


def test_a_ring_reaches_every_listener_until_its_with_ends() -> None:
    bell = statusbell.Bell()
    heard: list[str] = []

    with bell.listen(lambda: heard.append("a")), bell.listen(lambda: heard.append("b")):
        bell.ring()
        assert bell.listeners() == 2
    bell.ring()

    assert heard == ["a", "b"]
    assert bell.listeners() == 0


def test_a_listener_that_raises_does_not_stop_the_others() -> None:
    bell = statusbell.Bell()
    heard: list[int] = []

    def broken() -> None:
        raise RuntimeError

    with bell.listen(broken), bell.listen(lambda: heard.append(1)):
        bell.ring()

    assert heard == [1]


def test_ringing_with_nobody_listening_does_nothing() -> None:
    statusbell.ring()

    assert statusbell.BELL.listeners() == 0
