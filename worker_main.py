import asyncio
import sys

from app.database import SessionLocal
from app.agent.orchestrator import run_worker_loop
from app.agent.reaper import run_reaper_loop


async def run_both() -> None:
    """Run worker + reaper in one process (convenient for local dev)."""
    await asyncio.gather(
        run_worker_loop(SessionLocal, poll_interval=2.0),
        run_reaper_loop(SessionLocal, interval_seconds=60.0),
    )


async def run_worker_only() -> None:
    """Run only the agent worker (production: one process per role)."""
    await run_worker_loop(SessionLocal, poll_interval=2.0)


async def run_reaper_only() -> None:
    """Run only the stale-lock reaper (production: one process per role)."""
    await run_reaper_loop(SessionLocal, interval_seconds=60.0)


_MODES = {
    "both": run_both,
    "worker": run_worker_only,
    "reaper": run_reaper_only,
}


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "both"
    if mode not in _MODES:
        print(
            f"Usage: python {sys.argv[0]} [{'|'.join(_MODES)}]\n"
            f"  both    — run worker and reaper together (default, for local dev)\n"
            f"  worker  — run only the agent worker\n"
            f"  reaper  — run only the stale-lock reaper\n",
            file=sys.stderr,
        )
        sys.exit(2)
    asyncio.run(_MODES[mode]())


if __name__ == "__main__":
    main()
