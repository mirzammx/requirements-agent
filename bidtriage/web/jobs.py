"""Background jobs for the web app: one at a time per bid/shortlist folder, status kept in status.json."""

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable

STATUS_FILE = "status.json"
_lock = threading.Lock()


def read_status(folder: Path) -> dict:
    try:
        return json.loads((folder / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"state": "idle"}


def write_status(folder: Path, status: dict) -> None:
    # Replace the file whole: pages read it without the lock and must never see it half-written.
    path = folder / STATUS_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def set_detail(folder: Path, text: str) -> None:
    """Show a progress line ("Writing clause answers: 2 of 4 parts done") on a running job."""
    with _lock:
        status = read_status(folder)
        if status.get("state") == "running":
            write_status(folder, {**status, "detail": text})


def progress_for(folder: Path) -> Callable[[str], None]:
    return lambda text: set_detail(folder, text)


def start(folder: Path, step: str, work: Callable[[], object], *, sync: bool = False,
          then: Callable[[], None] | None = None) -> bool:
    """Run `work` for this folder unless a job is already running there. Returns False if one was.

    `then` runs after a successful job has been marked done (e.g. a finished check starting its pack).
    """
    with _lock:
        if read_status(folder).get("state") == "running":
            return False
        now = datetime.now()
        write_status(folder, {"state": "running", "step": step, "started": f"{now:%Y-%m-%d %H:%M}",
                              "started_at": now.isoformat(timespec="seconds")})

    def run():
        try:
            work()
            status = {"state": "done", "step": step}
        except Exception as exc:  # shown to the user on the page
            status = {"state": "failed", "step": step, "error": str(exc) or type(exc).__name__}
        status["finished"] = f"{datetime.now():%Y-%m-%d %H:%M}"
        with _lock:
            write_status(folder, status)
        if then and status["state"] == "done":
            try:
                then()
            except Exception:  # a follow-up must never undo the finished job
                pass

    if sync:
        run()
    else:
        threading.Thread(target=run, daemon=True).start()
    return True


def recover(folders: list[Path]) -> None:
    """After a restart, a job marked running can never finish: mark it failed so it can be re-run."""
    for folder in folders:
        status = read_status(folder)
        if status.get("state") == "running":
            write_status(folder, {**status, "state": "failed",
                                  "error": "Interrupted (the app was restarted). Run it again."})
