"""Draft a bid response in two steps, then the code guards.

Step 1 (one call) writes everything except the clause answers and lists the RFQ's sections.
Step 2 writes the clause answers in up to MAX_PARTS calls at the same time, one group of sections each.
The parts are joined in the RFQ's order into one ResponseDraft. If any part fails, the whole draft fails:
a pack with clauses missing is worse than no pack.
"""

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Callable

from bidtriage.analyzer import DEFAULT_MODEL, PROMPTS_DIR, AnalysisError, call_claude, user_text
from bidtriage.attachments import Skipped
from bidtriage.draft_schema import DraftOutline, ResponseDraft, SectionAnswers, SectionPlan
from bidtriage.gemini_analyzer import DEFAULT_GEMINI_MODEL, call_gemini
from bidtriage.guards import apply_guards
from bidtriage.models import Bid
from bidtriage.profile import load_profile
from bidtriage.schema import BidAssessment

PROVIDERS = {"claude": call_claude, "gemini": call_gemini}
DEFAULT_MODELS = {"claude": DEFAULT_MODEL, "gemini": DEFAULT_GEMINI_MODEL}
MAX_PARTS = 4

PLAN_STEP = ("This is step 1 of 2. Fill in everything except the clause answers, and list in `section_plan` "
             "every section of the RFQ that has clauses to answer, in the RFQ's order, saying where each is. "
             "The clause answers are written in step 2.")


def draft_user_text(bid: Bid, blocks: list[dict], skipped: list[Skipped], assessment: BidAssessment,
                    profile: dict[str, str], today: date) -> str:
    return (
        f"{user_text(bid, blocks, skipped, today)}\n\n"
        "# Triage assessment of this bid\n\n"
        f"{assessment.model_dump_json(indent=2)}\n\n"
        "# Rug-Rel company profile (empty value = unknown, never assert it)\n\n"
        f"{json.dumps(profile, indent=2, ensure_ascii=False)}\n\n"
        "Draft the response for this bid."
    )


def split_plan(plan: list[SectionPlan], parts: int) -> list[list[SectionPlan]]:
    """Contiguous groups (so the RFQ's order is kept), sizes differing by at most one, none empty."""
    n = min(parts, len(plan))
    if n == 0:
        return []
    size, extra = divmod(len(plan), n)
    groups, i = [], 0
    for k in range(n):
        step = size + (1 if k < extra else 0)
        groups.append(plan[i:i + step])
        i += step
    return groups


def part_text(base: str, group: list[SectionPlan]) -> str:
    lines = "\n".join(f"- {s.heading} ({s.where})" if s.where else f"- {s.heading}" for s in group)
    return (f"{base}\n\nThis is step 2: write the clause answers (`sections`) for these sections only, every "
            f"clause in them, in the RFQ's order:\n{lines}")


def draft_response(bid: Bid, blocks: list[dict], skipped: list[Skipped], assessment: BidAssessment, *,
                   provider: str = "claude", model: str | None = None, effort: str = "high",
                   today: date | None = None, profile: dict[str, str] | None = None,
                   client=None, on_progress: Callable[[str], None] | None = None) -> ResponseDraft:
    report = on_progress or (lambda _text: None)
    profile = profile if profile is not None else load_profile()
    system = (PROMPTS_DIR / "draft_system.md").read_text(encoding="utf-8")
    base = draft_user_text(bid, blocks, skipped, assessment, profile, today or date.today())
    call = PROVIDERS[provider]
    opts = {"client": client, "model": model or DEFAULT_MODELS[provider], "effort": effort}

    report("Reading the RFQ and planning the reply")
    outline = call(system, blocks, f"{base}\n\n{PLAN_STEP}", DraftOutline, label="reply plan", **opts)
    groups = split_plan(outline.section_plan, MAX_PARTS) or [[SectionPlan(heading="the whole RFQ", where="")]]

    report(f"Writing clause answers: 0 of {len(groups)} parts done")
    results: list[SectionAnswers | None] = [None] * len(groups)
    with ThreadPoolExecutor(max_workers=MAX_PARTS) as pool:
        futures = {pool.submit(call, system, blocks, part_text(base, g), SectionAnswers,
                               label="clause answers", **opts): i for i, g in enumerate(groups)}
        for done, future in enumerate(as_completed(futures), 1):
            part = future.result()   # a failed part fails the whole draft
            if not part.sections:
                # a part that answers nothing would leave its sections silently missing from the pack
                heads = ", ".join(s.heading for s in groups[futures[future]])
                raise AnalysisError(f"the AI returned no clause answers for: {heads}. Please try again.")
            results[futures[future]] = part
            report(f"Writing clause answers: {done} of {len(groups)} parts done")

    data = outline.model_dump(exclude={"section_plan"})
    data["sections"] = [s for r in results for s in r.sections]
    return apply_guards(ResponseDraft.model_validate(data), profile)
