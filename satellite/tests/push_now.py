"""One frame through the program's writer in the caller's thread, from its
claim to its end, as a key's worker runs it (``transport/pushed_files.py``):
for the tests that place a push between two steps of a scan's own thread.
A frame's transfers stay known from one call to the next for one agents
folder, as the worker keeps them."""

from pathlib import Path

from satellite.transport import file_sync, pushed_files

_writers: dict[str, pushed_files.Pushes] = {}


def push_now(agent_dir, msg: dict, snapshots=()) -> pushed_files.Outcome:
    """Apply ``msg`` (a ``file_push`` frame of ``agent_dir``'s agent) with the
    baselines in ``snapshots`` claimed meanwhile; its outcome."""
    agent_dir = Path(agent_dir)
    pushes = _writers.setdefault(str(agent_dir.parent), pushed_files.Pushes(agent_dir.parent))
    baselines = list(snapshots)
    pushes.sessions_of = lambda slug: baselines
    job = pushes.job_for(msg, pushes.agent_place(agent_dir.name, msg.get("path", "")))
    claim = file_sync.push_begin(job.targets(), job.rel_path) if job.claims and job.targets else None
    outcome = None
    try:
        outcome = pushed_files._call(job)
    except Exception as exc:  # noqa: BLE001  # a step's raise is its frame's error, as in the worker
        outcome = pushed_files.Outcome.failed(exc)
    finally:
        pushes.writer._settle(job, claim, outcome)
    return outcome
