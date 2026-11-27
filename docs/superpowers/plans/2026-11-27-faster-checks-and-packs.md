# Faster checks and packs: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut the reply pack from 5–10 min to about 1.5–3 min, run the BidAssist list check in parallel,
build packs early for promising tenders, and show live progress.

**Architecture:**
- **Pack:** split into an outline call followed by up to 4 parallel section calls, merged back into the
  unchanged `ResponseDraft`.
- **Limit:** one app-wide semaphore caps simultaneous AI calls at 4.
- **Jobs:** gain a progress line and a `then` hook, so a finished check can start its pack.

**Tech Stack:** Python 3.11, Flask, `concurrent.futures.ThreadPoolExecutor`, `threading.BoundedSemaphore`,
pydantic, pytest (in Docker).

**Spec:** `docs/superpowers/specs/2026-11-27-faster-checks-and-packs-design.md`

**Run tests:** `docker compose run --rm bid -m pytest -q -p no:cacheprovider [path]`

## Global Constraints

- At most 4 AI calls at once, app-wide.
- Pack: at most 4 section parts. If any part fails, the job fails and no partial pack is written.
- BidAssist batch size: 25.
- Early pack only for `fit_verdict` "strong" or "possible", and only when there is no decision yet.
- Reply documents count as "done" on the tender page only after a Go decision.
- Wording stays plain, like the rest of the app (no jargon on screen).
- `draft.json` and the pack files keep their exact current shape.

## Review Focus

1. **Early pack running, no decision yet:** Home must list the tender under Decide, not Wait.
2. **Go pressed while the early pack is still running:** no second job, and the reply shows `waiting` until
   the pack is done.
3. **The outline returns no sections (a very short RFQ):** one section call covers the whole RFQ, so the
   pack still has its clause table.
4. **A section call returns a heading the outline didn't name:** keep it, in that part's position. Never
   drop clauses.
5. **The app restarts during an early pack:** `recover` marks it failed. The tender page still offers Decide,
   and pressing Go starts a fresh pack.

---

### Task 1: App-wide AI call limit

**Files:**
- Create: `bidtriage/ai_limit.py`
- Modify: `bidtriage/gemini_analyzer.py` (`call_gemini`), `bidtriage/analyzer.py` (`call_claude`)
- Test: `tests/test_ai_limit.py`

**Interfaces:**
- Produces: `MAX_PARALLEL_AI_CALLS = 4`, `ai_slot()`, a context manager wrapping
  `threading.BoundedSemaphore(MAX_PARALLEL_AI_CALLS)`. Also a `limited(fn)` decorator applied to
  `call_gemini` and `call_claude`.

- [ ] **Step 1: Write the failing test.** `test_no_more_than_four_calls_at_once`:
  - 10 threads each call a `limited` function that records the current in-flight count and sleeps 0.05 s.
  - Assert the maximum seen is 4.
  - Assert `call_gemini.__wrapped__` exists.
- [ ] **Step 2: Run it.** `tests/test_ai_limit.py` FAILS with `ModuleNotFoundError`.
- [ ] **Step 3: Implement** `ai_limit.py`, and decorate `call_gemini` and `call_claude` with
  `@limited` (use `functools.wraps`).
- [ ] **Step 4: Run** the full suite. It PASSES, with existing tests unchanged.
- [ ] **Step 5: Commit** with message `feat: cap simultaneous AI calls at 4 app-wide`.

### Task 2: Job progress line and `then` hook

**Files:**
- Modify: `bidtriage/web/jobs.py`
- Test: `tests/test_jobs.py` (create if absent)

**Interfaces:**
- Produces:
  - `start(folder, step, work, *, sync=False, then: Callable[[], None] | None = None) -> bool`. `then`
    runs after the `done` status is written, and only on success. An exception from `then` is swallowed.
  - `set_detail(folder: Path, text: str) -> None` updates `detail` in a running status, under `_lock`.
  - The running status gains `"started_at"` (ISO seconds).
  - `progress_for(folder) -> Callable[[str], None]` returns `lambda t: set_detail(folder, t)`.

- [ ] **Step 1: Write the failing tests.**
  - `test_then_runs_after_done`: in the `then`, `read_status(folder)["state"] == "done"`.
  - `test_then_skipped_on_failure`.
  - `test_set_detail_shows_in_status`: work calls `set_detail`, and the status has `detail` while running.
    Test it in sync mode by reading the status inside the work.
- [ ] **Step 2: Run them.** They FAIL.
- [ ] **Step 3: Implement** the changes in `jobs.py`.
- [ ] **Step 4: Run** `tests/test_jobs.py` and the full suite. Both PASS.
- [ ] **Step 5: Commit** with message `feat: jobs report a progress line and can chain a follow-up`.

### Task 3: Reply pack in parallel parts

**Files:**
- Modify: `bidtriage/draft_schema.py`, `bidtriage/drafter.py`, `prompts/draft_system.md`, `draft.py`
  (`run_draft` gains `on_progress`)
- Test: `tests/test_drafter.py`

**Interfaces:**
- Consumes: `PROVIDERS[provider](system, blocks, text, schema, *, client, model, effort, label)` (as today).
- Produces, in `draft_schema.py`:
  - `SectionPlan(heading: str, where: str)`, where `where` is a description like "RFQ p.9–12, clauses 7.1–7.14".
  - `DraftOutline`: every `ResponseDraft` field except `sections`, plus `section_plan: list[SectionPlan]`.
    Build it by subclassing a shared base, so the field lists can't drift apart.
  - `SectionAnswers(sections: list[ComplianceSection])`.
- Produces, in `drafter.py`:
  - `MAX_PARTS = 4`.
  - `split_plan(plan: list[SectionPlan], parts: int) -> list[list[SectionPlan]]`: contiguous groups, sizes
    differing by at most 1, no empty groups.
  - `draft_response(..., on_progress: Callable[[str], None] | None = None)`: same return type and guards
    as today.
  - `run_draft(..., on_progress=None)` passes it through. Before writing the files, it reports
    "Building the Word and Excel files".
- **Flow:**
  1. Report "Reading the RFQ and planning the reply".
  2. Run one `DraftOutline` call with label `"reply plan"`.
  3. Split the plan.
  4. Run the parts in a `ThreadPoolExecutor(max_workers=MAX_PARTS)`. Each is one `SectionAnswers` call
     with label `"clause answers"`. The user text ends with the group's headings and `where` lines and
     "Write the clause answers for these sections only, every clause, in the RFQ's order".
  5. After each part, report "Writing clause answers: k of n parts done".
  6. Concatenate parts in group order and build a `ResponseDraft` from the outline plus sections.
  7. Run `apply_guards`.
  - An empty plan means one part with the note "the whole RFQ".
  - Any part's exception propagates, so the job fails.
- **Prompt:** `draft_system.md` gets a short "Two-step drafting" paragraph explaining the plan step and the
  section-part step.

- [ ] **Step 1: Write the failing tests.**
  - `test_split_plan`:
    - `split_plan(7 items, 4)` gives sizes `[2,2,2,1]`.
    - `split_plan(2 items, 4)` gives sizes `[1,1]`.
    - `split_plan([], 4)` gives `[]`.
  - `test_draft_is_outline_plus_parts_in_order`:
    - The fake provider returns a `DraftOutline` with 3 plan entries when given `schema is DraftOutline`.
    - For `SectionAnswers`, it returns one section per heading named in the text.
    - Assert the headings are in plan order, `rfq_number` comes from the outline, and the guards applied
      (reuse the existing `status == "review"` check).
  - `test_failing_part_fails_draft`: one part raises `AnalysisError`, so `draft_response` raises.
  - `test_empty_plan_still_gets_clauses`: exactly 1 `SectionAnswers` call, and the output has its sections.
  - `test_parts_run_in_parallel`:
    - The fake sleeps 0.2 s per part, with 4 parts.
    - The total time is under 0.6 s.
  - `test_progress_messages`: the collected messages include "planning", "4 of 4", and (from `run_draft`)
    "Building".
  - Update `test_draft_response_applies_guards` to the two-schema fake.
- [ ] **Step 2: Run** `tests/test_drafter.py`. It FAILS.
- [ ] **Step 3: Implement** the schema, drafter, prompt and `run_draft` changes.
- [ ] **Step 4: Run** the full suite. It PASSES.
- [ ] **Step 5: Commit** with message `feat: reply pack drafted as a plan plus up to 4 parallel parts`.

### Task 4: BidAssist list check in parallel

**Files:**
- Modify: `bidtriage/shortlister.py`, `shortlist.py` (`run_shortlist` gains `on_progress`)
- Test: `tests/test_shortlister.py`

**Interfaces:**
- **Batching:** `BATCH_SIZE = 25`.
- **`classify`:** `classify(..., on_progress=None)` runs batches in a `ThreadPoolExecutor(max_workers=4)`
  and reports "Checked k of n groups".
  - The result order stays the input order.
  - A failed batch still goes to `manual_check`.
  - It raises only if all batches fail.

- [ ] **Step 1: Write the failing tests.**
  - `test_batches_run_in_parallel`: the fake sleeps 0.2 s, with 4 batches. The total is under 0.6 s.
  - `test_progress_counts_groups`: the last message is "Checked 3 of 3 groups".
  - The existing `test_rows_are_batched` compares sorted batch sizes. Calls now arrive in any order.
- [ ] **Step 2: Run** the tests. They FAIL.
- [ ] **Step 3: Implement** the changes.
- [ ] **Step 4: Run** the full suite. It PASSES.
- [ ] **Step 5: Commit** with message `feat: BidAssist groups checked in parallel`.

### Task 5: Early packs, the Decision step fix and progress on screen

**Files:**
- Modify: `webapp.py` (`STEP_TEXT`, `start_bid`, `retriage_bid`, `needs_action`, `_bid_steps`,
  `show_bid`, list page routes), `bidtriage/web/templates/bid.html`, `shortlist.html`, `index.html`
- Test: `tests/test_webapp.py`

**Interfaces:**
- **Consumes:** `jobs.start(..., then=)`, `jobs.progress_for(folder)`, and `on_progress` on `run_triage`.
  `run_triage` gains it and reports "Reading N documents".
- **Early pack:**
  - Produces `maybe_start_early_pack(bid: Path) -> bool`. It starts job step `"draft_early"` when three
    things hold: the `assessment.json` `fit_verdict` is in `{"strong", "possible"}`, there is no
    `decision.json`, and there is no current pack.
  - It is passed as `then=` from every triage start.
- **Step text:**
  - `STEP_TEXT["draft"]` becomes "Making the reply documents (about 2–3 minutes)…".
  - `STEP_TEXT["draft_early"]` is "Preparing the reply documents in advance…".
- **Decision fix:**
  - In `_bid_steps`, the files count only when `decision == "Go"`.
  - In `needs_action`, a running `draft_early` with no decision lists the tender under Decide, not Wait.
  - In `_reply_state`, `draft_early` running counts as running, like `draft`.
- **Pages:** `bid.html` and `shortlist.html` show `status.detail` and the elapsed time from `started_at`
  under "Please wait".
- **Ready note:** when files exist and there is no decision, `bid.html` shows "Reply documents are ready
  (made in advance). Decide to send them." in the Decide area.

- [ ] **Step 1: Write the failing tests.** Use `sync_jobs` and fake providers as the existing webapp tests do.
  - `test_strong_check_starts_early_pack`: after the check, `status.json` ends with step `"draft_early"`
    done and the pack files exist.
  - `test_poor_check_does_not_start_pack`.
  - `test_early_pack_keeps_decide_step`: the page shows Decide as current, and Home shows the tender under
    the decide group.
  - `test_go_after_early_pack_needs_no_new_draft`: the draft provider is called once in total.
  - `test_running_early_pack_listed_under_decide`: write a running `draft_early` status by hand, and Home
    lists the tender under decide.
  - `test_progress_detail_on_page`: write a running status with `detail` "Writing clause answers: 2 of 4
    parts done", and the page contains it.
  - `test_restart_during_early_pack`: after `recover`, the page offers Decide, and Go starts a new `draft`
    job.
- [ ] **Step 2: Run** `tests/test_webapp.py`. It FAILS.
- [ ] **Step 3: Implement** the changes.
- [ ] **Step 4: Run** the full suite. It PASSES.
- [ ] **Step 5: Commit** with message `feat: packs start early for promising tenders; live progress on screen`.

### Task 6: Check thinking level, and real timings

**Files:**
- Possibly modify: `triage.py` (`run_triage` effort default for Gemini)
- Scratch script in the session scratchpad, not committed

- [ ] **Step 1:** On 2–3 past tenders in `data/bids`, run `run_triage` with Gemini at `effort="medium"`
  and at `"high"`. Record the time, `fit_verdict` and the main risk headings.
- [ ] **Step 2:** Switch the Gemini check default to medium only if `fit_verdict` matches on every tender
  and the main risks match. Otherwise leave it.
- [ ] **Step 3:** Time one real pack, old way against new way, on the same tender. Report both numbers.
- [ ] **Step 4:** Run the full suite. It PASSES.
- [ ] **Step 5:** Commit if anything changed. Message: `perf: tender check thinks at medium on Gemini`.

### Task 7: Ship

- [ ] **Step 1:** Update the `README` timings, and the `docs/architecture.html` flow (add the early pack).
- [ ] **Step 2:** Run the full suite, rebuild local web (`docker compose up -d --build web`), and run
  `deploy-azure.ps1`.
- [ ] **Step 3:** Check that the Azure site starts: the API returns 200 with the key.
- [ ] **Step 4:** Commit, fast-forward `main`, and push both branches.
