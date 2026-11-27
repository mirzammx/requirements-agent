from datetime import date

import pytest

import draft as draft_cli
from bidtriage import drafter
from bidtriage.draft_schema import ClauseResponse, ComplianceSection
from bidtriage.drafter import draft_response, draft_user_text
from bidtriage.models import Bid
from bidtriage.profile import PROFILE_KEYS
from tests.draft_fixtures import sample_draft
from tests.fixtures import sample_assessment

TODAY = date(2026, 10, 26)
BID = Bid(subject="AHRU Power Supply Requirement- HAL HYDERABAD", sender="imran", date="7 Oct", body="Check.")
PROFILE = {k: "" for k in PROFILE_KEYS} | {"company_name": "Rug-Rel Components & Systems Pvt Ltd"}


def test_user_text_contains_assessment_and_profile():
    text = draft_user_text(BID, [], [], sample_assessment(), PROFILE, TODAY)
    assert "2026-10-26" in text
    assert "HAL/HYD/IMM-INDG/M1/PSM-AHRU/2026/01" in text
    assert "100 ms hold-up" in text
    assert "Rug-Rel Components & Systems Pvt Ltd" in text
    assert '"gstin": ""' in text


def test_draft_response_applies_guards(monkeypatch):
    seen = []
    inner = None

    def fake_call(system, blocks, text, schema, **kwargs):
        seen.append({**kwargs, "schema": schema, "system": system})
        return inner(system, blocks, text, schema, **kwargs)

    monkeypatch.setitem(drafter.PROVIDERS, "claude", fake_call)
    inner = _two_step(_plan(1))
    out = draft_response(BID, [], [], sample_assessment(), provider="claude", today=TODAY, profile=PROFILE)
    assert out.sections[0].clauses[0].status == "review"
    assert [s["schema"].__name__ for s in seen] == ["DraftOutline", "SectionAnswers"]
    assert all(s["model"] == "claude-opus-5-5" for s in seen)
    assert "never" in seen[0]["system"].lower() and "price" in seen[0]["system"].lower()


@pytest.fixture
def bid_and_card(tmp_path):
    bid = tmp_path / "bid"
    bid.mkdir()
    (bid / "email.txt").write_text("Subject: AHRU\n\nCheck.", encoding="utf-8")
    card = tmp_path / "card"
    card.mkdir()
    (card / "assessment.json").write_text(sample_assessment().model_dump_json(), encoding="utf-8")
    return bid, card


def test_cli_writes_response_files(monkeypatch, bid_and_card):
    bid, card = bid_and_card
    monkeypatch.setattr(draft_cli, "draft_response", lambda *a, **k: sample_draft())
    assert draft_cli.main([str(bid), "--card", str(card)]) == 0
    names = sorted(p.name for p in (card / "response").iterdir())
    assert names == ["Checklist.md", "Compliance_Statement.docx", "Declarations.docx", "PreBid_Queries.docx",
                     "Price_Bid.xlsx", "Technical_Compliance.docx", "draft.json", "summary.json"]


def test_cli_missing_card_errors(tmp_path, capsys, bid_and_card):
    bid, _ = bid_and_card
    assert draft_cli.main([str(bid), "--card", str(tmp_path / "nope")]) == 1
    assert "error:" in capsys.readouterr().err


def test_cli_effort_defaults_low_for_gemini_high_for_claude(monkeypatch, bid_and_card):
    bid, card = bid_and_card
    seen = []
    monkeypatch.setattr(draft_cli, "draft_response", lambda *a, **k: seen.append(k["effort"]) or sample_draft())
    draft_cli.main([str(bid), "--card", str(card), "--provider", "gemini"])
    draft_cli.main([str(bid), "--card", str(card)])
    draft_cli.main([str(bid), "--card", str(card), "--provider", "gemini", "--effort", "high"])
    assert seen == ["low", "high", "high"]

def test_draft_saved_before_rendering_and_write_error_reported(monkeypatch, capsys, bid_and_card):
    bid, card = bid_and_card
    monkeypatch.setattr(draft_cli, "draft_response", lambda *a, **k: sample_draft())

    def locked(*a, **k):
        raise PermissionError("Technical_Compliance.docx is open in Word")

    monkeypatch.setattr(draft_cli, "build_technical_compliance", locked)
    assert draft_cli.main([str(bid), "--card", str(card)]) == 1
    assert (card / "response" / "draft.json").is_file()
    err = capsys.readouterr().err
    assert "error:" in err and "--from-draft" in err


def test_from_draft_rerenders_without_model_call(monkeypatch, bid_and_card):
    bid, card = bid_and_card
    (card / "response").mkdir()
    saved = card / "response" / "draft.json"
    saved.write_text(sample_draft().model_dump_json(), encoding="utf-8")

    def no_model(*a, **k):
        raise AssertionError("model called")

    monkeypatch.setattr(draft_cli, "draft_response", no_model)
    assert draft_cli.main([str(bid), "--card", str(card), "--from-draft", str(saved)]) == 0
    assert (card / "response" / "Technical_Compliance.docx").is_file()

def test_rebuild_removes_documents_no_longer_needed(monkeypatch, bid_and_card):
    bid, card = bid_and_card
    resp = card / "response"
    resp.mkdir()
    (resp / "Compliance_Statement.docx").write_bytes(b"stale form from an earlier draft")
    d = sample_draft()
    d.compliance_form_rows = []
    saved = resp / "draft.json"
    saved.write_text(d.model_dump_json(), encoding="utf-8")
    summary = draft_cli.run_draft(bid, card, from_draft=saved)
    assert summary["Compliance_Statement.docx"] is None
    assert not (resp / "Compliance_Statement.docx").exists()


def test_pack_write_error_message_includes_cause(monkeypatch, bid_and_card):
    bid, card = bid_and_card
    monkeypatch.setattr(draft_cli, "draft_response", lambda *a, **k: sample_draft())

    def locked(*a, **k):
        raise PermissionError("Technical_Compliance.docx is open in Word")

    monkeypatch.setattr(draft_cli, "build_technical_compliance", locked)
    with pytest.raises(draft_cli.PackWriteError, match="open in Word"):
        draft_cli.run_draft(bid, card)

# ---- two-step drafting: a plan, then up to 4 parallel parts ----

import re
import threading
import time

from bidtriage.analyzer import AnalysisError
from bidtriage.draft_schema import DraftOutline, SectionAnswers, SectionPlan
from bidtriage.drafter import split_plan


def _plan(n):
    return [SectionPlan(heading=f"Part-{i}", where=f"p.{i}") for i in range(n)]


def _outline(plan):
    data = sample_draft().model_dump()
    data.pop("sections")
    return DraftOutline(**data, section_plan=plan)


def _two_step(plan, *, calls=None, delay=0.0, fail_on=None, status="complied"):
    lock = threading.Lock()

    def call(system, blocks, text, schema, **kwargs):
        if schema is DraftOutline:
            return _outline(plan)
        assert schema is SectionAnswers
        heads = re.findall(r"^- (Part-\d+|the whole RFQ)", text, re.M)
        with lock:
            if calls is not None:
                calls.append(heads)
        time.sleep(delay)
        if fail_on and fail_on in heads:
            raise AnalysisError("Gemini is overloaded")
        return SectionAnswers(sections=[ComplianceSection(heading=h, clauses=[
            ClauseResponse(ref="1", requirement="QMS per AS9100", status=status, response="Complied",
                           source="p.1")]) for h in heads])
    return call


def test_split_plan():
    assert [len(g) for g in split_plan(_plan(7), 4)] == [2, 2, 2, 1]
    assert [len(g) for g in split_plan(_plan(2), 4)] == [1, 1]
    assert split_plan([], 4) == []
    assert [s.heading for g in split_plan(_plan(9), 4) for s in g] == [f"Part-{i}" for i in range(9)]


def test_draft_is_outline_plus_parts_in_order(monkeypatch):
    monkeypatch.setitem(drafter.PROVIDERS, "claude", _two_step(_plan(6)))
    out = draft_response(BID, [], [], sample_assessment(), provider="claude", today=TODAY, profile=PROFILE)
    assert [s.heading for s in out.sections] == [f"Part-{i}" for i in range(6)]
    assert out.rfq_number == sample_draft().rfq_number
    assert out.sections[0].clauses[0].status == "review"     # guards still applied (AS9100 not in profile)


def test_failing_part_fails_draft(monkeypatch):
    monkeypatch.setitem(drafter.PROVIDERS, "claude", _two_step(_plan(4), fail_on="Part-2"))
    with pytest.raises(AnalysisError):
        draft_response(BID, [], [], sample_assessment(), provider="claude", today=TODAY, profile=PROFILE)


def test_empty_plan_still_gets_clauses(monkeypatch):
    calls = []
    monkeypatch.setitem(drafter.PROVIDERS, "claude", _two_step([], calls=calls))
    out = draft_response(BID, [], [], sample_assessment(), provider="claude", today=TODAY, profile=PROFILE)
    assert calls == [["the whole RFQ"]]
    assert len(out.sections) == 1


def test_parts_run_in_parallel(monkeypatch):
    monkeypatch.setitem(drafter.PROVIDERS, "claude", _two_step(_plan(4), delay=0.2))
    start = time.monotonic()
    draft_response(BID, [], [], sample_assessment(), provider="claude", today=TODAY, profile=PROFILE)
    assert time.monotonic() - start < 0.6


def test_progress_messages(monkeypatch, bid_and_card):
    bid, card = bid_and_card
    monkeypatch.setitem(drafter.PROVIDERS, "claude", _two_step(_plan(8)))
    seen = []
    draft_cli.run_draft(bid, card, on_progress=seen.append)
    assert "planning" in seen[0].lower()
    assert any("4 of 4" in m for m in seen)
    assert "Building" in seen[-1]


def test_empty_part_fails_draft(monkeypatch):
    inner = _two_step(_plan(4))

    def call(system, blocks, text, schema, **kwargs):
        if schema is SectionAnswers and "Part-2" in text:
            return SectionAnswers(sections=[])
        return inner(system, blocks, text, schema, **kwargs)

    monkeypatch.setitem(drafter.PROVIDERS, "claude", call)
    with pytest.raises(AnalysisError, match="no clause answers"):
        draft_response(BID, [], [], sample_assessment(), provider="claude", today=TODAY, profile=PROFILE)
