# Faster tender checks and reply packs: design

## Why

Waiting on the AI hurts in three ways: people sit watching the screen, BD's reply to the customer goes out
later, and the app feels slow. Today the reply pack takes about 5–10 minutes, a single tender check takes
1–2 minutes, and a BidAssist list is checked one group of 60 tenders after another.

## Goals

- Make the reply pack much faster (target: about 1.5–3 minutes instead of 5–10).
- Usually have the pack ready before Mahadevan presses "Go", so Go → BD's reply has nothing to wait for.
- Make the BidAssist list check faster.
- Show what the AI is doing while people wait, not only "working…".

## Non-goals

- No change to what goes into the pack or how it is laid out.
- No paid AI plan. This stays on the free Gemini tier, with Claude as the existing option.

## Anti-goals (a failure even if it is faster)

- A pack with clauses quietly missing. If any part fails, the whole pack fails visibly, as it does today.
- Hitting the free tier so hard that everything starts failing with "busy" errors.
- The tender page skipping the Decision step because a pack already exists.

## Approaches considered

- **A. Faster steps only:** split the pack, run the list in parallel, maybe think less on the check.
- **B. A plus early packs:** start the pack as soon as the check looks promising.
- **C. B plus visible progress.** **Chosen**, because it removes the wait at Go, shortens what is left, and
  makes the remaining wait readable.

## Design

### 1. Reply pack in parallel parts (`bidtriage/drafter.py`)

- **Step 1, outline (one call):**
  - Writes everything in `ResponseDraft` except the clause answers: buyer details, dates, form rows, price
    lines, required documents, pre-bid queries and declarations.
  - Also returns the list of the RFQ's sections, each with a short note on where it is (document, pages
    or clause range), so the parts know what to cover.
- **Step 2, clause answers (up to 4 calls at the same time):**
  - The sections are split into up to 4 groups of similar size.
  - Each call gets the same documents and instructions, plus "write the clause answers for these sections
    only", and returns `list[ComplianceSection]`.
- **Merge:**
  - Parts are joined in the outline's section order into one `ResponseDraft`.
  - Then `apply_guards` runs as today.
  - `draft.json` and the documents come out exactly as before.
- **Failure:** if any part fails after its retries and model fallbacks, the job fails with a clear message.
  No partial pack is written.
- **Providers:** works the same for Gemini and Claude, through the existing `call_gemini` / `call_claude`.
- **Prompt:** `prompts/draft_system.md` gets a short note for each mode (outline / section part).

### 2. A shared limit on parallel AI calls

- **Limit:** at most 4 AI calls at once across the whole app, enforced in one place both providers go
  through, so several early packs plus a list check can't flood the free tier.
- **Order:** extra calls wait their turn.

### 3. BidAssist list check in parallel (`bidtriage/shortlister.py`)

- **Groups:** batch size goes from 60 to 25, and groups run in parallel under the shared limit.
- **Failures:** a failed group still sends only its tenders to "check by hand", as today.

### 4. Single tender check

- **Test first:** compare Gemini "think medium" against "think hard" on 2–3 past tenders in `data/bids`.
- **Switch rule:** switch the default only if the verdict (`fit_verdict`) and the main risks match.
  Otherwise keep "hard" and say so.
- **Effect:** saves roughly 30–60 seconds; it is not the main win.

### 5. Early packs (`webapp.py`)

- **Trigger:** when a tender check finishes with `fit_verdict` "strong" or "possible", the pack job starts
  automatically. It is the same draft job, run with the bid's own provider.
- **Wait for the shared limit:** packs started early stay behind the same 4-call limit.
- **Status on the page:** while it runs, the page says "Preparing reply documents in advance". Re-checking
  and remaking stay disabled while any job runs, as today.
- **Decision step fix:** the steps and Home lists treat reply documents as "done" only after a Go decision.
  Before that, the page still shows Decide, and adds "reply documents are ready" once they are.
- **Go:**
  - If the pack is current, the reply can be drafted at once.
  - If it is still running, the reply waits for it (today's `waiting` state).
  - If it is outdated (re-checked since), a fresh one starts (today's behaviour).
- **No-Go:** the pack simply stays unused.

### 6. Visible progress

- **Callback:** jobs get a small `progress(text)` callback that writes a `detail` line into `status.json`.
- **Draft steps:** "Reading the RFQ and planning the reply" → "Writing clause answers: 2 of 4 parts done" →
  "Building the Word and Excel files".
- **List check steps:** "Checked 3 of 5 groups".
- **Check steps:** "Reading N documents".
- **Display:** the tender and list pages already reload every 5 seconds while running. They show the
  detail line under "Please wait", plus how long the job has been running.

## Tests

- **Draft:**
  - The split draft merges parts in the outline's order.
  - One failing part fails the whole draft.
  - Calls really run in parallel and stay under the limit.
- **List check:** groups run in parallel, and one failed group goes to check-by-hand.
- **Early pack:**
  - Starts for strong/possible and not for poor/unclear.
  - The Decision step is not skipped.
- **Progress:** the progress text reaches `status.json` and the page.
- **Existing tests:** must keep passing.

## Left to the builder

- Exact batch size and group-splitting rule, within the numbers above.
- Exact wording of progress lines, kept in the app's plain style.
- Before and after timing on one real past tender, reported back.
