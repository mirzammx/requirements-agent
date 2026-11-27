from bidtriage.web import jobs


def test_then_runs_after_done(tmp_path):
    seen = []
    jobs.start(tmp_path, "triage", lambda: None, sync=True, then=lambda: seen.append(jobs.read_status(tmp_path)))
    assert seen and seen[0]["state"] == "done"


def test_then_skipped_on_failure(tmp_path):
    seen = []

    def boom():
        raise ValueError("x")

    jobs.start(tmp_path, "triage", boom, sync=True, then=lambda: seen.append(1))
    assert not seen and jobs.read_status(tmp_path)["state"] == "failed"


def test_failing_then_does_not_break_the_job(tmp_path):
    def bad():
        raise RuntimeError("later")

    jobs.start(tmp_path, "triage", lambda: None, sync=True, then=bad)
    assert jobs.read_status(tmp_path)["state"] == "done"


def test_set_detail_shows_in_status(tmp_path):
    seen = []

    def work():
        jobs.progress_for(tmp_path)("Writing clause answers: 2 of 4 parts done")
        seen.append(jobs.read_status(tmp_path))

    jobs.start(tmp_path, "draft", work, sync=True)
    assert seen[0]["state"] == "running"
    assert seen[0]["detail"] == "Writing clause answers: 2 of 4 parts done"
    assert "started_at" in seen[0]
    assert "detail" not in jobs.read_status(tmp_path)


def test_set_detail_ignored_when_not_running(tmp_path):
    jobs.set_detail(tmp_path, "late message")
    assert jobs.read_status(tmp_path) == {"state": "idle"}


def test_status_is_replaced_whole_never_half_written(tmp_path, monkeypatch):
    import os
    replaced = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: replaced.append(b) or real(a, b))
    jobs.write_status(tmp_path, {"state": "running"})
    assert replaced and jobs.read_status(tmp_path) == {"state": "running"}
    assert not list(tmp_path.glob("*.tmp"))
