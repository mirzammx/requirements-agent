import triage
from tests.fixtures import sample_assessment


def _run(monkeypatch, tmp_path, provider, **kw):
    seen = {}
    (tmp_path / "email.txt").write_text("Subject: AHRU\n\nCheck.", encoding="utf-8")
    fake = lambda *a, **k: seen.update(k) or sample_assessment()
    monkeypatch.setattr(triage, "analyze_gemini", fake)
    monkeypatch.setattr(triage, "analyze", fake)
    triage.run_triage(tmp_path, provider=provider, out_dir=tmp_path / "card", **kw)
    return seen["effort"]


def test_gemini_check_thinks_medium_by_default(monkeypatch, tmp_path):
    # measured on 3 past tenders: same verdict and main risks as "high", up to 40% faster
    assert _run(monkeypatch, tmp_path, "gemini") == "medium"


def test_claude_check_keeps_high_and_explicit_effort_wins(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, "claude") == "high"
    assert _run(monkeypatch, tmp_path, "gemini", effort="high") == "high"
