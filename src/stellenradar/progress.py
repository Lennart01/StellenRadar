"""In-memory progress registry for the active run, read by the web UI.

The pipeline (one run at a time per the runs_single_running index) reports each
phase as it progresses; the /runs/progress panel polls `active()`. Progress is
ephemeral by design: it lives here, not in the database, and vanishes when the
run finishes. Single writer (the run's own thread); many readers (HTMX polls).
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"

STATES = (PENDING, RUNNING, DONE, FAILED, SKIPPED)

# The fixed phase order of one run (pipeline.run_once). A step with no real
# denominator (the ghost pass) reports None and renders without a fraction.
PHASES = ("fetch", "descriptions", "ghost", "assess", "kununu", "salary", "notify")
# The user-selectable subset of PHASES (the ghost pass rides along with "fetch").
STAGES = tuple(p for p in PHASES if p != "ghost")


@dataclass
class Step:
    """One phase of the run, with an optional done/total fraction."""

    name: str
    total: int | None = None
    done: int = 0
    state: str = PENDING
    error: str = ""
    items: list[dict] = field(default_factory=list)


@dataclass
class RunProgress:
    """Progress of one run: a fixed phase list plus a started timestamp."""

    run_id: int
    started_at: str
    steps: dict[str, Step] = field(default_factory=dict)

    def view(self) -> list[Step]:
        """The phase list with inferred state: the first pending step is the one
        that is running now (the pipeline only sets explicit done/failed/skipped
        states after a step completes). Does not mutate the stored steps."""
        steps = list(self.steps.values())
        out = []
        seen_active = False
        for s in steps:
            if s.state == PENDING and not seen_active:
                out.append(Step(s.name, s.total, s.done, RUNNING, s.error, s.items))
                seen_active = True
            else:
                out.append(s)
        return out


_lock = threading.Lock()
_active: RunProgress | None = None


def begin(run_id: int, started_at: str) -> RunProgress:
    """Register the active run with its fixed phase list."""
    global _active
    with _lock:
        _active = RunProgress(
            run_id=run_id,
            started_at=started_at,
            steps={name: Step(name) for name in PHASES},
        )
    return _active


def finish() -> None:
    """Drop the active run (finished, failed or abandoned)."""
    global _active
    with _lock:
        _active = None


def active() -> RunProgress | None:
    return _active


def step(run_id: int, name: str) -> Step | None:
    """The step of the active run, or None when another run is active or it ended."""
    with _lock:
        if _active is None or _active.run_id != run_id:
            return None
        return _active.steps[name]


def total(run_id: int, name: str, total: int) -> None:
    """Denominator of a step becomes known (0 marks a phase with nothing to do)."""
    s = step(run_id, name)
    if s is not None:
        s.total = total


def add_total(run_id: int, name: str, amount: int) -> None:
    """Grow a step's denominator (several scrapers each contribute their pending rows)."""
    s = step(run_id, name)
    if s is not None:
        s.total = (s.total or 0) + amount


def advance(run_id: int, name: str, done: int = 1) -> None:
    s = step(run_id, name)
    if s is not None:
        s.done += done


def set_progress(run_id: int, name: str, done: int, total: int) -> None:
    """Set the step's fraction directly (done/total of a batch)."""
    s = step(run_id, name)
    if s is not None:
        s.done = done
        s.total = total


def add_item(
    run_id: int, name: str, label: str, state: str, detail: str = "", error: str = ""
) -> None:
    """A sub-item of a step (one per source in the fetch phase).

    Re-adding the same label updates that item instead of appending a second one.
    """
    s = step(run_id, name)
    if s is None:
        return
    for item in s.items:
        if item["label"] == label:
            item["state"] = state
            item["detail"] = detail
            item["error"] = error
            return
    s.items.append({"label": label, "state": state, "detail": detail, "error": error})


def fail(run_id: int, name: str, error: str) -> None:
    s = step(run_id, name)
    if s is not None:
        s.state = FAILED
        s.error = error


def skip(run_id: int, name: str) -> None:
    s = step(run_id, name)
    if s is not None:
        s.state = SKIPPED


def mark_running(run_id: int, name: str) -> None:
    """A step without a fixed denominator starts now (e.g. the ghost pass)."""
    s = step(run_id, name)
    if s is not None:
        s.state = RUNNING