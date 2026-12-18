"""Persistent job history and output housekeeping.

Job records used to live only in memory, so restarting the app left the videos
on disk with no way to see them in the UI. They are now appended to a JSONL
file next to the outputs and reloaded on startup.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

# How many records the list holds. Past this the oldest are taken off the list
# - not off the disk: see `_trim`.
MAX_HISTORY = 2000
# Jobs still in progress are never taken off the list, whatever their age.
ACTIVE = ("queued", "running", "detached")
VIDEO_SUFFIXES = {".mp4", ".webm", ".gif"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
# .webp is genuinely ambiguous: SaveAnimatedWEBP is the video fallback on
# ComfyUI installs without CreateVideo/VHS, and it is also a still format. The
# record's own `kind` decides; extension is only the fallback for orphans.
AMBIGUOUS_SUFFIXES = {".webp"}
MEDIA_SUFFIXES = VIDEO_SUFFIXES | IMAGE_SUFFIXES | AMBIGUOUS_SUFFIXES


@dataclass
class Record:
    id: str
    model_id: str
    prompt: str
    # "video" or "image". Images can produce several files from one job, so
    # `outputs` is the real field; `output` is kept as the first one for
    # backwards compatibility with history written before batches existed.
    kind: str = "video"
    outputs: list[str] = field(default_factory=list)
    fps: int = 0
    settings: dict = field(default_factory=dict)
    negative: str = ""
    negative_custom: bool = False
    prompt_raw: str = ""
    source_name: str = ""
    tier: str = ""
    length: int = 0
    seed: int = 0
    lightning: bool = False
    loras: list[str] = field(default_factory=list)
    status: str = "queued"
    message: str = ""
    output: str | None = None
    thumb: str | None = None
    width: int = 0
    height: int = 0
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    starred: bool = False
    # ComfyUI's own id for this job. Remembered the moment the graph is
    # accepted, because it is the only way back to work that ComfyUI is still
    # doing after this app has stopped waiting for it. Without it, a timeout
    # threw the link away: ComfyUI finished the render, wrote the file, and
    # nothing here ever went to collect it.
    prompt_id: str = ""
    # "local" or "cloud": which ComfyUI this job was sent to. Fixed when the
    # job is submitted - flipping the switch afterwards must not move a job
    # that is already uploaded to one machine onto the other half way through.
    target: str = "local"


class Library:
    def __init__(self, output_dir: Path, inbox_dir: Path | None = None) -> None:
        self.dir = output_dir
        self.thumbs = output_dir / ".thumbs"
        self.index = output_dir / ".history.jsonl"
        # Source images for image-to-image live here under the job's own id, so
        # "run again" still works; they are deleted with the job that owns them.
        self.inbox = inbox_dir
        self.records: dict[str, Record] = {}
        self.order: list[str] = []
        # Job ids something else still points at - a short drama's shots - so
        # they are never trimmed or cleared away. Set by the server; None means
        # nothing outside the library refers to its records.
        self.in_use: Callable[[], set[str]] | None = None

    # -- persistence ---------------------------------------------------------

    def load(self) -> None:
        if not self.index.is_file():
            return
        for line in self.index.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            known = {f for f in Record.__dataclass_fields__}
            record = Record(**{k: v for k, v in raw.items() if k in known})
            # Older records only had a single `output`.
            if record.output and not record.outputs:
                record.outputs = [record.output]
            elif record.outputs and not record.output:
                record.output = record.outputs[0]
            # A record whose video is gone is history we cannot show; drop it so
            # the gallery never offers a dead link.
            if record.status == "done" and record.outputs:
                record.outputs = [o for o in record.outputs if (self.dir / o).is_file()]
                if not record.outputs:
                    continue
                record.output = record.outputs[0]
            elif record.status == "running" and record.prompt_id:
                # ComfyUI had accepted it. Closing this app does not stop
                # ComfyUI - the launcher even reuses one that is still running
                # - so the render may well finish without us. Calling it a
                # failure left the file in ComfyUI's output folder and told the
                # user to render again. Detached jobs are what the reattacher
                # collects, or reports gone if ComfyUI no longer knows them.
                record.status = "detached"
                record.message = ("app 重開了。ComfyUI 那邊可能還在跑這個工作（或已經跑完）——"
                                  "不用重按，跑完會自己出現；如果 ComfyUI 也重開過，這裡會說要重新生成。")
            elif record.status in ("queued", "running"):
                # Interrupted by a restart before ComfyUI ever had it.
                record.status = "error"
                record.message = "app 重啟，這個工作沒跑完"
            # `add` appends a line rather than rewriting the file, so an id
            # can appear twice if a full save was cut short: the later wins.
            if record.id not in self.records:
                self.order.append(record.id)
            self.records[record.id] = record
        self._trim()

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(asdict(self.records[i]), ensure_ascii=False)
            for i in self.order
            if i in self.records
        ]
        tmp = self.index.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        # Windows refuses to replace a file another program has open, and a
        # virus scanner opens every file that was just written. The lock lasts
        # a moment; an error here used to end the job worker for good.
        for wait in (0.05, 0.2, 0.5, 1.0, 0):
            try:
                tmp.replace(self.index)
                return
            except PermissionError:
                if not wait:
                    raise
                time.sleep(wait)

    def _protected(self) -> set[str] | None:
        """Ids that must stay, or None when that cannot be worked out."""
        if self.in_use is None:
            return set()
        try:
            return set(self.in_use())
        except Exception:  # noqa: BLE001 - unknown means keep everything
            return None

    def _trim(self) -> None:
        """Keep the list to MAX_HISTORY records, oldest off first.

        Taking a record off the list leaves its files where they are. This used
        to delete them - starred work, and keyframes a short drama had accepted,
        included - silently, one file for every new job past 2000, and a single
        400-cell experiment gets there quickly. A file the list no longer knows
        is what "清孤兒檔" offers to delete, which is a choice the user makes.

        Starred records, records something still uses, and unfinished jobs are
        never taken off. If none of the old ones can go, the list stays longer.
        """
        excess = len(self.order) - MAX_HISTORY
        if excess <= 0:
            return
        keep = self._protected()
        if keep is None:
            return
        for job_id in list(self.order):
            if excess <= 0:
                break
            record = self.records.get(job_id)
            if record is not None and (record.starred or job_id in keep
                                       or record.status in ACTIVE):
                continue
            self.forget(job_id)
            excess -= 1

    def forget(self, job_id: str) -> bool:
        """Take a record off the list, keeping its output files on disk.

        The thumbnail and the image-to-image source copy go with it: both exist
        only to serve the record, and nothing could reach them afterwards.
        """
        record = self.records.pop(job_id, None)
        if job_id in self.order:
            self.order.remove(job_id)
        if record is None:
            return False
        extras = []
        if record.thumb:
            extras.append(self.thumbs / record.thumb)
        if self.inbox is not None and record.source_name:
            extras.append(self.inbox / f"{record.id}.png")
        for path in extras:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return True

    # -- records -------------------------------------------------------------

    def add(self, record: Record) -> Record:
        """Put a new job on the list and write it down.

        One line appended, not the whole history rewritten. At 2000 records a
        full save is a couple of megabytes; an experiment queues 400 jobs in a
        row, and rewriting the file for each one held the whole app (the page,
        progress, every request) for seconds at a time. A trim that took old
        records off still rewrites, so they do not come back on the next load.
        """
        self.records[record.id] = record
        self.order.append(record.id)
        before = len(self.order)
        self._trim()
        if len(self.order) != before or not self.index.is_file():
            self.save()
            return record
        try:
            line = json.dumps(asdict(record), ensure_ascii=False) + "\n"
            with self.index.open("rb") as fh:
                # A file edited by hand may not end in a newline; the new line
                # must not be glued onto the last record.
                fh.seek(0, 2)
                if fh.tell():
                    fh.seek(-1, 2)
                    if fh.read(1) != b"\n":
                        line = "\n" + line
            with self.index.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            self.save()
        return record

    def get(self, job_id: str) -> Record | None:
        return self.records.get(job_id)

    def recent(self, limit: int = 60, kind: str = "") -> list[Record]:
        """Most recent first. `kind` may be a comma-separated set.

        Several kinds at once matters because the image tab shows both `image`
        and `comic`. Filtering client-side instead means asking for N rows,
        getting N videos, and rendering an empty page.
        """
        wanted = {k.strip() for k in kind.split(",") if k.strip()}
        out: list[Record] = []
        for i in reversed(self.order):
            record = self.records.get(i)
            if record is None or (wanted and record.kind not in wanted):
                continue
            out.append(record)
            if len(out) >= limit:
                break
        return out

    def delete(self, job_id: str, persist: bool = True) -> bool:
        record = self.records.pop(job_id, None)
        if record is None:
            return False
        if job_id in self.order:
            self.order.remove(job_id)
        paths = [self.dir / o for o in (record.outputs or ([record.output] if record.output else []))]
        if record.thumb:
            paths.append(self.thumbs / record.thumb)
        if self.inbox is not None and record.source_name:
            paths.append(self.inbox / f"{record.id}.png")
        for path in paths:
            if path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass
        if persist:
            self.save()
        return True

    def clear(self, keep_starred: bool = True) -> int:
        # A short drama's accepted keyframes and clips are part of a project the
        # user is still working on, not loose gallery output: emptying the
        # gallery must not empty their shots too.
        keep = self._protected()
        if keep is None:
            raise RuntimeError("讀不到短劇專案用了哪些成品，為了不刪錯，這次沒有清。")
        removed = 0
        for job_id in list(self.order):
            record = self.records.get(job_id)
            if keep_starred and record and record.starred:
                continue
            if job_id in keep or (record and record.status in ACTIVE):
                continue
            removed += bool(self.delete(job_id, persist=False))
        self.save()
        return removed

    def star(self, job_id: str, value: bool) -> bool:
        record = self.records.get(job_id)
        if record is None:
            return False
        record.starred = value
        self.save()
        return True

    # -- disk ----------------------------------------------------------------

    def stats(self) -> dict:
        # Which record produced each file, so kind is authoritative and only
        # unowned files fall back to guessing from the extension.
        owner = {o: r.kind for r in self.records.values() for o in r.outputs}
        files = 0
        total = 0
        videos = images = 0
        if self.dir.is_dir():
            for path in self.dir.iterdir():
                if not path.is_file() or path.suffix.lower() not in MEDIA_SUFFIXES:
                    continue
                files += 1
                total += path.stat().st_size
                kind = owner.get(path.name)
                if kind is None:
                    kind = "video" if path.suffix.lower() in VIDEO_SUFFIXES else "image"
                if kind == "video":
                    videos += 1
                else:
                    images += 1
        known = set(owner)
        on_disk_known = sum(1 for o in known if (self.dir / o).is_file())
        return {
            "dir": str(self.dir),
            "count": files,
            "videos": videos,
            "images": images,
            "bytes": total,
            "records": len(self.records),
            "orphans": max(0, files - on_disk_known),
            "starred": sum(1 for r in self.records.values() if r.starred),
        }

    def sweep_orphans(self) -> int:
        """Delete media files with no matching record (e.g. from an old run)."""
        known = {o for r in self.records.values() for o in r.outputs}
        removed = 0
        if not self.dir.is_dir():
            return 0
        for path in self.dir.iterdir():
            if not path.is_file():
                continue
            if path.suffix.lower() not in MEDIA_SUFFIXES:
                continue
            if path.name not in known:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed
