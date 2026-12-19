"""Keeping the Mac awake while a film plays (a stand-in command replaces caffeinate)."""
import server


def awake():
    keeper = server.KeepAwake(command=["sleep", "600"])
    keeper.GRACE = 60
    return keeper


def test_nothing_happens_until_something_plays():
    keeper = awake()
    keeper.tick()
    assert keeper.proc is None


def test_playing_keeps_the_mac_awake_once():
    keeper = awake()
    try:
        keeper.touch()
        first = keeper.proc
        assert first is not None and first.poll() is None
        keeper.touch()
        keeper.tick()
        assert keeper.proc is first  # not one per request
    finally:
        keeper.stop()


def test_lets_go_after_the_grace_period():
    keeper = awake()
    keeper.touch()
    proc = keeper.proc
    keeper.tick(now=keeper.last + 61)
    assert keeper.proc is None and proc.poll() is not None


def test_restarts_if_the_helper_ends():
    keeper = awake()
    try:
        keeper.touch()
        keeper.proc.kill()
        keeper.proc.wait()
        keeper.tick()
        assert keeper.proc.poll() is None
    finally:
        keeper.stop()


def test_without_caffeinate_it_does_nothing():
    keeper = server.KeepAwake(command=[])
    keeper.touch()
    assert keeper.proc is None
