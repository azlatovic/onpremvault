"""Which runs keep their full manifest (grandfather-father-son)."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from onpremvault.storage.disk import Disk
from onpremvault.storage.format import ADDED, MANIFEST, is_finished, list_runs
from onpremvault.storage.run import remove_added


@dataclass(frozen=True)
class Retention:
    """How many days, ISO weeks and months keep their newest run; None means all."""

    daily: int | None = 30
    weekly: int | None = 52
    monthly: int | None = None

    def select(self, run_ids: Iterable[str]) -> set[str]:
        """Return the runs to keep. The newest one is always among them."""
        newest_first = sorted(run_ids, reverse=True)
        keep = set(newest_first[:1])
        rules: list[tuple[int | None, Callable[[datetime], object]]] = [
            (self.daily, lambda day: day.date()),
            (self.weekly, lambda day: day.isocalendar()[:2]),
            (self.monthly, lambda day: (day.year, day.month)),
        ]
        for limit, period_of in rules:
            periods: set[object] = set()
            for run_id in newest_first:
                period = period_of(datetime.strptime(run_id[:10], "%Y-%m-%d"))
                if period in periods:
                    continue
                if limit is not None and len(periods) >= limit:
                    break
                periods.add(period)
                keep.add(run_id)
        return keep


def prune(disk: Disk, runs: Path, retention: Retention) -> list[str]:
    """Remove the manifest and ``added/`` of runs that need no full state any more.

    ``run.json``, ``changes.jsonl`` and all content stay, so the history remains complete.
    """
    with_manifest = [
        run_id
        for run_id in list_runs(runs)
        if is_finished(runs / run_id) and (runs / run_id / MANIFEST).exists()
    ]
    pruned = sorted(set(with_manifest) - retention.select(with_manifest))
    for run_id in pruned:
        remove_added(runs / run_id / ADDED)
        disk.unlink(runs / run_id / MANIFEST)
    return pruned
