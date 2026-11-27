import threading
import time

from bidtriage.ai_limit import MAX_PARALLEL_AI_CALLS, limited
from bidtriage.analyzer import call_claude
from bidtriage.gemini_analyzer import call_gemini


def test_no_more_than_four_calls_at_once():
    lock = threading.Lock()
    now, peak = [0], [0]

    @limited
    def call():
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        time.sleep(0.05)
        with lock:
            now[0] -= 1

    threads = [threading.Thread(target=call) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert MAX_PARALLEL_AI_CALLS == 4
    assert peak[0] == 4


def test_both_providers_are_limited():
    assert hasattr(call_gemini, "__wrapped__") and hasattr(call_claude, "__wrapped__")
