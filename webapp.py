"""Local web app: buttons for shortlist -> fetch -> triage -> decision -> response -> download.

Run in Docker:  docker compose up web   then open http://localhost:8010

Who decides what:
- BD, on a shortlist: Fetch documents / Skip for each candidate tender (no bid decision yet).
- Mahadevan, on a bid's triage card: Go / No-go / Ask, after the full RFQ has been read.
"""

import hmac
import io
import json
import os
import re
import shutil
import threading
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from flask import (Flask, Response, abort, jsonify, redirect, render_template, request, send_file, send_from_directory,
                   url_for)
from werkzeug.security import safe_join
from werkzeug.utils import secure_filename

import draft
import shortlist
import triage
from bidtriage.email_loader import load_bid
from bidtriage.gem import GemError, bid_numbers_in_pdf, fetch_gem_document, gem_document_link
from bidtriage.intake import classify_mail, load_intake_settings
from bidtriage.render import CSS
from bidtriage.reply import build_reply
from bidtriage.schema import BidAssessment
from bidtriage.shortlist_out import EXTRA_CSS
from bidtriage.web import jobs

ROOT = Path(__file__).resolve().parent
ID_RE = re.compile(r"^\d{8}-[0-9a-f]{6}$")
TENDER_ACTIONS = ("Fetch", "Skip", "Clear")  # BD, on the shortlist (Clear = undo)
BID_DECISIONS = ("Go", "No-go", "Ask")       # Mahadevan, on the triage card
CANDIDATE_CATEGORIES = ("sbu2_power", "manual_check")
EMAIL_SUFFIXES = {".msg", ".eml"}
STEP_TEXT = {
    "triage": "Reading the RFQ and writing the summary (about a minute)…",
    "draft": "Making the reply documents (about 2–3 minutes)…",
    "draft_early": "Preparing the reply documents in advance, so they are ready if you decide to bid…",
    "shortlist": "Sorting the BidAssist list (about a minute)…",
}
EARLY_PACK_VERDICTS = {"strong", "possible"}
ADVANCE_MARKER = "made_in_advance.txt"


def _clean_title(text: str) -> str:
    """BidAssist starts every title with "Category: "; it only adds noise."""
    return re.sub(r"^\s*Category:\s*", "", text or "")


def _step_text(s: dict) -> str:
    step = s["status"].get("step", "")
    if step == "draft_early" and s.get("decision"):
        step = "draft"   # decided while the early pack was being made: it is now simply the pack
    return STEP_TEXT.get(step, "Working…")


def _elapsed(status: dict) -> str:
    """'running for 1 min 20 s' from the job's start time, or '' if unknown."""
    try:
        secs = int((datetime.now() - datetime.fromisoformat(status["started_at"])).total_seconds())
    except (KeyError, TypeError, ValueError):
        return ""
    if secs < 0:
        return ""
    return f"running for {secs // 60} min {secs % 60} s" if secs >= 60 else f"running for {secs} s"
FILE_NOTES = {"Technical_Compliance.docx": "Mahadevan fills the yellow gaps",
              "Compliance_Statement.docx": "The buyer's form: check it, fill the gaps",
              "Price_Bid.xlsx": "BD types the prices in the yellow cells",
              "Declarations.docx": "Print on letterhead and sign",
              "PreBid_Queries.docx": "Questions to send the buyer",
              "Checklist.md": "List of everything to send"}
DECISION_LABELS = {"Go": "Yes, bid", "No-go": "No", "Ask": "Need more info"}


def _unique_name(original: str, taken: set[str]) -> str:
    """A safe file name that keeps the extension (even for non-English names) and never overwrites."""
    suffix = Path(original).suffix.lower()
    suffix = suffix if suffix[1:].isalnum() else ""
    stem = secure_filename(Path(original).stem) or "upload"
    name, n = f"{stem}{suffix}", 2
    while name in taken:
        name, n = f"{stem}_{n}{suffix}", n + 1
    return name


def _new_id() -> str:
    return f"{datetime.now():%Y%m%d}-{uuid.uuid4().hex[:6]}"


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# Home's to-do tables, in the order the work flows (problems first so they are seen).
TODO_GROUPS = [
    {"id": "problem", "title": "Something went wrong", "who": "Problem", "hint": "Open it and press Try again."},
    {"id": "check", "title": "Check or skip", "who": "BD", "hint": "New tenders from BidAssist: get the RFQ, or skip."},
    {"id": "rfq", "title": "Get the RFQ", "who": "BD",
     "hint": "GeM tenders: one click downloads the RFQ. Other sites: download it there, then upload it."},
    {"id": "decide", "title": "Decide: bid or not", "who": "Mahadevan", "hint": "The AI summary is ready to read."},
    {"id": "documents", "title": "Make reply documents", "who": "BD", "hint": "Decision was Yes, bid."},
    {"id": "send", "title": "Send the reply", "who": "You", "hint": "The reply to BD is in (or going to) your Outlook Drafts."},
    {"id": "wait", "title": "In progress", "who": "Wait", "hint": "Nothing to do; these finish by themselves."},
]


def _default_provider() -> str:
    return "gemini" if os.environ.get("GEMINI_API_KEY") and not os.environ.get("ANTHROPIC_API_KEY") else "claude"


def _days_key(item: dict):
    d = item.get("days_left")
    return (0, d) if d is not None and d >= 0 else (1, -(d or 0)) if d is not None else (2, 0)


def create_app(data_dir: Path = ROOT / "data", samples_dir: Path = ROOT / "samples", sync_jobs: bool = False,
               allowed_hosts: set[str] = frozenset({"localhost:8010", "127.0.0.1:8010"}),
               intake_settings: dict | None = None, api_key: str = "", early_packs: bool = True):
    app = Flask(__name__, template_folder=str(ROOT / "bidtriage" / "web" / "templates"))
    app.config.update(MAX_CONTENT_LENGTH=50 * 1024 * 1024, SYNC_JOBS=sync_jobs, EARLY_PACKS=early_packs)
    data_dir = Path(data_dir)
    bids_dir, lists_dir = data_dir / "bids", data_dir / "shortlists"
    settings = intake_settings or load_intake_settings()
    for d in (bids_dir, lists_dir):
        if d.is_dir():
            jobs.recover([p for p in d.iterdir() if p.is_dir()])
    allowed_origins = {f"{scheme}://{h}" for h in allowed_hosts for scheme in ("http", "https")}

    @app.before_request
    def same_origin_only():
        # Another website open in the browser must not drive this app (paid AI calls) or read it
        # (DNS rebinding): require our own Host, and our own Origin/Referer on any POST that sends one.
        if request.host not in allowed_hosts:
            abort(400)
        # On Azure the pages sit behind company sign-in, but the mail watcher's API is left open to it,
        # so the API needs the watcher's secret key instead.
        if api_key and request.path.startswith("/api/") and not hmac.compare_digest(
                request.headers.get("X-BidDesk-Key", ""), api_key):
            abort(401)
        if request.method == "POST":
            origin = request.headers.get("Origin") or ""
            referer = request.headers.get("Referer") or ""
            if origin and origin not in allowed_origins:
                abort(403)
            if not origin and referer and not any(referer.startswith(o + "/") for o in allowed_origins):
                abort(403)

    @app.context_processor
    def common():
        return {"css": CSS + EXTRA_CSS, "providers": ("claude", "gemini"), "default_provider": _default_provider(),
                "decision_labels": DECISION_LABELS}

    # ---------------------------------------------------------------- data helpers

    def folder(kind_dir: Path, item_id: str) -> Path:
        path = kind_dir / item_id
        if not ID_RE.match(item_id) or not path.is_dir():
            abort(404)
        return path

    def samples() -> list[str]:
        if not Path(samples_dir).is_dir():
            return []
        return sorted(p.name for p in Path(samples_dir).iterdir() if p.is_dir())

    def shortlist_items(run: Path) -> list[dict]:
        items = _read_json(run / "result" / "shortlist.json", [])
        if any("detail_url" not in i for i in items):
            items = _add_detail_urls(run, items)  # list saved by an older version of the app
        return items

    def bid_state(bid: Path) -> dict:
        """Everything the pages need to know about where a bid stands."""
        meta = _read_json(bid / "meta.json", {"id": bid.name, "title": bid.name})
        response = bid / "card" / "response"
        summary = _read_json(response / "summary.json", {})
        files = [{"name": n, "count": c, "note": FILE_NOTES.get(n, ""), "exists": (response / n).is_file()}
                 for n, c in summary.items() if c is not None or n == "Checklist.md"]
        state = {
            "meta": meta,
            "status": jobs.read_status(bid),
            "has_card": (bid / "card" / "card.html").is_file(),
            "can_draft": (bid / "card" / "assessment.json").is_file(),
            "decision": _read_json(bid / "decision.json", {}).get("decision", ""),
            "files": files,
            "has_files": any(f["exists"] for f in files),
            "has_saved_draft": (response / "draft.json").is_file(),
            "mail": meta.get("mail"),
        }
        state["pack_current"] = state["has_files"] and _pack_is_current(bid)
        # A pack made in advance only counts once someone says "Yes, bid" (or for a bid with no AI summary).
        in_advance = (response / ADVANCE_MARKER).is_file()
        state["in_advance"] = in_advance
        state["files_count"] = state["has_files"] and (
            state["decision"] == "Go" or not state["can_draft"]
            or (not in_advance and state["decision"] != "No-go"))   # asked for by hand: show them
        # A failed advance pack is not a problem unless the decision is Go: nobody asked for it yet.
        st = state["status"]
        state["quiet_failure"] = (st.get("state") == "failed" and st.get("step") == "draft_early"
                                  and state["decision"] != "Go")
        state["reply"] = _reply_state(bid, state)
        state["steps"], state["next_action"] = _bid_steps(state)
        return state

    def listing(kind_dir: Path) -> list[dict]:
        if not kind_dir.is_dir():
            return []
        items = [{**_read_json(p / "meta.json", {"id": p.name, "title": p.name}), "status": jobs.read_status(p)}
                 for p in kind_dir.iterdir() if p.is_dir() and ID_RE.match(p.name)]
        return sorted(items, key=lambda m: m.get("created", ""), reverse=True)

    def all_bids() -> list[dict]:
        if not bids_dir.is_dir():
            return []
        states = [bid_state(p) for p in bids_dir.iterdir() if p.is_dir() and ID_RE.match(p.name)]
        return sorted(states, key=lambda s: s["meta"].get("created", ""), reverse=True)

    def bids_for_tenders(run_id: str) -> dict[str, str]:
        """tender_id -> bid id, for bids started from this shortlist."""
        found = {}
        for s in all_bids():
            source = s["meta"].get("source") or {}
            if source.get("shortlist") == run_id and source.get("tender_id"):
                found.setdefault(source["tender_id"], s["meta"]["id"])
        return found

    def needs_action() -> list[dict]:
        actions = []
        for run in listing(lists_dir):
            run_dir = lists_dir / run["id"]
            if run["status"].get("state") != "done":
                continue
            decisions = _read_json(run_dir / "decisions.json", {})
            started = bids_for_tenders(run["id"])
            for t in sorted((i for i in shortlist_items(run_dir) if i["category"] in CANDIDATE_CATEGORIES),
                            key=_days_key):
                if t.get("days_left") is not None and t["days_left"] < 0:
                    continue  # closed: nothing to do
                choice = decisions.get(t["tender_id"])
                if not choice:
                    actions.append({"group": "check", "who": "BD", "what": "Check or skip", "title": _clean_title(t["summary"]),
                                    "detail": f"{t['authority']} · {_closes(t)}",
                                    "href": url_for("show_shortlist", run_id=run["id"]) + "#" + _anchor(t["tender_id"]),
                                    "button": "Open list"})
                elif choice == "Fetch" and t["tender_id"] not in started:
                    on_gem = bool(gem_document_link(t.get("detail_url", "")))
                    actions.append({"group": "rfq", "who": "BD", "what": "Get the RFQ", "title": _clean_title(t["summary"]),
                                    "detail": f"{t['authority']} · {_closes(t)}"
                                              + ("" if on_gem else " · not on GeM: download it from the tender site"),
                                    "href": url_for("new_bid", shortlist=run["id"], tender=t["tender_id"]),
                                    "button": "Get RFQ & check" if on_gem else "Upload",
                                    # GeM: one click downloads the document and starts the AI summary
                                    "post": {"shortlist": run["id"], "tender": t["tender_id"]} if on_gem else None})
        for s in all_bids():
            m, st = s["meta"], s["status"].get("state")
            href = url_for("show_bid", bid_id=m["id"])
            early = st == "running" and s["status"].get("step") == "draft_early"
            if early and s["can_draft"] and not s["decision"]:
                # the pack is being made in advance; the decision does not wait for it
                actions.append({"group": "decide", "who": "Mahadevan", "what": "Decide: bid or not", "title": m["title"],
                                "detail": "AI summary is ready · reply documents being prepared in advance",
                                "href": href + "#decide", "button": "Read summary"})
            elif st == "running":
                actions.append({"group": "wait", "who": "Wait", "what": _step_text(s),
                                "title": m["title"], "detail": "", "href": href, "button": "Open"})
            elif st == "failed" and not s["quiet_failure"]:
                actions.append({"group": "problem", "who": "Problem", "what": "Something went wrong",
                                "title": m["title"], "detail": s["status"].get("error", ""), "href": href,
                                "button": "Open"})
            elif s["can_draft"] and not s["decision"]:
                actions.append({"group": "decide", "who": "Mahadevan", "what": "Decide: bid or not", "title": m["title"],
                                "detail": "AI summary is ready", "href": href + "#decide", "button": "Read summary"})
            elif s["decision"] == "Go" and not s["has_files"]:
                actions.append({"group": "documents", "who": "BD", "what": "Make the reply documents", "title": m["title"],
                                "detail": "Decision: Yes, bid", "href": href + "#response", "button": "Open"})
            elif s["reply"]["state"] == "due":
                actions.append({"group": "send", "who": "You", "what": "Reply is ready for Outlook", "title": m["title"],
                                "detail": "The mail helper will put it in your Outlook Drafts (start it if it is not running)",
                                "href": href + "#decide", "button": "Open"})
            elif s["reply"]["state"] == "drafted" and _within_days(s["reply"].get("drafted_at", ""), 3):
                actions.append({"group": "send", "who": "You", "what": "Send the reply from Outlook Drafts",
                                "title": m["title"], "detail": f"Put in Drafts on {s['reply']['drafted_at']}",
                                "href": href + "#decide", "button": "Open"})
        return actions

    def provider_arg() -> str:
        p = request.form.get("provider", "")
        return p if p in ("claude", "gemini") else _default_provider()

    def tender_from(run_id: str, tender_id: str) -> dict | None:
        if not run_id or not tender_id or not ID_RE.match(run_id) or not (lists_dir / run_id).is_dir():
            return None
        return next((t for t in shortlist_items(lists_dir / run_id) if t["tender_id"] == tender_id), None)

    # ---------------------------------------------------------------- overview + lists

    @app.get("/")
    def index():
        actions = needs_action()
        todo = [{**g, "rows": [a for a in actions if a["group"] == g["id"]]} for g in TODO_GROUPS]
        return render_template("index.html", active="overview", todo=[g for g in todo if g["rows"]],
                               shortlists=listing(lists_dir)[:5], bids=all_bids()[:5])

    @app.get("/shortlists")
    def list_shortlists(error: str = "", status: int = 200):
        return render_template("shortlists.html", active="shortlists", shortlists=listing(lists_dir),
                               error=error), status

    @app.get("/bids")
    def list_bids():
        return render_template("bids.html", active="bids", bids=all_bids())

    @app.get("/bids/new")
    def new_bid(error: str = "", status: int = 200, form: dict | None = None):
        form = form or {}
        run_id = request.values.get("shortlist", "")
        tender_id = request.values.get("tender", "")
        tender = tender_from(run_id, tender_id)
        if tender and not form:
            form = _tender_form(tender)
        return render_template("bid_new.html", active="new", samples=samples(), error=error, form=form,
                               tender=tender, run_id=run_id if tender else "",
                               run_meta=_read_json(lists_dir / run_id / "meta.json", {}) if tender else {}), status

    # ---------------------------------------------------------------- bids

    @app.post("/bids")
    def create_bid():
        provider = provider_arg()
        sample = request.form.get("sample", "")
        files = [f for f in request.files.getlist("files") if f and f.filename]
        subject, body = request.form.get("subject", "").strip(), request.form.get("body", "").strip()
        run_id, tender_id = request.form.get("shortlist", ""), request.form.get("tender", "")
        gem_link = request.form.get("gem_link", "").strip()
        if sample and sample not in samples():
            abort(400)
        tender = tender_from(run_id, tender_id)
        if (run_id or tender_id) and not tender:
            abort(400)
        if tender and not (sample or files or gem_link):
            # "Get RFQ & check" straight from the BidAssist list: fill in what the list already knows.
            known = _tender_form(tender)
            subject, body, gem_link = subject or known["subject"], body or known["body"], known["gem_link"]
        form = {"subject": subject, "body": body, "gem_link": gem_link}
        if not sample and not files and not gem_link:
            return new_bid("Add the RFQ files (PDF, Excel or the email .msg), or paste a GeM document link.", 400, form)
        if sum(Path(f.filename).suffix.lower() in EMAIL_SUFFIXES for f in files) > 1:
            return new_bid("Upload one email file (.msg or .eml) per bid; add its documents alongside it.", 400, form)

        gem_pdf = None
        if gem_link:
            try:
                gem_pdf = fetch_gem_document(gem_link)
            except GemError as exc:
                return new_bid(str(exc), 400, form)
            # GeM links use an internal number, not the bid number: make sure this is the right tender.
            expected = tender_id if re.fullmatch(r"GEM/\d{4}/B/\d+", tender_id or "") else ""
            found = bid_numbers_in_pdf(gem_pdf)
            if expected and found and expected not in found:
                return new_bid(f"This GeM document is for {found[0]}, not {expected}. Check that you copied the "
                               "link of the right bid.", 400, form)

        bid_id = _new_id()
        bid = bids_dir / bid_id
        inp = bid / "input"
        inp.mkdir(parents=True)
        if sample:
            shutil.copytree(Path(samples_dir) / sample, inp, dirs_exist_ok=True)
        if gem_pdf:
            (inp / "GeM_bid_document.pdf").write_bytes(gem_pdf)
        has_email = any(Path(f.filename).suffix.lower() in EMAIL_SUFFIXES for f in files)
        typed = (subject or body) and not has_email
        taken = {p.name for p in inp.iterdir()} | ({"email.txt"} if typed else set())
        if run_id:
            _set_tender_decision(lists_dir / run_id, tender_id, "Fetch")  # BD chose to check this tender
        for f in files:
            name = _unique_name(f.filename, taken)
            taken.add(name)
            f.save(inp / name)
        if typed and not (inp / "email.txt").exists():
            (inp / "email.txt").write_text(f"Subject: {subject}\n\n{body}\n", encoding="utf-8")

        title = subject or sample or (files[0].filename if files else bid_id)
        extra = {}
        if run_id:
            extra["source"] = {"shortlist": run_id, "tender_id": tender_id,
                               "shortlist_created": _read_json(lists_dir / run_id / "meta.json", {}).get("created", "")}
        start_bid(bid, provider, title, extra)
        return redirect(url_for("show_bid", bid_id=bid_id))

    def start_bid(bid: Path, provider: str, title: str, extra: dict) -> None:
        """Write meta.json and start triage on bid/input (one email file plus documents, or documents)."""
        bid_input = bid / "input"
        meta = {"id": bid.name, "title": title, "created": f"{datetime.now():%Y-%m-%d %H:%M}", "provider": provider,
                "input": "input", **extra}
        (bid / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        start_triage(bid, bid_input, provider)

    def start_triage(bid: Path, bid_input: Path, provider: str) -> bool:
        """The AI check; when it finishes, a promising tender gets its reply pack started in advance."""
        return jobs.start(bid, "triage",
                          lambda: triage.run_triage(bid_input, provider=provider, out_dir=bid / "card",
                                                    on_progress=jobs.progress_for(bid)),
                          sync=app.config["SYNC_JOBS"], then=lambda: maybe_start_early_pack(bid))

    def start_draft(bid: Path, step: str = "draft", provider: str | None = None) -> bool:
        meta = _read_json(bid / "meta.json", {})
        bid_input = bid / meta.get("input", "input")
        provider = provider or meta.get("provider") or _default_provider()

        def work():
            draft.run_draft(bid_input, bid / "card", provider=provider, on_progress=jobs.progress_for(bid))
            # Remember whether nobody asked for this pack yet: it stays out of sight until "Yes, bid".
            marker = bid / "card" / "response" / ADVANCE_MARKER
            if step == "draft_early":
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text("made in advance", encoding="utf-8")
            else:
                marker.unlink(missing_ok=True)

        return jobs.start(bid, step, work, sync=app.config["SYNC_JOBS"])

    def maybe_start_early_pack(bid: Path) -> bool:
        """Build the pack before anyone presses Go, for tenders the check rates strong or possible."""
        if not app.config["EARLY_PACKS"] or (bid / "decision.json").is_file():
            return False
        verdict = _read_json(bid / "card" / "assessment.json", {}).get("fit_verdict")
        if verdict not in EARLY_PACK_VERDICTS or _pack_is_current(bid):
            return False
        return start_draft(bid, "draft_early")

    def start_shortlist(run: Path, paths: list[Path], provider: str, title: str, extra: dict) -> None:
        meta = {"id": run.name, "title": title, "created": f"{datetime.now():%Y-%m-%d %H:%M}", "provider": provider,
                **extra}
        (run / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        jobs.start(run, "shortlist",
                   lambda: shortlist.run_shortlist(paths, provider=provider, out_dir=run / "result",
                                                   on_progress=jobs.progress_for(run)),
                   sync=app.config["SYNC_JOBS"])

    # ---------------------------------------------------------------- mail watcher API

    @app.post("/api/intake")
    def api_intake():
        """The watcher posts each new mail from the Outlook "Bid desk" folder here, once per EntryID."""
        upload = request.files.get("file")
        entry_id = request.form.get("entry_id", "").strip()
        if not upload or not entry_id or Path(upload.filename or "").suffix.lower() not in EMAIL_SUFFIXES:
            abort(400)
        with INTAKE_LOCK:
            log = _read_json(data_dir / "intake.json", {})
            if entry_id in log:
                return jsonify(log[entry_id])
            provider = _default_provider()
            item_id = _new_id()
            staging = data_dir / "intake" / item_id
            staging.mkdir(parents=True)
            mail_path = staging / _unique_name(upload.filename, set())
            upload.save(mail_path)
            try:
                mail = load_bid(mail_path)
            except Exception as exc:
                shutil.rmtree(staging, ignore_errors=True)
                return jsonify({"error": f"could not read the mail: {exc}"}), 400
            mail_meta = {"entry_id": entry_id, "subject": mail.subject, "sender": mail.sender,
                         "received": request.form.get("received", "") or mail.date}
            kind, screen, ignored = classify_mail(mail, settings)
            if kind == "bid":
                bid = bids_dir / item_id
                (bid / "input").mkdir(parents=True)
                shutil.move(str(mail_path), bid / "input" / mail_path.name)
                shutil.rmtree(staging, ignore_errors=True)
                result = {"kind": "bid", "bid_id": item_id}
                log[entry_id] = result
                _atomic_write_text(data_dir / "intake.json", json.dumps(log, indent=2))
                start_bid(bid, provider, mail.subject or mail_path.stem, {"mail": mail_meta})
            elif screen:
                run = lists_dir / item_id
                (run / "input").mkdir(parents=True)
                paths, taken = [], set()
                for a in screen:
                    name = _unique_name(a.filename, taken)
                    taken.add(name)
                    (run / "input" / name).write_bytes(a.data)
                    paths.append(run / "input" / name)
                shutil.rmtree(staging, ignore_errors=True)
                result = {"kind": "bidassist", "shortlist_id": item_id, "ignored": ignored}
                log[entry_id] = result
                _atomic_write_text(data_dir / "intake.json", json.dumps(log, indent=2))
                start_shortlist(run, paths, provider, ", ".join(a.filename for a in screen), {"mail": mail_meta})
            else:
                shutil.rmtree(staging, ignore_errors=True)
                result = {"kind": "ignored", "ignored": ignored,
                          "reason": f"no BidAssist alert listed in screen_alerts {settings['screen_alerts']}"}
                log[entry_id] = result
                _atomic_write_text(data_dir / "intake.json", json.dumps(log, indent=2))
        return jsonify(result)

    @app.get("/api/replies")
    def api_replies():
        """Replies the watcher should draft in Outlook now (never sent automatically)."""
        due = []
        for s in all_bids():
            if s["reply"]["state"] != "due":
                continue
            bid = bids_dir / s["meta"]["id"]
            try:
                assessment = BidAssessment.model_validate_json(
                    (bid / "card" / "assessment.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            attachments, placeholders = [], None
            if s["decision"] == "Go":
                placeholders = sum(f["count"] or 0 for f in s["files"] if f["name"].endswith(".docx"))
                zip_path = _write_pack_zip(bid, s["meta"].get("title", bid.name), response_files(bid))
                attachments.append(zip_path.relative_to(data_dir).as_posix())
            reply = build_reply(assessment, s["decision"], pack_placeholders=placeholders,
                                signature=settings["signature"])
            due.append({"bid_id": bid.name, "entry_id": s["mail"]["entry_id"], "decision": s["decision"],
                        "html": reply["html"], "text": reply["text"], "cc": settings["mahadevan_email"],
                        "attachments": attachments})
        return jsonify(due)

    @app.get("/api/attachment")
    def api_attachment():
        """A reply attachment listed by /api/replies (a pack zip), for a watcher on another computer."""
        rel = request.args.get("path", "")
        path = safe_join(str(bids_dir), rel.removeprefix("bids/")) if rel.startswith("bids/") else None
        if not path or not rel.endswith(".zip") or not Path(path).is_file():
            abort(404)
        return send_file(path, as_attachment=True, download_name=Path(path).name)

    @app.post("/api/replies")
    def api_reply_drafted_fixed():
        # One fixed address, so Azure sign-in can leave exactly the watcher's paths open.
        return api_reply_drafted(request.form.get("bid_id", ""))

    @app.post("/api/replies/<bid_id>/drafted")
    def api_reply_drafted(bid_id):
        bid = folder(bids_dir, bid_id)
        drafted = request.form.get("decision", "")
        with DECISION_LOCK:
            current = _read_json(bid / "decision.json", {}).get("decision", "")
            if not current or drafted not in BID_DECISIONS:
                abort(400)
            if drafted != current:
                # Mahadevan changed his mind while the draft was being made: the saved draft is outdated.
                return jsonify({"ok": False, "current": current,
                                "error": f"decision is now {current}; delete the {drafted} draft"}), 409
            _atomic_write_text(bid / "reply.json", json.dumps(
                {"decision": drafted, "drafted_at": f"{datetime.now():%Y-%m-%d %H:%M}"}, indent=2))
        return jsonify({"ok": True})

    @app.get("/bids/<bid_id>")
    def show_bid(bid_id):
        bid = folder(bids_dir, bid_id)
        s = bid_state(bid)
        return render_template("bid.html", active="bids", **s,
                               step_text=_step_text(s),
                               elapsed=_elapsed(s["status"]), msg=request.args.get("msg", ""))

    @app.get("/bids/<bid_id>/card")
    def bid_card(bid_id):
        card = folder(bids_dir, bid_id) / "card" / "card.html"
        if not card.is_file():
            abort(404)
        # Summaries keep the styles they were written with; serve every one with today's look.
        html = re.sub(r"<style>.*?</style>", lambda _m: f"<style>{CSS}</style>",
                      card.read_text(encoding="utf-8"), count=1, flags=re.S)
        return Response(html, mimetype="text/html")

    @app.post("/bids/<bid_id>/decide")
    def decide_bid(bid_id):
        bid = folder(bids_dir, bid_id)
        decision = request.form.get("decision", "")
        if decision not in BID_DECISIONS or not (bid / "card" / "assessment.json").is_file():
            abort(400)
        with DECISION_LOCK:
            _atomic_write_text(bid / "decision.json", json.dumps(
                {"decision": decision, "at": f"{datetime.now():%Y-%m-%d %H:%M}"}, indent=2))
        if decision == "Go" and not (response_files(bid) and _pack_is_current(bid)):
            # Go means BD needs the response pack (a fresh one if the card changed): start it now;
            # the reply waits for it. If a pack is already being made in advance, that one is used.
            start_draft(bid)
        return redirect(url_for("show_bid", bid_id=bid_id) + ("#response" if decision == "Go" else "#decide"))

    @app.post("/bids/<bid_id>/triage")
    def retriage_bid(bid_id):
        bid = folder(bids_dir, bid_id)
        bid_input = bid / _read_json(bid / "meta.json", {}).get("input", "input")
        started = start_triage(bid, bid_input, provider_arg())
        return redirect(url_for("show_bid", bid_id=bid_id, msg="" if started else "A job is already running."))

    @app.post("/bids/<bid_id>/draft")
    def draft_bid(bid_id):
        bid = folder(bids_dir, bid_id)
        if not (bid / "card" / "assessment.json").is_file():
            abort(400)
        started = start_draft(bid, provider=provider_arg())
        return redirect(url_for("show_bid", bid_id=bid_id, msg="" if started else "A job is already running."))

    @app.post("/bids/<bid_id>/rebuild")
    def rebuild_bid(bid_id):
        bid = folder(bids_dir, bid_id)
        saved = bid / "card" / "response" / "draft.json"
        if not saved.is_file():
            abort(400)
        bid_input = bid / _read_json(bid / "meta.json", {}).get("input", "input")
        started = jobs.start(bid, "draft",
                             lambda: draft.run_draft(bid_input, bid / "card", from_draft=saved),
                             sync=app.config["SYNC_JOBS"])
        return redirect(url_for("show_bid", bid_id=bid_id, msg="" if started else "A job is already running."))

    def response_files(bid: Path) -> list[str]:
        """Files of the current pack only: a document the latest draft did not need is never offered."""
        summary = _read_json(bid / "card" / "response" / "summary.json", {})
        return [n for n, c in summary.items()
                if (c is not None or n == "Checklist.md") and (bid / "card" / "response" / n).is_file()]

    @app.get("/bids/<bid_id>/files/<name>")
    def bid_file(bid_id, name):
        bid = folder(bids_dir, bid_id)
        if name not in response_files(bid):
            abort(404)
        return send_from_directory(bid / "card" / "response", name, as_attachment=True)

    @app.get("/bids/<bid_id>/response.zip")
    def bid_zip(bid_id):
        bid = folder(bids_dir, bid_id)
        names = response_files(bid)
        if not names:
            abort(404)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for n in names:
                z.write(bid / "card" / "response" / n, n)
        buf.seek(0)
        title = secure_filename(_read_json(bid / "meta.json", {}).get("title", bid_id)) or bid_id
        return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"{title}_response.zip")

    # ---------------------------------------------------------------- shortlists

    @app.post("/shortlists")
    def create_shortlist():
        provider = provider_arg()
        files = [f for f in request.files.getlist("files") if f and f.filename]
        if not files:
            return list_shortlists("Choose one or more BidAssist 'Tender List' .xlsx files.", 400)
        run_id = _new_id()
        run = lists_dir / run_id
        inp = run / "input"
        inp.mkdir(parents=True)
        paths, taken = [], set()
        for f in files:
            name = _unique_name(f.filename, taken)
            taken.add(name)
            f.save(inp / name)
            paths.append(inp / name)
        meta = {"id": run_id, "title": ", ".join(f.filename for f in files),
                "created": f"{datetime.now():%Y-%m-%d %H:%M}", "provider": provider}
        (run / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        jobs.start(run, "shortlist",
                   lambda: shortlist.run_shortlist(paths, provider=provider, out_dir=run / "result",
                                                   on_progress=jobs.progress_for(run)),
                   sync=app.config["SYNC_JOBS"])
        return redirect(url_for("show_shortlist", run_id=run_id))

    @app.get("/shortlists/<run_id>")
    def show_shortlist(run_id):
        run = folder(lists_dir, run_id)
        items = shortlist_items(run)
        groups = {c: sorted([i for i in items if i["category"] == c], key=_days_key)
                  for c in ("sbu2_power", "manual_check", "other_product_line", "not_relevant")}
        return render_template("shortlist.html", active="shortlists",
                               meta=_read_json(run / "meta.json", {"id": run_id}), status=jobs.read_status(run),
                               step_text=STEP_TEXT["shortlist"], elapsed=_elapsed(jobs.read_status(run)),
                               groups=groups,
                               decisions=_read_json(run / "decisions.json", {}), bids=bids_for_tenders(run_id),
                               total=len(items), msg=request.args.get("msg", ""))

    @app.post("/shortlists/<run_id>/decide")
    def decide(run_id):
        run = folder(lists_dir, run_id)
        tender_id, decision = request.form.get("tender_id", ""), request.form.get("decision", "")
        if decision not in TENDER_ACTIONS or tender_id not in {i["tender_id"] for i in shortlist_items(run)}:
            abort(400)
        msg = _set_tender_decision(run, tender_id, decision)
        return redirect(url_for("show_shortlist", run_id=run_id, msg=msg) + "#" + _anchor(tender_id))

    @app.get("/shortlists/<run_id>/files/<name>")
    def shortlist_file(run_id, name):
        run = folder(lists_dir, run_id)
        if name not in ("digest.html", "shortlist.xlsx") or not (run / "result" / name).is_file():
            abort(404)
        return send_from_directory(run / "result", name, as_attachment=name.endswith(".xlsx"))

    app.add_template_filter(_anchor, "anchor")
    app.add_template_filter(_closes, "closes")
    app.add_template_filter(_clean_title, "clean")
    app.add_template_filter(lambda t: gem_document_link(t.get("detail_url", "")), "gem_doc")
    return app


def _bid_steps(s: dict) -> tuple[list[dict], dict]:
    """The bid's five steps, each done / current / todo, and the one next action to show."""
    running = s["status"].get("state") == "running"
    failed = s["status"].get("state") == "failed" and not s["quiet_failure"]
    step = s["status"].get("step")
    files_count = s["files_count"]
    raw = [
        ("Documents", True),
        ("AI summary", s["can_draft"]),
        # "Need more info" means decide again later, so only Yes / No complete the decision
        ("Decision", s["decision"] in ("Go", "No-go")),
        ("Reply documents", files_count),
        ("Done", False),
    ]
    current = next((i for i, (_, done) in enumerate(raw) if not done), len(raw) - 1)
    if (files_count and (s["decision"] == "Go" or not s["can_draft"])) or s["decision"] == "No-go":
        current = 4   # documents made before anyone decided still wait for the decision
    steps = [{"label": label, "state": "done" if i < current else "current" if i == current else "todo"}
             for i, (label, _) in enumerate(raw)]
    if s["decision"] == "No-go" and not running:
        nxt = {"text": "Done. The decision is No, so no reply documents are needed.", "href": "#decide",
               "button": ""}
    elif current == 2 and (step == "draft_early" or not running):
        # Deciding never waits for a pack being made in advance (nor for a failed one).
        ask = s["decision"] == "Ask"
        nxt = {"text": ("Ask BD or the buyer the questions in the summary, then decide again." if ask else
                        "Mahadevan: Read the AI summary and decide: bid or not.")
                       + (" The reply documents are being prepared in advance." if running else ""),
               "href": "#decide", "button": "Decide"}
    elif running:
        nxt = {"text": _step_text(s), "href": "", "button": ""}
    elif failed:
        nxt = {"text": "Something went wrong. Press Try again below.", "href": "#status", "button": "See what happened"}
    elif current == 3:
        nxt = {"text": "Make the reply documents.", "href": "#response", "button": "Make reply documents"}
    elif current == 4:
        nxt = {"text": "Download the reply documents, fill the yellow gaps and prices, then send.",
               "href": "#response", "button": "Go to downloads"}
    else:
        nxt = {"text": "Waiting for the AI summary.", "href": "", "button": ""}
    return steps, nxt


def _reply_state(bid: Path, s: dict) -> dict:
    """n/a (bid not from mail) · none (no decision) · waiting (Go, pack not ready) · due · drafted."""
    if not s.get("mail"):
        return {"state": "n/a"}
    if not s["decision"]:
        return {"state": "none"}
    drafted = _read_json(bid / "reply.json", {})
    if drafted.get("decision") == s["decision"]:
        return {"state": "drafted", **drafted}
    if s["decision"] == "Go" and (not s["pack_current"] or s["status"].get("state") == "running"):
        return {"state": "waiting"}
    return {"state": "due"}


def _pack_is_current(bid: Path) -> bool:
    """A response pack counts only if it was made from the current card (not before a re-triage)."""
    summary, card = bid / "card" / "response" / "summary.json", bid / "card" / "assessment.json"
    try:
        return summary.stat().st_mtime >= card.stat().st_mtime
    except OSError:
        return False


def _write_pack_zip(bid: Path, title: str, names: list[str]) -> Path:
    response = bid / "card" / "response"
    path = response / f"{secure_filename(title) or bid.name}_response.zip"
    tmp = path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            z.write(response / n, n)
    os.replace(tmp, path)
    return path


def _within_days(stamp: str, days: int) -> bool:
    try:
        return (datetime.now() - datetime.strptime(stamp, "%Y-%m-%d %H:%M")).days < days
    except ValueError:
        return False


INTAKE_LOCK = threading.Lock()


def _anchor(tender_id: str) -> str:
    return "t-" + re.sub(r"[^A-Za-z0-9]+", "-", tender_id).strip("-")


def _closes(t: dict) -> str:
    d = t.get("days_left")
    if d is None:
        return f"closes {t.get('closing_date') or 'date not given'}"
    if d < 0:
        return f"closed {t.get('closing_date')}"
    return "closes today" if d == 0 else f"closes {t.get('closing_date')} ({d} days left)"


DECISION_LOCK = threading.Lock()


def _add_detail_urls(run: Path, items: list[dict]) -> list[dict]:
    """Fill in each tender's portal link from the list's own uploaded Excel, and save it (once)."""
    from bidtriage.bidassist import read_tender_lists

    try:
        urls = {t.tender_id: t.detail_url for t in read_tender_lists(sorted((run / "input").glob("*.xlsx")))}
    except (ValueError, OSError):
        urls = {}
    for i in items:
        i.setdefault("detail_url", urls.get(i.get("tender_id"), ""))
    try:
        _atomic_write_text(run / "result" / "shortlist.json", json.dumps(items, indent=2, ensure_ascii=False))
    except OSError:
        pass  # still shown correctly; tried again next time
    return items


def _tender_form(tender: dict) -> dict:
    """The Add tender form, filled in from a BidAssist list row."""
    return {"subject": _clean_title(tender["summary"]),
            "body": (f"Tender: {tender.get('tender_no') or tender['tender_id']}\n"
                     f"Authority: {tender['authority']}\nLocation: {tender.get('location', '')}\n"
                     f"Closes: {tender.get('closing_date', '')}\nValue: {tender.get('amount') or '-'}\n"
                     f"Picked by BD from the BidAssist list."),
            "gem_link": gem_document_link(tender.get("detail_url", ""))}


def _set_tender_decision(run: Path, tender_id: str, decision: str) -> str:
    """Save BD's choice for a shortlist tender (Clear = undo). Returns a message if Excel couldn't be updated."""
    with DECISION_LOCK:  # two quick clicks must not lose a decision or interleave workbook saves
        decisions = _read_json(run / "decisions.json", {})
        if decision == "Clear":
            decisions.pop(tender_id, None)
        else:
            decisions[tender_id] = decision
        _atomic_write_text(run / "decisions.json", json.dumps(decisions, indent=2))
        try:
            _write_decision_to_xlsx(run / "result" / "shortlist.xlsx", tender_id,
                                    None if decision == "Clear" else decision)
        except Exception:
            return ("Saved, but shortlist.xlsx could not be updated (is it open in Excel?). "
                    "Close it and click again to copy it into the workbook.")
    return ""


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _write_decision_to_xlsx(path: Path, tender_id: str, decision: str) -> None:
    import openpyxl

    wb = openpyxl.load_workbook(path)
    ws = wb.active
    headers = [c.value for c in ws[1]]
    id_col, decision_col = headers.index("Tender Id"), headers.index("Decision")
    for row in ws.iter_rows(min_row=2):
        if row[id_col].value == tender_id:
            row[decision_col].value = decision
    tmp = path.with_name(path.stem + ".tmp.xlsx")
    wb.save(tmp)
    os.replace(tmp, path)


def app_from_env():
    """The app as configured by environment variables (Azure App Service, or docker compose locally).

    BIDDESK_DATA_DIR       where tenders are stored (default: data/ in the project)
    BIDDESK_ALLOWED_HOSTS  extra host names it answers to, comma separated (e.g. biddesk.azurewebsites.net)
    BIDDESK_API_KEY        secret the mail watcher must send to /api/... (unset: no key, local use)
    """
    extra = {h.strip() for h in os.environ.get("BIDDESK_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return create_app(data_dir=Path(os.environ.get("BIDDESK_DATA_DIR") or ROOT / "data"),
                      allowed_hosts=frozenset({"localhost:8010", "127.0.0.1:8010"} | extra),
                      api_key=os.environ.get("BIDDESK_API_KEY", ""))


if __name__ == "__main__":
    app_from_env().run(host="0.0.0.0", port=8000, debug=False, threaded=True)
