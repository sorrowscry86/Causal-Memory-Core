"""Write path: judge runs outside the core lock; phase-3 revalidation."""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from test_d1_judge import _core, _rows  # noqa: E402
from cmc_judge import Verdict  # noqa: E402


class _BlockingJudge:
    """Records whether the core lock is free while judging; runs an optional hook."""
    model = "fake-d1"

    def __init__(self, core_ref, verdict):
        self.core_ref, self.verdict = core_ref, verdict
        self.lock_free_during_judge = None
        self.on_enter = None

    def judge(self, new_text, candidates):
        core = self.core_ref[0]
        # The RLock is re-entrant, so probe it from a different thread.
        result = {}
        t = threading.Thread(target=lambda: result.setdefault(
            "free", core._lock.acquire(timeout=1) and (core._lock.release() or True)))
        t.start()
        t.join()
        self.lock_free_during_judge = result.get("free", False)
        if self.on_enter:
            self.on_enter(core)
        return self.verdict


def _link():
    return Verdict("link", cause_index=0, probability=0.95, model="fake-d1")


def test_judge_runs_without_core_lock(tmp_path):
    ref = [None]
    j = _BlockingJudge(ref, _link())
    core = _core(tmp_path, j)
    ref[0] = core
    try:
        core.add_event("deploy the payment service")
        core.add_event("payment service deploy broke checkout")
        assert j.lock_free_during_judge is True
        rows = _rows(core)
        assert rows[1][1] == rows[0][0]
    finally:
        core.close()


def test_cause_archived_during_judging_stores_unlinked(tmp_path):
    ref = [None]
    j = _BlockingJudge(ref, _link())
    core = _core(tmp_path, j)
    ref[0] = core

    def archive_first(c):
        with c._lock:
            c.conn.execute("DELETE FROM events WHERE event_id = "
                           "(SELECT MIN(event_id) FROM events)")
    try:
        core.add_event("deploy the payment service")
        j.on_enter = archive_first
        core.add_event("payment service deploy broke checkout")
        rows = _rows(core)
        assert len(rows) == 1 and rows[0][1] is None and rows[0][4] is None
    finally:
        core.close()


def test_duplicate_key_during_judging_is_rejected(tmp_path):
    ref = [None]
    j = _BlockingJudge(ref, _link())
    core = _core(tmp_path, j)
    ref[0] = core
    results = []
    try:
        core.add_event("deploy the payment service")
        # A concurrent retry with the same key lands while the first is judging.
        j.on_enter = lambda c: (setattr(j, "on_enter", None),
                                results.append(c.add_event_once("payment deploy broke", "k1")))
        results.append(core.add_event_once("payment deploy broke", "k1"))
        assert sorted(results) == [False, True]
        assert len(_rows(core)) == 2
        assert core.add_event_once("payment deploy broke", "k1") is False
    finally:
        core.close()


def test_narrative_has_no_double_period(tmp_path):
    core = _core(tmp_path, _BlockingJudge([None], _link()))
    core.judge.core_ref[0] = core
    try:
        core.add_event("deploy the payment service.")
        core.add_event("payment service deploy broke checkout.")
        text = core.query("payment service deploy broke checkout")
        assert ".." not in text and "Initially, deploy the payment service." in text
    finally:
        core.close()
