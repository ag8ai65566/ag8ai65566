"""本機自我檢測: every downloaded model makes one small picture or one second of video.

Why this exists
---------------
Every graph this app builds has been checked by ComfyUI's own validator, but
validation is not generation: it never loads a weight, never runs out of
memory, never decodes a frame. This runs the real path - the same submit
functions and the same worker the pages use - once per installed model, small
enough to finish in minutes, and writes down for each one: did a file come
out, how long the job ran, and how close the card and the machine came to
running out of memory.

Memory is read from ComfyUI's /system_stats once a second. Those numbers are
the whole card and the whole computer, other programs included, and a sample a
second can miss a short spike - so the page reports "the most that was in use
at any sample", never "what this model needs".

Like approach.drive, the loop is handed the operations it needs (submit a case,
look up a job, sample memory, interrupt), so the order, the time limits and the
stop button are tested without a GPU.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

# Plain, safe-for-work subjects: the point is whether the model runs, and a
# report someone may paste into a chat should be fine to paste anywhere.
# A test picture is clearly an adult and dressed, whatever the checkpoint
# leans towards: the first run on the GPU, with "1girl" alone, came back from
# NoobAI half undressed. The negative is added to each model's own default.
TAG_PROMPT = ("1girl, adult, mature female, solo, smile, upper body, looking at viewer, sweater, "
              "simple background, soft lighting")
PHOTO_PROMPT = "photo of a smiling adult woman wearing a sweater, upper body, soft window light, plain background"
SAFE_NEGATIVE = "nsfw, nude, nipples, cleavage, lingerie, child, loli"
EDIT_PROMPT = "change the background to a clear blue sky"
VIDEO_PROMPT = "the camera slowly pushes in, a light breeze, subtle natural motion"
SEED = 20261218
VIDEO_SECONDS = 1.0

# A 1024px SDXL picture is well under a minute on a 10GB card; a second of
# video from a model that does not fit in VRAM can take a long time while
# weights stream from system memory. Past these, the case is called failed and
# ComfyUI is interrupted so the next model gets the card.
IMAGE_TIMEOUT = 15 * 60
VIDEO_TIMEOUT = 60 * 60

# Job states that end a case. "detached" is not one of them: it means this app
# stopped listening while ComfyUI kept going, and the reattacher will still
# bring the result home.
FINISHED = ("done", "error")
KEEP_RUNS = 5


@dataclass
class Case:
    kind: str                 # "image" or "video"
    model_id: str
    label: str
    detail: str = ""          # what will be made, in words: size, length, steps
    vram_hint_gb: int = 0     # the catalogue's own recommendation, for ordering
    bytes_hint: int = 0       # download size: the tie-break between two "24GB" models
    status: str = "pending"   # pending, running, ok, error, skipped, stopped
    job_id: str = ""
    seconds: float = 0.0      # the job's own run time, queue wait excluded
    vram_peak_gb: float = 0.0
    ram_peak_gb: float = 0.0
    output: str = ""
    message: str = ""


@dataclass
class Run:
    id: str
    created: float = field(default_factory=time.time)
    finished: float | None = None
    status: str = "running"   # running, done, stopped, error
    message: str = ""
    cases: list[Case] = field(default_factory=list)
    # What the machine was when this ran: GPU, memory, ComfyUI and PyTorch
    # versions, COMFY_ARGS. Results from a different setup are not comparable.
    env: dict = field(default_factory=dict)

    def counts(self) -> dict:
        out = {"ok": 0, "error": 0, "skipped": 0, "stopped": 0, "pending": 0, "running": 0}
        for c in self.cases:
            out[c.status] = out.get(c.status, 0) + 1
        return out

    def public(self) -> dict:
        return {**asdict(self), "counts": self.counts(), "report": report(self)}

    @classmethod
    def from_dict(cls, raw: dict) -> "Run":
        cases = [Case(**{k: v for k, v in c.items() if k in Case.__dataclass_fields__})
                 for c in raw.get("cases") or []]
        keep = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__ and k != "cases"}
        return cls(**keep, cases=cases)


class Store:
    """The last few runs, in one JSON file next to the job history."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.runs: dict[str, Run] = {}

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for item in raw.get("runs") or []:
            try:
                run = Run.from_dict(item)
            except TypeError:
                continue
            # A run that was going when the app stopped is not going any more.
            if run.status == "running":
                run.status = "stopped"
                run.message = "app 關掉時這次檢測還沒跑完。"
                for c in run.cases:
                    if c.status in ("pending", "running"):
                        c.status = "stopped"
            self.runs[run.id] = run

    def save(self) -> None:
        newest = sorted(self.runs.values(), key=lambda r: -r.created)[:KEEP_RUNS]
        self.runs = {r.id: r for r in newest}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"runs": [asdict(r) for r in newest]}, ensure_ascii=False,
                                  indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, run: Run) -> Run:
        self.runs[run.id] = run
        self.save()
        return run

    def latest(self) -> Run | None:
        return max(self.runs.values(), key=lambda r: r.created, default=None)

    def running(self) -> Run | None:
        return next((r for r in self.runs.values() if r.status == "running"), None)


def new_run(cases: list[Case], env: dict | None = None) -> Run:
    return Run(id=uuid.uuid4().hex[:10], cases=cases, env=dict(env or {}))


def order(cases: list[Case]) -> list[Case]:
    """Pictures first, then video from the lightest model to the heaviest.

    The cheap cases answer "does anything work at all" within minutes, and a
    model that takes the whole machine down - the likeliest end of a run on a
    small card - goes last, so it cannot cost the answers for the others.
    """
    return sorted(cases, key=lambda c: (c.kind != "image", c.vram_hint_gb, c.bytes_hint, c.label))


def gib(n: float) -> float:
    return round((n or 0) / 1024**3, 1)


def memory_in_use(stats: dict) -> tuple[float, float, float, float]:
    """(VRAM used, VRAM total, RAM used, RAM total) in bytes, from /system_stats."""
    devices = stats.get("devices") or []
    gpus = [d for d in devices if d.get("type") == "cuda"] or devices
    gpu = gpus[0] if gpus else {}
    v_total = float(gpu.get("vram_total") or 0)
    v_free = float(gpu.get("vram_free") or 0)
    system = stats.get("system") or {}
    r_total = float(system.get("ram_total") or 0)
    r_free = float(system.get("ram_free") or 0)
    return (max(0.0, v_total - v_free) if v_total else 0.0, v_total,
            max(0.0, r_total - r_free) if r_total else 0.0, r_total)


async def drive(
    run: Run,
    *,
    submit: Callable[[Case], Awaitable[str]],
    job: Callable[[str], object | None],
    sample: Callable[[], Awaitable[dict | None]],
    interrupt: Callable[[], Awaitable[None]],
    alive: Callable[[], Awaitable[bool]],
    cancelled: Callable[[], bool],
    save: Callable[[], None],
    before: Callable[[Case], Awaitable[None]] | None = None,
    tick: float = 1.0,
    timeout_for: Callable[[Case], float] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Run:
    """Run every case in order, one at a time, and fill in what happened.

    `submit` queues a case and returns its job id (raising ValueError with a
    reason the user can read if the app refuses it). `job` looks a job up and
    returns something with `status`, `message`, `started`, `finished`, `output`.
    `before` runs ahead of each case; the server uses it to have ComfyUI drop
    the previous model, so every case starts from the same empty card and its
    time includes loading its own weights, as a first use would.
    """
    limit = timeout_for or (lambda c: IMAGE_TIMEOUT if c.kind == "image" else VIDEO_TIMEOUT)
    try:
        for index, case in enumerate(run.cases):
            if cancelled():
                break
            case.status, case.message = "running", "排隊中…"
            save()
            if before is not None:
                await before(case)
            try:
                case.job_id = await submit(case)
            except ValueError as exc:
                case.status, case.message = "error", str(exc)
                save()
                continue

            began = clock()
            vram_peak = ram_peak = 0.0
            record = None
            while True:
                record = job(case.job_id)
                stats = await sample()
                # "detached" is the app having stopped listening, not ComfyUI
                # having stopped working: the job is still on the card.
                if stats and record is not None and getattr(record, "status", "") in ("running", "detached"):
                    v_used, _, r_used, _ = memory_in_use(stats)
                    vram_peak, ram_peak = max(vram_peak, v_used), max(ram_peak, r_used)
                if record is None:
                    case.status, case.message = "error", "這個工作不見了（被刪掉了？）"
                    break
                if record.status in FINISHED:
                    break
                case.message = getattr(record, "message", "") or "跑著…"
                if cancelled():
                    await interrupt()
                    case.status, case.message = "stopped", "你按了停止。"
                    break
                if clock() - began > limit(case):
                    await interrupt()
                    case.status = "error"
                    case.message = (f"超過 {int(limit(case) // 60)} 分鐘還沒跑完，已中斷。"
                                    "顯存不夠時權重會在記憶體和顯示卡之間搬來搬去，可能就是慢在這裡。")
                    break
                await asyncio.sleep(tick)

            case.vram_peak_gb, case.ram_peak_gb = gib(vram_peak), gib(ram_peak)
            if record is not None and case.status == "running":
                started = getattr(record, "started", None)
                finished = getattr(record, "finished", None)
                if started and finished:
                    case.seconds = round(finished - started, 1)
                if record.status == "done" and getattr(record, "output", None):
                    case.status, case.output, case.message = "ok", record.output, ""
                else:
                    case.status = "error"
                    case.message = getattr(record, "message", "") or "沒有產生檔案"
            save()

            if case.status == "error" and not await alive():
                # The likeliest reason ComfyUI is gone mid-run is that it ran
                # out of system memory and Windows closed it. Every later case
                # would fail the same way for a reason that is not theirs.
                for rest in run.cases[index + 1:]:
                    rest.status = "skipped"
                    rest.message = "ComfyUI 停了，這個沒測到。"
                run.status = "error"
                run.message = ("跑到「" + case.label + "」時 ComfyUI 沒有回應了，多半是記憶體不夠被關掉。"
                               "重新開 ComfyUI 之後，可以只測沒過的那幾個。")
                return run

        if cancelled():
            for c in run.cases:
                if c.status in ("pending", "running"):
                    c.status, c.message = "stopped", "你按了停止。"
            run.status, run.message = "stopped", "已停止。"
        else:
            run.status = "done"
            counts = run.counts()
            run.message = f"{counts['ok']} 個成功，{counts['error']} 個失敗。"
        return run
    finally:
        run.finished = time.time()
        save()


STATUS_WORDS = {"ok": "成功", "error": "失敗", "skipped": "沒測", "stopped": "停止",
                "pending": "等待", "running": "進行中"}


def report(run: Run) -> str:
    """Plain text, for pasting into a message or a bug report."""
    env = run.env or {}
    lines = [f"wan-video 本機自我檢測（{time.strftime('%Y-%m-%d %H:%M', time.localtime(run.created))}）"]
    hw = " · ".join(filter(None, [
        env.get("gpu", ""),
        f"顯存 {env['vram_gb']}GB" if env.get("vram_gb") else "",
        f"記憶體 {env['ram_gb']}GB" if env.get("ram_gb") else "",
    ]))
    if hw:
        lines.append(hw)
    sw = " · ".join(filter(None, [
        f"ComfyUI {env['comfy']}" if env.get("comfy") else "",
        f"PyTorch {env['torch']}" if env.get("torch") else "",
        f"COMFY_ARGS={env['comfy_args']}" if env.get("comfy_args") else "COMFY_ARGS=（沒有）",
    ]))
    lines.append(sw)
    lines.append("")
    for c in run.cases:
        head = f"[{STATUS_WORDS.get(c.status, c.status)}] {'圖' if c.kind == 'image' else '影片'}｜{c.label}"
        bits = [c.detail]
        if c.seconds:
            bits.append(f"{c.seconds:g} 秒")
        if c.vram_peak_gb:
            bits.append(f"顯存最多用到 {c.vram_peak_gb}GB")
        if c.ram_peak_gb:
            bits.append(f"記憶體最多用到 {c.ram_peak_gb}GB")
        lines.append(head + "｜" + "，".join(b for b in bits if b))
        if c.message and c.status != "ok":
            lines.append("    " + c.message.replace("\n", " ")[:400])
    if run.message:
        lines += ["", run.message]
    return "\n".join(lines)
