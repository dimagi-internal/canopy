import threading
import time

from orchestrator.file_lock import lock_exclusive


def test_second_holder_waits_until_first_releases(tmp_path):
    path = tmp_path / "x.lock"
    events = []
    holding = threading.Event()

    def first():
        with open(path, "a", encoding="utf-8") as fh, lock_exclusive(fh):
            holding.set()
            time.sleep(0.3)
            events.append("first released")

    t = threading.Thread(target=first)
    t.start()
    assert holding.wait(5)
    with open(path, "a", encoding="utf-8") as fh, lock_exclusive(fh):
        events.append("second acquired")
    t.join()
    assert events == ["first released", "second acquired"]


def test_lock_can_be_taken_again_after_release(tmp_path):
    path = tmp_path / "x.lock"
    for _ in range(3):
        with open(path, "a", encoding="utf-8") as fh, lock_exclusive(fh):
            pass
