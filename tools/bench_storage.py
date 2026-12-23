"""Measure how fast the storage engine is on a real disk.

Usage:

    mkdir /data/dev/perf-test
    OPV_HARDLINKS=auto python tools/bench_storage.py /data/dev/perf-test
    OPV_HARDLINKS=off  python tools/bench_storage.py /data/dev/perf-test
    rm -r /data/dev/perf-test

Target directory
    Must be an existing directory named "perf-test", or be inside one; anything else is
    refused. Each run creates a new subdirectory named after the mode ("auto" or "off") and
    stops if it already exists. The script never deletes anything: remove the directory
    yourself. The default mix needs about 2.3 GB for "auto" and 4.5 GB for "off".

Item mix (--items N, default 20000; the same for every run)
    98.5 %   20-100 KB
     1.5 %   1-5 MB
    1 in 5000 (at least one)   50 MB
    The content is random and comes from memory, so no download time is included.

OPV_HARDLINKS
    "auto" (default) or "off", as for opv. It affects finishing a run (added/) and the view,
    not storing items.

What it does
    Stores all items in a first run, changes 1 % of them in a second run, and then runs
    reindex, gc and view. It reports items/s, MB/s, batch commit times and the share of time
    spent in fsync. The later steps mostly read data that is still cached. The index is also
    in the target directory; in production it belongs on a local SSD.

Run one benchmark at a time, and not during a backup.
"""

import argparse
import io
import os
import random
import statistics
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from onpremvault.storage import Archive, Guard, Item, Run, create_archive
from onpremvault.storage.disk import Disk
from onpremvault.storage.writer import Batch

REQUIRED_NAME = "perf-test"
MODIFIED = datetime(2026, 12, 20, tzinfo=UTC)
FIRST_RUN = datetime(2026, 12, 22, 0, 30, tzinfo=UTC)
LARGEST = 50_000_000


class TimedDisk(Disk):
    """Measures the time spent in fsync."""

    def __init__(self) -> None:
        self.seconds: Counter[str] = Counter()
        self.calls: Counter[str] = Counter()

    def _measure(self, name: str, operation: Callable[[], None]) -> None:
        start = time.perf_counter()
        operation()
        self.seconds[name] += time.perf_counter() - start
        self.calls[name] += 1

    def sync_file(self, path: Path) -> None:
        self._measure("files", lambda: Disk.sync_file(self, path))

    def sync_folder(self, path: Path) -> None:
        self._measure("folders", lambda: Disk.sync_folder(self, path))

    def append(self, file: BinaryIO, content: bytes) -> None:
        self._measure("change list", lambda: Disk.append(self, file, content))


class Source:
    """Makes the items and their content."""

    def __init__(self, count: int) -> None:
        self._random = random.Random(1)
        self.sizes = [self._random.randint(20_000, 100_000) for _ in range(count)]
        for n in self._random.sample(range(count), count * 15 // 1000):
            self.sizes[n] = self._random.randint(1_000_000, 5_000_000)
        for n in self._random.sample(range(count), max(1, count // 5000)):
            self.sizes[n] = LARGEST
        self._pool = memoryview(self._random.randbytes(LARGEST + 10_000_000))

    def item(self, n: int, version: str) -> Item:
        if n % 4:
            folder = f"mail/user{n % 20}/folder{n // 20 % 30}"
        else:
            folder = f"sharepoint/site{n % 7}/docs/{n % 90}"
        path = f"{folder}/document_{n:08d}.bin"
        meta = {"subject": f"Subject {n}"}
        return Item(f"k:{n:08d}", folder, "file", path, MODIFIED, version, meta)

    def stream(self, n: int, version: str) -> BinaryIO:
        start = self._random.randrange(9_000_000)
        content = self._pool[start : start + self.sizes[n]]
        return io.BytesIO(b"%d %s " % (n, version.encode()) + content)


def record_commits(commits: list[tuple[float, int]]) -> None:
    """Make every batch commit add its duration and number of items to ``commits``."""
    original = Batch.commit

    def commit(self: Batch) -> None:
        count = len(self._staged)
        start = time.perf_counter()
        original(self)
        if count:
            commits.append((time.perf_counter() - start, count))

    Batch.commit = commit


def timed[T](name: str, step: Callable[[], T]) -> tuple[T, float]:
    """Run a step, print its duration and return its result and duration."""
    start = time.perf_counter()
    result = step()
    seconds = time.perf_counter() - start
    print(f"{name:<26}{seconds:8.2f} s", flush=True)
    return result, seconds


def benchmark(folder: Path, mode: str, count: int) -> None:
    """Run all steps in a new ``folder``."""
    data = folder / "data"
    data.mkdir(parents=True)
    source, disk = Source(count), TimedDisk()
    commits: list[tuple[float, int]] = []
    record_commits(commits)
    now = FIRST_RUN
    guard = Guard(None, free_warn=0, free_min=0)
    megabytes = sum(source.sizes) / 1e6
    print(f"OPV_HARDLINKS={mode}: {count} items, {megabytes:.0f} MB in {folder}")

    with Archive.open(
        data,
        folder / "index",
        guard=replace(guard, archive_id=create_archive(data, guard)),
        hardlinks="off" if mode == "off" else "auto",
        clock=lambda: now,
        disk=disk,
    ) as archive:
        run = archive.begin_run()
        disk.seconds.clear()
        disk.calls.clear()
        _, seconds = timed("store all items", lambda: store_all(run, source))
        print_write_results(count, megabytes, seconds, commits, disk)
        timed("finish the first run", run.finish_run)

        now += timedelta(days=1)
        second = archive.begin_run()
        timed("second run, 1 % changed", lambda: store_changes(second, source))
        timed("finish the second run", second.finish_run)

        report, _ = timed("reindex", archive.reindex)
        garbage, _ = timed("gc", archive.gc)
        view, _ = timed("view", lambda: archive.view(now, folder / "view"))
    if report.problems or garbage.files or view.problems or view.items != count:
        sys.exit("ERROR: the archive is not as expected; the results are not valid")


def store_all(run: Run, source: Source) -> None:
    for n in range(len(source.sizes)):
        run.put_item(source.item(n, "1"), source.stream(n, "1"))
    run._batch.commit()  # include the last batch in the measurement


def store_changes(run: Run, source: Source) -> None:
    for n in range(len(source.sizes)):
        version = "1" if n % 100 else "2"
        if not run.reuse(source.item(n, version)):
            run.put_item(source.item(n, version), source.stream(n, version))


def print_write_results(
    count: int,
    megabytes: float,
    seconds: float,
    commits: list[tuple[float, int]],
    disk: TimedDisk,
) -> None:
    times = [duration * 1000 for duration, _ in commits]
    print(f"  {count / seconds:.0f} items/s, {megabytes / seconds:.1f} MB/s")
    print(
        f"  {len(times)} batches of {count / len(times):.0f} items on average; commit: "
        f"average {statistics.mean(times):.0f} ms, median {statistics.median(times):.0f} ms, "
        f"worst {max(times):.0f} ms"
    )
    print(f"  fsync: {100 * disk.seconds.total() / seconds:.1f} % of the time")
    for name, spent in disk.seconds.items():
        print(f"    {name:<12}{disk.calls[name]:>7} calls {spent:8.2f} s")


def parse_arguments() -> tuple[Path, str, int]:
    """Read the command line and the environment, and refuse unsuitable targets."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("target", type=Path, help=f"directory named {REQUIRED_NAME}, or inside one")
    parser.add_argument("--items", type=int, default=20_000, help="number of items")
    arguments = parser.parse_args()

    target = arguments.target.resolve()
    if REQUIRED_NAME not in target.parts:
        parser.error(f"refusing to run: {target} is not in a directory named {REQUIRED_NAME}")
    if not target.is_dir():
        parser.error(f"{target} does not exist; create it first")
    if arguments.items < 1:
        parser.error("--items must be at least 1")
    mode = os.environ.get("OPV_HARDLINKS", "").strip().lower() or "auto"
    if mode not in ("auto", "off"):
        parser.error(f"OPV_HARDLINKS must be 'auto' or 'off': {mode}")
    folder = target / mode
    if folder.exists():
        parser.error(f"{folder} exists already; remove it first")
    return folder, mode, arguments.items


if __name__ == "__main__":
    benchmark(*parse_arguments())
