"""Drop an image, pick a model, type an instruction, get a short animation.

A single-worker queue in front of ComfyUI: one job at a time, because the GPU
is the bottleneck and everything else just waits its turn.

On VRAM: the per-model numbers are a *recommendation*, not a gate. Nothing here
refuses a job because a card looks small - ComfyUI swaps weights out to system
RAM and runs slower instead. The UI says how much headroom you have and offers
the flags that make a tight fit work; the choice is the user's.
"""

from __future__ import annotations

import asyncio
import contextvars
import errno
import inspect as pyinspect  # `inspect` is an endpoint below
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path

import aiohttp

import approach as approach_mod
import artistlab
import artists
import assemble
import charpacks
import civitai
import claims
import comics
import config
import anime
import controlnets
import images
import downloader
import envfile
import hfhub
import experiments as exp_mod
import inspect_image
import kaloscope
import library
import localonly
import mangaread
import pagelayout
import pixai
import posebook
import promptbook
import prompts
import promptdoctor
import promptmerge
import quicktags
import shortdrama
import styles
import refs as refslib
import registry
import reverse
import runner as runner_mod
import runpod
import selftest
import sources
import tags
import training
import updates
import upscalers
import wangp
import wfimport
import workflow
import comfy_client
import comfyboot
from comfy_client import ComfyClient, ComfyError
import fastapi.params
from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps

STATIC = Path(__file__).parent / "static"

app = FastAPI(title="wan-drop")
# Other web pages in the same browser must not drive this app: see localonly.py.
app.add_middleware(localonly.LocalOnly)


@app.exception_handler(downloader.NotEnoughSpace)
async def _not_enough_space(_request, exc: downloader.NotEnoughSpace) -> JSONResponse:
    # Every download button goes through the manager, so one handler covers
    # them all, with the same sentence the page already shows for errors.
    return JSONResponse({"detail": str(exc)}, status_code=400)


# Every error leaves this app as {"detail": "<a sentence>"}, because that is
# the one shape the page knows how to show. Without these, a crash went out as
# the plain text "Internal Server Error" - which the page fed to JSON.parse and
# showed as "Unexpected token 'I'… is not valid JSON" - and FastAPI's own
# validation error went out as a list of objects, shown as "[object Object]".
_INVALID = {
    "missing": "沒有填", "int_parsing": "要是整數", "int_type": "要是整數",
    "float_parsing": "要是數字", "float_type": "要是數字", "bool_parsing": "要是「是」或「否」",
    "string_type": "要是文字", "json_invalid": "不是正確的 JSON", "dict_type": "格式不對",
    "list_type": "要是一串值",
}


def upright(data: bytes) -> bytes:
    """A phone photo, turned the way it was taken.

    Phones store a portrait photo as a landscape bitmap with an EXIF note
    saying "rotate me". PIL ignores the note, so a portrait shot went into
    image-to-video and image-to-image lying on its side, and its aspect ratio
    picked a landscape size. Anything without the note comes back untouched,
    byte for byte; anything unreadable too, for the caller to refuse.
    """
    try:
        opened = Image.open(io.BytesIO(data))
        orientation = opened.getexif().get(0x0112, 1)
        if orientation in (None, 1):
            return data
        turned = ImageOps.exif_transpose(opened)
        out = io.BytesIO()
        turned.save(out, "PNG")
        return out.getvalue()
    except Exception:  # noqa: BLE001 - not a picture: the caller says so
        return data


def _short(text: object, limit: int = 200) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


@app.exception_handler(RequestValidationError)
async def _invalid_request(_request, exc: RequestValidationError) -> JSONResponse:
    problems = []
    for err in exc.errors()[:4]:
        where = ".".join(str(p) for p in err.get("loc") or ()
                         if p not in ("body", "query", "path", "form", "header")) or "送出的資料"
        problems.append(f"「{where}」{_INVALID.get(err.get('type'), _short(err.get('msg'), 80))}")
    return JSONResponse({"detail": "送出的資料有問題：" + "；".join(problems)}, status_code=422)


@app.exception_handler(ValueError)
async def _bad_value(_request, exc: ValueError) -> JSONResponse:
    # Mostly `int(payload.get(...))` on a value that is not a number. Printed
    # too, since this handler stops it reaching the server log on its own.
    traceback.print_exception(exc)
    return JSONResponse({"detail": f"這個要求處理不了（多半是某一欄的值不對）：{_short(exc)}"},
                        status_code=400)


@app.exception_handler(Exception)
async def _crashed(_request, exc: Exception) -> JSONResponse:
    # Starlette still logs the traceback after this answer goes out.
    return JSONResponse(
        {"detail": f"這個 app 出錯了（{type(exc).__name__}: {_short(exc)}）。再試一次；"
                   "一直發生的話，把這段文字貼給幫你維護的人。"},
        status_code=500)


client = ComfyClient(config.COMFY_URL)
# The rented GPU, if the user has one. Its ComfyUI is a second address; which
# one a job uses is decided when the job is submitted and stored on the job, so
# flipping the switch later does not move a job that is already queued.
cloud = runpod.Cloud(runpod.Store(config.CLOUD_STATE))
_job_comfy: contextvars.ContextVar[ComfyClient | None] = contextvars.ContextVar(
    "job_comfy", default=None)


def comfy() -> ComfyClient:
    """The ComfyUI the job being run right now goes to: local unless it is a cloud job."""
    return _job_comfy.get() or client


def on_cloud() -> bool:
    """Will the next job go to the rented machine?"""
    return cloud.state.target == "cloud"
models = downloader.Manager(config.MODELS_DIR)
lib = library.Library(config.OUTPUT_DIR, config.STAGING_DIR)
book = promptbook.Book(config.OUTPUT_DIR.parent / "promptbook.jsonl")
queue: asyncio.Queue[tuple[str, bytes]] = asyncio.Queue()
running: set[str] = set()
# Strong references to fire-and-forget tasks; see civitai_download.
_background: set[asyncio.Task] = set()


UPLOAD_MODEL_ID = "user-upload"
# A joined episode is its own kind of thing: no model made it, and it must not
# borrow the name of the one that made its shots. It is also not the same as an
# imported file, because deleting the shots it was built from does not
# invalidate it - it is a finished, independent file.
ASSEMBLY_MODEL_ID = "drama-assembly"

# Caps on an imported still. Not about disk - a decompression bomb is a small
# file that becomes gigabytes of pixels in memory, and a keyframe has no reason
# to be anywhere near either limit.
MAX_IMPORT_BYTES = 80_000_000
MAX_IMPORT_PIXELS = 64_000_000


def model_label(record: library.Record) -> str:
    """Records span two catalogues; look in the right one."""
    # An imported picture was not generated here, so it must not wear the name
    # of a model that did not make it - "which model produced this" has to keep
    # meaning what it says.
    if record.model_id == UPLOAD_MODEL_ID:
        return "（你自己匯入的圖）"
    if record.model_id == ASSEMBLY_MODEL_ID:
        return "（整集接起來的成品）"
    if record.kind in ("image", "comic"):
        model = images.resolve(record.model_id)
        return model.label if model else record.model_id
    model = registry.get(record.model_id)
    return model.label if model else record.model_id


def public(record: library.Record) -> dict:
    progress = getattr(record, "_progress", 0.0)
    return {
        "id": record.id,
        "model": record.model_id,
        "model_label": model_label(record),
        "prompt": record.prompt,
        # The prompt as typed, before any auto prefix - so "run again" does not
        # prepend Pony's score tags a second time.
        "prompt_raw": record.prompt_raw or record.prompt,
        "negative": record.negative,
        "negative_custom": record.negative_custom,
        "source": record.source_name,
        "status": record.status,
        "progress": round(progress, 3),
        "message": record.message,
        "kind": record.kind,
        "output": f"/outputs/{record.output}" if record.output else None,
        "outputs": [f"/outputs/{o}" for o in record.outputs],
        "fps": record.fps,
        # Interpolation raises the playback rate without changing the duration,
        # so both numbers are reported rather than one standing in for the other.
        "out_fps": (record.settings or {}).get("out_fps") or record.fps,
        "duration": round(record.length / record.fps, 2) if record.fps and record.length else 0,
        "settings": record.settings,
        "thumb": f"/thumbs/{record.thumb}" if record.thumb else None,
        "tier": record.tier,
        "length": record.length,
        "seed": record.seed,
        "lightning": record.lightning,
        "loras": record.loras,
        "starred": record.starred,
        "size": f"{record.width}x{record.height}" if record.width else None,
        "created": record.created,
        "elapsed": round((record.finished or time.time()) - (record.started or record.created), 1),
    }


@app.on_event("startup")
async def startup() -> None:
    for d in (config.OUTPUT_DIR, lib.thumbs, config.STAGING_DIR, config.INBOX_DIR):
        d.mkdir(parents=True, exist_ok=True)
    lib.load()
    book.load()
    cloud.store.load()
    APPROACH.load()
    LABS.load()
    SELFTEST.load()
    # A finished download changes what ComfyUI can offer, and its /object_info
    # is cached; drop that cache or the new model looks uninstalled.
    models.on_change = client.invalidate
    models.start()
    _start_worker()
    app.state.reattacher = asyncio.create_task(reattacher())
    app.state.comfy_sweep = asyncio.create_task(_sweep_later())
    app.state.cloud_keeper = asyncio.create_task(cloud_keeper())


async def _sweep_later() -> None:
    """Tidy ComfyUI's copies once things have settled, off the startup path."""
    await asyncio.sleep(60)
    try:
        freed = await asyncio.get_running_loop().run_in_executor(None, sweep_comfy_copies)
        if freed["files"]:
            print(f"清掉 ComfyUI 那邊重複的 {freed['files']} 個檔案（{freed['bytes'] / 1e6:.0f}MB）")
    except Exception:  # noqa: BLE001 - tidying never takes the app down
        traceback.print_exc()


@app.on_event("shutdown")
async def shutdown() -> None:
    lib.save()
    book.flush()
    for task in (getattr(app.state, "worker", None),
                 getattr(app.state, "reattacher", None),
                 getattr(app.state, "cloud_keeper", None), models.stop()):
        if task:
            task.cancel()


async def worker() -> None:
    """Serial job runner. Survives individual job failures."""
    while True:
        # A third element for the one model that takes a second picture; older
        # two-element items are still accepted so nothing in flight breaks.
        item = await queue.get()
        job_id, image_bytes = item[0], item[1]
        end_bytes = item[2] if len(item) > 2 else b""
        record = lib.get(job_id)
        if record is None:
            queue.task_done()
            continue
        running.add(job_id)
        bound = None
        try:
            if record.target == "cloud":
                # A rented machine may still be booting - the first boot
                # installs ComfyUI - so this wait narrates itself on the card.
                def say(text: str, record=record) -> None:
                    record.message = text
                record.message = "等雲端機就緒…"
                await cloud.wait_ready(say)
                job_client = cloud.comfy()
                if job_client is None:
                    raise runpod.CloudError("雲端機沒有開。到「設定」分頁的「雲端 GPU」開機。")
                bound = _job_comfy.set(job_client)
                cloud.touch()
            # Waited for per job, not once at startup. Outside the try, a
            # ComfyUI that is slow to boot kills the only queue consumer, and
            # because nothing restarts it every later job sits at "排隊中"
            # forever with no error to show for it.
            record.message = "等 ComfyUI 就緒…"
            await comfy().wait_until_ready()
            record.status, record.started = "running", time.time()
            record.message = "準備中…"
            await run_job(record, image_bytes, end_bytes)
            record.status, record.message = "done", getattr(record, "_note", "")
            record._progress = 1.0
        except (ComfyError, workflow.UnsupportedModel, runpod.CloudError) as exc:
            record.status, record.message = "error", str(exc)
        except Exception as exc:  # noqa: BLE001 - never kill the worker
            # A job ComfyUI accepted is ComfyUI's now: it will finish whether
            # or not this app was still listening. Losing the connection - or
            # timing out because ComfyUI's HTTP thread was blocked loading a
            # 21GB model - is not a reason to throw that away. A user waited a
            # long time, got a timeout, and the render was going the whole time
            # with nothing here left to collect it.
            if record.prompt_id:
                record.status = "detached"
                # "ComfyUI is still at it" was said for every failure, a full
                # disk and a closed ComfyUI included. Say which it is.
                record.message = (
                    _disk_trouble(exc) or _comfy_gone(exc) or
                    "這個 app 等不下去了，但 ComfyUI 那邊還在跑（或已經跑完）。"
                    "沒有取消，也不用重按 —— 跑完會自己出現。")
                traceback.print_exc()
            else:
                record.status = "error"
                # `explain` turns a connection failure into "ComfyUI is not
                # running, here is how to start it". Anything it does not
                # recognise still falls back to the class name and the message.
                # `explain`'s advice is about this computer's ComfyUI - how to
                # install it, how to start it - and is wrong for a rented one.
                record.message = (
                    f"雲端機那邊出錯了：{type(exc).__name__}: {exc}"
                    if record.target == "cloud"
                    else comfy_client.explain(exc, config.COMFY_URL))
                traceback.print_exc()
        finally:
            if record.target == "cloud":
                cloud.touch()
            if bound is not None:
                _job_comfy.reset(bound)
            # A detached job has not finished - something else is still doing
            # it - so it must not be stamped with an end time.
            if record.status != "detached":
                record.finished = time.time()
            running.discard(job_id)
            _save_library()
            queue.task_done()


def _save_library() -> bool:
    """Save the job list; on failure say so and carry on.

    Called where an exception would end the job worker. There is one worker
    and nothing restarted it, so a single failed save - a virus scanner
    holding the file, a full disk - left every later job at "排隊中" for good.
    What is not saved now is saved by the next job.
    """
    try:
        lib.save()
        return True
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return False


def _start_worker() -> asyncio.Task:
    task = asyncio.create_task(worker())
    task.add_done_callback(_worker_stopped)
    app.state.worker = task
    return task


def _worker_stopped(task: asyncio.Task) -> None:
    """Start a new worker if the old one died. A cancelled one was meant to stop."""
    if task.cancelled():
        return
    exc = task.exception()
    print(f"job worker stopped ({type(exc).__name__}: {exc}); starting a new one",
          file=sys.stderr)
    if exc is not None:
        traceback.print_exception(exc)
    _start_worker()


async def reattacher() -> None:
    """Keep checking for jobs ComfyUI finished while this app was not looking.

    A background loop rather than something the user has to press: the whole
    point is that they already waited once. Cheap - it does nothing at all
    unless a job is actually detached.
    """
    while True:
        try:
            if any(r.status == "detached" for r in lib.records.values()):
                await reattach()
        except Exception:  # noqa: BLE001 - this loop must never die
            traceback.print_exc()
        await asyncio.sleep(15)


async def cloud_keeper() -> None:
    """Look after the rented machine while it exists.

    Once a minute: tell the machine this app is still here (otherwise its own
    dead-man switch stops it), and give it back if nothing has used it for the
    idle limit. A job queued or running for it counts as use.
    """
    while True:
        await asyncio.sleep(60)
        try:
            if not cloud.state.pod_id or not runpod.api_key():
                continue
            agent = cloud.agent
            if agent is not None:
                try:
                    await agent.ping()
                except Exception:  # noqa: BLE001 - still booting, or gone
                    pass
            busy = any(r.target == "cloud" and r.status in ("queued", "running", "detached")
                       for r in lib.records.values())
            await cloud.idle_tick(busy)
        except Exception:  # noqa: BLE001 - this loop must never die
            traceback.print_exc()


# What each kind of node is doing, in words, and roughly how far through the
# job it is. Only the sampler reports a percentage, so everything after it used
# to leave the message reading "生成中 100%" - on a 10GB card decoding 121
# frames takes longer than the sampling did, and the page looked frozen for all
# of it. The sampler is also capped below 1.0 here so that 100% can only ever
# mean finished.
PHASE_BY_CLASS = {
    "VAEDecode": ("解碼影片…（顯存小的話這步最久，也最容易爆）", 0.88),
    "VAEDecodeTiled": ("分塊解碼影片…（顯存小的話這步最久）", 0.88),
    "VAEDecodeAudio": ("解碼聲音…", 0.90),
    "CreateVideo": ("組成影片…", 0.94),
    "SaveVideo": ("存檔…", 0.97),
    "SaveAnimatedWEBP": ("存檔…", 0.97),
    "SaveWEBM": ("存檔…", 0.97),
    "RIFE VFI": ("補幀…", 0.92),
    "FILM VFI": ("補幀…", 0.92),
    "ImageUpscaleWithModel": ("放大…", 0.92),
    "UNETLoader": ("載入模型…（第一次會比較久）", 0.04),
    "CheckpointLoaderSimple": ("載入模型…（第一次會比較久）", 0.04),
    "UnetLoaderGGUF": ("載入模型…（第一次會比較久）", 0.04),
    "CLIPLoader": ("載入文字編碼器…", 0.06),
    "VAELoader": ("載入 VAE…", 0.07),
}
# Sampling is most of the work but not all of it, so its own 0-100% is mapped
# into this range instead of reaching 1.0.
SAMPLING_CEILING = 0.85

# Each sampler reports its own 0-100%. Wan 2.2 14B runs two in a row (the
# high-noise expert, then the low-noise one), so the bar filled to 85%, fell
# back to 0 and filled again - seen on the RTX 3080 on 2026-12-18, where the
# second half of a 268 s job sat under a bar that had just gone backwards.
SAMPLER_CLASSES = frozenset({"KSampler", "KSamplerAdvanced", "SamplerCustom",
                             "SamplerCustomAdvanced"})


class _Stages:
    """Per-sampler progress as one fraction of all the sampling in a graph."""

    def __init__(self, graph: dict):
        self.graph = graph or {}
        self.total = max(1, sum(1 for node in self.graph.values()
                                if str((node or {}).get("class_type") or "") in SAMPLER_CLASSES))
        self.seen: list[str] = []

    def started(self, node_id: str) -> None:
        node = self.graph.get(node_id) or {}
        if str(node.get("class_type") or "") in SAMPLER_CLASSES and node_id not in self.seen:
            self.seen.append(node_id)

    def fraction(self, value: float) -> float:
        # A sampler ComfyUI had cached never starts, so the count can come up
        # short; that only makes the bar slower, never makes it go back.
        done = min(max(len(self.seen) - 1, 0), self.total - 1)
        return (done + min(max(value, 0.0), 1.0)) / self.total


def _phase_for(graph: dict, node_id: str) -> tuple[str, float] | None:
    """A human phase for the node ComfyUI just started, if we know one."""
    node = (graph or {}).get(node_id) or {}
    phase = PHASE_BY_CLASS.get(str(node.get("class_type") or ""))
    if phase:
        return phase
    title = ((node.get("_meta") or {}).get("title") or "").strip()
    return (f"{title}…", 0.0) if title else None


async def _store_outputs(record: library.Record, files) -> None:
    """Download ComfyUI's output files and file them under this job's id."""
    record.outputs = []
    for index, f in enumerate(files):
        data = await comfy().download(f)
        suffix = Path(f.filename).suffix or (".png" if record.kind == "image" else ".mp4")
        name = f"{record.id}{'' if index == 0 else f'-{index + 1}'}{suffix}"
        (config.OUTPUT_DIR / name).write_bytes(data)
        record.outputs.append(name)
        _drop_comfy_copy(f, len(data))
    record.output = record.outputs[0] if record.outputs else None


# -- ComfyUI's own copies ------------------------------------------------------
# ComfyUI writes every result into its own output folder, and every picture this
# app hands it into input/wan-drop. The app downloaded the result and never
# looked back, so each video was on disk twice and deleting it here left
# ComfyUI's copy behind: 344MB in ComfyUI/output against the app's own 43MB on
# the user's machine (2026-12-18). Only the folders this app names its outputs
# into are touched - a user's own ComfyUI work is never this app's to delete.
COMFY_OUTPUT_FOLDERS = ("wan", "img", "comic")
STALE_UPLOAD = 2 * 86400     # no job waits in ComfyUI's queue for two days


def _comfy_root() -> Path | None:
    """ComfyUI's folder on this machine, or None (Docker, not installed)."""
    try:
        return comfyboot.find().comfy
    except Exception:  # noqa: BLE001 - not knowing just means not cleaning
        return None


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except (OSError, ValueError):
        return False


def _drop_comfy_copy(f, size: int) -> None:
    """Delete ComfyUI's copy of an output this app has just saved.

    Only for the local ComfyUI (a rented machine's disk is not here), only in
    this app's own subfolders, and only a file of exactly the size just saved -
    a ComfyUI started with a different output folder simply has no match.
    """
    if comfy() is not client or getattr(f, "type", "") != "output":
        return
    sub = (f.subfolder or "").replace("\\", "/")
    top = sub.split("/")[0]
    if top not in COMFY_OUTPUT_FOLDERS:
        return
    root = _comfy_root()
    if root is None:
        return
    path = root / "output" / sub / f.filename
    try:
        # Inside the app's own subfolder once resolved: "wan/../mine" is not.
        if (_inside(path, root / "output" / top) and path.is_file()
                and path.stat().st_size == size):
            path.unlink()
    except OSError:
        pass


def sweep_comfy_copies(root: Path | None = None, now: float | None = None) -> dict:
    """Clear out what ComfyUI kept of this app's jobs: run at startup.

    * An output whose job is finished and saved here (same size), or whose job
      the user deleted, goes. One whose job is still running, waiting to be
      collected, or failed to download stays - it is the only copy.
    * A picture uploaded for a job goes once it is two days old.
    Returns how much was freed, for the log.
    """
    root = root if root is not None else _comfy_root()
    now = time.time() if now is None else now
    freed = {"files": 0, "bytes": 0}
    if root is None:
        return freed

    def drop(path: Path) -> None:
        try:
            size = path.stat().st_size
            path.unlink()
            freed["files"] += 1
            freed["bytes"] += size
        except OSError:
            pass

    saved_sizes: dict[str, set[int]] = {}
    for record in lib.records.values():
        sizes = set()
        for name in record.outputs or []:
            try:
                sizes.add((config.OUTPUT_DIR / name).stat().st_size)
            except OSError:
                pass
        saved_sizes[record.id] = sizes
    for top in COMFY_OUTPUT_FOLDERS:
        folder = root / "output" / top
        if not folder.is_dir():
            continue
        for path in folder.rglob("*"):
            if not path.is_file():
                continue
            # ComfyUI names them <prefix>_00001_.ext; the prefix is the job id
            # (and -pNN for a storyboard panel).
            job_id = path.name.split("_")[0].split("-p")[0]
            record = lib.get(job_id)
            if record is None:
                # Deleted here, or older than the history. Give a job that is
                # being written right now (no record yet) a day.
                if now - path.stat().st_mtime > 86400:
                    drop(path)
                continue
            if record.status != "done":
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size in saved_sizes.get(job_id, ()) or record.kind == "comic":
                # A storyboard's panels are saved under their own names; the
                # finished page is the deliverable either way.
                drop(path)
    uploads = root / "input" / "wan-drop"
    if uploads.is_dir():
        for path in uploads.iterdir():
            try:
                if path.is_file() and now - path.stat().st_mtime > STALE_UPLOAD:
                    drop(path)
            except OSError:
                pass
    return freed


async def provision(record: library.Record, graph: dict) -> None:
    """On a rented machine, put every model file this graph names onto it.

    The machine's ComfyUI is asked which files it lacks - the same check that
    would otherwise fail the job - and each name is looked up: a catalogue
    file is downloaded by the machine itself, a file only this computer has is
    uploaded. Then it is asked again, because a downloaded VAE can be what
    makes the next missing file visible. A local job does nothing here.
    """
    if record.target != "cloud":
        return
    job_client = comfy()
    tried: set[str] = set()
    for _ in range(3):
        wanted = []
        for issue in await job_client.diagnose(graph):
            value = str(issue.value or "")
            if (issue.kind in ("no-files", "bad-choice")
                    and sources.looks_like_model_file(value) and value not in wanted):
                wanted.append(value)
        if not wanted:
            return
        if set(wanted) <= tried:
            # Fetched and still missing: the file landed somewhere ComfyUI does
            # not look. Let validation report it rather than loop.
            return
        tried.update(wanted)
        plans, unknown = [], []
        for value in wanted:
            plan = sources.find(value, config.MODELS_DIR)
            if plan is None:
                unknown.append(value)
            else:
                plans.append(plan)
        if unknown:
            raise ComfyError(
                "雲端機上沒有這些檔案，這個 app 也不知道去哪裡拿"
                "（模型目錄裡沒有，你電腦上也沒有）：\n- " + "\n- ".join(unknown))
        keyless = [p.name for p in plans if sources.needs_civitai_key(p)]
        if keyless:
            raise ComfyError(
                f"{', '.join(keyless)} 要從 CivitAI 下載，需要 CivitAI API key。"
                "到「設定」分頁貼上再試。")

        def say(text: str) -> None:
            record.message = text
        await cloud.fetch(plans, say)
        job_client.invalidate()
        record.message = "模型已放上雲端機，開始生成…"


# Below this much free space a detached job's result is not even downloaded:
# it would only fail to be written, and it used to be downloaded again, whole,
# every 15 seconds for as long as the disk stayed full.
LOW_DISK = 300 * 1024 * 1024


def _disk_trouble(exc: BaseException) -> str:
    """What to tell the user if `exc` is this computer's disk refusing a write."""
    # aiohttp's ClientOSError is an OSError too, but it is the network talking.
    if isinstance(exc, aiohttp.ClientError) or not isinstance(exc, OSError):
        return ""
    if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112):
        return (f"硬碟空間不夠，存不下成品（{config.OUTPUT_DIR} 所在的磁碟）。"
                "ComfyUI 那邊已經做好了，不用重新生成 —— 清出空間後這裡會自己再去抓。")
    if isinstance(exc, PermissionError):
        return "成品寫不進輸出資料夾（被別的程式鎖住，或沒有權限）。等一下會自己再試。"
    return ""


def _comfy_gone(exc: BaseException) -> str:
    """What to tell the user if `exc` means ComfyUI stopped answering at all."""
    if isinstance(exc, (aiohttp.ClientConnectorError, ConnectionRefusedError,
                        aiohttp.ServerDisconnectedError)):
        return ("連不上 ComfyUI 了 —— 它可能被關掉，或忙到不回應。如果只是忙，跑完會自己出現；"
                "如果它被關掉了，重開 ComfyUI 之後這裡會說要不要重新生成。")
    return ""


def _retry_later(record: library.Record) -> None:
    """Wait longer before each new try: 30 s, 1, 2, 4… up to 15 minutes."""
    tries = int(getattr(record, "_retries", 0) or 0) + 1
    record._retries = tries
    record._retry_at = time.time() + min(15 * 2 ** tries, 900)


async def reattach() -> int:
    """Collect jobs ComfyUI finished while this app was not listening.

    The case this exists for: the wait times out (ComfyUI's HTTP thread blocks
    while it loads a model bigger than the card, which on a 10GB card is every
    time), the job is marked `detached`, and ComfyUI carries on and finishes
    it. Without this the file sits in ComfyUI's output folder forever and the
    user is told to press generate again - re-running a render that already
    succeeded, which on that hardware is another long wait.

    Returns how many jobs were picked up. Safe to call repeatedly.
    """
    picked = 0
    for record in list(lib.records.values()):
        if record.status != "detached" or not record.prompt_id:
            continue
        if record.target == "cloud":
            job_client = cloud.comfy()
            if job_client is None:
                # The machine is gone, and its ComfyUI with it.
                record.status = "error"
                record.message = "雲端機已經關掉了，這個工作的結果拿不回來。要重新生成。"
                record.finished = time.time()
                picked += 1
                continue
        else:
            job_client = client
        bound = _job_comfy.set(job_client)
        try:
            await _reattach_one(record)
            picked += record.status != "detached"
        finally:
            _job_comfy.reset(bound)
    if picked:
        lib.save()
    return picked


def _remember(record: library.Record):
    """An `on_queued` that writes ComfyUI's id down and saves it at once.

    From that moment ComfyUI owns a job that finishes whether or not this app
    is still listening, and the id is the only way back to it. Pictures and
    storyboards did not keep it: a first model load that outlasted the wait
    turned a picture ComfyUI went on to finish into an error card.
    """
    def queued(prompt_id: str) -> None:
        record.prompt_id = prompt_id
        _save_library()
    return queued


async def _collect_into(record: library.Record, files) -> None:
    """File a reattached job's outputs the way its own run would have."""
    if record.kind == "comic":
        await _finish_comic(record, files)
    elif record.kind == "image":
        await _finish_image(record, files)
    else:
        await _store_outputs(record, files)


async def _reattach_one(record: library.Record) -> None:
    """One detached job: collect it, report it gone, or leave it for later."""
    if time.time() < float(getattr(record, "_retry_at", 0) or 0):
        return
    try:
        files = await comfy().collect(record.prompt_id)
    except ComfyError as exc:
        record.status, record.message = "error", str(exc)
        record.finished = time.time()
        return
    except Exception as exc:  # noqa: BLE001 - ComfyUI down again; try later
        if gone := _comfy_gone(exc):
            record.message = gone
        return
    if not files:
        try:
            if not await comfy().pending(record.prompt_id):
                # Not in the queue and not in the history: ComfyUI was
                # restarted and the job went with it. Say that, rather
                # than leaving it "still running" forever.
                record.status = "error"
                record.message = (
                    "ComfyUI 那邊已經沒有這個工作了（它可能被重開過）。"
                    "這一顆要重新生成。")
                record.finished = time.time()
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        free = shutil.disk_usage(config.OUTPUT_DIR).free
    except OSError:
        free = LOW_DISK
    if free < LOW_DISK:
        record.message = _disk_trouble(OSError(errno.ENOSPC, "No space left on device"))
        _retry_later(record)
        return
    try:
        await _collect_into(record, files)
    except Exception as exc:  # noqa: BLE001 - keep it detached and retry
        record.message = _disk_trouble(exc) or f"抓結果的時候失敗了，會再試：{exc}"
        _retry_later(record)
        return
    record.status, record.message = "done", getattr(record, "_note", "")
    record._progress = 1.0
    record.finished = time.time()


async def run_job(record: library.Record, image_bytes: bytes,
                  end_bytes: bytes = b"") -> None:
    if record.kind in ("image", "comic"):
        return await run_image_job(record)
    model = registry.get(record.model_id)
    if model is None:
        raise ComfyError(f"不認識的模型：{record.model_id}")
    if reason := missing_reason(model, record.target):
        raise ComfyError(reason)

    params = config.params_for(model, lightning=record.lightning)
    params.length = record.length
    params.loras = [*params.loras, *config.parse_loras(",".join(record.loras))]
    extra = record.settings or {}
    params.interpolate = int(extra.get("interpolate") or 1)
    params.interpolate_model = str(extra.get("interpolate_model") or "")
    params.upscaler = str(extra.get("upscaler") or "")
    if params.interpolate > 1 and not params.interpolate_model:
        params.interpolate = 1
    record.fps = params.fps
    available = await comfy().node_classes()
    record.settings = {
        "steps": params.steps, "cfg": params.cfg, "shift": params.shift,
        "sampler": params.sampler, "scheduler": params.scheduler,
        "interpolate": params.interpolate, "interpolate_model": params.interpolate_model,
        "upscaler": params.upscaler,
        # What the file will really play at - asked of the same function the
        # graph builder uses, so a skipped interpolation is not advertised.
        "out_fps": workflow.output_fps(params, available),
    }

    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    record.width, record.height = workflow.fit_dimensions(*image.size, record.tier, model)

    thumb = image.copy()
    thumb.thumbnail((360, 360))
    record.thumb = f"{record.id}.jpg"
    thumb.save(lib.thumbs / record.thumb, "JPEG", quality=82)

    png = io.BytesIO()
    image.save(png, "PNG")
    uploaded = await comfy().upload_image(png.getvalue(), f"{record.id}.png")

    # The second picture, for the one model that takes one. Uploaded under its
    # own name so the graph can reference both.
    end_uploaded = ""
    if end_bytes:
        end_png = io.BytesIO()
        Image.open(io.BytesIO(end_bytes)).convert("RGB").save(end_png, "PNG")
        end_uploaded = await comfy().upload_image(end_png.getvalue(), f"{record.id}-end.png")

    # An imported workflow wins over a built one. It is the official graph from
    # the user's own ComfyUI, where it demonstrably runs; this app's builders
    # only exist for the families it has been able to verify.
    stored = wfimport.load(config.WORKFLOWS_DIR, model.id)
    if stored and end_uploaded:
        # The importer finds one image slot. It has no idea which LoadImage in
        # someone else's graph is the *last* frame, so putting the end frame in
        # would be a guess and leaving it out would quietly hand back an
        # ordinary image-to-video clip - the same silent downgrade the planner
        # already refuses. Say so instead.
        raise ComfyError(
            f"「{model.label}」有匯入的工作流，匯入的圖只認得一張輸入圖，"
            "放不進結束幀 —— 這樣跑出來會是普通的圖生影片，不是首尾幀。\n"
            "要用首尾幀，請到「模型」分頁把這個模型的匯入工作流刪掉，改用內建的；"
            "或是把這顆鏡頭改成圖生影片。")
    if stored:
        slots = wfimport.slots_from(stored)
        graph = wfimport.apply(
            stored["graph"], slots,
            image=uploaded,
            prompt=record.prompt,
            negative=record.negative if record.negative_custom else model.negative,
            seed=record.seed,
            width=record.width,
            height=record.height,
            prefix=f"wan/{record.id}",
        )
        record.message = "用你匯入的工作流…"
    else:
        graph = workflow.build(
            model,
            params,
            image_name=uploaded,
            prompt=record.prompt,
            # "" is a deliberate "no negative prompt"; only an unset one falls back.
            negative=record.negative if record.negative_custom else None,
            seed=record.seed,
            width=record.width,
            height=record.height,
            available_nodes=available,
            filename_prefix=f"wan/{record.id}",
            end_image_name=end_uploaded or None,
        )
    await provision(record, graph)
    if problems := await comfy().validate(graph):
        raise ComfyError("工作流程與這台 ComfyUI 不相容：\n- " + "\n- ".join(problems))

    # Sampling never claims the whole bar: there is a decode and an encode
    # after it, and on a small card the decode is the longest part.
    stages = _Stages(graph)

    def progress(value: float) -> None:
        share = stages.fraction(value)
        record._progress = max(getattr(record, "_progress", 0.0) or 0.0, share * SAMPLING_CEILING)
        record.message = f"生成中 {share * 100:.0f}%"

    def node_started(node_id: str) -> None:
        stages.started(node_id)
        phase = _phase_for(graph, node_id)
        if not phase:
            return
        text, at = phase
        record.message = text
        # Never go backwards: a branched graph finishes nodes out of order,
        # and a bar that jumps back reads as something having gone wrong.
        # The loaders start before the sampler has reported anything, so
        # there may be no progress yet: reading it bare raised, and every
        # local video was marked "detached" the moment its model loaded.
        if at:
            record._progress = max(getattr(record, "_progress", 0.0) or 0.0, at)

    def queued(prompt_id: str) -> None:
        # Written down and saved immediately. From here ComfyUI owns a job
        # that will finish whether or not this app is still listening, and
        # this id is the only way back to it - see `_reattach`.
        record.prompt_id = prompt_id
        _save_library()

    record.message = "載入模型…（第一次會比較久）"
    files = await comfy().run(graph, on_progress=progress, on_queued=queued,
                             on_node=node_started)
    if not files:
        raise ComfyError("ComfyUI 沒有回傳任何輸出檔案")

    record.message = "下載結果…"
    await _store_outputs(record, files)


# -- model availability ------------------------------------------------------


def effective_default() -> registry.ModelDef:
    """The model the UI preselects: the configured one only if installed."""
    configured = config.default_model()
    if models.model_status(configured)["installed"]:
        return configured
    for model in registry.runnable():
        if models.model_status(model)["installed"]:
            return model
    return configured


def missing_reason(model: registry.ModelDef, target: str = "") -> str | None:
    # A rented machine fetches what it lacks right before the job (see
    # `provision`), so "not on this computer" is not a reason to refuse one.
    if (target or cloud.state.target) == "cloud":
        return None
    state = models.model_status(model)
    if state["installed"]:
        return None
    missing = ", ".join(state["missing"][:3])
    more = " 等" if len(state["missing"]) > 3 else ""
    return (
        f"{model.label} 還沒下載完（缺 {len(state['missing'])} 個檔："
        f"{missing}{more}）。請到「模型」分頁下載，或改選已安裝的模型。"
    )


async def gpu_info() -> dict:
    """Real VRAM, straight from ComfyUI, so advice is based on the actual card."""
    try:
        stats = await client.system_stats()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": str(exc), "devices": []}
    devices = [
        {
            "name": d.get("name", "?"),
            "type": d.get("type", "?"),
            "vram_total": d.get("vram_total") or 0,
            "vram_free": d.get("vram_free") or 0,
        }
        for d in (stats.get("devices") or [])
    ]
    gpus = [d for d in devices if d["type"] == "cuda"] or devices
    total = max((d["vram_total"] for d in gpus), default=0)
    system = stats.get("system") or {}
    args = comfy_launch_args(system)
    return {
        "ok": True,
        "devices": devices,
        "vram_total": total,
        "vram_gb": round(total / 1024**3, 1) if total else 0,
        "ram_total": system.get("ram_total") or 0,
        "comfy_version": system.get("comfyui_version", ""),
        "torch_version": system.get("pytorch_version", ""),
        "comfy_args": args,
        "dynamic_vram": dynamic_vram(system, devices, args),
    }


# -- VRAM advice -------------------------------------------------------------
#
# Since ComfyUI 0.16.0 ("Default comfy to DynamicVram mode", #12658,
# 2026-02-28) an NVIDIA card runs with Dynamic VRAM by default: the weights
# that do not fit stay in system memory and are brought to the card as they
# are needed, with no flag at all. --lowvram does nothing then (its own help
# has said so since 0.22.0), and --novram, --highvram, --gpu-only, --cpu and
# --disable-dynamic-vram switch the whole thing off: comfy/cli_args.py
# enables_dynamic_vram(). main.py's dynamic_vram_supported() also wants an
# NVIDIA card (or ROCm 7.14+) and PyTorch 2.8 or later. Read in ComfyUI
# 0.49.0-26's source and its git history, 2026-12-18.
#
# What cannot be seen from outside is whether comfy-aimdo itself loaded; when
# it does not, ComfyUI falls back and prints so in its own window.
DYNAMIC_VRAM_SINCE = (0, 16, 0)
DYNAMIC_VRAM_TORCH = (2, 8)
DYNAMIC_VRAM_OFF = ("--novram", "--highvram", "--gpu-only", "--cpu", "--disable-dynamic-vram")


def comfy_launch_args(system: dict) -> list[str]:
    """ComfyUI's own command line, without the program, --listen and --port.

    It says what ComfyUI is really running with; .env only says what this app
    would start it with, and ComfyUI may have been started by hand.
    """
    out: list[str] = []
    skip = False
    for a in list(system.get("argv") or [])[1:]:
        a = str(a)
        if skip:
            skip = False
        elif a in ("--listen", "--port"):
            skip = True
        elif not a.startswith(("--listen=", "--port=")):
            out.append(a)
    return out


def _version(text: object) -> tuple[int, ...]:
    """(0, 49, 0) from "0.49.0", (2, 14, 1) from "2.14.1+cu130"; () when unreadable."""
    m = re.match(r"\s*v?(\d+(?:\.\d+)*)", str(text or ""))
    return tuple(int(n) for n in m.group(1).split(".")) if m else ()


def dynamic_vram(system: dict, devices: list[dict], args: list[str]) -> str:
    """Whether ComfyUI manages VRAM itself, as far as /system_stats can tell.

    "on"; "flag" when a launch flag turned it off; "old" when ComfyUI or
    PyTorch is too old for it; "unknown" for anything else (no NVIDIA card,
    an AMD build, versions that do not parse).
    """
    if "--enable-dynamic-vram" in args:
        return "on"
    if any(a in DYNAMIC_VRAM_OFF for a in args):
        return "flag"
    torch_v = str(system.get("pytorch_version") or "")
    if not any(d.get("type") == "cuda" for d in devices) or re.search(r"rocm|hip", torch_v, re.I):
        return "unknown"
    comfy, torch_n = _version(system.get("comfyui_version")), _version(torch_v)
    if not comfy or not torch_n:
        return "unknown"
    return "on" if comfy >= DYNAMIC_VRAM_SINCE and torch_n[:2] >= DYNAMIC_VRAM_TORCH else "old"


def _vram_advice(need_gb: float, vram_gb: float, unknown: str, gpu: dict | None) -> dict:
    """Advisory only, for any model kind. Never used to block a job."""
    if not vram_gb:
        return {"level": "unknown", "text": unknown, "flags": ""}
    if vram_gb + 0.5 >= need_gb:
        return {"level": "ok", "text": f"你的 {vram_gb}GB 夠跑這個模型。", "flags": ""}
    gpu = gpu or {}
    level = "tight" if vram_gb / need_gb >= 0.45 else "very_tight"
    head = f"這個模型建議 {need_gb}GB，你有 {vram_gb}GB。**還是跑得動**"
    state = gpu.get("dynamic_vram")
    if state == "on":
        slow = ("會慢一些，缺得越多越慢" if level == "tight"
                else "缺很多，會慢很多，系統記憶體也要夠大")
        return {"level": level, "flags": "", "text": (
            f"{head} —— ComfyUI 會自動把放不下的部分留在系統記憶體，邊算邊搬進顯卡，"
            f"**不用加任何啟動參數**。{slow}。")}
    if state == "flag":
        off = " ".join(a for a in gpu.get("comfy_args") or [] if a in DYNAMIC_VRAM_OFF)
        return {"level": level, "flags": "", "text": (
            f"{head}，但 ComfyUI 啟動參數裡的 {off} 會關掉 ComfyUI 的自動顯存管理"
            "（放不下的部分自動留在系統記憶體）。建議到「設定」分頁，把它從「ComfyUI 啟動參數」拿掉，"
            "再重開 ComfyUI。")}
    # Older ComfyUI or PyTorch, or not an NVIDIA card: the old flags still matter.
    flags = "--lowvram" if level == "tight" else "--novram"
    how_slow = "慢 2～4 倍" if level == "tight" else "慢 5 倍以上"
    text = f"{head} —— ComfyUI 會把權重換到系統記憶體，大約{how_slow}。"
    if state == "old":
        text += (f"你的 ComfyUI（{gpu.get('comfy_version') or '?'}）或 PyTorch（{gpu.get('torch_version') or '?'}）"
                 "太舊，還沒有自動顯存管理，更新之後就不用加參數。在那之前，")
    text += f"建議到「設定」分頁的「ComfyUI 啟動參數」填 {flags}，再重開 ComfyUI。"
    return {"level": level, "flags": flags, "text": text}


def vram_advice_generic(need_gb: int, vram_gb: float, gpu: dict | None = None) -> dict:
    """Advisory only, for any model kind. Never used to block a job."""
    note = (f"建議 {need_gb}GB 顯存。低於這個數字仍然跑得動 —— "
            "ComfyUI 會把權重換到系統記憶體，只是慢很多。")
    return _vram_advice(need_gb, vram_gb, note, gpu)


def vram_advice(model: registry.ModelDef, vram_gb: float, gpu: dict | None = None) -> dict:
    """Advisory only. Never used to block a job."""
    return _vram_advice(model.vram_gb, vram_gb, model.vram_note, gpu)


# -- generation --------------------------------------------------------------


def submit(
    image_bytes: bytes,
    *,
    # The second picture, for the one model whose node takes one. Empty for
    # everything else, and refused by the graph builder if it is not empty and
    # the model has nowhere to put it.
    end_bytes: bytes = b"",
    prompt: str,
    negative: str,
    negative_custom: bool = False,
    source: str,
    model: registry.ModelDef,
    tier: str,
    length: int,
    seed: int,
    lightning: bool,
    loras: list[str],
    settings: dict | None = None,
) -> library.Record:
    record = library.Record(
        id=uuid.uuid4().hex[:12],
        model_id=model.id,
        prompt=prompt.strip(),
        negative=negative.strip(),
        negative_custom=negative_custom,
        source_name=source,
        tier=tier,
        length=workflow.normalize_length(length),
        seed=seed,
        lightning=lightning and bool(model.lightning),
        loras=loras,
        settings=settings or {},
    )
    record.target = cloud.state.target
    if record.target == "cloud":
        cloud.touch()
    lib.add(record)
    queue.put_nowait((record.id, image_bytes, end_bytes))
    return record


@app.post("/api/generate")
async def generate(
    image: UploadFile,
    # Only MiniMax H3 has anywhere to put this: its node takes an optional
    # `last_frame`. Every other model refuses rather than ignoring it.
    end_image: UploadFile | None = None,
    prompt: str = Form(""),
    negative: str = Form(""),
    model: str = Form(""),
    tier: str = Form(""),
    length: int = Form(0),
    seconds: float = Form(0.0),
    seed: int = Form(-1),
    lightning: str = Form(""),
    negative_custom: str = Form(""),
    loras: str = Form(""),
    interpolate: int = Form(1),
    interpolate_model: str = Form(""),
    upscaler: str = Form(""),
) -> JSONResponse:
    data = await image.read()
    if not data:
        raise HTTPException(400, "圖片是空的")
    data = upright(data)
    try:
        Image.open(io.BytesIO(data)).verify()
    except Exception:
        raise HTTPException(400, "無法辨識這個圖片格式")

    end_data = await end_image.read() if end_image is not None else b""
    if end_image is not None and not end_data:
        raise HTTPException(400, "最後一張圖是空的")
    end_data = upright(end_data)
    if end_data:
        try:
            Image.open(io.BytesIO(end_data)).verify()
        except Exception:
            raise HTTPException(400, "無法辨識最後一張圖的格式")

    chosen = registry.get(model) if model else effective_default()
    if chosen is None:
        raise HTTPException(400, f"不認識的模型：{model}")
    # Runnable here means "this app ships a graph for it" OR "the user imported
    # one". Checking only the first is what made the picker offer a model the
    # server then refused.
    if not chosen.runnable and not wfimport.load(config.WORKFLOWS_DIR, chosen.id):
        raise HTTPException(
            400,
            f"{chosen.label} 只提供檔案下載，這個 app 沒有可以跑它的工作流。"
            "把 ComfyUI 官方的工作流匯入就可以了 —— "
            "短劇分頁「整集」那一格有「去匯入官方工作流」的按鈕，"
            "「模型」分頁最下面也有同一個地方。")
    if reason := missing_reason(chosen):
        raise HTTPException(400, reason)

    defaults = config.params_for(chosen)
    use_lightning = config.LIGHTNING if lightning == "" else lightning.lower() in ("1", "true", "on", "yes")

    picked: list[str] = []
    if loras.strip() and chosen.supports_lora:
        try:
            for entry in json.loads(loras):
                picked.append(f"{entry['name']}:{float(entry.get('strength', 1.0))}")
        except (ValueError, KeyError, TypeError):
            picked = [chunk.strip() for chunk in loras.split(",") if chunk.strip()]

    record = submit(
        data,
        end_bytes=end_data,
        prompt=prompt or config.PROMPT_DEFAULT,
        negative=negative,
        negative_custom=negative_custom.lower() in ("1", "true", "on", "yes"),
        source=image.filename or "upload",
        model=chosen,
        tier=tier if tier in chosen.tiers else config.default_tier(chosen),
        # defaults.fps honours an FPS override in .env; chosen.fps would not,
        # and then the produced clip would not be the duration that was picked.
        length=(workflow.frames_for_seconds(seconds, defaults.fps) if seconds > 0
                else (length or defaults.length)),
        seed=seed if seed >= 0 else random.randint(0, 2**31 - 1),
        lightning=use_lightning,
        loras=picked,
        settings={
            "interpolate": max(1, min(interpolate, 4)),
            "interpolate_model": interpolate_model,
            "upscaler": upscaler,
        },
    )
    return JSONResponse(public(record))


@app.get("/api/jobs")
async def list_jobs(limit: int = 60, kind: str = "") -> JSONResponse:
    return JSONResponse(
        {"jobs": [public(r) for r in lib.recent(limit, kind)], "queued": queue.qsize()}
    )


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str) -> JSONResponse:
    record = lib.get(job_id)
    if record is None:
        raise HTTPException(404, "找不到這個工作")
    return JSONResponse(public(record))


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str) -> JSONResponse:
    if job_id in running:
        raise HTTPException(409, "這個工作正在跑，先按「中斷」再刪")
    if not lib.delete(job_id):
        raise HTTPException(404, "找不到這個工作")
    return JSONResponse({"deleted": job_id})


@app.post("/api/jobs/{job_id}/star")
async def star_job(job_id: str, value: bool = Body(True, embed=True)) -> JSONResponse:
    if not lib.star(job_id, value):
        raise HTTPException(404, "找不到這個工作")
    return JSONResponse({"id": job_id, "starred": value})


@app.post("/api/library/clear")
async def clear_library(keep_starred: bool = Body(True, embed=True)) -> JSONResponse:
    if running:
        raise HTTPException(409, "還有工作在跑，等它跑完或按「中斷」")
    try:
        removed = lib.clear(keep_starred=keep_starred)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return JSONResponse({"removed": removed})


@app.post("/api/library/sweep")
async def sweep_library() -> JSONResponse:
    return JSONResponse({"removed": lib.sweep_orphans()})


@app.get("/api/library/stats")
async def library_stats() -> JSONResponse:
    return JSONResponse(lib.stats())


@app.post("/api/cancel")
async def cancel() -> JSONResponse:
    # A job on the rented machine is interrupted there, not here - and the
    # local ComfyUI may not even be running when everything goes to the cloud.
    remote = cloud.comfy()
    if remote is not None and any(
            (r := lib.get(j)) is not None and r.target == "cloud" for j in running):
        await remote.interrupt()
    else:
        await client.interrupt()
    return JSONResponse({"ok": True})


# -- models ------------------------------------------------------------------


@app.get("/api/models")
async def list_models() -> JSONResponse:
    gpu = await gpu_info()
    vram = gpu.get("vram_gb") or 0
    imported_workflows = wfimport.installed(config.WORKFLOWS_DIR)
    out = []
    for model in registry.MODELS:
        state = models.model_status(model)
        params = config.params_for(model)
        out.append(
            {
                "id": model.id,
                "label": model.label,
                # Short enough for a dropdown and still unique - the page
                # used to derive this itself by cutting at the em dash,
                # which produced three identical "Wan 2.2 I2V 14B".
                "short": registry.short_label(model.label),
                "family": model.family,
                "runnable": model.runnable,
                "vram_gb": model.vram_gb,
                "vram_note": model.vram_note,
                "vram_advice": vram_advice(model, vram, gpu),
                "download_bytes": model.download_bytes,
                "tiers": list(model.tiers),
                "default_tier": config.default_tier(model),
                "length": params.length,
                "fps": model.fps,
                "negative": model.negative,
                "supports_lightning": bool(model.lightning),
                # How many steps the speed LoRA runs at, so the checkbox can
                # say the real number. It was hardcoded "4 步加速" in the page,
                # which is Wan's - MiniMax H3's official template ships its
                # turbo LoRA at 6.
                "lightning_steps": model.lightning_steps,
                # The frame grid this family snaps to: n*period + phase. Wan
                # and Hunyuan are 4n+1; MiniMax H3 is 17n+5. The page derived
                # frames from seconds with 4n+1 hardcoded, so the seconds
                # picker quoted a frame count the graph never used.
                "frame_period": model.frame_period,
                "frame_phase": model.frame_phase,
                "supports_lora": model.supports_lora,
                "civitai_bases": list(model.civitai_bases),
                "civitai_bases_loose": list(model.civitai_bases_loose),
                "note": model.note,
                # A gated repo answers 401 to the very first byte, so the UI has
                # to be able to say so before the download button, not after.
                "gated_repos": model.gated_repos,
                "has_hf_token": bool(downloader.hf_token()),
                # Some licences restrict where the weights may be used at all -
                # HunyuanVideo excludes the EU, UK and Korea; MiniMax H3 adds
                # the United States. That belongs in front of the download
                # button, not in a note under it.
                "licence": model.licence.public() if model.licence else None,
                # A files-only model becomes generatable once the user imports
                # the official workflow from their own ComfyUI, so "can I run
                # this" is not a catalogue fact - it depends on this machine.
                "has_workflow": model.id in imported_workflows,
                "runnable_here": model.runnable or model.id in imported_workflows,
                # Generate-button gate. `installed` stays the literal fact
                # about this disk; the rented machine downloads for itself.
                "usable": state["installed"] or on_cloud(),
                # "video" or "tts". Only the video ones belong in a picker that
                # asks which model makes the clip.
                "role": model.role,
                "sampling": {
                    "steps": params.steps,
                    "cfg": params.cfg,
                    "shift": params.shift,
                    "sampler": params.sampler,
                    "scheduler": params.scheduler,
                },
                **state,
            }
        )
    return JSONResponse(
        {
            "models": out,
            "default": effective_default().id,
            "configured_default": config.default_model().id,
            "models_dir": str(config.MODELS_DIR),
            "upscalers": installed_upscalers(),
            "interpolators": installed_interpolators(),
            "gpu": gpu,
        }
    )


@app.post("/api/models/{model_id}/download")
async def download_model(model_id: str) -> JSONResponse:
    model = registry.get(model_id)
    if model is None:
        raise HTTPException(404, f"不認識的模型：{model_id}")
    return JSONResponse(models.enqueue(model).public())


@app.get("/api/downloads")
async def downloads() -> JSONResponse:
    return JSONResponse(models.state())


@app.post("/api/downloads/cancel")
async def cancel_download() -> JSONResponse:
    return JSONResponse({"cancelled": models.cancel()})


# -- LoRAs -------------------------------------------------------------------


@app.get("/api/loras")
async def list_loras() -> JSONResponse:
    return JSONResponse(
        {
            "loras": models.list_loras(),
            "dir": str(config.MODELS_DIR / "loras"),
            "civitai_key": bool(civitai.api_key()),
        }
    )


@app.delete("/api/loras/{name}")
async def delete_lora(name: str) -> JSONResponse:
    try:
        if not models.delete_lora(name):
            raise HTTPException(404, f"找不到 {name}")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"deleted": name})


@app.get("/api/civitai/search")
async def civitai_search(
    query: str = "",
    model: str = "",
    image_model: str = "",
    types: str = "LORA",
    scope: str = "strict",
    nsfw: str = "",
    sort: str = "Most Downloaded",
    period: str = "AllTime",
    cursor: str = "",
    limit: int = 24,
) -> JSONResponse:
    bases: list[str] = []
    if image_model:
        # Image side: SDXL-family bases for the selected checkpoint.
        if scope != "all":
            bases = list(images.CIVITAI_BASES.get(image_model, ()))
            if scope == "loose" or not bases:
                bases = list(images.CIVITAI_BASES_LOOSE)
    else:
        chosen = registry.get(model) if model else None
        if chosen and scope != "all":
            bases = list(chosen.civitai_bases)
            if scope == "loose":
                bases += list(chosen.civitai_bases_loose)
            if not bases and scope == "strict":
                # No exact base exists for this model (HunyuanVideo 1.5); fall
                # back so the search returns something rather than nothing.
                bases = list(chosen.civitai_bases_loose)
    want_nsfw = None if nsfw == "" else nsfw.lower() in ("1", "true", "yes", "on")
    try:
        result = await civitai.search(
            query=query, base_models=bases, nsfw=want_nsfw,
            sort=sort, period=period, cursor=cursor, limit=limit, types=types,
        )
    except civitai.CivitaiError as exc:
        raise HTTPException(502, str(exc))
    result["bases_used"] = bases
    installed = {l["name"] for l in models.list_loras()}
    ckpt_dir = config.MODELS_DIR / "checkpoints"
    if ckpt_dir.is_dir():
        installed |= {p.name for p in ckpt_dir.glob("*.safetensors")}
    for item in result["items"]:
        for version in item["versions"]:
            for f in version["files"]:
                f["installed"] = f["name"] in installed
    return JSONResponse(result)


@app.get("/api/workflows")
async def list_workflows() -> JSONResponse:
    """Which models have an imported workflow behind them."""
    return JSONResponse({
        "workflows": wfimport.installed(config.WORKFLOWS_DIR),
        "folder": str(config.WORKFLOWS_DIR),
        # The models this is for: ones the app downloads but has no verified
        # graph of its own for.
        # Video models only. The TTS entries are also files-only, but a
        # ComfyUI video workflow is not a thing they have - offering them here
        # is a dead end dressed up as an option.
        "candidates": [
            {"id": m.id, "label": m.label, "short": registry.short_label(m.label),
             "installed": models.model_status(m)["installed"]}
            for m in registry.MODELS
            if not m.family_runnable and m.role == "video"
        ],
    })


@app.post("/api/workflows/inspect")
async def inspect_workflow(payload: dict = Body(default={})) -> JSONResponse:
    """Read an exported workflow and say what it found, without saving."""
    payload = payload if isinstance(payload, dict) else {}
    try:
        graph = wfimport.parse(str(payload.get("json") or ""))
    except wfimport.ImportError_ as exc:
        raise HTTPException(400, str(exc)) from exc
    detected = wfimport.detect(graph)
    return JSONResponse({
        "nodes": len(graph),
        "detected": detected.public(),
        "summary": wfimport.summary(detected),
        "comfy_url": config.COMFY_URL,
    })


@app.post("/api/workflows/{model_id}")
async def save_workflow(model_id: str, payload: dict = Body(default={})) -> JSONResponse:
    """Attach an exported workflow to a model, so it can be generated from here."""
    model = registry.get(model_id)
    if model is None:
        raise HTTPException(404, f"不認識的模型：{model_id}")
    payload = payload if isinstance(payload, dict) else {}
    try:
        graph = wfimport.parse(str(payload.get("json") or ""))
    except wfimport.ImportError_ as exc:
        raise HTTPException(400, str(exc)) from exc
    detected = wfimport.detect(graph)

    # Overrides from the confirmation step, when detection got something wrong.
    for name in ("image", "positive", "negative"):
        chosen = payload.get(name)
        if isinstance(chosen, dict) and chosen.get("node"):
            node_id = str(chosen["node"])
            node = graph.get(node_id)
            if node is None:
                raise HTTPException(400, f"這個工作流沒有第 {node_id} 號節點")
            key = str(chosen.get("key") or "")
            if key not in (node.get("inputs") or {}):
                raise HTTPException(400, f"第 {node_id} 號節點沒有 {key} 這個欄位")
            setattr(detected, name, wfimport.Slot(
                node_id, key, node.get("class_type", ""),
                str((node.get("_meta") or {}).get("title") or "")))

    if not detected.usable:
        raise HTTPException(
            400, "這個工作流少了必要的東西：" + "、".join(detected.missing)
                 + "。要有一個放提詞的欄位和一個儲存節點才跑得起來。")
    record = wfimport.save(config.WORKFLOWS_DIR, model_id, graph, detected,
                           source=str(payload.get("source") or ""))
    return JSONResponse({"saved": True, "model_id": model_id,
                         "nodes": record["nodes"],
                         "summary": wfimport.summary(detected)})


@app.delete("/api/workflows/{model_id}")
async def delete_workflow(model_id: str) -> JSONResponse:
    return JSONResponse({"removed": wfimport.remove(config.WORKFLOWS_DIR, model_id)})


@app.post("/api/civitai/resolve")
async def civitai_resolve(payload: dict = Body(default={})) -> JSONResponse:
    """Turn a CivitAI link the user pasted into something downloadable.

    The built-in search only finds what CivitAI's own ranking surfaces. Someone
    who already found the LoRA they want - in a browser, from a friend, off a
    forum post - has a URL and no way to use it, which is the gap this closes.
    """
    payload = payload if isinstance(payload, dict) else {}
    try:
        return JSONResponse(await civitai.resolve(str(payload.get("url") or "")))
    except civitai.CivitaiError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/hf/resolve")
async def hf_resolve(payload: dict = Body(default={})) -> JSONResponse:
    """Look up a pasted Hugging Face link and list the weight files in it.

    There is no HF search here on purpose - see hfhub.py for the two reasons.
    This answers the narrower question the module can answer honestly: the user
    has a link, what is in it.
    """
    payload = payload if isinstance(payload, dict) else {}
    try:
        return JSONResponse(await hfhub.resolve(
            str(payload.get("url") or ""), token=downloader.hf_token()))
    except hfhub.NeedsToken as exc:
        raise HTTPException(401, str(exc)) from exc
    except hfhub.HubError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/hf/download")
async def hf_download(payload: dict = Body(default={})) -> JSONResponse:
    """Fetch the files the user ticked.

    The browser sends repo, revision and paths - never a URL. hfhub builds the
    URL, so the Hugging Face token can only ever be sent to huggingface.co.
    """
    payload = payload if isinstance(payload, dict) else {}
    repo_id = str(payload.get("repo_id") or "")
    revision = str(payload.get("revision") or "main")
    wanted = payload.get("files") or []
    if not wanted:
        raise HTTPException(400, "沒有勾選任何檔案")

    token = downloader.hf_token()
    headers = (("Authorization", f"Bearer {token}"),) if token else ()

    remote = []
    for item in wanted:
        if not isinstance(item, dict):
            raise HTTPException(400, "檔案格式不對")
        path = str(item.get("path") or "")
        folder = str(item.get("folder") or "loras")
        if folder not in ("loras", "checkpoints", "vae", "text_encoders",
                          "diffusion_models", "controlnet", "model_patches"):
            raise HTTPException(400, f"不認識的資料夾：{folder}")
        try:
            url = hfhub.download_url(repo_id, revision, path)
        except hfhub.HubError as exc:
            raise HTTPException(400, str(exc)) from exc
        remote.append(downloader.RemoteFile(
            url=url, folder=folder, name=path.rsplit("/", 1)[-1],
            size=int(item.get("size") or 0), headers=headers,
            label=f"{repo_id}/{path}"))

    meta = {
        "source": "huggingface",
        "url": f"https://huggingface.co/{repo_id}",
        "repo_id": repo_id, "revision": revision,
        "base_model": str(payload.get("base_model") or ""),
        "base_confidence": str(payload.get("base_confidence") or "unknown"),
        "license": str(payload.get("licence") or ""),
        "name": repo_id.rsplit("/", 1)[-1],
        "trained_words": payload.get("trained_words") or [],
    }
    return JSONResponse(models.enqueue_files(
        key=f"hf:{repo_id}@{revision}",
        label=f"HF · {repo_id}",
        files=remote,
        sidecars={f.name: meta for f in remote},
    ).public())


@app.post("/api/loras/import")
async def import_lora(payload: dict = Body(default={})) -> JSONResponse:
    """Copy a .safetensors the user already has into the LoRA folder.

    A path rather than an upload: this app is local, the file is already on the
    same disk, and a 500MB round trip through the browser to land two
    directories away would be pure ceremony. A folder imports everything in it,
    which is what someone who has been collecting LoRAs actually has.
    """
    payload = payload if isinstance(payload, dict) else {}
    raw = str(payload.get("path") or "").strip().strip('"')
    if not raw:
        raise HTTPException(400, "要先給一個檔案或資料夾的路徑")
    source = Path(raw).expanduser()
    if not source.exists():
        raise HTTPException(404, f"找不到：{source}")

    if source.is_dir():
        found = sorted(p for p in source.iterdir()
                       if p.suffix.lower() in (".safetensors", ".pt"))
        if not found:
            raise HTTPException(400, f"{source} 裡面沒有 .safetensors 檔案")
    else:
        if source.suffix.lower() not in (".safetensors", ".pt"):
            raise HTTPException(
                400,
                f"LoRA 要是 .safetensors 檔（你給的是 {source.suffix or '沒有副檔名'}）。"
                "如果你下載到的是 .zip，先解壓縮。")
        found = [source]

    target_dir = config.MODELS_DIR / "loras"
    target_dir.mkdir(parents=True, exist_ok=True)
    copied, skipped, failed = [], [], []
    for item in found:
        target = target_dir / item.name
        # Already there is not an error, and silently overwriting someone's file
        # because the names collide would be worse than saying so.
        if target.exists():
            skipped.append(item.name)
            continue
        try:
            # Copy, never move: the user's own copy stays where they put it.
            # Written beside the target first so a failure cannot leave a
            # half-file that ComfyUI would list and then choke on.
            part = target.with_name(target.name + ".part")
            shutil.copyfile(item, part)
            part.replace(target)
            copied.append(item.name)
        except OSError as exc:
            failed.append(f"{item.name}（{exc.strerror or exc}）")
            for leftover in (target_dir / (item.name + ".part"),):
                leftover.unlink(missing_ok=True)

    return JSONResponse({
        "copied": copied, "skipped": skipped, "failed": failed,
        "folder": str(target_dir),
        "loras": models.list_loras(),
    })


@app.post("/api/civitai/download")
async def civitai_download(payload: dict = Body(...)) -> JSONResponse:
    files = payload.get("files") or []
    if not files:
        raise HTTPException(400, "沒有指定要下載的檔案")
    try:
        headers = tuple(civitai.download_headers().items())
    except civitai.NeedsApiKey as exc:
        raise HTTPException(400, str(exc))

    folder = "checkpoints" if payload.get("kind") == "checkpoint" else "loras"
    remote = []
    for f in files:
        url, name = f.get("url"), f.get("name")
        if not url or not name:
            raise HTTPException(400, "檔案缺少 url 或 name")
        if "/" in name or "\\" in name:
            raise HTTPException(400, f"不合法的檔名：{name}")
        remote.append(
            downloader.RemoteFile(
                url=url, folder=folder, name=name,
                size=int(f.get("size") or 0), headers=headers,
            )
        )

    label = payload.get("label") or remote[0].name
    meta = {
        "url": payload.get("page_url", ""),
        "trained_words": payload.get("trained_words") or [],
        "base_model": payload.get("base_model", ""),
        "version_id": payload.get("version_id"),
        "name": label,
    }
    download = models.enqueue_files(
        key=f"civitai:{payload.get('version_id') or remote[0].name}",
        label=f"LoRA · {label}",
        files=remote,
        sidecars={f.name: meta for f in remote},
    )
    # The sample image is small and the search response already handed us the
    # URL; fetching it now is what turns the LoRA list from filenames into
    # something you can actually recognise.
    if preview_url := str(payload.get("preview") or ""):
        for f in remote:
            # Held in a set until done: asyncio keeps only a weak reference to a
            # running task, so a bare create_task can be garbage-collected
            # mid-flight and the LoRA quietly installs with no cover image.
            task = asyncio.create_task(models.fetch_preview(folder, f.name, preview_url))
            _background.add(task)
            task.add_done_callback(_background.discard)
    return JSONResponse(download.public())


@app.get("/api/loras/{name}/preview")
async def lora_preview(name: str) -> FileResponse:
    try:
        path = models.preview_path("loras", name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not path.is_file():
        raise HTTPException(404, "這個 LoRA 沒有預覽圖")
    return FileResponse(path)


@app.post("/api/loras/{name}/preview")
async def set_lora_preview(name: str, payload: dict = Body(...)) -> JSONResponse:
    """Attach a preview to a LoRA that arrived without one."""
    url = str(payload.get("url") or "")
    if not url:
        raise HTTPException(400, "沒有給圖片網址")
    try:
        target = models.preview_path("loras", name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    target.unlink(missing_ok=True)
    if not await models.fetch_preview("loras", name, url):
        raise HTTPException(502, "抓不到這張預覽圖")
    return JSONResponse({"name": name, "preview": True})


@app.post("/api/loras/{name}/preview/upload")
async def upload_lora_preview(name: str, image: UploadFile) -> JSONResponse:
    """Or use one of your own generated images as the LoRA's cover."""
    data = await image.read()
    if not data:
        raise HTTPException(400, "圖片是空的")
    data = upright(data)
    try:
        target = models.preview_path("loras", name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    try:
        picture = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        raise HTTPException(400, "無法辨識這個圖片格式")
    picture.thumbnail((512, 512))
    target.parent.mkdir(parents=True, exist_ok=True)
    picture.save(target, "JPEG", quality=85)
    return JSONResponse({"name": name, "preview": True})


@app.get("/api/updates")
async def check_updates(refresh: bool = False) -> JSONResponse:
    """Is anything here out of date? Best-effort; never blocks generation."""
    if refresh:
        updates.forget()
    loop = asyncio.get_running_loop()
    git = await loop.run_in_executor(
        None, updates.app_updates, config.REPO_DIR, config.COMFY_DIR
    )
    watched: list = []
    for folder in ("loras", "checkpoints"):
        directory = config.MODELS_DIR / folder
        if directory.is_dir():
            watched += sorted(directory.glob("*.safetensors"))
    try:
        civitai_items = await updates.civitai_updates(watched)
    except Exception as exc:  # noqa: BLE001 - a check must never break the page
        return JSONResponse({**git, "civitai": [], "civitai_error": str(exc)})
    return JSONResponse({**git, "civitai": civitai_items, "civitai_error": ""})


@app.get("/api/civitai/status")
async def civitai_status() -> JSONResponse:
    return JSONResponse(
        {
            "has_key": bool(civitai.api_key()),
            "sorts": civitai.SORTS,
            "periods": civitai.PERIODS,
            "help": (
                "搜尋不用 API key，下載需要。到 civitai.com → 右上頭像 → "
                "Account settings → API Keys 產生一個，填進 .env 的 "
                "CIVITAI_API_KEY=，然後重啟 app。"
            ),
        }
    )


# -- text to image -----------------------------------------------------------


def image_status(model: images.ImageModel) -> dict:
    if model.id.startswith(images.CUSTOM_PREFIX):
        # Size is unknown for a user-installed file; presence is all we can check.
        here = (config.MODELS_DIR / "checkpoints" / model.file.name).is_file()
        # On a rented machine it is uploaded from here, so the rule is the same.
        return {"installed": here, "usable": here, "partial": False, "bytes_on_disk": 0,
                "missing": [] if here else [model.file.name]}
    states = [models.file_status(f) for f in model.all_files]
    on_disk = sum(n for _, n in states)
    missing = [f.name for f, (st, _) in zip(model.all_files, states) if st != "ok"]
    return {
        "installed": not missing,
        # Can a job use it right now: on this disk, or on the rented machine,
        # which downloads a catalogue model itself before the job runs.
        "usable": not missing or on_cloud(),
        "partial": bool(missing) and on_disk > 0,
        "bytes_on_disk": on_disk,
        "missing": missing,
    }


def installed_checkpoints() -> list[str]:
    folder = config.MODELS_DIR / "checkpoints"
    return sorted(p.name for p in folder.glob("*.safetensors")) if folder.is_dir() else []


async def run_comic_job(record: library.Record) -> None:
    """Render every panel, then compose the page here rather than in ComfyUI."""
    model = images.resolve(record.model_id, installed_checkpoints())
    if model is None:
        raise ComfyError(f"不認識的圖片模型：{record.model_id}")
    state = image_status(model)
    if not state["installed"] and record.target != "cloud":
        raise ComfyError(
            f"{model.label} 還沒下載完（缺 {', '.join(state['missing'][:3])}）。"
            "請到「模型」分頁下載。"
        )
    cfg = record.settings or {}
    layout = resolve_layout(cfg)
    if layout is None:
        raise ComfyError(f"不認識的分鏡：{cfg.get('layout')}")

    settings = images.ImageSettings.from_dict(cfg)
    rng = random.Random(record.seed)
    shared = prompts.expand(str(cfg.get("shared", "")), rng)
    raw_panels = list(cfg.get("panels") or [])
    raw_controls = list(cfg.get("controls") or [])
    # Each surviving crop is handed to ComfyUI once, up front. A crop that has
    # since been swept just leaves that panel unguided - the rest of the page
    # still keeps its composition.
    uploaded: dict[str, str] = {}
    if settings.controlnet:
        for name in dict.fromkeys(c for c in raw_controls if c):
            path = control_path(str(name))
            if path is None:
                continue
            try:
                uploaded[str(name)] = await comfy().upload_image(path.read_bytes(), str(name))
            except (OSError, ComfyError):
                continue
    # Whatever the crops did, say so on the finished card rather than in a
    # message the progress ticker overwrites two lines later.
    warning = ""
    if settings.controlnet and raw_controls and not uploaded:
        warning = "構圖參考圖已經過期，這一頁只照提詞畫。回「分鏡克隆」重讀一次原稿就會有。"
    elif settings.controlnet and len(uploaded) < len([c for c in raw_controls if c]):
        warning = "有幾格的構圖參考圖過期了，那幾格只照提詞畫。"

    panels: list[tuple[str, int, int, str]] = []
    for index, panel in enumerate(layout.panels):
        text = raw_panels[index] if index < len(raw_panels) else ""
        control = raw_controls[index] if index < len(raw_controls) else ""
        width, height = comics.panel_size(panel, layout.aspect)
        panels.append(
            (
                comics.scaffold(
                    prompts.expand(str(text), rng), shared,
                    model.positive_prefix if cfg.get("use_prefix", True) else "",
                ),
                width,
                height,
                uploaded.get(str(control), ""),
            )
        )

    graph = images.build_comic(
        model,
        settings,
        panels=panels,
        negative=record.negative,
        seed=record.seed,
        available_nodes=await comfy().node_classes(),
        filename_prefix=f"comic/{record.id}",
    )
    await provision(record, graph)
    if problems := await comfy().validate(graph):
        raise ComfyError("工作流程與這台 ComfyUI 不相容：\n- " + "\n- ".join(problems))

    def progress(value: float) -> None:
        record._progress = value
        record.message = f"畫第 {min(layout.count, int(value * layout.count) + 1)}/{layout.count} 格…"

    record.message = "載入模型…（第一次會比較久）"
    files = await comfy().run(graph, on_progress=progress, on_queued=_remember(record))
    if not files:
        raise ComfyError("ComfyUI 沒有回傳任何輸出檔案")
    await _finish_comic(record, files, warning)


async def _finish_comic(record: library.Record, files, warning: str = "") -> None:
    """Download the panels and letter the page: after a run, or a reattach."""
    cfg = record.settings or {}
    layout = resolve_layout(cfg)
    if layout is None:
        raise ComfyError(f"不認識的分鏡：{cfg.get('layout')}")

    record.message = "拼版中…"
    # ComfyUI returns outputs in node order, which is panel order here, but the
    # filenames carry the index too - sort on those so a reordered response
    # cannot silently scramble the page.
    ordered = sorted(files, key=lambda f: f.filename)
    art: list[Image.Image] = []
    record.outputs = []
    for index, f in enumerate(ordered[: layout.count]):
        data = await comfy().download(f)
        name = f"{record.id}-p{index + 1:02d}.png"
        (config.OUTPUT_DIR / name).write_bytes(data)
        record.outputs.append(name)
        _drop_comfy_copy(f, len(data))
        art.append(Image.open(io.BytesIO(data)))

    bubbles = [
        [comics.Bubble(text=str(b.get("text", "")), at=str(b.get("at", "top-left")))
         for b in (row or []) if str(b.get("text", "")).strip()]
        for row in (cfg.get("bubbles") or [])
    ]
    style = comics.PageStyle(
        gutter=int(cfg.get("gutter", 18)),
        border=int(cfg.get("border", 5)),
        width=int(cfg.get("page_width", 1600)),
        font_path=str(cfg.get("font", "")),
    )
    page = comics.compose(layout, art, bubbles, style)
    page_name = f"{record.id}.png"
    page.save(config.OUTPUT_DIR / page_name, "PNG")
    # The page is the deliverable, so it leads; the panels stay available for
    # anyone who wants to re-letter or re-crop one.
    record.outputs.insert(0, page_name)
    record.output = page_name
    record.width, record.height = page.size

    thumb = page.copy()
    thumb.thumbnail((480, 480))
    record.thumb = f"{record.id}.jpg"
    thumb.convert("RGB").save(lib.thumbs / record.thumb, "JPEG", quality=84)
    if warning:
        # Kept through "done": the worker used to blank the message, so this
        # warning never reached the card.
        record._note = warning
        record.message = warning


async def run_image_job(record: library.Record) -> None:
    if record.kind == "comic":
        return await run_comic_job(record)
    model = images.resolve(record.model_id, installed_checkpoints())
    if model is None:
        raise ComfyError(f"不認識的圖片模型：{record.model_id}")
    state = image_status(model)
    if not state["installed"] and record.target != "cloud":
        raise ComfyError(
            f"{model.label} 還沒下載完（缺 {', '.join(state['missing'][:3])}）。"
            "請到「模型」分頁下載。"
        )

    settings = images.ImageSettings.from_dict(record.settings)
    # One expansion per image, seeded by the job's own seed so a re-run with the
    # same seed reproduces the same set of wildcard picks.
    rng = random.Random(record.seed)
    expanded = [prompts.expand(record.prompt, rng) for _ in range(settings.batch)]
    if len(set(expanded)) > 1:
        record.settings = {**record.settings, "expanded": expanded}

    init_name = ""
    if record.source_name:
        # image-to-image: the source was stashed at submit time, because the
        # worker runs long after the upload request has gone.
        source = config.STAGING_DIR / f"{record.id}.png"
        if not source.is_file():
            raise ComfyError("找不到剛才那張來源圖，請重新上傳一次")
        init_name = await comfy().upload_image(source.read_bytes(), f"{record.id}.png")

    control_name = ""
    if settings.controlnet and (record.settings or {}).get("control_image"):
        staged = config.STAGING_DIR / f"{record.id}-control.png"
        if not staged.is_file():
            raise ComfyError("找不到剛才那張構圖參考圖，請重新上傳一次")
        control_name = await comfy().upload_image(
            staged.read_bytes(), f"{record.id}-control.png"
        )

    reference_name = ""
    if ((settings.ipadapter or model.loader == "qwen_edit")
            and (record.settings or {}).get("reference_image")):
        staged = config.STAGING_DIR / f"{record.id}-reference.png"
        if not staged.is_file():
            raise ComfyError("找不到剛才那張參考圖，請重新放一次")
        reference_name = await comfy().upload_image(staged.read_bytes(), f"{record.id}-reference.png")

    graph = images.build(
        model,
        settings,
        prompt=expanded,
        negative=prompts.expand(record.negative, rng),
        seed=record.seed,
        width=record.width,
        height=record.height,
        init_image=init_name,
        control_image=control_name,
        reference_image=reference_name,
        available_nodes=await comfy().node_classes(),
        filename_prefix=f"img/{record.id}",
    )
    await provision(record, graph)
    if problems := await comfy().validate(graph):
        raise ComfyError("工作流程與這台 ComfyUI 不相容：\n- " + "\n- ".join(problems))

    stages = _Stages(graph)  # a hires pass or a refiner is a second sampler

    def progress(value: float) -> None:
        share = stages.fraction(value)
        record._progress = max(getattr(record, "_progress", 0.0) or 0.0, share)
        record.message = f"生成中 {share * 100:.0f}%"

    record.message = "載入模型…（第一次會比較久）"
    files = await comfy().run(graph, on_progress=progress, on_node=stages.started,
                             on_queued=_remember(record))
    if not files:
        raise ComfyError("ComfyUI 沒有回傳任何輸出檔案")
    await _finish_image(record, files)


async def _finish_image(record: library.Record, files) -> None:
    """Download the pictures and make the thumbnail: after a run, or a reattach."""
    record.message = "下載結果…"
    await _store_outputs(record, files)
    if not record.outputs:
        raise ComfyError("ComfyUI 沒有回傳任何輸出檔案")

    # A thumbnail keeps the gallery light even with a big batch of PNGs.
    try:
        thumb = Image.open(config.OUTPUT_DIR / record.output).convert("RGB")
        thumb.thumbnail((420, 420))
        record.thumb = f"{record.id}.jpg"
        thumb.save(lib.thumbs / record.thumb, "JPEG", quality=84)
    except Exception:  # noqa: BLE001 - a missing thumbnail is not a failure
        pass


@app.get("/api/image/models")
async def image_models() -> JSONResponse:
    gpu = await gpu_info()
    vram = gpu.get("vram_gb") or 0
    try:
        info = await client.object_info()
        samplers = (info.get("KSampler", {}).get("input", {})
                    .get("required", {}).get("sampler_name", [[]])[0])
        schedulers = (info.get("KSampler", {}).get("input", {})
                      .get("required", {}).get("scheduler", [[]])[0])
    except Exception:  # noqa: BLE001
        samplers, schedulers = [], []

    known = {m.file.name for m in images.IMAGE_MODELS}
    # Checkpoints the user installed themselves are first-class entries, not a
    # list they can look at but never select.
    catalogue = list(images.IMAGE_MODELS) + [
        images.custom_model(name) for name in installed_checkpoints() if name not in known
    ]
    installed_up = installed_upscalers()

    out = []
    for model in catalogue:
        state = image_status(model)
        out.append(
            {
                "id": model.id,
                "label": model.label,
                "short": registry.short_label(model.label),
                "vram_gb": model.vram_gb,
                "vram_advice": vram_advice_generic(model.vram_gb, vram, gpu),
                "download_bytes": model.download_bytes,
                "steps": model.steps,
                "cfg": model.cfg,
                "sampler": model.sampler,
                "scheduler": model.scheduler,
                "clip_skip": model.clip_skip,
                "positive_prefix": model.positive_prefix,
                "negative": model.negative,
                "prompt_style": model.prompt_style,
                "tag_style": model.tag_style,
                "artist_form": model.artist_form,
                "sizes": {k: list(v) for k, v in model.sizes.items()},
                "default_size": model.default_size,
                "nsfw_note": model.nsfw_note,
                "note": model.note,
                "civitai_bases": list(images.CIVITAI_BASES.get(model.id, ())),
                "custom": model.id.startswith(images.CUSTOM_PREFIX),
                # Where the weights come from, and - for CivitAI - whether the
                # user has the key that fetching them needs. Saying that on the
                # card beats a download that 401s after the user picked it.
                "source": model.source,
                "needs_civitai_key": bool(model.civitai_version) and not civitai.api_key(),
                "sha256": model.sha256,
                "checked": model.checked,
                # The checkpoint filename, so an image that names the model it
                # was made with can be matched back to an entry here.
                "file_name": model.file.name,
                # "checkpoint" (SDXL) or "unet" (a newer family built from its
                # official template): the second has no ControlNet, no comic
                # mode, and - when zero_negative - no use for a negative prompt.
                "loader": model.loader,
                # Which ControlNets fit ("sdxl", "anima", or "" for none).
                "controlnet_family": model.control_family,
                "zero_negative": model.zero_negative,
                "licence_note": model.licence_note,
                **state,
            }
        )
    return JSONResponse(
        {
            "models": out,
            "help": images.HELP,
            "samplers": samplers,
            "schedulers": schedulers,
            "loose_bases": list(images.CIVITAI_BASES_LOOSE),
            "ipadapter": ipadapter_status(),
            "upscalers": installed_up,
            "embeddings": await client.embeddings(),
            "custom_size": CUSTOM_SIZE,
            "syntax": [list(pair) for pair in prompts.SYNTAX_HELP],
            "not_supported": [list(pair) for pair in prompts.NOT_SUPPORTED],
            "gpu": gpu,
        }
    )


@app.delete("/api/checkpoints/{name}")
async def delete_checkpoint(name: str) -> JSONResponse:
    folder = (config.MODELS_DIR / "checkpoints").resolve()
    path = (folder / name).resolve()
    if folder != path.parent or not path.name:
        raise HTTPException(400, f"不合法的檔名：{name}")
    if name in {m.file.name for m in images.IMAGE_MODELS}:
        raise HTTPException(
            400, "這是目錄裡的內建底模，請到「模型」分頁處理，避免和下載狀態不同步"
        )
    if not path.is_file():
        raise HTTPException(404, f"找不到 {name}")
    path.unlink()
    client.invalidate()
    return JSONResponse({"deleted": name})


@app.post("/api/image/models/{model_id}/download")
async def download_image_model(model_id: str) -> JSONResponse:
    model = images.get(model_id)
    if model is None:
        raise HTTPException(404, f"不認識的圖片模型：{model_id}")
    if not model.downloadable:
        raise HTTPException(400, "自己裝的底模沒有下載來源")

    # A CivitAI checkpoint needs the user's key, and the key goes only to
    # civitai.com. The extra files (the SDXL VAE) still come from Hugging Face,
    # so they keep the plain URL and no auth - one model can span both hosts and
    # neither host gets the other's credentials.
    civitai_headers: tuple[tuple[str, str], ...] = ()
    if model.civitai_version:
        try:
            civitai_headers = tuple(civitai.download_headers().items())
        except civitai.NeedsApiKey as exc:
            raise HTTPException(400, str(exc)) from exc

    remote = []
    for f in model.all_files:
        if model.civitai_version and f is model.file:
            remote.append(downloader.RemoteFile(
                url=f"https://civitai.com/api/download/models/{model.civitai_version}",
                folder=f.folder, name=f.name, size=f.size,
                headers=civitai_headers, label=model.label))
        else:
            remote.append(downloader.RemoteFile(
                url=downloader.url_for(f), folder=f.folder, name=f.name, size=f.size))
    return JSONResponse(
        models.enqueue_files(
            key=f"image:{model.id}", label=model.label, files=remote, kind="model"
        ).public()
    )


@app.post("/api/image/generate")
async def image_generate(payload: dict = Body(...)) -> JSONResponse:
    model = images.resolve(str(payload.get("model", "")), installed_checkpoints())
    if model is None:
        raise HTTPException(400, f"不認識的圖片模型：{payload.get('model')}")
    state = image_status(model)
    if not (state["installed"] or on_cloud()):
        raise HTTPException(
            400,
            f"{model.label} 還沒下載完（缺 {', '.join(state['missing'][:3])}）。"
            "短劇分頁「整集」那一格、或「模型」分頁，都可以下載它。",
        )

    init_name = str(payload.get("init_image") or "")
    raw_prompt = str(payload.get("prompt", "")).strip()
    if not raw_prompt and not init_name:
        raise HTTPException(400, "提詞是空的 —— 沒放來源圖的話，畫面全靠提詞")
    if complaint := prompts.weights_ok(raw_prompt):
        raise HTTPException(400, complaint)

    prompt = raw_prompt
    # Never prepend twice: a re-run sends back a prompt that may already carry
    # the prefix.
    if (payload.get("use_prefix", True) and model.positive_prefix
            and not raw_prompt.startswith(model.positive_prefix)):
        prompt = f"{model.positive_prefix}, {raw_prompt}"

    size_name = str(payload.get("size") or model.default_size)
    if size_name == CUSTOM_SIZE:
        width, height = custom_size(payload)
    else:
        width, height = model.sizes.get(size_name, (1024, 1024))
    batch = max(1, min(int(payload.get("batch", 1)), 16))
    seed = int(payload.get("seed", -1))

    settings = images.ImageSettings.from_dict(
        {
            **images.defaults_for(model).to_dict(),
            **{k: v for k, v in payload.items() if v is not None},
            "batch": batch,
            "loras": parse_image_loras(payload.get("loras") or []),
        }
    )
    if settings.upscaler and settings.upscaler not in installed_upscalers():
        raise HTTPException(400, f"還沒下載放大模型 {settings.upscaler}，請到「模型」分頁下載")
    if settings.hires_upscaler and settings.hires_upscaler not in installed_upscalers():
        raise HTTPException(400, f"還沒下載放大模型 {settings.hires_upscaler}，請到「模型」分頁下載")

    source_name = ""
    if init_name:
        source = (config.STAGING_DIR / init_name).resolve()
        if config.STAGING_DIR.resolve() not in source.parents or not source.is_file():
            raise HTTPException(400, "找不到剛才上傳的來源圖，請重新放一次")
        source_name = init_name

    control_name = ""
    if settings.controlnet and not model.control_family:
        raise HTTPException(400, f"{model.label} 沒有對應的 ControlNet。拿掉構圖參考，或換一個底模。")
    if settings.controlnet and controlnets.family_of(settings.controlnet) != model.control_family:
        raise HTTPException(400, f"{settings.controlnet} 不是 {model.label.split('—')[0].strip()} 用的 ControlNet。"
                                 "Anima 要選「Anima ControlNet-LLLite」那幾支，SDXL 系底模要選 SDXL 的。")
    if settings.controlnet:
        if settings.controlnet not in installed_controlnets():
            raise HTTPException(
                400, f"還沒下載 ControlNet 模型 {settings.controlnet}，請到「模型」分頁下載"
            )
        raw_control = str(payload.get("control_image") or "")
        control = (config.STAGING_DIR / raw_control).resolve() if raw_control else None
        if control is None or config.STAGING_DIR.resolve() not in control.parents \
                or not control.is_file():
            raise HTTPException(400, "開了 ControlNet 就要放一張構圖參考圖")
        control_name = raw_control

    reference_name = ""
    if model.loader == "qwen_edit":
        # An edit model edits something: without a picture there is nothing to do.
        if not init_name:
            raise HTTPException(400, f"{model.label.split('—')[0].strip()} 是編輯模型："
                                     "先在「以圖生圖」放一張要改的圖，提詞寫要怎麼改。")
        raw_reference = str(payload.get("reference_image") or "")
        if raw_reference:
            reference = (config.STAGING_DIR / raw_reference).resolve()
            if config.STAGING_DIR.resolve() not in reference.parents or not reference.is_file():
                raise HTTPException(400, "找不到剛才那張參考圖，請重新放一次")
            reference_name = raw_reference
    elif settings.ipadapter:
        if settings.ipadapter not in images.IPADAPTER_MODES:
            raise HTTPException(400, f"不認識的參考方式：{settings.ipadapter}")
        if model.loader != "checkpoint":
            raise HTTPException(400, f"{model.label} 不能用 IP-Adapter 參考圖（只支援 SDXL 系底模）。")
        missing = [f.name for f in images.IPADAPTER_FILES
                   if models.file_status(f)[0] != "ok"]
        if missing and not on_cloud():
            raise HTTPException(400, "還沒下載 IP-Adapter 的模型（" + "、".join(missing)
                                + "）。到「模型」分頁下載，或切到雲端 GPU。")
        raw_reference = str(payload.get("reference_image") or "")
        reference = (config.STAGING_DIR / raw_reference).resolve() if raw_reference else None
        if reference is None or config.STAGING_DIR.resolve() not in reference.parents \
                or not reference.is_file():
            raise HTTPException(400, "開了參考圖就要放一張參考圖")
        reference_name = raw_reference

    record = library.Record(
        id=uuid.uuid4().hex[:12],
        model_id=model.id,
        kind="image",
        prompt=prompt,
        prompt_raw=raw_prompt,
        # Key presence, not truthiness: an empty string is a deliberate
        # "run with no negative prompt".
        negative=str(payload["negative"]) if "negative" in payload else model.negative,
        negative_custom=True,
        seed=seed if seed >= 0 else random.randint(0, 2**31 - 1),
        width=width,
        height=height,
        tier=size_name,
        length=batch,
        source_name=source_name,
        loras=[f"{n}:{m}" for n, m, _ in settings.loras],
        settings={**settings.to_dict(), "control_image": control_name,
                  "reference_image": reference_name},
    )
    if source_name:
        # The worker runs long after this request is gone, so the picture has to
        # be on disk under the job's own name rather than held in memory.
        (config.STAGING_DIR / f"{record.id}.png").write_bytes(source.read_bytes())
    if control_name:
        (config.STAGING_DIR / f"{record.id}-control.png").write_bytes(control.read_bytes())
    if reference_name:
        (config.STAGING_DIR / f"{record.id}-reference.png").write_bytes(reference.read_bytes())
    record.target = cloud.state.target
    if record.target == "cloud":
        cloud.touch()
    lib.add(record)
    queue.put_nowait((record.id, b""))
    return JSONResponse(public(record))


CUSTOM_SIZE = "自訂尺寸"


def custom_size(payload: dict) -> tuple[int, int]:
    """SDXL wants multiples of 8 and falls apart far from ~1 megapixel."""
    try:
        width = int(payload.get("width") or 1024)
        height = int(payload.get("height") or 1024)
    except (TypeError, ValueError):
        raise HTTPException(400, "自訂尺寸要填數字")
    width = max(256, min(width, 2048)) // 8 * 8
    height = max(256, min(height, 2048)) // 8 * 8
    return width, height


def parse_image_loras(raw: list) -> list[list]:
    picked: list[list] = []
    for entry in raw:
        name = str(entry.get("name", ""))
        if "/" in name or "\\" in name or not name:
            raise HTTPException(400, f"不合法的 LoRA 檔名：{name}")
        model_s = float(entry.get("strength", 0.8))
        clip_s = float(entry.get("strength_clip", model_s))
        picked.append([name, model_s, clip_s])
    return picked


def installed_upscalers() -> list[str]:
    folder = config.MODELS_DIR / "upscale_models"
    if not folder.is_dir():
        return []
    return sorted(
        p.name for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in (".pth", ".safetensors")
    )


@app.post("/api/image/upload")
async def image_upload(image: UploadFile) -> JSONResponse:
    """Stash a source image for image-to-image, and report its aspect ratio."""
    data = await image.read()
    if not data:
        raise HTTPException(400, "圖片是空的")
    data = upright(data)
    try:
        opened = Image.open(io.BytesIO(data))
        opened.verify()
        width, height = Image.open(io.BytesIO(data)).size
    except Exception:
        raise HTTPException(400, "無法辨識這個圖片格式")
    name = f"src-{uuid.uuid4().hex[:12]}.png"
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    # Staging files belong to nobody until a job claims a copy, so sweep the
    # ones an abandoned tab left behind rather than growing the folder forever.
    cutoff = time.time() - 24 * 3600
    for stale in config.STAGING_DIR.glob("src-*.png"):
        if stale.stat().st_mtime < cutoff:
            stale.unlink(missing_ok=True)
    Image.open(io.BytesIO(data)).convert("RGB").save(config.STAGING_DIR / name, "PNG")
    return JSONResponse({"name": name, "width": width, "height": height})


@app.get("/api/upscalers")
async def list_upscalers() -> JSONResponse:
    here = set(installed_upscalers())
    out = [
        {
            "id": u.id, "label": u.label, "name": u.name, "scale": u.scale,
            "best_for": u.best_for, "size": u.size, "installed": u.name in here,
        }
        for u in upscalers.UPSCALERS
    ]
    extra = sorted(here - {u.name for u in upscalers.UPSCALERS})
    out += [
        {"id": "", "label": name, "name": name, "scale": 0, "best_for": "你自己放進去的",
         "size": 0, "installed": True}
        for name in extra
    ]
    here_interp = set(installed_interpolators())
    interp = [
        {
            "id": i.id, "label": i.label, "name": i.name, "best_for": i.best_for,
            "size": i.size, "installed": i.name in here_interp,
        }
        for i in upscalers.INTERPOLATORS
    ]
    interp += [
        {"id": "", "label": name, "name": name, "best_for": "你自己放進去的",
         "size": 0, "installed": True}
        for name in sorted(here_interp - {i.name for i in upscalers.INTERPOLATORS})
    ]
    return JSONResponse(
        {
            "upscalers": out, "help": upscalers.HELP,
            "interpolators": interp, "interp_help": upscalers.INTERP_HELP,
        }
    )


def installed_controlnets(family: str = "") -> list[str]:
    """ControlNet files on disk, optionally only those for one family.

    SDXL ControlNets live in models/controlnet (anything there counts - a file
    the user dropped in is SDXL by assumption). Anima's ControlNet-LLLite are
    model patches in models/model_patches, a folder other patches share, so
    only the ones in the catalogue are listed from there.
    """
    names: list[str] = []
    folder = config.MODELS_DIR / "controlnet"
    if folder.is_dir():
        names += [p.name for p in folder.iterdir()
                  if p.is_file() and p.suffix.lower() in (".pth", ".safetensors", ".ckpt")]
    patches = config.MODELS_DIR / "model_patches"
    known = {c.name for c in controlnets.CONTROLNETS if c.family != "sdxl"}
    if patches.is_dir():
        names += [p.name for p in patches.iterdir() if p.is_file() and p.name in known]
    if family:
        names = [n for n in names if controlnets.family_of(n) == family]
    return sorted(set(names))


@app.get("/api/controlnets")
async def list_controlnets() -> JSONResponse:
    here = set(installed_controlnets())
    out = [
        {
            "id": c.id, "label": c.label, "name": c.name, "best_for": c.best_for,
            "size": c.size, "installed": c.name in here, "union": c.union,
            "union_type": c.union_type, "family": c.family,
        }
        for c in controlnets.CONTROLNETS
    ]
    # A file the user dropped in themselves is perfectly usable; we just do not
    # know whether it is a union model, so it is offered as a plain one.
    out += [
        {"id": "", "label": name, "name": name, "best_for": "你自己放進去的",
         "size": 0, "installed": True, "union": False, "union_type": "", "family": "sdxl"}
        for name in sorted(here - {c.name for c in controlnets.CONTROLNETS})
    ]
    return JSONResponse(
        {
            "controlnets": out,
            "help": controlnets.HELP,
            "note": controlnets.NOTE,
            "union_types": list(controlnets.UNION_TYPES),
            "preprocessors": [{"id": k, "help": v}
                              for k, v in controlnets.PREPROCESSORS.items()],
        }
    )


@app.post("/api/updates/comfy/pull")
async def pull_comfy() -> JSONResponse:
    """The "在 ComfyUI 資料夾按 git pull" the update notice used to just tell you to do.

    A fast-forward only (see `updates.pull`), then ComfyUI's own requirements,
    the same two steps update-windows.ps1 takes. Pulling alone could leave a
    ComfyUI that wants a package it does not have and will not start again.
    """
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, updates.pull, config.COMFY_DIR)
    result["dir"] = str(config.COMFY_DIR)
    moved = result["ok"] and result.get("before") != result.get("after")
    result["note"] = ""
    if moved:
        python = comfyboot.find().python
        ok, said = await loop.run_in_executor(
            None, updates.install_requirements, python, config.COMFY_DIR)
        result["packages_ok"] = ok
        if ok:
            result["note"] = ("ComfyUI 和它要的套件都更新好了。要重開 ComfyUI 才生效"
                              "（關掉 ComfyUI 那個黑視窗，再跑一次 start.bat）。")
        else:
            result["note"] = ("ComfyUI 的程式更新好了，但裝它要的新套件時出錯"
                              "（多半是 ComfyUI 正在用那些檔案）。先關掉 ComfyUI 那個黑視窗，"
                              f"再按一次這個按鈕。原文：{said[:200]}")
    if not result["ok"]:
        raise HTTPException(400, result["detail"])
    return JSONResponse(result)


# -- cloud GPU (Runpod) ------------------------------------------------------


def _cloud_call(exc: Exception) -> HTTPException:
    return HTTPException(400, str(exc))


@app.get("/api/cloud")
async def cloud_status() -> JSONResponse:
    """Everything the 雲端 GPU card shows. Never includes a token or the key."""
    s = cloud.state
    pod_status, problem = "", ""
    if s.pod_id and runpod.api_key():
        # First, so that a machine deleted elsewhere is already forgotten in
        # the answer this call gives, not only in the next one.
        try:
            pod = await cloud.pod()
            pod_status = str((pod or {}).get("status") or "")
        except runpod.CloudError as exc:
            problem = str(exc)
    now = time.time()
    out = {
        "has_key": bool(runpod.api_key()),
        "target": s.target,
        "pod_id": s.pod_id,
        "gpu": {"id": s.gpu_id, "name": s.gpu_name, "vram": s.gpu_vram},
        "tier": s.tier,
        "cost_per_hr": s.cost_per_hr,
        "idle_minutes": s.idle_minutes,
        "volume": {"id": s.volume_id, "data_center": s.volume_dc, "gb": s.volume_gb,
                   # Runpod's listed rate for network volumes, billed whether a
                   # machine is running or not.
                   "per_month": round(s.volume_gb * 0.07, 2)},
        "started": s.started,
        "running_seconds": round(now - s.started) if s.started else 0,
        "running_cost": round((now - s.started) / 3600 * s.cost_per_hr, 3) if s.started else 0,
        "idle_left": (max(0, round(s.idle_minutes * 60 - (now - (s.last_used or s.started))))
                      if s.pod_id and s.idle_minutes else None),
        "spent_total": round(s.spent_total, 3),
        "hours_total": round(s.seconds_total / 3600, 2),
        "history": s.history[:10],
        "last_error": s.last_error,
        "comfy_url": cloud.comfy_url,
        "pod_status": pod_status, "phase": "", "log": [],
    }
    if problem:
        out["error"] = problem
    if s.pod_id and out["has_key"]:
        agent = cloud.agent
        if agent is not None and out["pod_status"] == "RUNNING":
            try:
                status = await agent.status()
                out["phase"] = str(status.get("phase") or "")
                out["log"] = list(status.get("log") or [])[-15:]
                out["disk"] = status.get("disk") or {}
            except Exception:  # noqa: BLE001 - not listening yet
                out["phase"] = ""
    return JSONResponse(out)


@app.get("/api/cloud/gpus")
async def cloud_gpus(tier: str = "SECURE") -> JSONResponse:
    try:
        rows = runpod.gpu_rows(await cloud.api.gpus(tier), tier, cloud.state.volume_dc)
    except runpod.CloudError as exc:
        raise _cloud_call(exc)
    return JSONResponse({"tier": tier, "data_center": cloud.state.volume_dc, "gpus": rows})


@app.post("/api/cloud/rent")
async def cloud_rent(payload: dict = Body(default={})) -> JSONResponse:
    gpu_id = str(payload.get("gpu_id") or "").strip()
    if not gpu_id:
        raise HTTPException(400, "先選一張顯卡")
    try:
        await cloud.rent(gpu_id=gpu_id, tier=str(payload.get("tier") or "SECURE"),
                         volume_gb=int(payload.get("volume_gb") or 150),
                         comfy_args=str(payload.get("comfy_args") or ""))
    except (runpod.CloudError, ValueError) as exc:
        raise _cloud_call(exc)
    return await cloud_status()


@app.post("/api/cloud/release")
async def cloud_release() -> JSONResponse:
    if any(r.target == "cloud" and r.status == "running" for r in lib.records.values()):
        raise HTTPException(409, "雲端機上還有工作在跑。先按「中斷」，或等它跑完再關。")
    try:
        await cloud.release()
    except runpod.CloudError as exc:
        raise _cloud_call(exc)
    return await cloud_status()


@app.post("/api/cloud/volume/delete")
async def cloud_volume_delete() -> JSONResponse:
    try:
        await cloud.drop_volume()
    except runpod.CloudError as exc:
        raise _cloud_call(exc)
    return await cloud_status()


@app.post("/api/cloud/target")
async def cloud_target(payload: dict = Body(default={})) -> JSONResponse:
    target = str(payload.get("target") or "")
    if target not in ("local", "cloud"):
        raise HTTPException(400, "target 只能是 local 或 cloud")
    cloud.state.target = target
    cloud.store.save()
    return JSONResponse({"target": target})


@app.post("/api/cloud/settings")
async def cloud_settings(payload: dict = Body(default={})) -> JSONResponse:
    if "idle_minutes" in payload:
        try:
            minutes = int(payload["idle_minutes"])
        except (TypeError, ValueError):
            raise HTTPException(400, "閒置分鐘數要是整數")
        # 0 would mean "never stop on its own", which is how a bill happens.
        cloud.state.idle_minutes = max(5, min(minutes, 240))
    cloud.store.save()
    return JSONResponse({"idle_minutes": cloud.state.idle_minutes})


@app.get("/api/cloud/log")
async def cloud_log(name: str = "boot") -> JSONResponse:
    if not cloud.state.pod_id:
        return JSONResponse({"lines": []})
    try:
        if name == "comfy" and cloud.agent is not None:
            lines = await cloud.agent.log("comfy", 120)
        else:
            lines = await cloud.boot_log()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"lines": [], "error": str(exc)})
    return JSONResponse({"lines": lines})


# -- training a LoRA on the rented machine ------------------------------------

CLOUD_TRAIN: dict = {"phase": "idle", "message": "", "name": "", "fetched": []}
CONSENT_TEXT = ("這是原創角色、畫風，或我有權使用的圖片；"
                "不是未經同意的真人，也沒有未成年人物。")
DATASETS_DIR = config.OUTPUT_DIR.parent / "datasets"


def _train_name(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(raw or "")).strip("_")[:64]


async def _dataset_guard(images: list[Path], captions: list[str], trigger: str) -> None:
    """The same line as everywhere else: no minors, in the words or the pictures."""
    stop = reverse.blocked_text(trigger) + [t for c in captions for t in reverse.blocked_text(c)]
    here = tags.installed(config.MODELS_DIR)
    if not stop and here:
        base = tags.folder(config.MODELS_DIR, here[0])
        loop = asyncio.get_running_loop()
        for path in images:
            try:
                picture = Image.open(path)
                picture.load()
                guess = await loop.run_in_executor(None, tags.describe, picture, base)
            except Exception:  # noqa: BLE001 - an unreadable file is reported by the check
                continue
            stop += reverse.blocked(guess)
    if stop:
        raise HTTPException(400, "訓練資料裡看起來有未成年人物（" + "、".join(sorted(set(stop)))
                            + "）。這個 app 不訓練這類內容。")


@app.post("/api/cloud/train")
async def cloud_train(payload: dict = Body(default={})) -> JSONResponse:
    """Upload a training folder to the rented machine and train an SDXL LoRA there."""
    if not payload.get("consent"):
        raise HTTPException(400, "要先勾選確認：" + CONSENT_TEXT)
    trigger = str(payload.get("trigger") or "").strip()
    if problem := training.check_trigger(trigger):
        raise HTTPException(400, problem)
    name = _train_name(payload.get("name") or trigger)
    if not name:
        raise HTTPException(400, "輸出名稱不能是空的")
    folder = Path(str(payload.get("folder") or "").strip()).expanduser()
    if not folder.is_dir():
        raise HTTPException(404, f"找不到這個資料夾：{folder}")
    samples = [s for s in training.read_dataset(folder) if s.width and s.height]
    if len(samples) < 5:
        raise HTTPException(400, f"資料夾裡只有 {len(samples)} 張能讀的圖，至少要 5 張，建議 15～30 張。")
    model = images.get(str(payload.get("model") or ""))
    if model is None or model.loader != "checkpoint":
        raise HTTPException(400, "雲端訓練目前只支援 SDXL 系的底模（Illustrious、NoobAI、Pony、Juggernaut…）。")
    if not cloud.state.pod_id or not runpod.api_key():
        raise HTTPException(400, "先到「設定」→「雲端 GPU」開一台雲端機。")
    if CLOUD_TRAIN["phase"] in ("preparing", "uploading"):
        raise HTTPException(409, "上一個訓練還在準備中")
    await _dataset_guard([folder / s.name for s in samples], [s.caption for s in samples], trigger)

    recipe = training.RECIPES["sdxl"]
    spec = {"name": name, "base_folder": "checkpoints", "base_name": model.file.name,
            "network_dim": recipe.network_dim, "network_alpha": recipe.network_alpha,
            "learning_rate": recipe.learning_rate, "unet_lr": recipe.learning_rate,
            "text_encoder_lr": recipe.text_encoder_lr, "optimizer": recipe.optimizer,
            "scheduler": recipe.scheduler, "resolution": recipe.resolution,
            "batch_size": recipe.batch_size, "repeats": recipe.repeats, "epochs": recipe.epochs}
    CLOUD_TRAIN.update({"phase": "preparing", "message": "等雲端機就緒…", "name": name, "fetched": []})

    async def go() -> None:
        def say(text: str) -> None:
            CLOUD_TRAIN["message"] = text
        try:
            await cloud.wait_ready(say)
            plan = sources.find(model.file.name, config.MODELS_DIR)
            if plan is None:
                raise runpod.CloudError(f"不知道去哪裡下載底模 {model.file.name}")
            if sources.needs_civitai_key(plan):
                raise runpod.CloudError(f"{model.label} 要從 CivitAI 下載，先到「設定」貼 CivitAI API key。")
            await cloud.fetch([plan], say)
            CLOUD_TRAIN["phase"] = "uploading"
            agent = cloud.agent
            for index, sample in enumerate(samples, 1):
                say(f"上傳訓練圖 {index}/{len(samples)}…")
                await agent.upload(folder / sample.name, f"{name}/img", sample.name, area="train")
                caption = config.STAGING_DIR / f"train-{name}-{Path(sample.name).stem}.txt"
                caption.write_text(sample.caption or trigger, encoding="utf-8")
                await agent.upload(caption, f"{name}/img", Path(sample.name).stem + ".txt", area="train")
                caption.unlink(missing_ok=True)
                cloud.touch()
            await agent.train(spec)
            CLOUD_TRAIN.update({"phase": "submitted", "message": ""})
        except Exception as exc:  # noqa: BLE001 - shown on the page
            CLOUD_TRAIN.update({"phase": "error", "message": str(exc)})

    task = asyncio.create_task(go())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return JSONResponse({**CLOUD_TRAIN, "images": len(samples)})


@app.get("/api/cloud/train")
async def cloud_train_status() -> JSONResponse:
    out = {"local": dict(CLOUD_TRAIN), "remote": None, "consent": CONSENT_TEXT}
    agent = cloud.agent
    if agent is not None and cloud.state.pod_id:
        try:
            out["remote"] = await agent.train_status()
        except Exception as exc:  # noqa: BLE001 - machine booting or gone
            out["remote_error"] = str(exc)
    return JSONResponse(out)


@app.post("/api/cloud/train/stop")
async def cloud_train_stop() -> JSONResponse:
    agent = cloud.agent
    if agent is None:
        raise HTTPException(400, "雲端機沒有開")
    try:
        return JSONResponse(await agent.train_stop())
    except runpod.CloudError as exc:
        raise _cloud_call(exc)


@app.post("/api/cloud/train/fetch")
async def cloud_train_fetch(payload: dict = Body(default={})) -> JSONResponse:
    """Bring the finished LoRA(s) back into this computer's loras folder."""
    agent = cloud.agent
    if agent is None:
        raise HTTPException(400, "雲端機沒有開")
    status = await agent.train_status()
    if status.get("phase") != "done" or not status.get("outputs"):
        raise HTTPException(400, "雲端上還沒有訓練好的 LoRA")
    name = status["name"]
    wanted = [str(n) for n in (payload.get("files") or []) if str(n) in status["outputs"]]
    # The last epoch by default; the earlier ones are there to compare.
    wanted = wanted or [f"{name}.safetensors" if f"{name}.safetensors" in status["outputs"]
                        else status["outputs"][-1]]
    CLOUD_TRAIN.update({"phase": "fetching", "message": "", "fetched": []})

    async def go() -> None:
        try:
            for file in wanted:
                def progress(share: float, file=file) -> None:
                    CLOUD_TRAIN["message"] = f"抓回 {file}：{share * 100:.0f}%"
                await agent.fetch_file(f"loras/{name}", file, config.MODELS_DIR / "loras" / file, progress)
                CLOUD_TRAIN["fetched"].append(file)
            CLOUD_TRAIN.update({"phase": "fetched", "message": "已放進 LoRA 資料夾，重新整理 LoRA 清單就看得到。"})
            client.invalidate()
        except Exception as exc:  # noqa: BLE001
            CLOUD_TRAIN.update({"phase": "error", "message": str(exc)})

    task = asyncio.create_task(go())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return JSONResponse({"fetching": wanted})


# One picture -> a varied training set. Each line is something the caption
# names (so it is taught as variable) while the character stays the same.
BOOTSTRAP_SHOTS = (
    "close-up portrait, looking at viewer", "upper body, smiling", "upper body, from side",
    "full body, standing", "full body, walking", "sitting on a chair", "from behind, looking back",
    "cowboy shot, arms crossed", "portrait, three-quarter view", "full body, outdoors, park",
    "upper body, indoors, window light", "close-up, laughing", "full body, from above",
    "upper body, from below", "sitting on the floor", "portrait, night, city lights",
    "full body, running", "upper body, hands on hips", "close-up, profile", "full body, leaning on a wall",
)
BOOTSTRAPS: dict[str, dict] = {}


@app.post("/api/training/bootstrap")
async def training_bootstrap(payload: dict = Body(default={})) -> JSONResponse:
    """Generate a varied set of one character from one picture, to pick from."""
    if not payload.get("consent"):
        raise HTTPException(400, "要先勾選確認：" + CONSENT_TEXT)
    trigger = str(payload.get("trigger") or "").strip()
    if problem := training.check_trigger(trigger):
        raise HTTPException(400, problem)
    staged = str(payload.get("image") or "")
    source = (config.STAGING_DIR / staged).resolve()
    if not staged or config.STAGING_DIR.resolve() not in source.parents or not source.is_file():
        raise HTTPException(400, "先放一張角色的圖")
    await _dataset_guard([source], [], trigger)
    model = images.get(str(payload.get("model") or ""))
    if model is None:
        raise HTTPException(400, "先選一個圖片底模")
    count = max(4, min(int(payload.get("count") or 20), 30))
    how = "edit" if model.loader == "qwen_edit" else "ipadapter"
    if how == "ipadapter" and model.loader != "checkpoint":
        raise HTTPException(400, "從一張圖生訓練圖要用 SDXL 系底模（配 IP-Adapter）或 Qwen-Image Edit。")
    run = {"id": uuid.uuid4().hex[:10], "trigger": trigger, "jobs": []}
    for index in range(count):
        shot = BOOTSTRAP_SHOTS[index % len(BOOTSTRAP_SHOTS)]
        if how == "edit":
            body = {"model": model.id, "init_image": staged, "batch": 1, "seed": -1,
                    "prompt": f"Keep the same character, face, hair and outfit. Show them {shot}."}
        else:
            body = {"model": model.id, "prompt": f"{trigger}, adult, {shot}", "batch": 1, "seed": -1,
                    "ipadapter": "all", "ipadapter_weight": 0.85, "reference_image": staged}
        answer = await image_generate(body)
        run["jobs"].append({"job": json.loads(answer.body)["id"],
                            "caption": training.caption_for(trigger, shot=shot)})
    BOOTSTRAPS[run["id"]] = run
    return JSONResponse(run)


@app.post("/api/training/collect")
async def training_collect(payload: dict = Body(default={})) -> JSONResponse:
    """Copy the picked results into a training folder, each with its caption."""
    run = BOOTSTRAPS.get(str(payload.get("id") or ""))
    if run is None:
        raise HTTPException(404, "找不到這一批")
    picked = {str(j) for j in (payload.get("jobs") or [])}
    folder = DATASETS_DIR / _train_name(run["trigger"])
    folder.mkdir(parents=True, exist_ok=True)
    copied = 0
    for entry in run["jobs"]:
        record = lib.get(entry["job"])
        if entry["job"] not in picked or record is None or not record.output:
            continue
        src = config.OUTPUT_DIR / record.output
        if not src.is_file():
            continue
        dest = folder / f"{entry['job']}{src.suffix}"
        shutil.copyfile(src, dest)
        dest.with_suffix(".txt").write_text(entry["caption"], encoding="utf-8")
        copied += 1
    return JSONResponse({"folder": str(folder), "copied": copied})


@app.get("/api/settings")
async def get_settings() -> JSONResponse:
    return JSONResponse({"settings": envfile.state(), "file": str(envfile.path())})


@app.post("/api/settings")
async def set_setting(payload: dict = Body(...)) -> JSONResponse:
    name = str((payload or {}).get("name", ""))
    if name not in envfile.WRITABLE:
        raise HTTPException(400, f"不能從網頁設定這個：{name}")
    try:
        envfile.write(name, str((payload or {}).get("value", "")))
    except (OSError, ValueError) as exc:
        raise HTTPException(400, f"寫不進 .env：{exc}")
    return JSONResponse({"settings": envfile.state(), "file": str(envfile.path()),
                         "needs_restart": envfile.WRITABLE[name]["restart"]})


@app.get("/api/packs")
async def list_packs() -> JSONResponse:
    """Every character pack, with whether its LoRA and its base model are here.

    The whole cast ships in one response - it is ~130KB for the Hololive pack
    and the picker has to be instant, so paging it would cost more than it saves.
    """
    here = {l["name"] for l in models.list_loras()}
    installed_ckpts = installed_checkpoints()
    out = []
    for pack in charpacks.PACKS:
        wanted = images.get(pack.wants_model) if pack.wants_model else None
        out.append({
            **pack.public(),
            "installed": pack.file in here,
            "model_installed": bool(wanted and image_status(wanted)["installed"]),
            "model_label": wanted.label if wanted else "",
            "checkpoints": installed_ckpts,
        })
    return JSONResponse({"packs": out, "help": charpacks.HELP,
                         "civitai_key": bool(civitai.api_key())})


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@app.post("/api/packs/{pack_id}/prompt")
async def pack_prompt(pack_id: str, payload: dict = Body(default={})) -> JSONResponse:
    """One character in one outfit, assembled into a prompt ready to generate."""
    pack = charpacks.get(pack_id)
    if pack is None:
        raise HTTPException(404, f"不認識的角色包：{pack_id}")
    payload = payload if isinstance(payload, dict) else {}
    try:
        costume = int(payload.get("costume", 0))
    except (TypeError, ValueError):
        costume = 0
    # Which base model is selected changes the answer twice over: whether the
    # artist tag does anything, and which quality tags belong on the end.
    model_id = str(payload.get("model", "") or pack.wants_model)
    model = images.resolve(model_id, installed_checkpoints())
    built = charpacks.build_prompt(
        pack, str(payload.get("character", "")), costume,
        extra=str(payload.get("extra", "")),
        quality=payload.get("quality", True) is not False,
        model=model.id if model else "",
        style=bool(payload.get("style")),
        artist_weight=_as_float(payload.get("artist_weight"), 1.0),
        likeness=_as_float(payload.get("likeness"), 0.0),
        # `official art` is danbooru vocabulary, so it only belongs on a
        # checkpoint trained on danbooru captions.
        likeness_tags=(charpacks.LIKENESS_TAGS
                       if (model and model.tag_style == "danbooru") else ""),
        quality_tags=(model.positive_prefix if model and model.id != pack.wants_model else ""),
    )
    if built is None:
        raise HTTPException(404, f"這個角色包裡沒有：{payload.get('character')}")
    here = {l["name"] for l in models.list_loras()}
    built["lora_installed"] = pack.file in here
    return JSONResponse(built)


@app.get("/api/quicktags")
async def list_quicktags() -> JSONResponse:
    """The verified quick-pick tag list, with post counts and the corrections.

    Static data, so it ships whole and is filtered in the browser.
    """
    return JSONResponse(quicktags.public())


# -- style library: recipes, quality presets, merge, prompt doctor -----------


@app.get("/api/styles")
async def list_styles(model: str = "", tag_style: str = "") -> JSONResponse:
    """Every style recipe and quality preset, optionally filtered to one model.

    `tag_style` decides which spelling the one-click prompt uses: `danbooru` for
    the anime finetunes, `natural` for Juggernaut and SDXL base. When it is not
    given it is taken from the model, which is what the UI does.
    """
    if not tag_style:
        m = images.get(model) if model else None
        tag_style = m.tag_style if m else "danbooru"
    return JSONResponse(styles.public(model, tag_style))


@app.get("/api/styles/search")
async def search_styles(q: str = "", model: str = "", tag_style: str = "") -> JSONResponse:
    if not tag_style:
        m = images.get(model) if model else None
        tag_style = m.tag_style if m else "danbooru"
    hits = styles.search(q, model)
    return JSONResponse({"recipes": [r.public(tag_style) for r in hits], "query": q})


@app.post("/api/styles/apply")
async def apply_style(payload: dict) -> JSONResponse:
    """Merge a recipe or a quality preset into a prompt and return the diff.

    Nothing is written anywhere: the browser gets the merged prompt plus a list
    of what changed, and decides whether to accept it. That is the whole point of
    the diff - a one-click apply the user cannot see into is a one-click apply
    they stop trusting the second it eats a LoRA trigger.
    """
    prompt = str(payload.get("prompt") or "")
    negative = str(payload.get("negative") or "")
    model_id = str(payload.get("model") or "")
    replace = payload.get("replace_conflicts", True)
    m = images.get(model_id) if model_id else None
    tag_style = str(payload.get("tag_style") or (m.tag_style if m else "danbooru"))

    recipe_id = str(payload.get("recipe") or "")
    preset_id = str(payload.get("preset") or "")
    tags = payload.get("tags")

    if recipe_id:
        merged = promptmerge.apply_recipe(
            prompt, negative, recipe_id, model_id=model_id,
            tag_style=tag_style, replace_conflicts=bool(replace),
        )
        if merged is None:
            raise HTTPException(status_code=404, detail="沒有這個風格配方")
    elif preset_id:
        merged = promptmerge.apply_preset(prompt, negative, preset_id, model_id=model_id)
        if merged is None:
            raise HTTPException(status_code=404, detail="沒有這個品質預設")
    elif isinstance(tags, list):
        merged = promptmerge.merge(
            prompt, negative, [str(t) for t in tags],
            [str(t) for t in (payload.get("negative_tags") or [])],
            model_id=model_id, replace_conflicts=bool(replace),
        )
    else:
        raise HTTPException(status_code=400, detail="要給 recipe、preset 或 tags 其中一個")

    return JSONResponse(merged.public())


@app.post("/api/styles/remove")
async def remove_style_tags(payload: dict) -> JSONResponse:
    """The undo half: take a named set of tags back out of a prompt."""
    prompt = str(payload.get("prompt") or "")
    tags = [str(t) for t in (payload.get("tags") or [])]
    return JSONResponse({"prompt": promptmerge.remove_tags(prompt, tags)})


@app.post("/api/prompt/check")
async def check_prompt(payload: dict) -> JSONResponse:
    """Prompt health: canvas size, dialect, conflicts, duplicates.

    Runs on plain data with no model loaded, so it is cheap enough to call on
    every keystroke-debounce from the browser.
    """
    findings = promptdoctor.check(
        str(payload.get("prompt") or ""),
        str(payload.get("negative") or ""),
        model_id=str(payload.get("model") or ""),
        width=int(payload.get("width") or 0),
        height=int(payload.get("height") or 0),
    )
    return JSONResponse(promptdoctor.summary(findings))


# -- 短劇: shot lists, the format rules, and what to generate per shot --------
#
# The clip was never the hard part. An episode is a hundred clips that have to
# look like the same person in the same room, and that is bookkeeping. This
# group of endpoints is the bookkeeping - including which generation attempts
# belong to which shot, which is what turns a progress counter into a fact
# rather than a decoration.

DRAMAS = shortdrama.ProjectStore(config.OUTPUT_DIR / ".shortdrama.jsonl")


def _drama_job_ids() -> set[str]:
    """Every job id a short drama's shots point at, attempts and accepted takes.

    Read into a store of its own rather than through DRAMAS: `DRAMAS.load()`
    swaps every project object, and code holding one across this call - it
    runs inside `lib.add` - would then save a copy the store no longer has.
    """
    # Asked on every new job once the library is full - 400 times in a row
    # for one experiment - so the answer is kept until the file changes.
    try:
        stat = DRAMAS.path.stat()
        stamp = (str(DRAMAS.path), stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        return set()
    if _DRAMA_IDS_CACHE.get("stamp") == stamp:
        return set(_DRAMA_IDS_CACHE["ids"])
    store = shortdrama.ProjectStore(DRAMAS.path)
    store.load()
    ids: set[str] = set()
    for project in store.items.values():
        for shot in project.shots:
            for stage in shortdrama.STAGES:
                ids.update(shot.jobs_for(stage))
                ids.add(shot.active_for(stage))
    ids.discard("")
    _DRAMA_IDS_CACHE.update(stamp=stamp, ids=frozenset(ids))
    return ids


_DRAMA_IDS_CACHE: dict = {}


lib.in_use = _drama_job_ids


def _drama_installed() -> set[str]:
    if on_cloud():
        # Every model is "installed" for planning purposes: the rented machine
        # fetches what it lacks before each shot.
        return {m.id for m in registry.MODELS}
    return {m.id for m in registry.MODELS if models.model_status(m).get("installed")}


def _drama_jobs(project) -> dict:
    """The job records this project's shots refer to, for derived state.

    Read from the library rather than stored on the shot: a job can finish,
    fail or be deleted after the shot was saved, and a copy of its status would
    be the version the UI shows.
    """
    wanted: set[str] = set()
    for shot in project.shots:
        # `shortdrama.STAGES`, not a list spelled out here. Spelled out, it said
        # keyframe/endframe/video and the audio stage was added without it - so
        # an uploaded take was stored and never looked up again, and the panel
        # showed nothing where the sound should be.
        for stage in shortdrama.STAGES:
            wanted.update(shot.jobs_for(stage))
            if shot.active_for(stage):
                wanted.add(shot.active_for(stage))
    return {j: lib.records[j] for j in wanted if j in lib.records}


def _drama_or_404(project_id: str):
    DRAMAS.load()
    project = DRAMAS.get(project_id)
    if project is None:
        raise HTTPException(404, "找不到這個短劇專案")
    return project


def _drama_payload(project) -> dict:
    jobs = _drama_jobs(project)
    findings = shortdrama.check(project, installed=_drama_installed())
    return {**project.public(jobs), "health": shortdrama.summary(findings),
            "jobs": {j: public(r) for j, r in jobs.items()}}


@app.get("/api/drama")
async def list_dramas() -> JSONResponse:
    DRAMAS.load()
    return JSONResponse({
        **shortdrama.public(),
        "projects": [p.public(_drama_jobs(p)) for p in DRAMAS.list()],
        "installed": sorted(_drama_installed()),
    })


@app.post("/api/drama")
async def create_drama(payload: dict = Body(default={})) -> JSONResponse:
    payload = payload if isinstance(payload, dict) else {}
    DRAMAS.load()
    project = DRAMAS.create(str(payload.get("title") or ""))
    DRAMAS.save()
    return JSONResponse(_drama_payload(project))


@app.get("/api/drama/{project_id}")
async def get_drama(project_id: str) -> JSONResponse:
    return JSONResponse(_drama_payload(_drama_or_404(project_id)))


@app.post("/api/drama/{project_id}")
async def update_drama(project_id: str, payload: dict = Body(default={})
                       ) -> JSONResponse:
    """Replace the spec, the cast and the shot list in one write.

    Whole-document, because the shot list is edited as a table and a partial
    update would need the browser and the server to agree on row identity. The
    generation bookkeeping is the exception: `keyframe_jobs`, `active_video` and
    their siblings are carried over from the stored shot by id and are never
    taken from the browser, so a stale table cannot wipe a finished render.
    """
    project = _drama_or_404(project_id)
    payload = payload if isinstance(payload, dict) else {}

    for key in ("title", "note"):
        if key in payload:
            setattr(project, key, str(payload[key] or ""))

    if isinstance(payload.get("delivery"), dict):
        d = payload["delivery"]
        project.delivery = shortdrama.DeliverySpec(
            width=max(1, int(d.get("width") or project.delivery.width)),
            height=max(1, int(d.get("height") or project.delivery.height)),
            fps=max(1, int(d.get("fps") or project.delivery.fps)),
            fit=(str(d.get("fit") or project.delivery.fit)
                 if str(d.get("fit") or project.delivery.fit) in assemble.FITS else ""))
    if isinstance(payload.get("keyframes"), dict):
        k = payload["keyframes"]
        want = str(k.get("model_id") or project.keyframes.model_id)
        if images.get(want) is None:
            raise HTTPException(400, f"沒有這個圖片底模：{want}")
        project.keyframes = shortdrama.KeyframeProfile(
            model_id=want,
            width=max(1, int(k.get("width") or project.keyframes.width)),
            height=max(1, int(k.get("height") or project.keyframes.height)),
            style_id=str(k.get("style_id") or ""))
    if isinstance(payload.get("routes"), dict):
        routes = {}
        for method, raw in payload["routes"].items():
            if method not in shortdrama.METHODS or not isinstance(raw, dict):
                continue
            model_id = str(raw.get("model_id") or "")
            picked = registry.get(model_id) if model_id else None
            if model_id and picked is None:
                raise HTTPException(400, f"沒有這個影片模型：{model_id}")
            # The picker only offers role="video", but the picker is not the
            # only way in - this is an open endpoint, and a TTS bundle set here
            # would fail much later with something unreadable.
            if picked is not None and picked.role != "video":
                raise HTTPException(
                    400, f"「{picked.label}」不是影片模型，不能拿來生成鏡頭。")
            finish = raw.get("finish") or {}
            mode = str(finish.get("mode") or "native")
            if mode not in ("native", "interpolate", "retime", "manual"):
                raise HTTPException(400, f"不認識的收尾方式：{mode}")
            routes[method] = shortdrama.Route(
                model_id=model_id,
                finish=shortdrama.FinishPolicy(
                    mode=mode, factor=max(1, int(finish.get("factor") or 1)),
                    retime_audio=bool(finish.get("retime_audio"))))
        if routes:
            project.routes = routes

    if isinstance(payload.get("cast"), list):
        project.cast = [shortdrama.Character(
            key=str(c.get("key") or "").strip() or uuid.uuid4().hex[:6],
            name=str(c.get("name") or ""),
            gender=str(c.get("gender") or "female"),
            trigger=str(c.get("trigger") or ""), costume=str(c.get("costume") or ""),
            lora=str(c.get("lora") or ""), voice=str(c.get("voice") or ""),
            note=str(c.get("note") or ""),
        ) for c in payload["cast"] if isinstance(c, dict)]

    if isinstance(payload.get("shots"), list):
        keep = {s.id: s for s in project.shots if s.id}
        shots = []
        for raw in payload["shots"]:
            if not isinstance(raw, dict):
                continue
            prior = keep.get(str(raw.get("id") or ""))
            shots.append(shortdrama.Shot(
                id=str(raw.get("id") or ""), no=0,
                seconds=round(float(raw.get("seconds") or 3.2), 2),
                size=str(raw.get("size") or "近景"),
                who=[str(w) for w in (raw.get("who") or [])],
                speaker=str(raw.get("speaker") or ""),
                action=str(raw.get("action") or ""),
                motion=str(raw.get("motion") or ""),
                dialogue=str(raw.get("dialogue") or ""),
                method=str(raw.get("method") or "i2v"),
                scene=str(raw.get("scene") or ""),
                extra=str(raw.get("extra") or ""),
                note=str(raw.get("note") or ""),
                flow=bool(raw.get("flow", prior.flow if prior else False)),
            # Attempts and acceptances are never from the browser - they are
            # copied from the stored shot, every stage of them. See the
            # docstring, and Shot.carry_over for why it is a loop.
            ).carry_over(prior))
        project.shots = shots
        shortdrama.normalise(project)

    DRAMAS.save()
    return JSONResponse(_drama_payload(project))


@app.delete("/api/drama/{project_id}")
async def delete_drama(project_id: str) -> JSONResponse:
    DRAMAS.load()
    if not DRAMAS.delete(project_id):
        raise HTTPException(404, "找不到這個短劇專案")
    DRAMAS.save()
    return JSONResponse({"ok": True})


def _shot_or_404(project, shot_id: str):
    shot = project.shot(shot_id)
    if shot is None:
        raise HTTPException(404, "這個專案沒有這顆鏡頭")
    return shot


@app.get("/api/drama/{project_id}/shot/{shot_id}")
async def drama_shot(project_id: str, shot_id: str) -> JSONResponse:
    """The keyframe prompt and the ordered plan for one shot."""
    project = _drama_or_404(project_id)
    shot = _shot_or_404(project, shot_id)
    built = shortdrama.keyframe_prompt(project, shot)
    model = images.get(project.keyframes.model_id)
    if project.keyframes.style_id:
        merged = promptmerge.apply_recipe(
            built["prompt"], "", project.keyframes.style_id,
            model_id=project.keyframes.model_id,
            tag_style=model.tag_style if model else "danbooru")
        if merged is not None:
            built["prompt"] = merged.prompt
            built["negative"] = merged.negative
    jobs = _drama_jobs(project)
    return JSONResponse({**built, "shot": shot.public(),
                         "state": shortdrama.shot_state(shot, jobs),
                         "plan": shortdrama.shot_plan(project, shot),
                         # What the video step will actually be told, and
                         # whether that is the motion field or a fallback to the
                         # keyframe's description. The browser should not have
                         # to re-derive a rule that lives in shortdrama.py.
                         "video": shortdrama.video_prompt(shot)})


RUNS = runner_mod.Runs(config.OUTPUT_DIR / ".drama-run.json")
RUNS.load()


def _drama_models(project) -> list[dict]:
    """Every model this episode needs, and whether it is actually on disk.

    The drama page used to report a missing model once per shot, as twenty
    identical failures with a filename in them and no way to act - the user
    had to work out which tab to go to and which of forty entries it was. The
    same information belongs here, once, with the button attached.
    """
    out: list[dict] = []
    image_model = images.get(project.keyframes.model_id)
    if image_model is not None:
        state = image_status(image_model)
        out.append({
            "kind": "image", "id": image_model.id, "label": image_model.label,
            "short": registry.short_label(image_model.label),
            "for": "關鍵幀",
            "installed": state["installed"],
            "usable": state["usable"],
            "missing": state["missing"][:3],
            "bytes": sum(f.size for f in image_model.all_files),
            "downloadable": bool(getattr(image_model, "downloadable", True)),
        })
    for method in sorted(project.methods_used):
        route = project.route(method)
        model = registry.get(route.model_id) if route else None
        if model is None:
            continue
        state = models.model_status(model)
        out.append({
            "kind": "video", "id": model.id, "label": model.label,
            "short": registry.short_label(model.label),
            "for": shortdrama.METHODS[method].zh,
            "installed": state["installed"],
            "usable": state["installed"] or on_cloud(),
            "missing": (state.get("missing") or [])[:3],
            "bytes": sum(f.size for f in model.all_files),
            "downloadable": True,
            "runnable_here": model.runnable or bool(
                wfimport.load(config.WORKFLOWS_DIR, model.id)),
        })
    # One entry per model: a project with four methods on one model should not
    # offer the same download four times.
    seen, unique = set(), []
    for entry in out:
        if (entry["kind"], entry["id"]) in seen:
            continue
        seen.add((entry["kind"], entry["id"]))
        unique.append(entry)
    return unique



@app.get("/api/drama/{project_id}/run")
async def run_status(project_id: str) -> JSONResponse:
    """What a run would do, and what one in flight has done so far."""
    project = _drama_or_404(project_id)
    jobs = _drama_jobs(project)
    # Only this project's run. The runner holds one at a time, and showing
    # another project's summary under these shots would be a lie about what
    # was queued - it was the first thing this panel got wrong.
    current = RUNS.current
    mine = current is not None and current.project == project_id
    return JSONResponse({
        "run": current.public() if mine else {"active": False},
        "other_run": (current.public() if current is not None and not mine
                      else None),
        "keyframe_todo": [s.no for s in runner_mod.shots_needing(project, jobs, "keyframe")],
        "video_todo": [s.no for s in runner_mod.shots_needing(project, jobs, "video")],
        "video_blocked": runner_mod.blocked_reason(project, jobs, "video"),
        "max_per_run": runner_mod.MAX_PER_RUN,
        # What this episode needs on disk, with enough for the page to offer
        # the download itself instead of sending the user to another tab.
        "models": _drama_models(project),
    })


@app.post("/api/drama/{project_id}/run/stop")
async def run_stop(project_id: str) -> JSONResponse:
    _drama_or_404(project_id)
    return JSONResponse({"stopped": RUNS.stop(), "run": RUNS.public()})


@app.post("/api/drama/{project_id}/run")
async def run_episode(project_id: str, payload: dict = Body(default={})) -> JSONResponse:
    """Queue one pass over the whole episode.

    Deliberately two passes rather than one: keyframes, then the user picks,
    then videos. See runner.py for why nothing is accepted automatically.
    """
    project = _drama_or_404(project_id)
    payload = payload if isinstance(payload, dict) else {}
    stage = str(payload.get("stage") or "keyframe")
    if stage not in ("keyframe", "video"):
        raise HTTPException(400, f"不認識的階段：{stage}")
    if RUNS.current and RUNS.current.active:
        raise HTTPException(409, "已經有一輪在排了。等它排完，或按「停止」。")

    per_shot = max(1, min(int(payload.get("per_shot") or 2), 4))
    jobs = _drama_jobs(project)
    if reason := runner_mod.blocked_reason(project, jobs, stage):
        raise HTTPException(400, reason)
    # A missing model is one problem, not twenty. Reporting it per shot was
    # technically accurate and completely useless: the same sentence repeated,
    # with a filename in it, and nothing to press.
    want = "image" if stage == "keyframe" else "video"
    absent = [m for m in _drama_models(project)
              if m["kind"] == want and not m["usable"]]
    if absent:
        raise HTTPException(
            400,
            f"{absent[0].get('short') or absent[0]['label']} 還沒下載完，"
            f"所以現在生不出東西。下面那顆「下載」按鈕可以直接下載"
            f"（{absent[0]['bytes'] / 1e9:.1f}GB），下載完再按一次。")
    # Downloaded but with no graph this app can drive is a different problem
    # with a different fix, and it was surfacing once per shot as a sentence
    # that got cut off before the part explaining what to do.
    # A model that has no such mode can never work - not by downloading, not by
    # importing a graph - so it is checked before either of those.
    if want == "video":
        for method in sorted(project.methods_used):
            route = project.route(method)
            model = registry.get(route.model_id) if route else None
            if model is None or not model.methods or method in model.methods:
                continue
            can = "、".join(shortdrama.METHODS[m].zh for m in model.methods
                            if m in shortdrama.METHODS)
            raise HTTPException(
                400,
                f"「{shortdrama.METHODS[method].zh}」這條路線指到 "
                f"{model.label.split('—')[0].strip()}，但這個模型沒有這種模式"
                f"（它只能做：{can}）。到第 0 步把這條路線換成別的模型。")

    ungraphed = [m for m in _drama_models(project)
                 if m["kind"] == want and m["usable"]
                 and m.get("runnable_here") is False]
    if ungraphed:
        raise HTTPException(
            400,
            f"{ungraphed[0].get('short') or ungraphed[0]['label']} 的檔案下載好了，"
            "但這個 app 沒有可以跑它的工作流。下面那顆「去匯入官方工作流」"
            "會帶你到匯入的地方（模型也幫你選好）—— "
            "在 ComfyUI 用官方範本跑一次確認會動，Workflow → Export (API) "
            "存出 .json，匯進來之後這一頁就能用它生成。")
    todo = runner_mod.shots_needing(project, jobs, stage)
    if not todo:
        raise HTTPException(
            400, "每顆鏡頭都已經有採用的" + ("影片" if stage == "video" else "關鍵幀") + "了。")
    if len(todo) * per_shot > runner_mod.MAX_PER_RUN:
        raise HTTPException(
            400,
            f"{len(todo)} 顆鏡頭 × 一次 {per_shot} 個 = {len(todo) * per_shot} 個工作，"
            f"超過一輪的上限 {runner_mod.MAX_PER_RUN}。把「一次幾個」調低，"
            "或分批跑。")

    # Freeze the plan before submitting anything. A run lasts as long as
    # generating does, and editing shot 12 halfway through must not mean the
    # first half of the episode used one version of the project and the second
    # half another, with nothing recording it.
    tasks, refusals = _plan_run(project, jobs, stage, per_shot)
    if not tasks:
        raise HTTPException(
            400,
            "這一輪沒有可以排的工作。" + (refusals[0].reason if refusals else ""))

    run = RUNS.start(project.id, stage, per_shot, tasks)
    # Shots that cannot run are known now, not twenty minutes in.
    run.failures.extend(refusals)
    RUNS.save()
    # Kept in _background: the event loop holds tasks only weakly, so one that
    # nobody references can be collected halfway through an episode.
    task = asyncio.create_task(_drive_run(project.id, run))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return JSONResponse({"run": run.public()})


def _plan_run(project, jobs: dict, stage: str, per_shot: int
              ) -> tuple[list, list]:
    """Build every task's payload up front, and collect what cannot be built.

    Doing it here rather than at submission time means a shot that can never
    work - no motion written, a route this app has no graph for - is reported
    the moment the button is pressed, instead of after the shots before it have
    already taken twenty minutes of GPU.
    """
    tasks, refusals = [], []
    for shot in runner_mod.shots_needing(project, jobs, stage):
        try:
            payload = (_keyframe_payload(project, shot) if stage == "keyframe"
                       else _video_payload(project, jobs, shot))
        except HTTPException as exc:
            refusals.append(runner_mod.Failure(shot.no, str(exc.detail)))
            continue
        for _ in range(per_shot):
            tasks.append(runner_mod.Task(shot.id, shot.no, stage, dict(payload)))
    return tasks, refusals


async def _drive_run(project_id: str, run) -> None:
    """Submit the frozen plan, recording what fails instead of stopping.

    One shot failing is not a reason to abandon the other nineteen - and the
    reason it failed is usually the same for all of them, which is much easier
    to see from a list at the end than from one error and silence.

    Jobs go in a few at a time rather than all at once. There is one worker, so
    a full queue is not faster; it only means someone who wants to try a single
    shot waits behind the whole episode, and that "stop" arrives too late to
    stop anything.

    The project is read only to record job ids against shots. Everything the
    jobs are made from was decided in `_plan_run`, so an edit made while this
    is running lands on the next run, not on the second half of this one.
    """
    submitted: list[str] = []
    refused: set[str] = set()
    for task in run.tasks:
        if run.stopped:
            break
        # A shot that already failed does not get its remaining candidates
        # attempted: the reason is the same every time, and three copies of it
        # in the failure list tell the user nothing extra.
        if task.shot_id in refused:
            continue
        project = DRAMAS.get(project_id)
        if project is None:
            run.message = "專案不見了。"
            break
        await _wait_for_room(run, submitted)
        if run.stopped:
            break
        try:
            job_id = await (_queue_keyframe(task.payload) if task.stage == "keyframe"
                            else _queue_video(task.payload))
        except HTTPException as exc:
            run.failures.append(runner_mod.Failure(task.shot_no, str(exc.detail)))
            refused.add(task.shot_id)
            RUNS.save()
            continue
        except Exception as exc:                                  # noqa: BLE001
            run.failures.append(runner_mod.Failure(task.shot_no, str(exc)))
            refused.add(task.shot_id)
            RUNS.save()
            continue
        submitted.append(job_id)
        # Read again, here, after the waiting: every poll of the page goes
        # through `_drama_or_404`, which reloads the store and replaces every
        # project object. The one fetched before `_wait_for_room` - minutes ago
        # from the fourth job on - is no longer the one `DRAMAS.save()` writes,
        # and an id added to it was lost: the clip was in the gallery but not
        # on its shot. Nothing awaits between this line and the save.
        project = DRAMAS.get(project_id)
        shot = project.shot(task.shot_id) if project is not None else None
        if shot is not None:
            attempts = shot.jobs_for(task.stage)
            if job_id not in attempts:
                attempts.append(job_id)
            DRAMAS.save()
        run.queued += 1
        RUNS.save()
    run.finished = time.time()
    if not run.message:
        run.message = (f"這一輪送了 {run.queued} 個工作"
                       + (f"，其中 {len(run.failures)} 顆有問題" if run.failures else "")
                       + "。到每顆鏡頭挑一個採用。")
    RUNS.save()


async def _wait_for_room(run, submitted: list[str]) -> None:
    """Block until fewer than WINDOW of this run's jobs are still unfinished.

    Counts only jobs this run submitted. A job the user started by hand is
    their business, and stalling the episode because of it would be wrong -
    though it does share the same single worker, so it will be waited on
    anyway, just not counted against the window.
    """
    waited = 0.0
    while not run.stopped:
        pending = 0
        for job_id in submitted:
            record = lib.get(job_id)
            if record is not None and record.status in ("queued", "running"):
                pending += 1
        if pending < runner_mod.WINDOW:
            return
        if waited > runner_mod.SLOT_TIMEOUT_SECONDS:
            # A job that never finishes would otherwise leave this loop running
            # for as long as the app does. Stopping says so; carrying on would
            # mean quietly abandoning the window and flooding the queue.
            run.stopped = True
            run.message = ("等了很久前面的工作都沒有跑完，這一輪先停下來。"
                           "到素材庫看看是不是有工作卡住了。")
            RUNS.save()
            return
        await asyncio.sleep(runner_mod.POLL_SECONDS)
        waited += runner_mod.POLL_SECONDS


def _keyframe_payload(project, shot) -> dict:
    """Everything one keyframe job needs, resolved now rather than at submit.

    The style recipe is merged here too: a recipe swapped mid-run would
    otherwise apply to the back half of the episode only.
    """
    built = shortdrama.keyframe_prompt(project, shot)
    model = images.get(project.keyframes.model_id)
    if project.keyframes.style_id:
        merged = promptmerge.apply_recipe(
            built["prompt"], "", project.keyframes.style_id,
            model_id=project.keyframes.model_id,
            tag_style=model.tag_style if model else "danbooru")
        if merged is not None:
            built["prompt"], built["negative"] = merged.prompt, merged.negative
    payload = {
        "model": project.keyframes.model_id,
        "prompt": built["prompt"], "negative": built.get("negative") or "",
        "width": project.keyframes.width, "height": project.keyframes.height,
        "batch": 1, "seed": -1,
        "loras": [{"name": n, "strength": 1.0, "strength_clip": 1.0}
                  for n in built.get("loras") or []],
    }
    if shot.guide:
        payload.update(_anime_redraw(project, shot))
    return payload


def _anime_redraw(project, shot) -> dict:
    """The ControlNet half of redrawing a manga panel as an anime frame.

    The panel's line art (lettering already painted out, see anime.py) goes in
    as edges through the Union model's line-art mode. Strong and held for most
    of the steps, so the composition and the poses are the panel's; let go at
    the end so faces and hands are drawn by the checkpoint, not traced off a
    blurred scan. Numbers are this app's starting point, not a tuned optimum.

    The prompt is built here, not by keyframe_prompt: that one carries the
    shot's Chinese description, which an SDXL anime model reads as noise. What
    it gets instead is the count, each character's colour design, the framing,
    and what the tagger saw in the panel.
    """
    if not (config.STAGING_DIR / shot.guide).is_file():
        raise HTTPException(
            400, "這顆鏡頭的漫畫線稿不見了（暫存資料夾被清過）。回「漫畫 → 動畫」再讀一次這幾頁。")
    union = next((c for c in controlnets.CONTROLNETS if c.union and c.family == "sdxl"), None)
    if union is None or union.name not in installed_controlnets():
        raise HTTPException(
            400, "上色要用 ControlNet Union Promax（約 2.5GB），還沒下載。到「模型」分頁 → ControlNet 下載。")
    people = [c for c in (project.character(k) for k in shot.who) if c]
    size = shortdrama.SHOT_SIZES.get(shot.size, shortdrama.SHOT_SIZES["近景"])
    designs = []
    if size["people"]:
        designs.append(shortdrama.count_tag(people))
        designs += [p.trigger for p in people] + [p.costume for p in people]
    designs.append(size["tag"])
    return {
        "prompt": anime.prompt("", designs, [t.strip() for t in shot.extra.split(",")]),
        "size": CUSTOM_SIZE, "width": anime.WIDTH, "height": anime.HEIGHT,
        "negative": anime.NEGATIVE,
        "controlnet": union.name, "control_image": shot.guide,
        "controlnet_preprocess": "none",
        "controlnet_union_type": "canny/lineart/anime_lineart/mlsd",
        # 0.9 / 0.8 first; on the 3080 a busy action panel (rain, splashes,
        # a leaping figure) came out a smear - its every stray line obeyed.
        # 0.8 / 0.7 kept faces and poses and left the model room.
        "controlnet_strength": 0.8, "controlnet_start": 0.0, "controlnet_end": 0.7,
    }


async def _queue_keyframe(payload: dict) -> str:
    """Submit one frozen keyframe payload through the ordinary image path."""
    response = await image_generate(dict(payload))
    return json.loads(bytes(response.body))["id"]


# MiniMax H3 learnt from edited footage and cuts inside a clip by itself: on the
# 3080 a 3 s shot of a ninja leaping from a tree spent half its length on the
# bare trunk, and a first-and-last-frame clip jumped from the full figure to
# the close-up in one frame. A drama shot is one cut - the episode is where the
# editing happens - so its clips are asked for one take. With this sentence the
# ninja stayed in frame while the camera swung to the tree, and the jump became
# a fast push-in. Wan 2.2 never cut on the same shots and is not told.
ONE_TAKE = {
    "i2v": "一個鏡頭拍到底，不剪接、不換場景；角色、服裝和背景都維持第一幀的樣子。",
    "flf": "一個鏡頭拍到底，不剪接，畫面連續地從第一幀變到最後一幀。",
}


def _video_payload(project, jobs: dict, shot) -> dict:
    """Everything one video job needs, including which file it starts from.

    The source is pinned to the accepted keyframe *as it is now*. Accepting a
    different take while the run is going changes the next run, not this one.
    """
    method = shortdrama.METHODS.get(shot.method)
    route = project.route(shot.method)
    model = registry.get(route.model_id) if route else None
    end_name = ""
    if method is not None and method.needs_endframe:
        # Only a model that actually takes two pictures may run this. Sending
        # just the first frame would produce a perfectly good video that is not
        # the one asked for, and nothing downstream would notice.
        if model is None or (model.methods and "flf" not in model.methods):
            raise HTTPException(
                400,
                f"「首尾幀」這條路線指到 {(model.label if model else route.model_id if route else '?')}"
                "，它吃不了第二張圖 —— 首尾幀請用 Wan 2.2 I2V 14B（fp8、Q8、Q4）或 MiniMax H3。"
                "到第 0 步把這條路線改過去，或把這顆改成「圖生影片」。")
        end_id = shot.active_for("endframe")
        following = project.shots[project.shots.index(shot) + 1:] if shot in project.shots else []
        if shot.flow and following:
            # The action carries on into the next shot: end on its keyframe,
            # so the two clips meet on the same frame.
            end_id = following[0].active_for("keyframe")
            if not end_id:
                raise HTTPException(
                    400, f"這顆接到下一顆（第 {following[0].no} 顆），要先採用下一顆的關鍵幀。")
        end_rec = jobs.get(end_id) if end_id else None
        end_out = getattr(end_rec, "output", None) if end_rec else None
        if not end_out or not (config.OUTPUT_DIR / end_out).is_file():
            raise HTTPException(
                400,
                "「首尾幀」還缺最後一張圖 —— 這顆鏡頭要先採用一張<b>結束幀</b>。"
                "在這顆鏡頭的面板裡生一張或上傳一張，採用它之後再排影片。")
        end_name = end_out
    job_id = shot.active_for("keyframe")
    record = jobs.get(job_id) if job_id else None
    output = getattr(record, "output", None) if record else None
    path = (config.OUTPUT_DIR / output) if output else None
    if not path or not path.is_file():
        raise HTTPException(400, "找不到採用的關鍵幀檔案")
    motion = shortdrama.video_prompt(shot)["prompt"]
    if not motion:
        raise HTTPException(400, "還沒填「影片怎麼動」")
    if route is None:
        raise HTTPException(400, f"「{shot.method}」沒有設定路線")
    if model is not None and model.family == "minimax_h3":
        motion = motion.rstrip("。.!！ ") + "。" + ONE_TAKE["flf" if end_name else "i2v"]
    return {"source": output, "prompt": motion, "model": route.model_id,
            "seconds": shot.seconds, "end_source": end_name}


async def _queue_video(payload: dict) -> str:
    """Submit one frozen video payload through the ordinary video path."""
    path = config.OUTPUT_DIR / str(payload.get("source") or "")
    if not path.is_file():
        # The file was there when the run was planned. Someone has cleared the
        # library since, and saying so beats a failure from inside ffmpeg.
        raise HTTPException(400, "採用的關鍵幀檔案在這一輪開始之後不見了")

    class _Upload:
        """The shape /api/generate's UploadFile parameter is used through."""

        def __init__(self, where):
            self.path = where
            self.filename = where.name

        async def read(self) -> bytes:
            return self.path.read_bytes()

    end = str(payload.get("end_source") or "")
    end_path = (config.OUTPUT_DIR / end) if end else None
    if end and (end_path is None or not end_path.is_file()):
        raise HTTPException(400, "採用的結束幀在這一輪開始之後不見了")

    response = await generate(**{
        # Called as a plain function, an endpoint's `Form("")` defaults arrive
        # as FastAPI objects, not as "". `lightning.lower()` on one is what
        # made every video of an episode run fail; resolve them all, so a
        # parameter added to /api/generate later cannot do it again.
        **_form_defaults(generate),
        "image": _Upload(path),
        "end_image": _Upload(end_path) if end_path else None,
        "prompt": str(payload.get("prompt") or ""),
        "model": str(payload.get("model") or ""),
        "seconds": float(payload.get("seconds") or 0.0), "seed": -1})
    return json.loads(bytes(response.body))["id"]


def _form_defaults(endpoint) -> dict:
    """The plain default of every `Form(...)` parameter of an endpoint."""
    out = {}
    for name, param in pyinspect.signature(endpoint).parameters.items():
        default = param.default
        if isinstance(default, fastapi.params.Form):
            out[name] = default.default
    return out


@app.get("/api/drama/{project_id}/assemble")
async def assemble_status(project_id: str) -> JSONResponse:
    """Can this project be joined into one file yet, and with what."""
    project = _drama_or_404(project_id)
    jobs = _drama_jobs(project)
    ready, missing = _assemble_segments(project, jobs)
    ffmpeg = assemble.find_ffmpeg(config.REPO_DIR)
    ffprobe = assemble.find_ffprobe(ffmpeg)
    # Measuring is a subprocess per shot, so it happens off the event loop and
    # only when there is a plausible chance of joining.
    if ready and ffmpeg and not missing:
        await asyncio.to_thread(_measure, ready, ffmpeg, ffprobe)
    odd = assemble.off_ratio(ready, project.delivery.width, project.delivery.height)
    unknown = assemble.unmeasured(ready)
    can = bool(ready) and not missing and bool(ffmpeg) and not (
        odd and not project.delivery.fit)
    return JSONResponse({
        "ready": [s.public() for s in ready],
        "missing": missing,
        "can": can,
        "ffmpeg": ffmpeg,
        "ffmpeg_version": assemble.version(ffmpeg) if ffmpeg else "",
        "ffprobe": ffprobe,
        "ffprobe_version": assemble.version(ffprobe) if ffprobe else "",
        "how_to_get": "" if ffmpeg else assemble.HOW_TO_GET,
        "delivery": project.delivery.public(),
        # The shape question, and whether it has been answered.
        "off_ratio": odd,
        "unmeasured": unknown,
        "fit": project.delivery.fit,
        "fit_options": assemble.FITS,
        "needs_fit": bool(odd) and not project.delivery.fit,
    })


def _measure(segments: list, ffmpeg: str, ffprobe: str) -> None:
    """Fill in what each accepted file actually is. Blocking; run in a thread."""
    for segment in segments:
        if segment.media is None:
            try:
                segment.media = assemble.probe_cached(
                    segment.path, ffprobe=ffprobe, ffmpeg=ffmpeg)
            except assemble.AssembleError:
                segment.media = None


def _assemble_segments(project, jobs) -> tuple[list, list[int]]:
    """The accepted videos in shot order, and which shots have none.

    Order is the shot list's, not the library's: a shot regenerated later is
    still the same shot, and sorting by creation time would silently reorder
    the episode.
    """
    ready, missing = [], []
    for shot in project.shots:
        job_id = shot.active_for("video")
        record = jobs.get(job_id) if job_id else None
        output = getattr(record, "output", None) if record else None
        path = (config.OUTPUT_DIR / output) if output else None
        if path and path.is_file():
            ready.append(assemble.Segment(path, shot.seconds, shot.no,
                                          audio=_shot_audio(shot, jobs)))
        else:
            missing.append(shot.no)
    return ready, missing


def _shot_audio(shot, jobs) -> Path | None:
    """The sound file this shot accepted, if it is still on disk.

    None of the runnable models take sound as an *input* - H3 generates its own
    and Wan S2V, which does, has no graph here - so an uploaded take is the
    shot's soundtrack, and the only place it can be used is the join. It used
    to be stored and then never read, which meant attaching dialogue to every
    shot and getting a silent episode with nothing said about it.
    """
    job_id = shot.active_for("audio")
    record = jobs.get(job_id) if job_id else None
    output = getattr(record, "output", None) if record else None
    path = (config.OUTPUT_DIR / output) if output else None
    return path if path and path.is_file() else None


@app.post("/api/drama/{project_id}/assemble")
async def assemble_episode(project_id: str, payload: dict = Body(default={})) -> JSONResponse:
    """Join every accepted shot into one playable file."""
    project = _drama_or_404(project_id)
    payload = payload if isinstance(payload, dict) else {}
    jobs = _drama_jobs(project)
    ready, missing = _assemble_segments(project, jobs)
    if missing:
        raise HTTPException(
            400,
            f"還有 {len(missing)} 顆鏡頭沒有採用的影片"
            f"（第 {'、'.join(str(n) for n in missing[:8])} 顆"
            + ("…" if len(missing) > 8 else "") + "）。每一顆都要先採用一支。")
    if not ready:
        raise HTTPException(400, "這個專案還沒有鏡頭。")
    ffmpeg = assemble.find_ffmpeg(config.REPO_DIR)
    if not ffmpeg:
        raise HTTPException(400, assemble.HOW_TO_GET)
    ffprobe = assemble.find_ffprobe(ffmpeg)

    # A fit sent with the press is the user answering the question below, so it
    # is remembered rather than applied once and forgotten.
    if str(payload.get("fit") or "") in assemble.FITS:
        project.delivery.fit = str(payload["fit"])
        DRAMAS.save()

    await asyncio.to_thread(_measure, ready, ffmpeg, ffprobe)
    odd = assemble.off_ratio(ready, project.delivery.width, project.delivery.height)
    if odd and not project.delivery.fit:
        # Both answers lose something, so this is not a default to pick quietly:
        # one crops faces out of frame, the other adds bars. The user chooses
        # once and the choice is kept.
        raise HTTPException(
            400,
            f"有 {len(odd)} 顆鏡頭的比例跟交付尺寸不一樣"
            f"（第 {'、'.join(str(n) for n in odd[:6])} 顆）。"
            f"要「{assemble.FITS['cover']}」還是「{assemble.FITS['contain']}」？"
            "在下面選一個再按一次。")
    fit = project.delivery.fit or "contain"

    record = library.Record(
        id=uuid.uuid4().hex[:12],
        model_id=ASSEMBLY_MODEL_ID,
        prompt=f"{project.title or '短劇'} 完整成品".strip(),
        kind="video",
        status="running",
        source_name=project.title,
        width=project.delivery.width, height=project.delivery.height,
        fps=project.delivery.fps,
        created=time.time(),
        # Enough provenance to answer "where did this come from" a month later,
        # without needing the project to still exist in the same shape.
        settings={
            "origin": "assemble", "project": project.id,
            "project_title": project.title,
            "shots": len(ready),
            "shot_numbers": [s.shot_no for s in ready],
            "sources": [s.path.name for s in ready],
            "fit": fit,
            "ffmpeg": assemble.version(ffmpeg),
            "ffprobe": assemble.version(ffprobe),
            "measured": bool(ffprobe),
        },
    )
    lib.add(record)

    def progress(value: float, message: str) -> None:
        record._progress = value
        record.message = message

    try:
        result = await asyncio.to_thread(
            assemble.build, ready,
            config.OUTPUT_DIR / f"{record.id}.mp4",
            width=project.delivery.width, height=project.delivery.height,
            fps=project.delivery.fps, ffmpeg=ffmpeg, ffprobe=ffprobe,
            fit=fit,
            workdir=config.OUTPUT_DIR / ".assemble" / record.id,
            on_progress=progress)
    except assemble.AssembleError as exc:
        record.status = "error"
        record.message = str(exc)
        record.finished = time.time()
        _save_library()
        raise HTTPException(400, str(exc)) from exc
    except BaseException as exc:
        # Anything else - ffmpeg vanishing mid-run, a disk error, the request
        # being cancelled - used to leave this record at "running" with a bar
        # that never moved again, until the app was restarted.
        if isinstance(exc, Exception):
            traceback.print_exc()
        record.status = "error"
        record.message = (
            _disk_trouble(exc) if isinstance(exc, Exception) and _disk_trouble(exc) else
            f"接片時出了意外（{type(exc).__name__}: {exc}）。再按一次「接成一支影片」；"
            "一直發生的話，把這段文字貼給幫你維護的人。")
        record.finished = time.time()
        _save_library()
        if isinstance(exc, Exception):
            raise HTTPException(500, record.message) from exc
        raise

    record.status = "done"
    record.message = ""
    record._progress = 1.0
    record.outputs = [result["file"]]
    record.output = result["file"]
    record.length = int(result["seconds"] * project.delivery.fps)
    record.finished = time.time()
    record.settings = {**record.settings, **result}
    _save_library()
    return JSONResponse({"job": record.id, **result})


def _open_still(data: bytes, what: str = "圖片") -> tuple[Image.Image, bool, str]:
    """An uploaded picture, checked and made plain RGB: (image, had_alpha, mode).

    Shared by every path that turns a user's file into a still this app keeps -
    a shot's keyframe, a comic page - so they refuse the same things with the
    same words.
    """
    if not data:
        raise HTTPException(400, "圖片是空的")
    if len(data) > MAX_IMPORT_BYTES:
        raise HTTPException(
            400, f"檔案太大（{len(data)/1e6:.0f}MB）。上限是 "
                 f"{MAX_IMPORT_BYTES//1_000_000}MB —— {what}不需要這麼大。")
    try:
        probe = Image.open(io.BytesIO(data))
        probe.verify()
        opened = Image.open(io.BytesIO(data))
        pixels = opened.size[0] * opened.size[1]
        if pixels > MAX_IMPORT_PIXELS:
            raise HTTPException(
                400, f"這張圖 {opened.size[0]}×{opened.size[1]}，像素太多。"
                     f"上限約 {MAX_IMPORT_PIXELS//1_000_000} 百萬像素。")
        # EXIF orientation is a real trap: a phone photo can be stored
        # landscape with a "rotate me" tag, and PIL ignores it unless asked.
        # The video model would then animate a sideways picture.
        opened = ImageOps.exif_transpose(opened)
        had_alpha = opened.mode in ("RGBA", "LA", "P")
        mode_was = opened.mode
        if had_alpha:
            # Flattening onto black is a choice, not a no-op: `.convert("RGB")`
            # would do it silently and the user would wonder where the
            # transparent background went.
            flat = Image.new("RGB", opened.size, (0, 0, 0))
            alpha = opened.convert("RGBA").split()[-1]
            flat.paste(opened.convert("RGB"), mask=alpha)
            opened = flat
        else:
            # Covers CMYK JPEGs and greyscale, both of which reach here.
            opened = opened.convert("RGB")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "無法辨識這個圖片格式。JPG / PNG / WebP 都可以。")
    return opened, had_alpha, mode_was


def _library_still(opened: Image.Image, filename: str, settings: dict,
                   label: str = "（匯入的圖片）") -> library.Record:
    """File a still the user brought as a finished library record.

    A real record rather than a path stored somewhere: `shot_state` computes a
    shot's progress by joining its attempts against the library, and a second
    kind of attempt living elsewhere would need every one of those paths to
    learn about it.
    """
    width, height = opened.size
    record = library.Record(
        id=uuid.uuid4().hex[:12],
        model_id=UPLOAD_MODEL_ID,
        prompt=f"{label}{filename}".strip(),
        kind="image",
        status="done",
        source_name=filename or "upload",
        width=width, height=height,
        created=time.time(),
        finished=time.time(),
        # `kind` means media type, not how it was obtained - the gallery and the
        # job filters both branch on it - so the origin lives in settings.
        settings={"origin": "upload", "original_filename": filename,
                  "original_mode": opened.mode, **settings},
    )
    name = f"{record.id}.png"
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    # Re-encoded rather than stored as uploaded, which drops EXIF, GPS and XMP
    # along the way. A holiday photo should not carry its coordinates into a
    # folder the user will later share.
    clean = Image.new("RGB", opened.size)
    clean.putdata(list(opened.getdata()))
    clean.save(config.OUTPUT_DIR / name, "PNG")
    record.outputs = [name]
    record.output = name
    thumb = clean.copy()
    thumb.thumbnail((480, 480))
    record.thumb = f"{record.id}.jpg"
    lib.thumbs.mkdir(parents=True, exist_ok=True)
    thumb.convert("RGB").save(lib.thumbs / record.thumb, "JPEG", quality=84)
    lib.add(record)
    return record


@app.post("/api/drama/{project_id}/shot/{shot_id}/upload")
async def drama_upload(project_id: str, shot_id: str,
                       image: UploadFile,
                       stage: str = Form("keyframe")) -> JSONResponse:
    """Use a picture the user already has as this shot's keyframe.

    The gap this closes: the drama tab could only ever *generate* a keyframe,
    so "I already have the shot I want" had nowhere to go - which is image-to-
    video's most natural use.

    The upload becomes a real library record rather than a path stored on the
    shot. That keeps one source of truth: `shot_state` computes progress by
    joining attempts against the library, and a second kind of attempt that
    lived somewhere else would need every one of those paths to learn about it.
    """
    project = _drama_or_404(project_id)
    shot = _shot_or_404(project, shot_id)
    if stage not in ("keyframe", "endframe"):
        # Not "video": an uploaded clip has no frames this app produced and
        # nothing downstream can re-derive, and letting one in would make
        # "已採用影片" mean two different things. Audio has its own endpoint,
        # because it is not an image and must not be run through PIL.
        raise HTTPException(400, f"只能匯入關鍵幀或結束幀，不能匯入 {stage}")

    data = await image.read()
    opened, had_alpha, mode_was = _open_still(data, "關鍵幀")
    width, height = opened.size
    record = _library_still(opened, image.filename or "",
                            {"import_stage": stage, "original_mode": mode_was})

    attempts = shot.jobs_for(stage)
    if record.id not in attempts:
        attempts.append(record.id)
    # Accepted only when nothing was accepted yet. Choosing the file is a
    # deliberate act, so the first import needs no second confirmation - but
    # silently replacing a take the user already picked is the "progress that
    # fills itself in" failure this page was built to avoid.
    replaced = bool(shot.active_for(stage))
    if not replaced:
        shot.set_active(stage, record.id)
    DRAMAS.save()

    # The video model's output follows the ratio of the still it is handed, so a
    # picture that is not the delivery shape is worth saying so about now rather
    # than after twenty shots have been generated from it.
    delivery = project.delivery
    note = ""
    if width and height and delivery.ratio:
        ratio = width / height
        if abs(ratio - delivery.ratio) > shortdrama.VERTICAL_TOLERANCE:
            note = (f"這張圖是 {width}×{height}（比例 {ratio:.3f}），"
                    f"交付是 {delivery.ratio:.3f}。影片會照這張圖的比例出來，"
                    f"所以之後得再裁掉一部分。")
    if replaced:
        note = ("這顆鏡頭已經有採用的" + ("結束幀" if stage == "endframe" else "關鍵幀")
                + "了，所以這張先放著沒有取代它 —— 要換的話按它下面的「採用這個」。"
                + ("　" + note if note else ""))
    if had_alpha:
        note = ("原圖有透明背景，已經填成黑色（不然影片模型會拿到一塊沒定義的區域）。"
                + ("　" + note if note else ""))
    return JSONResponse({**_drama_payload(project), "imported": record.id,
                         "accepted": not replaced, "note": note})


AUDIO_SUFFIXES = (".wav", ".mp3", ".flac", ".m4a", ".ogg", ".opus")
MAX_AUDIO_BYTES = 60_000_000


@app.post("/api/drama/{project_id}/shot/{shot_id}/audio")
async def drama_audio(project_id: str, shot_id: str,
                      audio: UploadFile) -> JSONResponse:
    """Attach a sound file to a shot: it becomes that shot's soundtrack.

    Not a generation input. Nothing runnable here takes sound as an input -
    MiniMax H3 generates its own (`MiniMaxH3ImageToVideo` has no audio slot at
    all), and Wan S2V, which genuinely is audio-driven, is files-only with no
    graph in this app. So the one place an uploaded take can be used is the
    join, where it is laid over the shot's picture.

    Uploaded rather than generated: this app has no text-to-speech, and has
    never run one. See docs for the candidates.
    """
    project = _drama_or_404(project_id)
    shot = _shot_or_404(project, shot_id)
    name = audio.filename or "audio"
    if not name.lower().endswith(AUDIO_SUFFIXES):
        raise HTTPException(
            400, f"要是聲音檔（{'、'.join(AUDIO_SUFFIXES)}），你給的是 {name}")
    data = await audio.read()
    if not data:
        raise HTTPException(400, "這個檔案是空的")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(
            400, f"檔案太大（{len(data)/1e6:.0f}MB）。一句台詞不會這麼大。")

    record = library.Record(
        id=uuid.uuid4().hex[:12],
        model_id=UPLOAD_MODEL_ID,
        prompt=f"（匯入的音檔）{name}",
        kind="audio",
        status="done",
        source_name=name,
        created=time.time(), finished=time.time(),
        settings={"origin": "upload", "original_filename": name,
                  "import_stage": "audio"},
    )
    suffix = Path(name).suffix.lower()
    stored = f"{record.id}{suffix}"
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (config.OUTPUT_DIR / stored).write_bytes(data)
    record.outputs = [stored]
    record.output = stored
    lib.add(record)

    attempts = shot.jobs_for("audio")
    if record.id not in attempts:
        attempts.append(record.id)
    if not shot.active_for("audio"):
        shot.set_active("audio", record.id)
    DRAMAS.save()

    # What it will and will not do, said at the moment of upload. It used to
    # say "switch to S2V and it will drive the lips", which pointed at a route
    # this app has no graph for - and it did not mention the one thing the file
    # actually does.
    note = ("這個音檔會在「合成整集」的時候蓋到這顆鏡頭上"
            "（比畫面短就補靜音，長就切掉）。"
            "它不會進生成 —— 這裡能跑的模型都不吃音檔當輸入，"
            "MiniMax H3 的聲音是它自己生的。")
    return JSONResponse({**_drama_payload(project), "imported": record.id,
                         "note": note})


@app.post("/api/drama/{project_id}/shot/{shot_id}/attach")
async def drama_attach(project_id: str, shot_id: str,
                       payload: dict = Body(default={})) -> JSONResponse:
    """Record that a generation job belongs to this shot at this stage.

    The job is created by the ordinary image/video endpoints - this app has one
    generator and it stays that way - and then pointed at here. Recording the
    link rather than the result is deliberate: the shot keeps a list of attempts
    and their status is read back from the library, so a job that fails or is
    deleted later cannot leave the shot claiming to be finished.
    """
    project = _drama_or_404(project_id)
    shot = _shot_or_404(project, shot_id)
    payload = payload if isinstance(payload, dict) else {}
    stage = str(payload.get("stage") or "")
    job_id = str(payload.get("job") or "")
    if stage not in ("keyframe", "endframe", "video", "audio"):
        raise HTTPException(400, f"不認識的階段：{stage}")
    if job_id not in lib.records:
        raise HTTPException(404, "找不到這個生成工作")
    attempts = shot.jobs_for(stage)
    if job_id not in attempts:
        attempts.append(job_id)
    DRAMAS.save()
    return JSONResponse(_drama_payload(project))


@app.post("/api/drama/{project_id}/shot/{shot_id}/accept")
async def drama_accept(project_id: str, shot_id: str,
                       payload: dict = Body(default={})) -> JSONResponse:
    """Mark one attempt as the take that counts. Only this makes a shot done.

    Nothing is accepted automatically. The last job to finish is not the one the
    user picked, and a progress bar that fills itself in is a progress bar that
    lies.
    """
    project = _drama_or_404(project_id)
    shot = _shot_or_404(project, shot_id)
    payload = payload if isinstance(payload, dict) else {}
    stage = str(payload.get("stage") or "")
    job_id = str(payload.get("job") or "")
    if stage not in ("keyframe", "endframe", "video", "audio"):
        raise HTTPException(400, f"不認識的階段：{stage}")
    if job_id and job_id not in shot.jobs_for(stage):
        raise HTTPException(400, "這個工作不屬於這顆鏡頭的這個階段")
    if job_id:
        record = lib.records.get(job_id)
        if record is None or record.status != "done":
            raise HTTPException(400, "只有已經跑完的工作可以採用")
    shot.set_active(stage, job_id)     # "" clears the acceptance
    DRAMAS.save()
    return JSONResponse(_drama_payload(project))


def _count(payload, most: int) -> int:
    try:
        return max(1, min(int(payload.get("count") or 1), most))
    except (TypeError, ValueError):
        return 1


async def _queue_for_shot(project_id: str, shot_id: str, stage: str,
                          planned: dict, count: int) -> JSONResponse:
    """Queue `count` copies of one frozen payload and attach them to the shot."""
    submit = _queue_keyframe if stage == "keyframe" else _queue_video
    queued: list[str] = []
    try:
        for _ in range(count):
            queued.append(await submit(dict(planned)))
    finally:
        # Whatever got queued is attached, even when a later copy failed: a
        # job running with no shot to show it under is a job the user loses.
        project = _drama_or_404(project_id)
        shot = _shot_or_404(project, shot_id)
        attempts = shot.jobs_for(stage)
        for job_id in queued:
            if job_id not in attempts:
                attempts.append(job_id)
        DRAMAS.save()
    return JSONResponse({"queued": queued, **_drama_payload(project)})


@app.post("/api/drama/{project_id}/shot/{shot_id}/keyframe")
async def drama_shot_keyframe(project_id: str, shot_id: str,
                              payload: dict = Body(default={})) -> JSONResponse:
    """Queue this one shot's keyframe exactly the way an episode run would.

    The page used to build the request itself and left out what the run adds:
    the shape, the style recipe, and for an anime shot the panel's line art -
    so the one shot made by hand came out unlike the rest of the episode.
    """
    project = _drama_or_404(project_id)
    shot = _shot_or_404(project, shot_id)
    payload = payload if isinstance(payload, dict) else {}
    return await _queue_for_shot(project_id, shot_id, "keyframe",
                                 _keyframe_payload(project, shot), _count(payload, 8))


@app.post("/api/drama/{project_id}/shot/{shot_id}/video")
async def drama_shot_video(project_id: str, shot_id: str,
                           payload: dict = Body(default={})) -> JSONResponse:
    """Queue this one shot's video the way an episode run would.

    The page made single-shot videos itself, straight through /api/generate
    with one picture - so a 首尾幀 shot could not be made one at a time at
    all, and the page said this app had no such workflow. It does now (Wan 2.2
    14B and MiniMax H3), and the run already knows which end frame to send.
    """
    project = _drama_or_404(project_id)
    shot = _shot_or_404(project, shot_id)
    payload = payload if isinstance(payload, dict) else {}
    planned = _video_payload(project, _drama_jobs(project), shot)
    return await _queue_for_shot(project_id, shot_id, "video", planned, _count(payload, 4))


@app.post("/api/drama/{project_id}/accept-first")
async def drama_accept_first(project_id: str, payload: dict = Body(default={})) -> JSONResponse:
    """Accept, for every shot that has none yet, its first finished take.

    Still the user's act - a button they press, which says what it will do -
    for an episode of forty redrawn panels where going through each one is
    the job they asked the app to spare them. Shots already accepted are left
    as they are.
    """
    project = _drama_or_404(project_id)
    payload = payload if isinstance(payload, dict) else {}
    stage = str(payload.get("stage") or "keyframe")
    if stage not in ("keyframe", "video"):
        raise HTTPException(400, f"不認識的階段：{stage}")
    accepted = 0
    for shot in project.shots:
        if shot.active_for(stage):
            continue
        for job_id in shot.jobs_for(stage):
            record = lib.records.get(job_id)
            if record is not None and record.status == "done" and record.output:
                shot.set_active(stage, job_id)
                accepted += 1
                break
    DRAMAS.save()
    return JSONResponse({"accepted": accepted, **_drama_payload(project)})


# -- experiments: fixed-seed sweeps ------------------------------------------

# -- 漫畫轉分鏡 -------------------------------------------------------------------
# Pages in, a 短劇 project out: one shot per panel, the panel as its keyframe,
# the rest read off the page by a local vision-language model. See mangaread.py.
#
# A read is held in memory only. It is minutes of work that produces a project,
# and the project is what persists; a restart mid-read loses the read, says so
# the next time the page asks, and leaves nothing half-made behind, because
# nothing is saved until every page has been read and checked.

MANGA_READS: dict[str, dict] = {}
_MANGA_KEEP = 8


def _manga_public(state: dict) -> dict:
    return {k: v for k, v in state.items() if not k.startswith("_")}


def _natural(name: str) -> list:
    """`page2` before `page10`: the order files are picked in is not reliable."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


@app.get("/api/manga")
async def manga_status() -> JSONResponse:
    here = set(mangaread.installed(config.MODELS_DIR))
    reads = sorted(MANGA_READS.values(), key=lambda r: r["started"], reverse=True)
    return JSONResponse({
        "readers": [r.public(r.id in here) for r in mangaread.READERS],
        "default": mangaread.DEFAULT_READER,
        "tagger": bool(tags.installed(config.MODELS_DIR)),
        "onnx": _has_onnx(),
        "max_pages": mangaread.MAX_PAGES,
        "reads": [_manga_public(r) for r in reads[:_MANGA_KEEP]],
        "anime": {
            "missing": _anime_models()[2],
            "detector": anime.detector_installed(config.MODELS_DIR),
            "detector_size": anime.DETECTOR.size,
        },
    })


@app.post("/api/anime/detector/download")
async def download_anime_detector() -> JSONResponse:
    """The optional balloon-and-lettering detector for 漫畫 → 動畫."""
    return JSONResponse(_queue_single("detector:comic-text", "漫畫對話框偵測",
                                      anime.DETECTOR))


@app.post("/api/manga/reader/{reader_id}/download")
async def download_reader(reader_id: str) -> JSONResponse:
    reader = mangaread.get(reader_id)
    if reader is None:
        raise HTTPException(404, f"不認識的模型：{reader_id}")
    return JSONResponse(_queue_single(f"reader:{reader.id}", f"讀漫畫 · {reader.label}",
                                      reader.file))


@app.get("/api/manga/read/{read_id}")
async def manga_read_status(read_id: str) -> JSONResponse:
    state = MANGA_READS.get(read_id)
    if state is None:
        raise HTTPException(404, "找不到這次讀取 —— app 重開過的話，讀到一半的會不見，要重新開始。")
    return JSONResponse(_manga_public(state))


@app.post("/api/manga/read/{read_id}/stop")
async def manga_read_stop(read_id: str) -> JSONResponse:
    state = MANGA_READS.get(read_id)
    if state is None:
        raise HTTPException(404, "找不到這次讀取")
    if state["status"] == "running":
        state["_stop"] = True
        state["message"] = "讀完這一頁就停…"
    return JSONResponse(_manga_public(state))


@app.post("/api/manga/read")
async def manga_read(pages: list[UploadFile] = File(...), reading: str = Form("rtl"),
                     title: str = Form(""), reader: str = Form(""),
                     style: str = Form("panels")) -> JSONResponse:
    """Start reading comic pages into a new 短劇 project.

    `style` "panels" makes each panel move as drawn; "anime" redraws every
    panel as a colour widescreen anime frame with the lettering taken out, and
    joins panels of one movement with first-and-last-frame clips.
    """
    if not isinstance(style, str):      # called as a plain function: Form default
        style = "panels"
    if style not in ("panels", "anime"):
        raise HTTPException(400, f"不認識的做法：{style}")
    if style == "anime":
        _anime_ready()
    if reading not in ("rtl", "ltr"):
        raise HTTPException(400, "閱讀方向只能是 rtl（日漫，右到左）或 ltr（左到右）")
    chosen = mangaread.get(reader or mangaread.DEFAULT_READER)
    if chosen is None:
        raise HTTPException(400, f"不認識的模型：{reader}")
    if chosen.id not in mangaread.installed(config.MODELS_DIR):
        raise HTTPException(
            400, f"還沒下載讀漫畫用的模型「{chosen.label}」"
                 f"（{chosen.file.size / 1e9:.1f}GB）。按這張卡片上的下載鈕。")
    # The age check is not optional, so neither is the model that does it.
    if not tags.installed(config.MODELS_DIR):
        raise HTTPException(
            400, "讀漫畫之前要先用「看圖分析模型」檢查每一格有沒有未成年角色 —— "
                 "到「模型」分頁下載它（約 380MB），再回來按一次。")
    if not _has_onnx():
        raise HTTPException(400, "缺少 onnxruntime 套件。關掉 app，跑一次 update.bat 就會裝好。")
    if any(r["status"] == "running" for r in MANGA_READS.values()):
        raise HTTPException(409, "已經有一份漫畫在讀了。等它讀完，或先按「停止」。")
    if not pages:
        raise HTTPException(400, "沒有收到任何圖片")
    if len(pages) > mangaread.MAX_PAGES:
        raise HTTPException(400, f"一次最多 {mangaread.MAX_PAGES} 頁，你選了 {len(pages)} 頁。"
                                 "分幾次讀，每次會各建一個專案。")

    opened: list[tuple[str, Image.Image]] = []
    for upload in sorted(pages, key=lambda u: _natural(u.filename or "")):
        picture, _alpha, _mode = _open_still(await upload.read(), "漫畫頁")
        opened.append((upload.filename or f"page{len(opened) + 1}", picture))

    read_id = uuid.uuid4().hex[:10]
    state = {
        "id": read_id, "status": "running", "page": 0, "pages": len(opened),
        "panels": 0, "message": "準備中…", "problems": [], "blocked": [],
        "project_id": "", "reading": reading, "reader": chosen.id, "style": style,
        "title": title.strip() or Path(opened[0][0]).stem,
        "started": time.time(), "finished": 0.0,
    }
    MANGA_READS[read_id] = state
    for old in sorted(MANGA_READS.values(), key=lambda r: r["started"])[:-_MANGA_KEEP]:
        if old["status"] != "running":
            MANGA_READS.pop(old["id"], None)
    task = asyncio.create_task(_manga_run(state, opened, chosen))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return JSONResponse(_manga_public(state))


_MOTION_LOCK = asyncio.Lock()   # one picture at a time through the reading model


def _reader_or_400() -> mangaread.Reader:
    """The installed reading model, after the checks every one-picture read needs."""
    installed = mangaread.installed(config.MODELS_DIR)
    reader = next((r for r in mangaread.READERS if r.id in installed), None)
    if reader is None:
        first = mangaread.READERS[0]
        raise HTTPException(
            400, f"要先下載看圖寫字的模型「{first.label}」（{first.file.size / 1e9:.1f}GB）："
                 "到「短劇」分頁的「漫畫 → 動畫」卡片按下載。")
    if not tags.installed(config.MODELS_DIR):
        raise HTTPException(
            400, "要先用「看圖分析模型」檢查這張圖有沒有未成年角色 —— "
                 "到「模型」分頁下載它（約 380MB），再按一次。")
    if not _has_onnx():
        raise HTTPException(400, "缺少 onnxruntime 套件。關掉 app，跑一次 update.bat 就會裝好。")
    if _MOTION_LOCK.locked() or any(r["status"] == "running" for r in MANGA_READS.values()):
        raise HTTPException(409, "看圖模型正在忙（另一張圖或一份漫畫），等它好了再按。")
    return reader


async def _wd_blocked(picture: Image.Image) -> list[str]:
    """What the age check finds, read by a WD tagger.

    Always a WD tagger (tags.installed puts them first, and counts PixAI only
    beside one), whatever the page chose to describe the picture with: the
    check's tags are in the WD vocabulary.
    """
    loop = asyncio.get_running_loop()
    tagger = tags.installed(config.MODELS_DIR)[0]
    guess = await loop.run_in_executor(
        None, tags.describe, picture, tags.folder(config.MODELS_DIR, tagger), tags.DEFAULT_GENERAL)
    return reverse.blocked(guess)


async def _age_gate(picture: Image.Image, text: str = "") -> None:
    """The tagger looks first: a picture or a hint with a minor in it stops here."""
    if hit := sorted(set(await _wd_blocked(picture) + reverse.blocked_text(text))):
        raise HTTPException(400, f"看圖分析模型認出 {'、'.join(hit)}。這個 app 不做未成年人物的內容。")


async def _ask_reader(reader: mangaread.Reader, picture: Image.Image, text: str, *,
                      max_length: int, prefix: str) -> str:
    """Show one picture to the reading model in this computer's ComfyUI; its answer.

    Always the local ComfyUI, like the comic reader: the picture may be adult
    and does not leave the machine, whatever the page header says about the
    cloud. The model is unloaded afterwards - the next thing is an image or a
    video model, and a 7GB reader left on the card is in its way.
    """
    local = client
    async with _MOTION_LOCK:
        try:
            await local.wait_until_ready(timeout=30)
        except ComfyError:
            raise HTTPException(503, "要用這台電腦的 ComfyUI，但它沒有在跑。用「更新並啟動」把它開起來再試。")
        shrunk = picture.copy()
        shrunk.thumbnail((mangaread.MAX_SIDE, mangaread.MAX_SIDE))
        png = io.BytesIO()
        shrunk.save(png, "PNG")
        try:
            uploaded = await local.upload_image(png.getvalue(), f"{prefix}-{uuid.uuid4().hex[:8]}.png")
            graph = mangaread.graph(reader.file.name, uploaded, text, seed=random.randint(1, 2**31 - 1),
                                    max_length=max_length)
            if problems := await local.validate(graph):
                raise HTTPException(500, "ComfyUI 不接受看圖寫字的工作流：" + "；".join(problems[:3]))
            queued: list[str] = []
            await local.run(graph, on_queued=queued.append)
            answers = await local.texts(queued[0]) if queued else []
        except ComfyError as exc:
            raise HTTPException(502, str(exc))
        finally:
            try:
                await local.free()
            except Exception:  # noqa: BLE001
                pass
    return answers[-1] if answers else ""


@app.post("/api/motion/suggest")
async def motion_suggest(image: UploadFile = File(...), hint: str = Form("")) -> JSONResponse:
    """The local reading model looks at one picture and drafts its motion.

    The tagger's age check runs first, and what the model wrote is checked
    again, the same two lines the comic reader holds.
    """
    hint = hint if isinstance(hint, str) else ""
    reader = _reader_or_400()
    picture, _alpha, _mode = _open_still(await image.read(), "圖片")
    await _age_gate(picture)
    answer = await _ask_reader(reader, picture, mangaread.motion_prompt(hint),
                               max_length=512, prefix="motion")
    motion = mangaread.parse_motion(answer)
    if not motion:
        raise HTTPException(502, "模型沒有寫出東西。再按一次試試。")
    if reasons := mangaread.blocked_words(motion):
        raise HTTPException(400, f"模型寫的描述裡有未成年相關的字（{'、'.join(reasons)}），不採用。")
    return JSONResponse({"motion": motion, "reader": reader.label})


@app.post("/api/reverse/natural")
async def reverse_natural(image: UploadFile = File(...), hints: str = Form("")) -> JSONResponse:
    """反推 written as sentences, for the image models that learned from captions.

    `hints` is the tag list the page is showing (the user may have trimmed
    it); the model is told to trust the picture over it. The same two age
    lines as AI 幫我寫動作: the tagger looks first - at the picture and at the
    hints - and what the model wrote is scanned again.
    """
    hints = hints if isinstance(hints, str) else ""
    hints = ", ".join(h.strip()[:60] for h in hints.replace("\n", ",").split(",")
                      if h.strip())[:2000]
    reader = _reader_or_400()
    picture, _alpha, _mode = _open_still(await image.read(), "圖片")
    await _age_gate(picture, hints)
    answer = await _ask_reader(reader, picture, reverse.natural_prompt(hints),
                               max_length=reverse.NATURAL_MAX_TOKENS, prefix="natural")
    text = reverse.natural_from(answer)
    if not text:
        raise HTTPException(502, "模型沒有寫出描述。再按一次試試。")
    if reasons := mangaread.blocked_words(text):
        raise HTTPException(400, f"模型寫的描述裡有未成年相關的字（{'、'.join(reasons)}），不採用。")
    return JSONResponse({"prompt": text, "reader": reader.label})


# Which installed models an anime project uses. The checkpoints in order of
# preference: NoobAI-XL and Illustrious are anime models trained on danbooru
# tags, which is what the colour designs and the tagger speak.
ANIME_CHECKPOINTS = ("noobai", "illustrious")
# Video: one model for the panels that cut and the ones that flow on, so the
# two kinds of clip look alike - every one of these takes a last frame.
# MiniMax H3 first: #1 open-weights model on Artificial Analysis's image-to-
# video arena (checked 2026-12-18), and on the 3080 it drew the test page's
# samurai as a moving anime shot - a push-in to his face as he turns - where
# Wan 2.2 turned him on the spot. It costs time: 1344x768, 3 s, 6 steps was
# 593 s cold against Wan fp8's ~320 s at 832x480. Then Wan, fp8 first: on the
# 3080 it was faster than Q4 (handoff, 2026-12).
ANIME_VIDEO = ("minimax-h3", "wan22-14b-fp8", "wan22-14b-q8", "wan22-14b-q4")


def _anime_models() -> tuple[str, str, list[str]]:
    """(checkpoint id, video model id, what is missing in the user's words)."""
    missing: list[str] = []
    installed = installed_checkpoints()
    checkpoint = next((m for m in ANIME_CHECKPOINTS
                       if (found := images.resolve(m, installed)) is not None
                       and found.file.name in installed), "")
    if not checkpoint:
        missing.append("動漫底模 NoobAI-XL 或 Illustrious（「模型」分頁 → 圖片模型）")
    union = next((c for c in controlnets.CONTROLNETS if c.union and c.family == "sdxl"), None)
    if union is None or union.name not in installed_controlnets():
        missing.append("ControlNet Union Promax（約 2.5GB，「模型」分頁 → ControlNet）")
    video = next((m for m in ANIME_VIDEO
                  if (model := registry.get(m)) is not None
                  and models.model_status(model)["installed"]), "")
    if not video:
        missing.append("影片模型 MiniMax H3（建議）或 Wan 2.2 I2V 14B（fp8、Q8、Q4 任一個），"
                       "「模型」分頁 → 影片模型")
    return checkpoint, video, missing


def _anime_ready() -> None:
    if not anime.available():
        raise HTTPException(400, "缺少 scipy 套件。關掉 app，跑一次 update.bat 就會裝好。")
    _, _, missing = _anime_models()
    if missing:
        raise HTTPException(400, "做成動畫要先下載：" + "；".join(missing) + "。")


def _anime_guide(state: dict, index: int, crop: Image.Image) -> tuple[str, int, int]:
    """Save one panel's line-art guide.

    (staged file name, balloons removed, lettering with no balloon removed).
    With the detector downloaded it finds both; without it, balloons only.
    """
    marks = None
    if anime.detector_installed(config.MODELS_DIR):
        try:
            marks = anime.detect(crop, anime.detector_file(config.MODELS_DIR))
        except Exception as exc:  # noqa: BLE001 - a broken download must not stop the read
            state.setdefault("problems", []).append(
                f"對話框偵測模型跑不起來（{type(exc).__name__}），第 {index} 格改用內建的找法。")
    picture, lettering = anime.guide(crop, marks=marks)
    name = f"anime-{state['id']}-{index:03d}.png"
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    picture.save(config.STAGING_DIR / name, "PNG")
    return name, lettering.found, lettering.free


async def _manga_ask(local: ComfyClient, reader, page_png: bytes, name: str,
                     text: str, panels: int) -> mangaread.PageRead:
    """One page through the model, with one retry if the answer is not JSON."""
    uploaded = await local.upload_image(page_png, name)
    last: Exception | None = None
    for seed in (7, 8):
        graph = mangaread.graph(reader.file.name, uploaded, text, seed=seed)
        problems = await local.validate(graph)
        if problems:
            raise ComfyError("ComfyUI 不接受讀漫畫的工作流：" + "；".join(problems[:3]))
        queued: list[str] = []
        await local.run(graph, on_queued=queued.append)
        answers = await local.texts(queued[0]) if queued else []
        try:
            return mangaread.parse(answers[-1] if answers else "", panels)
        except mangaread.Unreadable as exc:
            last = exc
    raise ComfyError(f"模型的回答讀不懂（試了兩次）：{last}")


async def _manga_run(state: dict, pages: list[tuple[str, Image.Image]], reader) -> None:
    loop = asyncio.get_running_loop()
    local = client       # always this computer's ComfyUI: adult pages stay local
    tagger = tags.installed(config.MODELS_DIR)[0]
    panels: list[mangaread.Panel] = []
    crops: list[Image.Image] = []
    reads: list[mangaread.PageRead] = []
    layouts: list[list[pagelayout.Box]] = []
    scenes: list[str] = []      # per panel: the tagger's pose / framing / place tags
    to_anime = state.get("style") == "anime"
    # The final status is applied only after the model has been unloaded, so
    # "done" never shows while the card is still full.
    outcome: dict = {}
    asked = False

    def stop(reasons: list[str]) -> None:
        outcome.update(status="blocked", blocked=reasons,
                       message="這份漫畫看起來有未成年人物，整份停止，什麼都沒有存。"
                               "這個 app 不做這類內容。")

    def stopped() -> None:
        outcome.update(status="stopped", message="已停止，什麼都沒有存。")

    try:
        # 1. Panels, and the age check on every one of them - all pages first,
        #    so a stop costs seconds, not the model's minutes.
        for number, (name, page) in enumerate(pages, 1):
            state.update(page=number, message=f"第 {number}/{len(pages)} 頁：找格子、檢查角色年齡…")
            found = await loop.run_in_executor(None, pagelayout.detect, page, 900,
                                               state["reading"])
            boxes = found.boxes or [pagelayout.Box(0.0, 0.0, 1.0, 1.0)]
            if not found.boxes:
                state["problems"].append(f"第 {number} 頁看不出格子，整頁當成一格。")
            layouts.append(boxes)
            for box in boxes:
                crop = mangaread.crop(page, box)
                guess = await loop.run_in_executor(
                    None, tags.describe, crop, tags.folder(config.MODELS_DIR, tagger),
                    tags.DEFAULT_GENERAL)
                if hit := reverse.blocked(guess):
                    stop([f"第 {number} 頁：看圖分析模型認出 {'、'.join(hit)}"])
                    return
                crops.append(crop)
                scenes.append(", ".join(anime.keep_tags(guess.parts()["scene"])))
            if state.get("_stop"):
                stopped()
                return

        # 2. The model reads each page.
        state["message"] = "等 ComfyUI…"
        try:
            await local.wait_until_ready(timeout=60)
        except ComfyError:
            raise ComfyError("讀漫畫要用這台電腦的 ComfyUI，但它沒有在跑。"
                             "用「更新並啟動」或「直接啟動」把它開起來再試一次。")
        context = mangaread.Context()
        for number, (name, page) in enumerate(pages, 1):
            boxes = layouts[number - 1]
            state.update(page=number,
                         message=f"第 {number}/{len(pages)} 頁：模型讀圖中"
                                 f"（{len(boxes)} 格）…" + ("第一頁要先載入模型，約一分鐘。"
                                                            if number == 1 else ""))
            png = io.BytesIO()
            mangaread.mark(page, boxes).save(png, "PNG")
            text = mangaread.prompt(len(boxes), state["reading"], context, anime=to_anime)
            asked = True
            read = await _manga_ask(local, reader, png.getvalue(),
                                    f"manga-{state['id']}-{number}.png", text, len(boxes))
            if reasons := mangaread.blocked(read):
                stop([f"第 {number} 頁：{r}" for r in reasons])
                return
            state["problems"] += [f"第 {number} 頁：{p}" for p in read.problems]
            reads.append(read)
            if read.page:
                context.story.append(read.page)
            for c in read.characters:
                if all(c["name"] != k["name"] for k in context.characters):
                    context.characters.append(c)
            if state.get("_stop"):
                stopped()
                return

        # 3. Everything passed: now, and only now, keep anything.
        state["message"] = "建立短劇專案…"
        index = 0
        balloons = 0
        free_text = 0
        for number, read in enumerate(reads, 1):
            for panel in read.panels:
                crop = crops[index]
                index += 1
                aspect = crop.width / max(1, crop.height)
                if to_anime:
                    state["message"] = f"把第 {index} 格變成動畫線稿（拿掉對話框）…"
                    guide, found, free = await loop.run_in_executor(
                        None, _anime_guide, state, index, crop)
                    balloons += found
                    free_text += free
                    panels.append(mangaread.Panel(page=number, read=panel, aspect=aspect,
                                                  guide=guide, tags=scenes[index - 1]))
                    continue
                record = _library_still(
                    crop, f"{state['title']} p{number}-{panel.n}",
                    {"import_stage": "keyframe", "manga_read": state["id"]},
                    label="（漫畫格）")
                panels.append(mangaread.Panel(page=number, read=panel, keyframe=record.id,
                                              aspect=aspect))
        cast, keys = mangaread.build_cast(reads)
        DRAMAS.load()
        project = DRAMAS.create(state["title"])
        project.cast = cast
        project.shots = [mangaread.to_shot(p, keys) for p in panels]
        if to_anime:
            checkpoint, video, _ = _anime_models()
            project.delivery = shortdrama.DeliverySpec(width=1920, height=1080, fps=24,
                                                       fit="contain")
            project.keyframes = shortdrama.KeyframeProfile(
                model_id=checkpoint or "noobai", width=anime.WIDTH, height=anime.HEIGHT)
            for method in ("i2v", "flf"):
                project.routes[method] = shortdrama.Route(video or "wan22-14b-q4")
            flows = mangaread.settle_flows(project.shots)
            project.note = (
                f"由「漫畫 → 動畫」從 {len(pages)} 頁漫畫建立（{reader.label}）。"
                f"拿掉了 {balloons} 個對話框"
                + (f"、{free_text} 處沒有框的字（狀聲字）" if free_text else "")
                + f"；{flows} 顆鏡頭的動作接到下一顆（用首尾幀）。"
                + ("" if anime.detector_installed(config.MODELS_DIR) else
                   "沒有框的字（多數狀聲字）沒有拿掉：在「漫畫 → 動畫」卡片下載偵測模型（168MB）就會一起拿掉。")
                + "下一步：按「生成全部關鍵幀」把每一格重畫成彩色動畫畫面，挑好再做影片。")
        else:
            project.delivery = mangaread.delivery_for(panels)
            if project.delivery.width > project.delivery.height:
                # The keyframes are the panels, but a keyframe regenerated later
                # should still come out the delivery's shape, not the 9:16 default.
                project.keyframes = shortdrama.KeyframeProfile(width=1360, height=768)
            project.note = (f"由「漫畫轉分鏡」從 {len(pages)} 頁漫畫建立（{reader.label}）。"
                            "每一格已經當成那顆鏡頭的關鍵幀；動作、台詞是模型讀的，請檢查過再排影片。")
        shortdrama.normalise(project)
        DRAMAS.save()
        lib.save()
        outcome.update(status="done", project_id=project.id, panels=len(panels),
                       message=f"讀完了：{len(pages)} 頁、{len(panels)} 顆鏡頭。")
    except ComfyError as exc:
        outcome.update(status="error", message=str(exc))
    except Exception as exc:  # noqa: BLE001 - a failed read must not take the app down
        traceback.print_exc()
        outcome.update(status="error", message=comfy_client.explain(exc, config.COMFY_URL))
    finally:
        # Hand the card back: the next thing is almost always a video model,
        # and a 7GB language model still sitting in memory is in its way.
        if asked:
            state["message"] = "把讀圖模型從顯卡卸下來…"
            try:
                await local.free()
            except Exception:  # noqa: BLE001
                pass
        state.update(outcome or {"status": "error", "message": "讀取中斷了。"},
                     finished=time.time())


EXPERIMENTS = exp_mod.ExperimentStore(config.OUTPUT_DIR / ".experiments.jsonl")
EXPERIMENTS.load()


def _provenance(payload: dict) -> dict:
    """Hash what actually produced the pictures, by content not by filename."""
    ckpt_dir = config.MODELS_DIR / "checkpoints"
    lora_dir = config.MODELS_DIR / "loras"
    wanted_models = set(payload.get("axes", {}).get("model", []) or [])
    base_model = str(payload.get("base", {}).get("model", ""))
    if base_model:
        wanted_models.add(base_model)
    checkpoints = {}
    for model_id in wanted_models:
        model = images.resolve(model_id, installed_checkpoints())
        if model is not None:
            path = ckpt_dir / model.file.name
            if path.is_file():
                checkpoints[model.file.name] = path
    loras = {}
    for entry in payload.get("base", {}).get("loras", []) or []:
        name = str(entry.get("name", ""))
        path = lora_dir / name
        if name and path.is_file():
            loras[name] = path
    return exp_mod.provenance(
        checkpoints=checkpoints, loras=loras,
        comfy_commit=updates.head_commit(config.COMFY_DIR),
        extra={"app_commit": updates.head_commit(config.REPO_DIR)})


@app.get("/api/experiments")
async def list_experiments() -> JSONResponse:
    return JSONResponse({
        "experiments": [e.public() for e in EXPERIMENTS.recent()],
        "axes": exp_mod.AXES,
        "criteria": exp_mod.CRITERIA,
        "max_jobs": exp_mod.MAX_JOBS,
        "max_seeds": exp_mod.MAX_SEEDS,
    })


@app.post("/api/experiments/preview")
async def preview_experiment(payload: dict = Body(default={})) -> JSONResponse:
    """What a sweep would cost, before committing a GPU to it."""
    payload = payload if isinstance(payload, dict) else {}
    seeds = [int(s) for s in payload.get("seeds", []) if str(s).lstrip("-").isdigit()]
    if not seeds:
        seeds = exp_mod.make_seeds(int(payload.get("seed_count", 3) or 3))
    variants, warning = exp_mod.expand(payload.get("axes", {}) or {}, seeds)
    return JSONResponse({
        "variants": [v.public() for v in variants],
        "seeds": seeds,
        "jobs": len(variants) * len(seeds),
        "warning": warning,
    })


@app.post("/api/experiments")
async def create_experiment(payload: dict = Body(default={})) -> JSONResponse:
    payload = payload if isinstance(payload, dict) else {}
    base = payload.get("base", {}) or {}
    if not isinstance(base, dict) or not base.get("prompt"):
        raise HTTPException(400, "實驗要有一段基礎提詞")
    seeds = [int(s) for s in payload.get("seeds", []) if str(s).lstrip("-").isdigit()]
    if not seeds:
        seeds = exp_mod.make_seeds(int(payload.get("seed_count", 3) or 3))
    EXPERIMENTS.load()
    experiment, warning = EXPERIMENTS.create(
        str(payload.get("name", "")), base, payload.get("axes", {}) or {}, seeds,
        _provenance(payload))
    EXPERIMENTS.save()
    return JSONResponse({**experiment.public(), "warning": warning})


@app.post("/api/experiments/{exp_id}/run")
async def run_experiment(exp_id: str) -> JSONResponse:
    """Queue every cell of the matrix, on the same seeds.

    Each job goes through the ordinary generate endpoint, so a sweep is exactly
    the generation the user would have run by hand - same validation, same
    graph, same history - just without the bookkeeping mistakes.
    """
    EXPERIMENTS.load()
    experiment = EXPERIMENTS.get(exp_id)
    if experiment is None:
        raise HTTPException(404, "找不到這個實驗")
    # has_run, not job_count: a run where every generation failed leaves
    # placeholders and no job ids, and guarding on the count would let the whole
    # experiment be queued a second time on top of the first.
    if experiment.has_run:
        raise HTTPException(400, "這個實驗已經跑過了")
    queued, failed = 0, []
    for variant in experiment.variants:
        variant.jobs = []
        for seed in experiment.seeds:
            request = exp_mod.settings_for(experiment.base, variant, seed)
            request["batch"] = 1
            try:
                response = await image_generate(request)
                record = json.loads(bytes(response.body).decode("utf-8"))
            except HTTPException as exc:
                failed.append(f"{variant.label} · seed {seed}: {exc.detail}")
                # Keep the slot. Position in this list is what says which seed a
                # job belongs to, so dropping a failed cell slides every later
                # job one seed to the left - and the pairwise comparison then
                # labels seed 33's picture as seed 22. That is a wrong result
                # rather than a missing one, which is far worse.
                variant.jobs.append("")
                continue
            variant.jobs.append(record["id"])
            queued += 1
    EXPERIMENTS.save()
    return JSONResponse({**experiment.public(), "queued": queued,
                         "failed": failed[:10]})


@app.get("/api/experiments/{exp_id}")
async def get_experiment(exp_id: str) -> JSONResponse:
    EXPERIMENTS.load()
    experiment = EXPERIMENTS.get(exp_id)
    if experiment is None:
        raise HTTPException(404, "找不到這個實驗")
    # Attach the current state of each job so a contact sheet can render.
    jobs = {}
    for variant in experiment.variants:
        for job_id in variant.jobs:
            record = lib.records.get(job_id)
            if record is not None:
                jobs[job_id] = public(record)
    return JSONResponse({**experiment.public(), "jobs": jobs})


@app.get("/api/experiments/{exp_id}/pair")
async def experiment_pair(exp_id: str, criterion: str = "likeness") -> JSONResponse:
    """The next blind pair to judge, or nothing left."""
    EXPERIMENTS.load()
    experiment = EXPERIMENTS.get(exp_id)
    if experiment is None:
        raise HTTPException(404, "找不到這個實驗")
    if criterion not in exp_mod.CRITERIA:
        raise HTTPException(400, f"不認識的評分項目：{criterion}")
    pair = exp_mod.next_pair(experiment, criterion)
    if pair is None:
        return JSONResponse({"done": True, "standings": experiment.standings()})
    for side in ("a", "b"):
        record = lib.records.get(pair[side]["job"])
        pair[side]["image"] = public(record)["output"] if record else ""
        pair[side]["ready"] = bool(record and record.status == "done")
    return JSONResponse({"done": False, "pair": pair, "criterion": criterion,
                         "question": exp_mod.CRITERIA[criterion]})


@app.post("/api/experiments/{exp_id}/vote")
async def experiment_vote(exp_id: str, payload: dict = Body(default={})
                          ) -> JSONResponse:
    EXPERIMENTS.load()
    experiment = EXPERIMENTS.get(exp_id)
    if experiment is None:
        raise HTTPException(404, "找不到這個實驗")
    payload = payload if isinstance(payload, dict) else {}
    criterion = str(payload.get("criterion", ""))
    if criterion not in exp_mod.CRITERIA:
        raise HTTPException(400, f"不認識的評分項目：{criterion}")
    winner = str(payload.get("winner", ""))
    loser = str(payload.get("loser", ""))
    other = str(payload.get("other", ""))
    known = {v.id for v in experiment.variants}
    if loser not in known or (winner and winner not in known):
        raise HTTPException(400, "投票對象不在這個實驗裡")
    if winner:
        if winner == loser:
            raise HTTPException(400, "贏家和輸家不能是同一組設定")
        other = ""      # a decided vote has no third side
    else:
        # A tie is a statement about two variants, so both have to arrive or the
        # standings credit one of them and the pairing logic cannot tell what
        # was compared.
        if other not in known or other == loser:
            raise HTTPException(400, "平手投票必須帶兩個不同的設定")
    experiment.votes.append(exp_mod.Vote(
        criterion=criterion, winner=winner, loser=loser, other=other,
        seed=int(payload.get("seed", 0) or 0)))
    EXPERIMENTS.save()
    return JSONResponse({"standings": experiment.standings(),
                         "votes": len(experiment.votes)})


@app.delete("/api/experiments/{exp_id}")
async def delete_experiment(exp_id: str) -> JSONResponse:
    EXPERIMENTS.load()
    if not EXPERIMENTS.delete(exp_id):
        raise HTTPException(404, "找不到這個實驗")
    EXPERIMENTS.save()
    return JSONResponse({"ok": True})


# -- official reference art --------------------------------------------------
#
# The point of this whole group of endpoints is one button: take a picture the
# user collected and hand it to the generator as an image, because words average
# and a picture does not. Everything else here is filing.

REF_LIB = refslib.RefLibrary(config.REFS_DIR)
REF_LIB.load()


def _ref_candidates(pack_id: str):
    pack = charpacks.get(pack_id)
    return refslib.candidates_from_pack(pack) if pack else []


@app.get("/api/refs")
async def list_refs(pack: str = "hololive-collection") -> JSONResponse:
    REF_LIB.load()
    return JSONResponse({
        "pack": pack,
        "counts": REF_LIB.counts(pack),
        "unfiled": [r.public("/refs") for r in REF_LIB.unfiled(pack)],
        "total": sum(1 for r in REF_LIB.refs if r.pack == pack),
    })


@app.get("/api/refs/{pack}/{character}")
async def refs_for_character(pack: str, character: str) -> JSONResponse:
    REF_LIB.load()
    return JSONResponse({
        "refs": [r.public("/refs") for r in REF_LIB.for_character(pack, character)]
    })


@app.post("/api/refs/scan")
async def scan_refs(payload: dict = Body(default={})) -> JSONResponse:
    """Dry run: look at a local folder and say what an import would do.

    Reads filenames only, never pixels, and writes nothing. The archive is the
    user's own filing system and this matcher has never seen its naming
    convention, so showing the answer before touching anything is the only
    honest way to find out whether it works.
    """
    payload = payload if isinstance(payload, dict) else {}
    pack = str(payload.get("pack") or "hololive-collection")
    cands = _ref_candidates(pack)
    if not cands:
        raise HTTPException(400, f"不認識的角色包：{pack}")
    folder = str(payload.get("path") or "").strip().strip('"')
    if not folder:
        raise HTTPException(400, "要給一個資料夾路徑")
    root = Path(folder).expanduser()
    if not root.is_dir():
        raise HTTPException(400, f"找不到這個資料夾：{root}")
    rows, problems = refslib.scan(root, cands)
    return JSONResponse({
        "path": str(root), "pack": pack, "problems": problems,
        **refslib.scan_summary(rows),
    })


@app.post("/api/refs/import-folder")
async def import_refs_folder(payload: dict = Body(default={})) -> JSONResponse:
    """Import a local folder. Indexes in place by default; never moves anything.

    `copy: true` takes a copy into the refs folder instead, which is what you
    want if the source is a USB stick or a temp download you are about to
    delete. Otherwise the archive stays where it is and only gets an index.
    """
    payload = payload if isinstance(payload, dict) else {}
    pack = str(payload.get("pack") or "hololive-collection")
    cands = _ref_candidates(pack)
    if not cands:
        raise HTTPException(400, f"不認識的角色包：{pack}")
    folder = str(payload.get("path") or "").strip().strip('"')
    if not folder:
        raise HTTPException(400, "要給一個資料夾路徑")
    root = Path(folder).expanduser()
    if not root.is_dir():
        raise HTTPException(400, f"找不到這個資料夾：{root}")
    REF_LIB.load()
    result = REF_LIB.import_folder(
        root, pack, cands,
        copy=bool(payload.get("copy")),
        only_matched=bool(payload.get("only_matched")),
    )
    REF_LIB.save()
    return JSONResponse({
        **result, "path": str(root), "pack": pack,
        "counts": REF_LIB.counts(pack),
        "unfiled_list": [r.public("/refs") for r in REF_LIB.unfiled(pack)][:60],
    })


@app.get("/api/refs/file/{pack}/{name}")
async def ref_file(pack: str, name: str) -> FileResponse:
    """Serve one reference image.

    The static mount under /refs only covers files that live in the refs folder.
    A linked reference lives in the user's own archive, so it needs a route that
    looks the path up in the index - which also means nothing outside the index
    is reachable through it.
    """
    REF_LIB.load()
    ref = REF_LIB.get(pack, name)
    if ref is None:
        raise HTTPException(404, "找不到這張參考圖")
    path = REF_LIB.path(ref)
    if not path.is_file():
        raise HTTPException(404, "檔案不在了（原始資料夾被移動或刪掉了？）")
    return FileResponse(path)


@app.post("/api/refs/import")
async def import_refs(files: list[UploadFile], pack: str = Form("hololive-collection")
                      ) -> JSONResponse:
    """Take a pile of downloaded images (or a zip of them) and file them.

    Reports what it could not place rather than guessing: an unmatched file is
    one click to assign, a mis-matched one is a wrong reference you find out
    about three generations later.
    """
    cands = _ref_candidates(pack)
    if not cands:
        raise HTTPException(400, f"不認識的角色包：{pack}")
    REF_LIB.load()
    filed, unfiled, dupes, failed = 0, 0, 0, []
    for upload in files:
        raw = await upload.read()
        name = upload.filename or "image.png"
        items: list[tuple[str, bytes]] = []
        if name.lower().endswith(".zip"):
            import io
            import zipfile
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    for info in zf.infolist():
                        if info.is_dir() or info.file_size > refslib.MAX_BYTES:
                            continue
                        if Path(info.filename).suffix.lower() in refslib.IMAGE_SUFFIXES:
                            items.append((Path(info.filename).name, zf.read(info)))
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{name}: 解不開（{type(exc).__name__}）")
                continue
        else:
            items.append((name, raw))
        for item_name, data in items:
            try:
                ref = REF_LIB.add(data, item_name, pack, cands)
            except ValueError as exc:
                failed.append(str(exc))
                continue
            if ref.note == "duplicate":
                dupes += 1
            elif ref.character:
                filed += 1
            else:
                unfiled += 1
    REF_LIB.save()
    return JSONResponse({
        "filed": filed, "unfiled": unfiled, "dupes": dupes, "failed": failed[:20],
        "counts": REF_LIB.counts(pack),
        "unfiled_list": [r.public("/refs") for r in REF_LIB.unfiled(pack)],
    })


@app.post("/api/refs/{pack}/{name}/assign")
async def assign_ref(pack: str, name: str, payload: dict = Body(default={})
                     ) -> JSONResponse:
    REF_LIB.load()
    ref = REF_LIB.get(pack, name)
    if ref is None:
        raise HTTPException(404, "找不到這張參考圖")
    payload = payload if isinstance(payload, dict) else {}
    character = str(payload.get("character", ""))
    if character and not any(c.key == character for c in _ref_candidates(pack)):
        raise HTTPException(400, f"這個角色包裡沒有：{character}")
    REF_LIB.assign(ref, character)
    REF_LIB.save()
    return JSONResponse(ref.public("/refs"))


@app.delete("/api/refs/{pack}/{name}")
async def delete_ref(pack: str, name: str) -> JSONResponse:
    REF_LIB.load()
    if not REF_LIB.delete(pack, name):
        raise HTTPException(404, "找不到這張參考圖")
    REF_LIB.save()
    return JSONResponse({"ok": True})


@app.post("/api/refs/{pack}/{name}/use")
async def use_ref(pack: str, name: str) -> JSONResponse:
    """Copy a reference into staging so a generation can use it.

    Same staging path an uploaded source image takes, so it works with img2img
    and ControlNet without either of those knowing references exist.
    """
    REF_LIB.load()
    ref = REF_LIB.get(pack, name)
    if ref is None:
        raise HTTPException(404, "找不到這張參考圖")
    source = REF_LIB.path(ref)
    if not source.is_file():
        raise HTTPException(404, "這張參考圖的檔案不見了")
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    staged = f"ref-{uuid.uuid4().hex[:10]}{source.suffix.lower()}"
    (config.STAGING_DIR / staged).write_bytes(source.read_bytes())
    return JSONResponse({"name": staged, "width": ref.width, "height": ref.height,
                         "original": ref.original})


@app.get("/api/artists")
async def list_artists() -> JSONResponse:
    """The artist roster: tag, style note, measured signals, post count."""
    return JSONResponse(artists.public())


@app.get("/api/posebook")
async def list_posebook() -> JSONResponse:
    """Every pose codex, whole. Same reasoning as /api/packs.

    ~380KB for the one that ships, and the picker walks a 3-level tree that has
    to feel instant, so it is sent once and filtered in the browser.
    """
    books = posebook.load_all()
    return JSONResponse({
        "books": [b.public() for b in books],
        "artist_negative": posebook.ARTIST_NEGATIVE,
    })


@app.post("/api/posebook/{book_id}/prompt")
async def posebook_prompt(book_id: str, payload: dict = Body(default={})) -> JSONResponse:
    """One pose, assembled. The artist group is opt-in, which is the point.

    A codex entry's artist tags are the tester's style, not the pose. Left on by
    default they would quietly overrule whatever the user picked in a character
    pack, so `artists` defaults to off and carries its own weight when on.
    """
    book = posebook.get(book_id)
    if book is None:
        raise HTTPException(404, f"不認識的動作庫：{book_id}")
    payload = payload if isinstance(payload, dict) else {}
    pose = book.get(str(payload.get("pose", "")))
    if pose is None:
        raise HTTPException(404, f"這個動作庫裡沒有：{payload.get('pose')}")
    try:
        variant = int(payload.get("variant", 0))
    except (TypeError, ValueError):
        variant = 0
    built = posebook.build_prompt(
        pose, variant,
        artists=bool(payload.get("artists")),
        artist_weight=_as_float(payload.get("artist_weight"), 1.0),
        cast=bool(payload.get("cast")),
        extra=str(payload.get("extra", "")),
        head=str(payload.get("head", "")),
    )
    return JSONResponse(built)


@app.post("/api/posebook/import")
async def import_posebook(file: UploadFile) -> JSONResponse:
    """Preview what a codex document would become, without saving anything.

    These documents get revised, and the next revision should not need a code
    change - but it should not silently replace a working database either, so
    this reports what it found and leaves writing to the build script.
    """
    data = await file.read()
    if not data:
        raise HTTPException(400, "檔案是空的")
    text, error = promptbook.read_text(data, file.filename or "codex.txt")
    if error:
        raise HTTPException(400, error)
    book = posebook.parse_codex(text, codex_id="preview",
                                name=file.filename or "", source="")
    groups = book.public()["groups"]
    return JSONResponse({
        "count": len(book.poses),
        "variants": sum(len(p.variants) for p in book.poses),
        "skipped": book.skipped,
        "skipped_variants": book.skipped_variants,
        "groups": [{"label": g["label"],
                    "sections": len(g["sections"]),
                    "poses": sum(len(s["poses"]) for s in g["sections"])}
                   for g in groups],
        "artists": book.artist_index()[:30],
        "sample": [p.public() for p in book.poses[:3]],
    })


@app.post("/api/packs/{pack_id}/download")
async def download_pack_lora(pack_id: str) -> JSONResponse:
    """Fetch the pack's LoRA from CivitAI, which needs the user's own API key."""
    pack = charpacks.get(pack_id)
    if pack is None:
        raise HTTPException(404, f"不認識的角色包：{pack_id}")
    if not pack.download_url:
        raise HTTPException(400, f"這個角色包沒有附下載連結，請自己到 {pack.civitai} 抓")
    try:
        headers = tuple(civitai.download_headers().items())
    except civitai.NeedsApiKey as exc:
        raise HTTPException(400, str(exc))
    remote = downloader.RemoteFile(
        url=pack.download_url, folder="loras", name=pack.file,
        size=pack.size, headers=headers,
    )
    meta = {"url": pack.civitai, "trained_words": [], "base_model": pack.base_model,
            "version_id": pack.version_id, "name": pack.label}
    return JSONResponse(
        models.enqueue_files(
            key=f"pack:{pack.id}", label=f"角色包 · {pack.label}",
            files=[remote], sidecars={pack.file: meta},
        ).public()
    )


@app.post("/api/controlnets/{controlnet_id}/download")
async def download_controlnet(controlnet_id: str) -> JSONResponse:
    chosen = controlnets.get(controlnet_id)
    if chosen is None:
        raise HTTPException(404, f"不認識的 ControlNet：{controlnet_id}")
    return JSONResponse(
        _queue_single(f"controlnet:{chosen.id}", f"ControlNet · {chosen.label}", chosen.file)
    )


def installed_interpolators() -> list[str]:
    folder = config.MODELS_DIR / "frame_interpolation"
    if not folder.is_dir():
        return []
    return sorted(
        p.name for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in (".pth", ".safetensors", ".pkl")
    )


def _queue_single(key: str, label: str, file) -> dict:
    remote = downloader.RemoteFile(
        url=downloader.url_for(file), folder=file.folder, name=file.name, size=file.size,
    )
    return models.enqueue_files(
        key=key, label=label, files=[remote], kind="model"
    ).public()


IPADAPTER_NODES = ("ComfyUI_IPAdapter_plus", "https://github.com/cubiq/ComfyUI_IPAdapter_plus.git")


def _install_ipadapter_nodes() -> str:
    """Add the node pack to this computer's ComfyUI if it is not there.

    New installs get it from the setup scripts; an install made before it was
    added does not, and update.bat deliberately never touches the ComfyUI
    folder. So the download button does it - a git clone into custom_nodes,
    nothing else - and says ComfyUI has to be restarted to load it.
    """
    found = comfyboot.find()
    if found.comfy is None:
        return "找不到這台電腦上的 ComfyUI 資料夾，節點包要自己裝到 ComfyUI/custom_nodes/ComfyUI_IPAdapter_plus。"
    dest = found.comfy / "custom_nodes" / IPADAPTER_NODES[0]
    if dest.is_dir():
        return ""
    git = shutil.which("git")
    if not git:
        return "這台電腦沒有 git，節點包要自己下載到 " + str(dest)
    done = subprocess.run([git, "clone", "--depth", "1", IPADAPTER_NODES[1], str(dest)],
                          capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        return "裝 IP-Adapter 節點包失敗：" + (done.stderr or "").strip()[-300:]
    client.invalidate()
    return "IP-Adapter 節點包裝好了，要重開 ComfyUI 才會載入（黑視窗關掉再開，或按頁首的啟動）。"


@app.post("/api/ipadapter/download")
async def download_ipadapter() -> JSONResponse:
    """Both IP-Adapter files, plus the node pack if this ComfyUI lacks it."""
    for file in images.IPADAPTER_FILES:
        if models.file_status(file)[0] != "ok":
            _queue_single(f"ipadapter:{file.name}", f"IP-Adapter · {file.name}", file)
    note = ""
    if cloud.state.target != "cloud":
        note = await asyncio.get_running_loop().run_in_executor(None, _install_ipadapter_nodes)
    return JSONResponse({"queued": True, "note": note})


def ipadapter_status() -> dict:
    states = [models.file_status(f) for f in images.IPADAPTER_FILES]
    installed = all(state == "ok" for state, _ in states)
    return {"installed": installed, "usable": installed or on_cloud(),
            "bytes": sum(f.size for f in images.IPADAPTER_FILES),
            "modes": {k: v[1] for k, v in images.IPADAPTER_MODES.items()}}


@app.post("/api/upscalers/{upscaler_id}/download")
async def download_upscaler(upscaler_id: str) -> JSONResponse:
    chosen = upscalers.get(upscaler_id)
    if chosen is None:
        raise HTTPException(404, f"不認識的放大模型：{upscaler_id}")
    return JSONResponse(
        _queue_single(f"upscaler:{chosen.id}", f"放大模型 · {chosen.label}", chosen.file)
    )


@app.post("/api/interpolators/{interp_id}/download")
async def download_interpolator(interp_id: str) -> JSONResponse:
    chosen = upscalers.interpolator(interp_id)
    if chosen is None:
        raise HTTPException(404, f"不認識的補幀模型：{interp_id}")
    return JSONResponse(
        _queue_single(f"interp:{chosen.id}", f"補幀模型 · {chosen.label}", chosen.file)
    )


@app.post("/api/promptbook/preview")
async def promptbook_preview(file: UploadFile) -> JSONResponse:
    """Parse an uploaded collection and show what came out - saving nothing.

    A guess about the shape of someone else's document should be reviewable
    before it lands in their library, so importing is two steps: look, then
    keep.
    """
    data = await file.read()
    if not data:
        raise HTTPException(400, "檔案是空的")
    if len(data) > 64 * 1024 * 1024:
        raise HTTPException(400, "檔案太大了（上限 64MB）")
    name = Path(file.filename or "collection.txt").name
    if Path(name).suffix.lower() not in promptbook.SUPPORTED:
        raise HTTPException(
            400,
            f"不支援 {Path(name).suffix or '這種'} 檔。支援："
            + "、".join(sorted(promptbook.SUPPORTED)),
        )
    parsed = await asyncio.get_running_loop().run_in_executor(
        None, promptbook.parse, data, name
    )
    known = set(book.entries)
    # The parse result stays here and is imported by token. Returning every
    # entry so the browser can post it straight back would round-trip the whole
    # collection twice - a 64MB upload (this endpoint's own cap) becomes
    # 100MB+ of JSON each way - to render forty preview rows.
    token = uuid.uuid4().hex[:16]
    _pending[token] = (time.time(), name, parsed.entries)
    _sweep_pending()
    return JSONResponse(
        {
            "token": token,
            "how": parsed.how,
            "note": parsed.note,
            "count": len(parsed.entries),
            "new": sum(1 for e in parsed.entries if e.key not in known),
            "source": name,
            "sample": [e.public() for e in parsed.entries[:40]],
        }
    )


# token -> (when, source, entries). Previews the user never confirmed are
# dropped rather than held forever.
_pending: dict[str, tuple[float, str, list]] = {}
PENDING_TTL = 30 * 60
PENDING_MAX = 8


def _sweep_pending() -> None:
    cutoff = time.time() - PENDING_TTL
    for key in [k for k, v in _pending.items() if v[0] < cutoff]:
        _pending.pop(key, None)
    while len(_pending) > PENDING_MAX:
        _pending.pop(min(_pending, key=lambda k: _pending[k][0]), None)


@app.post("/api/promptbook/import")
async def promptbook_import(payload: dict = Body(...)) -> JSONResponse:
    """Keep the entries a preview produced, minus anything the user dropped."""
    token = str(payload.get("token", ""))
    staged = _pending.pop(token, None)
    if staged is None:
        raise HTTPException(400, "這份預覽已經過期了，請重新選一次檔案")
    _, source, entries = staged
    drop = {str(d) for d in (payload.get("drop") or [])}
    # Entries came from promptbook.parse, so they are already cleaned and
    # length-capped by _finish; nothing untrusted is reconstructed here.
    keep = [e for e in entries if e.key not in drop]
    if not keep:
        raise HTTPException(400, "沒有要匯入的內容")
    added, duplicate = await asyncio.get_running_loop().run_in_executor(
        None, book.add_all, keep
    )
    return JSONResponse(
        {"added": added, "duplicate": duplicate, "total": len(book.entries),
         "source": source}
    )


@app.get("/api/promptbook")
async def promptbook_list(q: str = "", starred: bool = False,
                          limit: int = 60, offset: int = 0) -> JSONResponse:
    found, total = book.search(q, starred, max(1, min(limit, 300)), max(0, offset))
    return JSONResponse(
        {
            "entries": [e.public() for e in found],
            "total": total,
            "all": len(book.entries),
            "sources": book.sources(),
        }
    )


@app.post("/api/promptbook/{entry_id}/star")
async def promptbook_star(entry_id: str, payload: dict = Body(...)) -> JSONResponse:
    if not book.star(entry_id, bool(payload.get("starred", True))):
        raise HTTPException(404, "找不到這一則")
    return JSONResponse({"ok": True})


@app.post("/api/promptbook/{entry_id}/used")
async def promptbook_used(entry_id: str) -> JSONResponse:
    book.used(entry_id)
    return JSONResponse({"ok": True})


@app.delete("/api/promptbook/{entry_id}")
async def promptbook_delete(entry_id: str) -> JSONResponse:
    if not book.delete(entry_id):
        raise HTTPException(404, "找不到這一則")
    return JSONResponse({"ok": True, "total": len(book.entries)})


@app.delete("/api/promptbook/source/{source}")
async def promptbook_delete_source(source: str) -> JSONResponse:
    removed = book.delete_source(source)
    return JSONResponse({"removed": removed, "total": len(book.entries)})


@app.get("/api/taggers")
async def list_taggers() -> JSONResponse:
    usable = tags.installed(config.MODELS_DIR)
    here = set(usable)
    on_disk = set(tags.present(config.MODELS_DIR))
    return JSONResponse(
        {
            "taggers": [
                {"id": t.id, "label": t.label, "note": t.note, "size": t.size, "kind": t.kind,
                 "installed": t.id in here,
                 # PixAI downloaded, but with no WD tagger beside it to do the age check.
                 "needs_wd": t.id in on_disk and t.id not in here,
                 "runtime": _has_onnx() if t.kind == "wd" else pixai.available()}
                for t in tags.TAGGERS
            ],
            "installed": usable,          # WD first: [0] is what the age check runs
            "runtime": _has_onnx(),
        }
    )


def _has_onnx() -> bool:
    try:
        import onnxruntime  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


@app.post("/api/taggers/{tagger_id}/download")
async def download_tagger(tagger_id: str) -> JSONResponse:
    chosen = tags.get(tagger_id)
    if chosen is None:
        raise HTTPException(404, f"不認識的分析模型：{tagger_id}")
    remote = [
        downloader.RemoteFile(url=downloader.url_for(f), folder=f.folder,
                              name=f.name, size=f.size)
        for f in (chosen.model, chosen.labels)
    ]
    return JSONResponse(
        models.enqueue_files(
            key=f"tagger:{chosen.id}", label=f"看圖分析 · {chosen.label}",
            files=remote, kind="model",
        ).public()
    )


@app.post("/api/inspect")
async def inspect(image: UploadFile, tagger: str = Form(""),
                  threshold: float = Form(0.0)) -> JSONResponse:
    """What made this image, and what is in it.

    Two answers with very different standing, so they are returned separately
    and labelled: `metadata` is read out of the file and is exact; `tags` is a
    model's opinion of the pixels. Nothing here claims to identify a LoRA from
    an image, because nothing can - a LoRA is only reported when the file
    itself names one.
    """
    data = await image.read()
    if not data:
        raise HTTPException(400, "圖片是空的")
    data = upright(data)
    try:
        picture = Image.open(io.BytesIO(data))
        picture.load()
    except Exception:
        raise HTTPException(400, "無法辨識這個圖片格式")
    return JSONResponse(await _inspect_picture(picture, inspect_image.read_metadata(picture),
                                               tagger, threshold))


async def _inspect_picture(picture: Image.Image, found, tagger: str, threshold: float) -> dict:
    """The shared body of 看圖猜設定, for an upload or a picture fetched from a link.

    `threshold` 0 (what the page sends) means the chosen tagger's own: WD
    and PixAI are calibrated very differently.
    """
    here = tags.installed(config.MODELS_DIR)
    chosen = tagger if tagger in here else (here[0] if here else "")
    result: dict = {
        "tagger": chosen,
        "taggers": [{"id": t, "label": tags.BY_ID[t].label} for t in here],
        "size": list(picture.size),
        "metadata": found.public(),
        "tags": None,
        "tagger_error": "",
        "loras": [],
        "suggest_model": "",
        "rating_label": "",
        "recipe": None,
        "blocked": [],
    }

    if chosen:
        try:
            loop = asyncio.get_running_loop()
            guess = await loop.run_in_executor(
                None, tags.describe, picture,
                tags.folder(config.MODELS_DIR, chosen),
                max(0.05, min(float(threshold), 0.95)) if threshold and threshold > 0 else None,
            )
            result["tags"] = guess.public()
            result["suggest_model"] = tags.suggest_model(guess)
            result["rating_label"] = tags.RATING_LABEL.get(guess.rating, guess.rating)
            result["lora_hints"] = tags.matching_loras(guess, models.list_loras())
            result["_guess"] = guess
        except ImportError:
            result["tagger_error"] = (
                "缺少 onnxruntime 套件。關掉 app，跑一次 update.bat 或 install.bat 就會裝好。"
            )
        except Exception as exc:  # noqa: BLE001 - a failed guess must not 500
            result["tagger_error"] = f"分析失敗：{type(exc).__name__}: {exc}"
    elif not tags.installed(config.MODELS_DIR):
        result["tagger_error"] = "還沒下載看圖分析模型（到「模型」分頁下載，約 380MB）。"

    # The one hard line in a filter-free tool: a picture with a minor in it is
    # not something this app will help reproduce, by description or by LoRA.
    guess = result.pop("_guess", None)
    stop = (reverse.blocked(guess) if guess else []) + reverse.blocked_text(found.prompt)
    unchecked = False
    if guess is not None and tags.BY_ID[chosen].kind != "wd":
        try:
            stop += await _wd_blocked(picture)
        except Exception as exc:  # noqa: BLE001 - no age check, no tags and no recipe
            result.update({"tags": None, "lora_hints": [], "suggest_model": "", "rating_label": "",
                           "tagger_error": f"年齡檢查（WD 分析模型）沒跑成，所以不顯示結果：{type(exc).__name__}"})
            guess, unchecked = None, True
    if stop:
        result.update({
            "blocked": sorted(set(stop)), "tags": None, "lora_hints": [], "recipe": None,
            "metadata": {**found.public(), "prompt": "", "negative": ""},
            "tagger_error": "這張圖看起來有未成年人物（"
                            + "、".join(sorted(set(stop))) + "）。這個 app 不做這類內容的反推。",
        })
        return result
    if unchecked:
        return result
    result["recipe"] = reverse.recipe(found, guess, picture.size).public()

    # Which of the LoRAs the file named do we actually have?
    have = {l["name"] for l in models.list_loras()}
    for lora in found.loras:
        name = str(lora.get("name", ""))
        stem = name.rsplit(".", 1)[0].lower()
        match = next((h for h in have if h.rsplit(".", 1)[0].lower() == stem), "")
        result["loras"].append(
            {
                **lora,
                "installed": bool(match),
                "installed_as": match,
                "search": f"https://civitai.com/search/models?query={name.rsplit('.', 1)[0]}",
            }
        )
    return result


CIVITAI_IMAGE_MAX = 40 * 1024 * 1024
_CIVITAI_FILE = re.compile(r"^civitai-\d+\.png$")


async def _civitai_fetch(url: str) -> bytes:
    """The picture behind a CivitAI image link, capped in size."""
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": civitai.UA}) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=90)) as response:
                if response.status != 200:
                    raise HTTPException(502, f"下載圖片失敗（CivitAI 回應 {response.status}）")
                data = await downloader.read_capped(response, CIVITAI_IMAGE_MAX)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise HTTPException(502, "下載圖片時斷線了，再試一次。") from exc
    if len(data) > CIVITAI_IMAGE_MAX:
        raise HTTPException(400, "這張圖太大了")
    return data


@app.post("/api/inspect/civitai")
async def inspect_civitai(payload: dict = Body(default={})) -> JSONResponse:
    """看圖猜設定 for a CivitAI image link: the author's own generation data
    from CivitAI, plus the picture itself so the rest of the page (tags,
    auto-approach, compare) works the same as for an upload."""
    image_id = inspect_image.civitai_image_id(str(payload.get("url") or ""))
    if image_id is None:
        raise HTTPException(400, "看不懂這個連結。請貼 CivitAI 圖片頁的網址，例如 https://civitai.com/images/123456789")
    try:
        listing = await civitai.get_json("images", [("imageId", str(image_id)), ("withMeta", "true"),
                                                    ("nsfw", "X")])
    except civitai.CivitaiError as exc:
        raise HTTPException(502, str(exc)) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise HTTPException(502, "連不上 CivitAI，等一下再試。") from exc
    items = (listing or {}).get("items") or []
    if not items:
        raise HTTPException(404, "CivitAI 找不到這張圖：可能已經刪除，或要登入才看得到"
                                 "（到「設定」分頁貼上 CivitAI API key 再試）。")
    item = items[0]
    url = str(item.get("url") or "")
    if not url.startswith("https://"):
        raise HTTPException(502, "CivitAI 沒有給這張圖的網址。")
    data = await _civitai_fetch(url)
    try:
        picture = Image.open(io.BytesIO(data))
        picture.load()
    except Exception:
        raise HTTPException(502, "CivitAI 給的檔案不是看得懂的圖片")
    if picture.width * picture.height > MAX_IMPORT_PIXELS:
        raise HTTPException(400, "這張圖太大了")
    # The file can carry exact data of its own; otherwise CivitAI's record.
    own = inspect_image.read_metadata(picture)
    found = own if own.prompt else (inspect_image.from_civitai_meta(item.get("meta") or {}) or own)
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    _prune_staged("civitai-", set())
    name = f"civitai-{image_id}.png"
    picture.convert("RGB").save(config.STAGING_DIR / name, "PNG")
    tagger = str(payload.get("tagger") or "")
    try:
        threshold = float(payload.get("threshold") or 0)
    except (TypeError, ValueError):
        threshold = 0.0
    result = await _inspect_picture(picture, found, tagger, threshold)
    result["civitai"] = {"id": image_id, "page": f"https://civitai.com/images/{image_id}",
                         "file": f"/api/inspect/civitai/file/{name}",
                         "author": str(item.get("username") or "")}
    return JSONResponse(result)


@app.get("/api/inspect/civitai/file/{name}")
async def inspect_civitai_file(name: str) -> FileResponse:
    path = config.STAGING_DIR / name
    if not _CIVITAI_FILE.match(name) or not path.is_file():
        raise HTTPException(404, "找不到這張圖（可能已經過期，再貼一次連結）")
    return FileResponse(path, media_type="image/png")


def _tagger_or_400(tagger: str) -> tuple[str, Path]:
    here = tags.installed(config.MODELS_DIR)
    chosen = tagger if tagger in here else (here[0] if here else "")
    if not chosen:
        raise HTTPException(400, "還沒下載看圖分析模型（到「模型」分頁下載，約 380MB）。")
    return chosen, tags.folder(config.MODELS_DIR, chosen)


async def _blocked_by(picture: Image.Image, chosen: str, guess: tags.Guess) -> list[str]:
    """The age check for a picture `chosen` described: its own tags, and the
    WD tagger's whenever `chosen` is not a WD tagger (PixAI's vocabulary has
    only 6 of the 18 tags the check looks for)."""
    stop = reverse.blocked(guess)
    if tags.BY_ID[chosen].kind != "wd":
        stop += await _wd_blocked(picture)
    return sorted(set(stop))


async def _read_picture(upload: UploadFile) -> Image.Image:
    data = await upload.read()
    if not data:
        raise HTTPException(400, "圖片是空的")
    data = upright(data)
    try:
        picture = Image.open(io.BytesIO(data))
        picture.load()
    except Exception:
        raise HTTPException(400, "無法辨識這個圖片格式")
    if picture.width * picture.height > MAX_IMPORT_PIXELS:
        raise HTTPException(400, "這張圖太大了")
    return picture


@app.post("/api/reverse/resolve")
async def reverse_resolve(payload: dict = Body(default={})) -> JSONResponse:
    """Look up on CivitAI every model and LoRA an image's metadata names."""
    from types import SimpleNamespace

    meta = payload.get("metadata") or {}
    loras = [l for l in (meta.get("loras") or []) if isinstance(l, dict)][:10]
    resources = [r for r in (meta.get("resources") or [])
                 if isinstance(r, dict) and str(r.get("version_id") or "").isdigit()][:10]
    found = SimpleNamespace(
        model=str(meta.get("model") or "")[:200],
        model_hash=re.sub(r"[^0-9A-Fa-f]", "", str(meta.get("model_hash") or ""))[:64],
        loras=[{**l, "hash": re.sub(r"[^0-9A-Fa-f]", "", str(l.get("hash") or ""))[:64]}
               for l in loras],
        resources=resources)
    return JSONResponse({"resources": await reverse.resolve(found),
                         "has_key": bool(civitai.api_key())})


@app.post("/api/reverse/loras")
async def reverse_loras(image: UploadFile, tagger: str = Form(""),
                        model: str = Form("")) -> JSONResponse:
    """LoRAs on CivitAI whose sample pictures look like this one, best first.

    Slow on purpose-built hardware and slower on a CPU: every candidate's
    sample picture is downloaded and read by the tagger (a second or two
    each). The page says so before it is pressed.
    """
    picture = await _read_picture(image)
    chosen, base = _tagger_or_400(tagger)
    loop = asyncio.get_running_loop()
    try:
        guess = await loop.run_in_executor(None, tags.describe, picture, base)
        target = await loop.run_in_executor(None, tags.vector, picture, base)
        stop = await _blocked_by(picture, chosen, guess)
    except ImportError:
        raise HTTPException(400, "缺少 onnxruntime 套件。跑一次 update.bat 或 install.bat。")
    if stop:
        raise HTTPException(400, "這張圖看起來有未成年人物（" + "、".join(stop)
                            + "）。這個 app 不做這類內容的反推。")
    model_id = model if model in reverse.BASES else tags.suggest_model(guess)
    searched = reverse.queries(guess)
    try:
        candidates = await reverse.search_candidates(guess, model_id)
    except civitai.CivitaiError as exc:
        raise HTTPException(400, str(exc))
    ranked = await reverse.rank(candidates, target, lambda pic: tags.vector(pic, base),
                                reverse.style_signature(picture))
    have = {l["name"].rsplit(".", 1)[0].lower() for l in models.list_loras()}
    for cand in ranked:
        cand["installed"] = cand["file"]["name"].rsplit(".", 1)[0].lower() in have
    return JSONResponse({"candidates": ranked, "queries": searched, "model": model_id,
                         "has_key": bool(civitai.api_key())})


@app.post("/api/reverse/compare")
async def reverse_compare(image: UploadFile, job: str = Form(""),
                          tagger: str = Form("")) -> JSONResponse:
    """How close a generated attempt came to the picture it copies, and what to fix."""
    original = await _read_picture(image)
    record = lib.get(job)
    if record is None or not record.output:
        raise HTTPException(404, "找不到這個成品")
    path = config.OUTPUT_DIR / record.output
    if not path.is_file() or path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
        raise HTTPException(400, "這個成品不是圖片")
    attempt = Image.open(path)
    attempt.load()
    chosen, base = _tagger_or_400(tagger)
    loop = asyncio.get_running_loop()
    a_guess = await loop.run_in_executor(None, tags.describe, original, base)
    if stop := await _blocked_by(original, chosen, a_guess):
        raise HTTPException(400, "這張圖看起來有未成年人物（" + "、".join(stop)
                            + "）。這個 app 不做這類內容的反推。")
    b_guess = await loop.run_in_executor(None, tags.describe, attempt, base)
    a_vec = await loop.run_in_executor(None, tags.vector, original, base)
    b_vec = await loop.run_in_executor(None, tags.vector, attempt, base)
    return JSONResponse(reverse.compare(a_guess, b_guess, reverse.similarity(a_vec, b_vec)))


# -- 繪師實驗室: which artists, and which blend ---------------------------------

LABS = artistlab.Store(config.OUTPUT_DIR / ".artistlab.json")
_lab_stop: set[str] = set()


def _kaloscope_base() -> Path | None:
    return kaloscope.folder(config.MODELS_DIR) if kaloscope.installed(config.MODELS_DIR) else None


def _prune_staged(prefix: str, keep: set[str], max_age: float = 2 * 24 * 3600) -> None:
    """Delete old staged files with this prefix that nothing refers to any more.

    Lab targets and approach originals are full-size copies of the user's
    pictures, made each time one is chosen. Their stores only keep the last
    few runs, so without this the staging folder grew by a picture (or a
    folder's worth of thumbnails) per try, forever.
    """
    cutoff = time.time() - max_age
    for path in config.STAGING_DIR.glob(prefix + "*"):
        try:
            if path.name not in keep and path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


def _prune_lab_targets() -> None:
    _prune_staged("lab-target-", {lab.target for lab in LABS.labs.values() if lab.target})


def _staged(name: str) -> Path | None:
    """A file this app staged earlier, by the name it gave the page."""
    if not name:
        return None
    path = (config.STAGING_DIR / name).resolve()
    if config.STAGING_DIR.resolve() not in path.parents or not path.is_file():
        return None
    return path


@app.get("/api/artistlab")
async def artistlab_status() -> JSONResponse:
    labs = sorted(LABS.labs.values(), key=lambda l: -l.created)[:6]
    return JSONResponse({
        "kaloscope": {"installed": kaloscope.installed(config.MODELS_DIR),
                      "bytes": sum(f.size for f in kaloscope.FILES), "licence": kaloscope.LICENCE,
                      "runtime": _has_onnx()},
        "max_artists": artistlab.MAX_ARTISTS,
        "default_prompt": artistlab.DEFAULT_PROMPT,
        "labs": [{"id": l.id, "created": l.created, "count": len(l.entries), "status": l.status}
                 for l in labs],
    })


@app.post("/api/kaloscope/download")
async def kaloscope_download() -> JSONResponse:
    remote = [downloader.RemoteFile(url=downloader.url_for(f), folder=f.folder, name=f.name, size=f.size)
              for f in kaloscope.FILES]
    return JSONResponse(models.enqueue_files(
        key="kaloscope", label="看圖認畫師 · Kaloscope 3.0", files=remote, kind="model").public())


@app.post("/api/artistlab/identify")
async def artistlab_identify(image: UploadFile, top: int = Form(30)) -> JSONResponse:
    """Which artist tags a picture's style looks like. The picture is kept
    (staged) so it can be the lab's target without uploading it twice."""
    picture = await _read_picture(image)
    base = _kaloscope_base()
    if base is None:
        raise HTTPException(400, "還沒下載「看圖認畫師」模型（169MB）。按下面的下載。")
    # An AI picture that kept its settings says which artist tags made it -
    # exactly, where the style model cannot (see artistlab.prompt_artists).
    found = inspect_image.read_metadata(picture)
    if stop := reverse.blocked_text(found.prompt):
        raise HTTPException(400, "這張圖的提詞裡有未成年相關的詞（" + "、".join(stop)
                            + "）。這個 app 不做這類內容。")
    here = tags.installed(config.MODELS_DIR)
    loop = asyncio.get_running_loop()
    if here:
        guess = await loop.run_in_executor(None, tags.describe, picture,
                                           tags.folder(config.MODELS_DIR, here[0]))
        if stop := reverse.blocked(guess):
            raise HTTPException(400, "這張圖看起來有未成年人物（" + "、".join(stop)
                                + "）。這個 app 不做這類內容。")
    try:
        matches, _style = await loop.run_in_executor(
            None, kaloscope.analyse, picture, base, max(5, min(int(top), 100)))
    except ImportError:
        raise HTTPException(400, "缺少 onnxruntime 套件。跑一次 update.bat 或 install.bat。")
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    _prune_lab_targets()
    name = f"lab-target-{uuid.uuid4().hex[:10]}.png"
    picture.convert("RGB").save(config.STAGING_DIR / name, "PNG")
    named = artistlab.prompt_artists(found.prompt, set(kaloscope.labels(config.MODELS_DIR)))
    return JSONResponse({"matches": matches, "note": kaloscope.confidence(matches), "target": name,
                         "generated": found.source, "named": [{"tag": t, "count": 1} for t in named]})


# Several pictures in one style, read as one. A folder takes a second or two a
# picture on the CPU, so it runs in the background and the page watches it.
REFSETS: dict[str, dict] = {}
REFSET_KEEP = 3


def _refset_or_404(set_id: str) -> dict:
    state = REFSETS.get(set_id)
    if state is None:
        raise HTTPException(404, "找不到這批圖（app 重開過的話要重新放一次）")
    return state


def _refset_forget() -> None:
    """Keep the last few sets; older ones go, with their thumbnails."""
    idle = [s for s in sorted(REFSETS.values(), key=lambda s: s["created"]) if s["status"] != "running"]
    while len(REFSETS) >= REFSET_KEEP and idle:
        REFSETS.pop(idle.pop(0)["id"], None)
    for stale in config.STAGING_DIR.glob("lab-set-*"):
        if stale.name.split("-")[2].split(".")[0] in REFSETS:
            continue
        if stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
        else:
            stale.unlink(missing_ok=True)


def _refset_pool(state: dict) -> None:
    """Pool the pictures still counted, and stage the result as a lab target."""
    items = state["items"]
    keep = [i for i in range(len(items)) if i not in state["excluded"]]
    pooled = kaloscope.pool([items[i]["probs"] for i in keep], [items[i]["vector"] for i in keep],
                            state["names"], state["top"])
    place = {index: n for n, index in enumerate(keep)}
    pictures = []
    for index, item in enumerate(items):
        n = place.get(index)
        pictures.append({
            "index": index, "name": item["name"], "first": item["first"],
            "likeness": pooled["each"][n] if n is not None
            else round(kaloscope.similarity(item["vector"], pooled["style"]), 3),
            "outlier": n is not None and n in pooled["outliers"], "excluded": n is None})
    _prune_lab_targets()
    target = f"lab-target-{uuid.uuid4().hex[:10]}.json"
    kaloscope.write_target(config.STAGING_DIR / target, pooled["style"], [items[i]["name"] for i in keep])
    named = sorted(state.get("named", {}).items(), key=lambda kv: (-kv[1], kv[0]))
    state["result"] = {
        "matches": pooled["matches"], "note": kaloscope.confidence(pooled["matches"]),
        "consistency": kaloscope.consistency(pooled), "pairwise": pooled["pairwise"],
        "count": pooled["count"], "pictures": pictures, "target": target,
        "generated": state.get("generated", 0), "named": [{"tag": t, "count": c} for t, c in named]}


def _refset_public(state: dict) -> dict:
    out = {k: state[k] for k in ("id", "status", "done", "total", "found", "message", "skipped")}
    if state["status"] == "done":
        out.update(state["result"])
    return out


async def _refset_run(state: dict, sources: list[tuple[str, Path]], scratch: Path | None) -> None:
    loop = asyncio.get_running_loop()
    kbase = _kaloscope_base()
    here = tags.installed(config.MODELS_DIR)
    tbase = tags.folder(config.MODELS_DIR, here[0]) if here else None
    refused: list[tuple[str, list[str]]] = []
    known = set(kaloscope.labels(config.MODELS_DIR))
    try:
        for name, path in sources:
            if state["status"] != "running":            # replaced by a newer set
                return
            try:
                picture = Image.open(path)
                picture.load()
                if picture.width * picture.height > MAX_IMPORT_PIXELS:
                    raise ValueError("too large")
            except Exception:  # noqa: BLE001 - one bad file should not sink the folder
                state["skipped"].append({"name": name, "why": "讀不出來（不是圖片、檔案壞了或太大）"})
                state["done"] += 1
                continue
            found = inspect_image.read_metadata(picture)
            said = reverse.blocked_text(found.prompt)
            if said:
                refused.append((name, said))
            elif found.source:
                state["generated"] += 1
                for tag in artistlab.prompt_artists(found.prompt, known):
                    state["named"][tag] = state["named"].get(tag, 0) + 1
            if tbase is not None and not said:
                guess = await loop.run_in_executor(None, tags.describe, picture, tbase)
                if stop := reverse.blocked(guess):
                    # The folder is refused either way. The rest is still
                    # checked, so every such picture is named in one go
                    # rather than one per attempt - but nothing more is read
                    # for style.
                    refused.append((name, stop))
            if refused:
                state["done"] += 1
                continue
            probs, vector, names = await loop.run_in_executor(None, kaloscope.infer, picture, kbase)
            thumb = picture.convert("RGB")
            thumb.thumbnail((256, 256))
            thumb.save(config.STAGING_DIR / f"lab-set-{state['id']}-{len(state['items'])}.jpg", "JPEG", quality=82)
            state["names"] = names
            state["items"].append({"name": name, "probs": probs, "vector": vector,
                                   "first": kaloscope.ranked(probs, names, 1)[0]["tag"]})
            state["done"] += 1
        if state["status"] != "running":
            return
        if refused:
            listed = "、".join(f"「{n}」（{'、'.join(t)}）" for n, t in refused[:8])
            more = f" 等 {len(refused)} 張" if len(refused) > 8 else ""
            state.update(status="error", items=[], message=(
                f"這批圖裡有看起來是未成年人物的：{listed}{more}。這個 app 不做這類內容，整批都沒有分析。"))
            return
        if not state["items"]:
            state.update(status="error", message="沒有一張讀得出來。")
            return
        _refset_pool(state)
        state["status"] = "done"
    except ImportError:
        state.update(status="error", message="缺少 onnxruntime 套件。跑一次 update.bat 或 install.bat。")
    except Exception as exc:  # noqa: BLE001 - shown on the page instead of vanishing
        traceback.print_exc()
        state.update(status="error", message=f"分析失敗：{exc}")
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


@app.post("/api/artistlab/references")
async def artistlab_references(images: list[UploadFile] = File(default=[]), path: str = Form(""),
                               top: int = Form(30)) -> JSONResponse:
    """Many pictures in one style - uploaded, or a folder on this computer.

    Telling it "these are all one style" is what makes the answer better: the
    subject of each picture averages out and the style is what remains.
    """
    if _kaloscope_base() is None:
        raise HTTPException(400, "還沒下載「看圖認畫師」模型（169MB）。按下面的下載。")
    if not _has_onnx():
        raise HTTPException(400, "缺少 onnxruntime 套件。跑一次 update.bat 或 install.bat。")
    listed: list[Path] = []
    raw = str(path or "").strip().strip('"')
    if raw:
        folder = Path(raw).expanduser()
        if not folder.is_dir():
            raise HTTPException(400, f"找不到這個資料夾：{folder}")
        listed = sorted((p for p in folder.iterdir()
                         if p.is_file() and p.suffix.lower() in training.IMAGE_SUFFIXES),
                        key=lambda p: p.name.lower())
        if not listed and not images:
            raise HTTPException(400, "這個資料夾裡沒有圖片（只看這一層的 png / jpg / webp / bmp，不看子資料夾）。")
    if not listed and not images:
        raise HTTPException(400, "先選幾張圖，或貼上資料夾路徑")
    set_id = uuid.uuid4().hex[:10]
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    for other in REFSETS.values():
        if other["status"] == "running":
            other.update(status="error", message="已被新的一批取代。")
    _refset_forget()
    found = len(images) + len(listed)
    # Sampled before anything is written, so a thousand uploads cost sixty files.
    chosen = kaloscope.sample([("upload", u) for u in images] + [("disk", p) for p in listed])
    sources: list[tuple[str, Path]] = []
    scratch = None
    for kind, item in chosen:
        if kind == "disk":
            sources.append((item.name, item))
            continue
        if scratch is None:
            scratch = config.STAGING_DIR / f"lab-set-{set_id}-src"
            scratch.mkdir(parents=True, exist_ok=True)
        # A browser may send a path, with either kind of slash; keep the name.
        name = re.split(r"[\\/]", str(item.filename or ""))[-1] or f"圖 {len(sources) + 1}"
        saved = scratch / f"{len(sources):03d}{Path(name).suffix.lower()[:6]}"
        saved.write_bytes(await item.read())
        sources.append((name, saved))
    state = {"id": set_id, "created": time.time(), "status": "running", "done": 0,
             "total": len(sources), "found": found, "message": "", "skipped": [], "items": [],
             "names": [], "excluded": set(), "top": max(5, min(int(top), 100)), "result": {},
             "generated": 0, "named": {}}
    REFSETS[set_id] = state
    task = asyncio.create_task(_refset_run(state, sources, scratch))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return JSONResponse(_refset_public(state))


@app.get("/api/artistlab/references/{set_id}")
async def artistlab_references_get(set_id: str) -> JSONResponse:
    return JSONResponse(_refset_public(_refset_or_404(set_id)))


@app.post("/api/artistlab/references/{set_id}/exclude")
async def artistlab_references_exclude(set_id: str, payload: dict = Body(default={})) -> JSONResponse:
    """Leave some pictures out (the ones that are not that style) and pool again."""
    state = _refset_or_404(set_id)
    if state["status"] != "done":
        raise HTTPException(409, "這批圖還沒分析完")
    wanted = {int(i) for i in (payload.get("exclude") or [])
              if isinstance(i, int) and 0 <= i < len(state["items"])}
    if len(wanted) >= len(state["items"]):
        raise HTTPException(400, "至少要留一張")
    state["excluded"] = wanted
    _refset_pool(state)
    return JSONResponse(_refset_public(state))


@app.get("/api/artistlab/references/{set_id}/thumb/{index}")
async def artistlab_references_thumb(set_id: str, index: int) -> FileResponse:
    state = _refset_or_404(set_id)
    if not 0 <= index < len(state["items"]):
        raise HTTPException(404, "沒有這張")
    return FileResponse(config.STAGING_DIR / f"lab-set-{state['id']}-{index}.jpg")


@app.post("/api/artistlab/parse")
async def artistlab_parse(payload: dict = Body(default={})) -> JSONResponse:
    parsed = artistlab.parse(str(payload.get("text") or ""))
    known = kaloscope.labels(config.MODELS_DIR) if kaloscope.installed(config.MODELS_DIR) else []
    parsed["checked"] = artistlab.spellcheck(parsed["artists"], known)
    parsed["can_check"] = bool(known)
    return JSONResponse(parsed)


def _lab_or_404(lab_id: str):
    lab = LABS.labs.get(lab_id)
    if lab is None:
        raise HTTPException(404, "找不到這個實驗")
    return lab


def _lab_callbacks(lab):
    """The three things the search needs from this app: queue, wait, score."""
    loop = asyncio.get_running_loop()
    kbase = _kaloscope_base()
    target = _staged(lab.target)
    score = None
    wanted: dict = {}
    if kbase is not None and target is not None:
        if target.suffix == ".json":
            # A folder of references, pooled: the centroid of their styles.
            # A small JSON file, so reading it here costs nothing.
            wanted["style"] = kaloscope.read_target(target)
        else:
            wanted["picture"] = target

    def target_style():
        """The picture's style, worked out once, off the event loop."""
        picture = Image.open(wanted.pop("picture"))
        picture.load()
        wanted["style"] = kaloscope.style(picture, kbase)

    if wanted.get("style") is not None or "picture" in wanted:

        async def score(output: str) -> float:
            if "picture" in wanted:
                await loop.run_in_executor(None, target_style)
            attempt = Image.open(config.OUTPUT_DIR / output)
            attempt.load()
            vector = await loop.run_in_executor(None, kaloscope.style, attempt, kbase)
            return kaloscope.similarity(wanted["style"], vector)

    async def submit(lab, entry) -> str:
        payload = {k: v for k, v in lab.base.items()
                   if k not in ("prompt", "negative", "seed", "batch", "init_image", "control_image",
                                "reference_image", "controlnet", "ipadapter")}
        payload.update({"prompt": artistlab.full_prompt(lab, entry), "negative": lab.negative,
                        "batch": 1, "seed": lab.seed, "denoise": 1.0})
        answer = await image_generate(payload)
        return json.loads(answer.body)["id"]

    async def wait(jobs: list[str]) -> dict:
        done = await approach_mod.poll_jobs(lib.get, jobs, lambda: lab.id in _lab_stop)
        if lab.id in _lab_stop:
            for job in jobs:
                record = lib.get(job)
                if record is not None and record.status == "queued":
                    lib.delete(job)
        return done

    return submit, wait, score


def _lab_spawn(lab, coroutine) -> None:
    async def go() -> None:
        try:
            await coroutine
        except HTTPException as exc:               # a job was refused up front
            lab.status, lab.message = "error", str(exc.detail)
            LABS.save()
        finally:
            _lab_stop.discard(lab.id)
    task = asyncio.create_task(go())
    _background.add(task)
    task.add_done_callback(_background.discard)


@app.post("/api/artistlab")
async def artistlab_start(payload: dict = Body(default={})) -> JSONResponse:
    """Start a solo sweep: one picture per artist, same prompt, same seed."""
    base = payload.get("base") if isinstance(payload.get("base"), dict) else {}
    model = images.resolve(str(base.get("model", "")), installed_checkpoints())
    if model is None:
        raise HTTPException(400, "先在圖片分頁選一個底模")
    if not model.artist_form:
        raise HTTPException(400, f"{model.label.split('—')[0].strip()} 不吃畫師標籤"
                                 "（訓練時沒有畫師名）。換成 NoobAI、Illustrious 或 Anima。")
    if not (image_status(model)["installed"] or on_cloud()):
        raise HTTPException(400, f"{model.label} 還沒下載。到「模型」分頁下載，或切到雲端 GPU。")
    names = payload.get("artists")
    parsed = artistlab.parse("\n".join(str(n) for n in names) if isinstance(names, list)
                             else str(payload.get("text") or ""))
    if not parsed["artists"]:
        raise HTTPException(400, "清單是空的 —— 貼上畫師標籤，或先用「看圖認畫師」找一批")
    prompt = str(payload.get("prompt") or "").strip() or artistlab.DEFAULT_PROMPT
    if stop := reverse.blocked_text(prompt):
        raise HTTPException(400, "測試提詞裡有未成年相關的詞（" + "、".join(stop) + "）。")
    if payload.get("preview"):
        # Smaller and plain: a sweep is a hundred pictures, and a style reads
        # fine at this size.
        base = {**base, "size": CUSTOM_SIZE, "width": 768, "height": 1024,
                "hires_scale": 0, "upscaler": ""}
    target = str(payload.get("target") or "")
    if target and _staged(target) is None:
        raise HTTPException(400, "找不到目標圖，請重新放一次")
    try:
        seed = int(payload.get("seed"))
    except (TypeError, ValueError):
        seed = -1
    lab = artistlab.new_lab(
        base=base, prompt=prompt,
        negative=str(payload["negative"]) if "negative" in payload else model.negative,
        form=model.artist_form, seed=seed if seed >= 0 else random.randint(0, 2**31 - 1),
        target=target)
    lab.status = "running"
    LABS.add(lab)
    submit, wait, score = _lab_callbacks(lab)
    _lab_spawn(lab, artistlab.run_solo(lab, parsed["artists"], submit=submit, wait=wait, score=score,
                                       cancelled=lambda: lab.id in _lab_stop, save=LABS.save))
    return JSONResponse({**lab.public(), "dropped": parsed["dropped"], "truncated": parsed["truncated"],
                         "scoring": score is not None})


@app.get("/api/artistlab/{lab_id}")
async def artistlab_get(lab_id: str) -> JSONResponse:
    return JSONResponse(_lab_or_404(lab_id).public())


@app.post("/api/artistlab/{lab_id}/mix")
async def artistlab_mix(lab_id: str, payload: dict = Body(default={})) -> JSONResponse:
    """Blend the starred artists, or the best-scoring ones, and keep improving."""
    lab = _lab_or_404(lab_id)
    if lab.status == "running":
        raise HTTPException(409, "這個實驗還在跑，等它跑完或先按停止")
    tried = [e.artists[0][0] for e in lab.entries if e.stage == "solo" and e.output]
    picked = [str(t) for t in (payload.get("pool") or []) if str(t) in tried]
    if not picked:
        picked = [e.artists[0][0] for e in lab.entries if e.stage == "solo" and e.star and e.output]
    if not picked:
        top = max(2, min(int(payload.get("top") or 8), 16))
        picked = [e.artists[0][0] for e in lab.ranked(("solo",))[:top]]
    if len(picked) < 2:
        raise HTTPException(400, "至少要兩位畫師才能組合：在上面打星，或放一張目標圖讓它自己排名")
    sizes = tuple(sorted({int(s) for s in (payload.get("sizes") or [2, 3])
                          if 2 <= int(s) <= artistlab.MAX_SIZE})) or (2, 3)
    lab.status = "running"
    LABS.save()
    submit, wait, score = _lab_callbacks(lab)
    _lab_spawn(lab, artistlab.run_mix(
        lab, picked[:16], count=max(2, min(int(payload.get("count") or 12), 40)), sizes=sizes,
        rounds=max(0, min(int(payload.get("rounds") or 0), 8)),
        per_round=max(2, min(int(payload.get("per_round") or 8), 20)),
        submit=submit, wait=wait, score=score,
        cancelled=lambda: lab.id in _lab_stop, save=LABS.save))
    return JSONResponse({**lab.public(), "pool": picked[:16], "scoring": score is not None})


@app.post("/api/artistlab/{lab_id}/star")
async def artistlab_star(lab_id: str, payload: dict = Body(default={})) -> JSONResponse:
    lab = _lab_or_404(lab_id)
    entry = lab.find(str(payload.get("key") or ""))
    if entry is None:
        raise HTTPException(404, "找不到這一格")
    entry.star = bool(payload.get("star"))
    LABS.save()
    return JSONResponse({"key": entry.key, "star": entry.star})


@app.post("/api/artistlab/{lab_id}/stop")
async def artistlab_stop(lab_id: str) -> JSONResponse:
    lab = _lab_or_404(lab_id)
    if lab.status == "running":
        _lab_stop.add(lab_id)
    return JSONResponse(lab.public())


# -- 自動逼近: generate, score, correct, again ---------------------------------

APPROACH = approach_mod.Store(config.OUTPUT_DIR / ".approach.json")
_approach_stop: set[str] = set()


def _approach_payload(run, arm, rnd) -> dict:
    """One candidate: the image tab's settings, with this round's prompt."""
    payload = {k: v for k, v in run.base.items() if k not in ("prompt", "negative", "seed", "batch")}
    payload.update({
        "prompt": rnd.prompt, "negative": rnd.negative, "batch": 1, "seed": -1,
        "init_image": run.original if arm.start_from_original else "",
        "denoise": rnd.denoise if arm.start_from_original and rnd.denoise else 1.0,
    })
    return payload


@app.post("/api/reverse/approach")
async def reverse_approach(image: UploadFile, base: str = Form("{}"), prompt: str = Form(""),
                           negative: str = Form(""), rounds: int = Form(5),
                           per_round: int = Form(2), target: float = Form(0.9),
                           from_original: str = Form("1"), denoise: float = Form(0.45),
                           benchmark: str = Form(""), tagger: str = Form("")) -> JSONResponse:
    """Start trying to make this picture again, round after round."""
    picture = await _read_picture(image)
    chosen, tagger_base = _tagger_or_400(tagger)
    try:
        settings = json.loads(base or "{}")
    except ValueError:
        raise HTTPException(400, "設定格式不對")
    if not isinstance(settings, dict):
        raise HTTPException(400, "設定格式不對")
    model = images.resolve(str(settings.get("model", "")), installed_checkpoints())
    if model is None:
        raise HTTPException(400, f"不認識的圖片模型：{settings.get('model')}")
    if not (image_status(model)["installed"] or on_cloud()):
        raise HTTPException(400, f"{model.label} 還沒下載。到「模型」分頁下載，或切到雲端 GPU。")
    if not prompt.strip():
        raise HTTPException(400, "起始提詞是空的 —— 先按上面的反推，或自己寫一段")

    loop = asyncio.get_running_loop()
    try:
        orig_guess = await loop.run_in_executor(None, tags.describe, picture, tagger_base)
        orig_vec = await loop.run_in_executor(None, tags.vector, picture, tagger_base)
        stop = await _blocked_by(picture, chosen, orig_guess)
    except ImportError:
        raise HTTPException(400, "缺少 onnxruntime 套件。跑一次 update.bat 或 install.bat。")
    if stop := stop + reverse.blocked_text(prompt):
        raise HTTPException(400, "這張圖看起來有未成年人物（" + "、".join(sorted(set(stop)))
                            + "）。這個 app 不做這類內容。")
    orig_style = reverse.style_signature(picture)
    orig_layout = approach_mod.structure_signature(picture)
    # With Kaloscope installed, "style" is its trained style vector rather
    # than the palette-and-lines measure, which cannot tell two hands apart.
    kbase = _kaloscope_base()
    orig_kalo = (await loop.run_in_executor(None, kaloscope.style, picture, kbase)
                 if kbase is not None else None)

    run = approach_mod.new_run(
        original="", base=settings, prompt=prompt.strip(), negative=negative.strip(),
        max_rounds=rounds, per_round=per_round, target=target,
        start_from_original=from_original.lower() in ("1", "true", "on", "yes"),
        denoise=denoise, benchmark=benchmark.lower() in ("1", "true", "on", "yes"),
        zero_negative=model.zero_negative, natural=model.tag_style == "natural")
    run.original = f"approach-{run.id}.png"
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    _prune_staged("approach-", {r.original for r in APPROACH.runs.values() if r.original})
    picture.convert("RGB").save(config.STAGING_DIR / run.original, "PNG")
    APPROACH.add(run)

    async def submit(arm, rnd) -> list[str]:
        jobs = []
        for _ in range(run.per_round):
            answer = await image_generate(_approach_payload(run, arm, rnd))
            jobs.append(json.loads(answer.body)["id"])
        return jobs

    async def wait(jobs: list[str]) -> dict:
        done = await approach_mod.poll_jobs(lib.get, jobs, lambda: run.id in _approach_stop)
        if run.id in _approach_stop:
            # Do not leave the rest of a stopped round in the queue.
            for job in jobs:
                record = lib.get(job)
                if record is not None and record.status == "queued":
                    lib.delete(job)
        return done

    async def score(output: str) -> dict:
        attempt = Image.open(config.OUTPUT_DIR / output)
        attempt.load()
        guess = await loop.run_in_executor(None, tags.describe, attempt, tagger_base)
        vec = await loop.run_in_executor(None, tags.vector, attempt, tagger_base)
        content = reverse.similarity(orig_vec, vec)
        diff = reverse.compare(orig_guess, guess, content)
        if orig_kalo is not None:
            style_score = kaloscope.similarity(
                orig_kalo, await loop.run_in_executor(None, kaloscope.style, attempt, kbase))
        else:
            style_score = reverse.style_similarity(orig_style, reverse.style_signature(attempt))
        return {"content": content,
                "style": style_score,
                "structure": approach_mod.structure_similarity(
                    orig_layout, approach_mod.structure_signature(attempt)),
                "missing": diff["missing"], "extra": diff["extra"]}

    async def go() -> None:
        try:
            await approach_mod.drive(run, submit=submit, wait=wait, score=score,
                                     cancelled=lambda: run.id in _approach_stop,
                                     save=APPROACH.save)
        except HTTPException as exc:          # a candidate was refused up front
            run.status, run.message = "error", str(exc.detail)
            APPROACH.save()
        finally:
            _approach_stop.discard(run.id)

    task = asyncio.create_task(go())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return JSONResponse(run.public())


@app.get("/api/reverse/approach")
async def reverse_approach_list() -> JSONResponse:
    runs = sorted(APPROACH.runs.values(), key=lambda r: -r.created)[:6]
    return JSONResponse({"runs": [r.public() for r in runs]})


@app.get("/api/reverse/approach/{run_id}")
async def reverse_approach_get(run_id: str) -> JSONResponse:
    run = APPROACH.runs.get(run_id)
    if run is None:
        raise HTTPException(404, "找不到這次逼近")
    return JSONResponse(run.public())


@app.post("/api/reverse/approach/{run_id}/stop")
async def reverse_approach_stop(run_id: str) -> JSONResponse:
    run = APPROACH.runs.get(run_id)
    if run is None:
        raise HTTPException(404, "找不到這次逼近")
    if run.status == "running":
        _approach_stop.add(run_id)
    return JSONResponse(run.public())


@app.get("/api/comic/layouts")
async def comic_layouts() -> JSONResponse:
    return JSONResponse(
        {
            "layouts": [comics.public(l) for l in comics.LAYOUTS],
            "help": comics.HELP,
            "shots": [list(pair) for pair in comics.SHOT_HINTS],
            "anchors": list(comics.ANCHORS),
            "max_panels": comics.MAX_PANELS,
            # Without a CJK-capable font the bubbles have to be skipped, so the
            # UI needs to know before the user types dialogue into them.
            "font": bool(comics.find_font(20)),
            "color_negative": comics.COLOR_NEGATIVE,
            # Restaging needs two downloads to do anything. Without them it
            # still "works" - it measures rectangles and then draws whatever
            # you typed, which looks exactly like the feature being broken.
            # So the requirements are stated before the upload, not after.
            "restage_ready": {
                "tagger": bool(tags.installed(config.MODELS_DIR)),
                "controlnet": bool(installed_controlnets("sdxl")),
            },
        }
    )


def resolve_layout(payload: dict):
    """A catalogue layout, or one measured off a page the user uploaded."""
    name = str(payload.get("layout", "four-grid"))
    if name == comics.CUSTOM_ID:
        try:
            aspect = float(payload.get("custom_aspect") or (2 / 3))
        except (TypeError, ValueError):
            # Comes from the client; a bad value is a 400, not a 500.
            aspect = 2 / 3
        return comics.custom_layout(payload.get("custom_panels") or [], aspect)
    return comics.get(name)


@app.post("/api/comic/restage")
async def comic_restage(
    page: UploadFile,
    character: UploadFile | None = None,
    outfit_from: str = Form("character"),
    reading: str = Form("ltr"),
    tagger: str = Form(""),
    defer: bool = Form(True),
) -> JSONResponse:
    """Read a page's panel layout and staging, ready to redraw with someone else.

    Nothing is generated here. It returns the detected panels, and for each one
    a suggested prompt built from the shot's own tags plus the new character's
    - so the whole thing lands in the comic editor as editable text rather than
    as a black box. Every tag is labelled with where it came from.
    """
    page_bytes = await page.read()
    if not page_bytes:
        raise HTTPException(400, "頁面圖片是空的")
    try:
        page_image = Image.open(io.BytesIO(page_bytes))
        page_image.load()
        page_image = page_image.convert("RGB")
    except Exception:
        raise HTTPException(400, "無法辨識這個頁面圖片")

    loop = asyncio.get_running_loop()
    found = await loop.run_in_executor(
        None, pagelayout.detect, page_image, 900,
        "rtl" if reading == "rtl" else "ltr",
    )
    result: dict = {
        "layout": found.public(),
        "panels": [],
        "character": None,
        "tagger_error": "",
        "outfit_from": "page" if outfit_from == "page" else "character",
        "controls": [],
        "controlnets": installed_controlnets("sdxl"),
    }
    if not found.boxes:
        result["tagger_error"] = found.note
        return JSONResponse(result)

    # Every panel's own crop is kept, so the new page can be guided by the old
    # one's actual composition and not merely by tags copied off it. This is
    # what turns "a similar scene" into "the same shot with someone else in it".
    result["controls"] = _save_controls(page_image, found.boxes)

    here = tags.installed(config.MODELS_DIR)
    chosen = tagger if tagger in here else (here[0] if here else "")
    if not chosen:
        result["tagger_error"] = (
            "分鏡切出來了，但要看懂每一格畫了什麼需要「看圖分析模型」"
            "（到「模型」分頁下載，約 380MB）。現在只會給你空的格子。"
            "（構圖參考圖已經留好了，即使沒有這個模型，用 ControlNet 一樣能複製分鏡。）"
        )
        result["panels"] = [{"scene": [], "prompt": ""} for _ in found.boxes]
        return JSONResponse(result)

    base = tags.folder(config.MODELS_DIR, chosen)
    look: list[str] = []
    outfit: list[str] = []
    if character is not None:
        char_bytes = await character.read()
        if char_bytes:
            try:
                char_image = Image.open(io.BytesIO(char_bytes))
                char_image.load()
            except Exception:
                raise HTTPException(400, "無法辨識這個角色圖片")
            try:
                guess = await loop.run_in_executor(None, tags.describe, char_image, base)
            except ImportError:
                result["tagger_error"] = (
                    "缺少 onnxruntime 套件，所以看不懂圖。關掉 app 跑一次 update.bat 就會裝好。"
                    "分鏡還是量好了。"
                )
                return JSONResponse(result)
            except Exception as exc:  # noqa: BLE001 - keep the layout we did get
                result["tagger_error"] = f"角色圖分析失敗：{type(exc).__name__}: {exc}"
                return JSONResponse(result)
            split = tags.split_tags([n for n, _ in guess.general])
            look = split["look"]
            outfit = split["outfit"]
            result["character"] = {
                **guess.public(),
                "look": [tags.to_prompt(t) for t in look],
                "outfit": [tags.to_prompt(t) for t in outfit],
                "dropped": [tags.to_prompt(t) for t in split["scene"] + split["drop"]],
            }

    # Tagging is ~2s per panel on CPU, so a nine-panel page is half a minute of
    # nothing happening. The layout itself takes under a second, so it is handed
    # back straight away under a token and the panels are fetched one at a time,
    # which gives the UI something real to show progress against.
    if defer:
        token = uuid.uuid4().hex[:16]
        _restage[token] = (time.time(), page_image, base, look, outfit,
                           result["outfit_from"], found.boxes)
        _sweep_restage()
        result["token"] = token
        result["panels"] = [None] * len(found.boxes)
        return JSONResponse(result)

    for box in found.boxes:
        result["panels"].append(
            await _read_panel(page_image, box, base, look, outfit,
                              result["outfit_from"])
        )
    return JSONResponse(result)


CONTROL_PREFIX = "ctrl-"
CONTROL_RE = re.compile(r"^ctrl-[0-9a-f]{12}-\d{2}\.png$")
# A control crop is only wanted for as long as the tab that made it is open.
CONTROL_TTL = 24 * 3600


def _save_controls(page_image: Image.Image, boxes: list) -> list[str]:
    """Stash each panel's own art, to guide the redraw of that same panel.

    Returns one entry per box, in box order, so index N of this list always
    belongs to panel N. A box too small to crop yields "" rather than shifting
    every later panel's reference onto the wrong rectangle.
    """
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - CONTROL_TTL
    for stale in config.STAGING_DIR.glob(f"{CONTROL_PREFIX}*.png"):
        try:
            if stale.stat().st_mtime < cutoff:
                stale.unlink(missing_ok=True)
        except OSError:
            pass
    group = uuid.uuid4().hex[:12]
    out: list[str] = []
    for index, box in enumerate(boxes[:99]):
        crop = pagelayout.crops(page_image, [box])
        if not crop:
            out.append("")
            continue
        name = f"{CONTROL_PREFIX}{group}-{index:02d}.png"
        try:
            crop[0].convert("RGB").save(config.STAGING_DIR / name, "PNG")
        except OSError:
            out.append("")
            continue
        out.append(name)
    return out


def control_path(name: str) -> Path | None:
    """The staged crop behind a name the client sent back, or None.

    The name makes a round trip through the browser, so it is matched against
    the exact shape this server writes rather than trusted - otherwise it is a
    path straight out of the staging folder.
    """
    if not CONTROL_RE.match(name or ""):
        return None
    path = config.STAGING_DIR / name
    return path if path.is_file() else None


@app.get("/api/comic/control/{name}")
async def comic_control(name: str) -> FileResponse:
    """The stashed crop, so the editor can show what each panel will follow."""
    path = control_path(name)
    if path is None:
        raise HTTPException(404, "找不到這張構圖參考圖（可能已經過期）")
    return FileResponse(path, media_type="image/png")


# token -> (when, page, tagger dir, look, outfit, outfit_from, boxes)
_restage: dict[str, tuple] = {}
RESTAGE_TTL = 20 * 60
RESTAGE_MAX = 4


def _sweep_restage() -> None:
    cutoff = time.time() - RESTAGE_TTL
    for key in [k for k, v in _restage.items() if v[0] < cutoff]:
        _restage.pop(key, None)
    while len(_restage) > RESTAGE_MAX:
        _restage.pop(min(_restage, key=lambda k: _restage[k][0]), None)


async def _read_panel(page_image, box, base, look, outfit, outfit_from) -> dict:
    """Tag one panel and turn it into a prompt for the new character."""
    blank = {"scene": [], "outfit": [], "dropped": [], "rating": "",
             "no_people": False, "prompt": ""}
    # crops() skips a degenerate box, so panels are paired to rectangles
    # explicitly - zipping the two lists would shift every later panel's prompt
    # onto the wrong rectangle whenever one crop was dropped.
    crop = pagelayout.crops(page_image, [box])
    if not crop:
        return {**blank, "note": "這一格太小，讀不出內容"}
    try:
        guess = await asyncio.get_running_loop().run_in_executor(
            None, tags.describe, crop[0], base
        )
    except Exception as exc:  # noqa: BLE001 - a failed panel must not lose the layout
        return {**blank, "note": f"這一格分析失敗：{type(exc).__name__}"}

    split = tags.split_tags([n for n, _ in guess.general])
    # The shot keeps its blocking; the character brings their own face. A
    # character name detected on the page is always dropped - that is the
    # original cast, and replacing them is the entire point.
    # An establishing shot with nobody in it must not have a character pasted
    # into it - "no humans, blue eyes, long hair" argues with itself, and the
    # model settles the argument by drawing a person. Their clothes do it just
    # as surely as their face, so an empty panel takes neither: it keeps only
    # what the page itself had.
    empty = any(n in ("no_humans", "scenery") for n, _ in guess.general)
    pieces = list(split["scene"])
    if empty:
        pieces += split["outfit"]
    else:
        pieces = look + pieces
        pieces += (outfit or split["outfit"]) if outfit_from == "character" else split["outfit"]
    seen: set[str] = set()
    ordered = [t for t in pieces if not (t in seen or seen.add(t))]
    return {
        "scene": [tags.to_prompt(t) for t in split["scene"]],
        "outfit": [tags.to_prompt(t) for t in split["outfit"]],
        "dropped": [tags.to_prompt(t) for t in split["look"] + split["drop"]]
        + [tags.to_prompt(n) for n, _ in guess.characters],
        "rating": guess.rating,
        "no_people": empty,
        "note": "這格沒有人物，所以沒有套用角色外觀" if empty else "",
        "prompt": ", ".join(tags.to_prompt(t) for t in ordered),
    }


@app.post("/api/comic/restage/{token}/panel/{index}")
async def restage_panel(token: str, index: int,
                        payload: dict = Body(default={})) -> JSONResponse:
    """Read one panel of a page a previous restage call measured."""
    staged = _restage.get(token)
    if staged is None:
        raise HTTPException(400, "這次的分析已經過期了，請重新上傳一次頁面")
    when, page_image, base, look, outfit, outfit_from, boxes = staged
    if not 0 <= index < len(boxes):
        raise HTTPException(404, "沒有這一格")
    # The switch can be flipped after the fact without re-uploading anything.
    # A body of `null` arrives as None rather than as the default, so the shape
    # is checked instead of assumed.
    payload = payload if isinstance(payload, dict) else {}
    if payload.get("outfit_from") in ("character", "page"):
        outfit_from = str(payload["outfit_from"])
    _restage[token] = (time.time(), page_image, base, look, outfit, outfit_from, boxes)
    return JSONResponse(
        {"index": index,
         "panel": await _read_panel(page_image, boxes[index], base, look,
                                    outfit, outfit_from)}
    )


@app.post("/api/comic/generate")
async def comic_generate(payload: dict = Body(...)) -> JSONResponse:
    model = images.resolve(str(payload.get("model", "")), installed_checkpoints())
    if model is None:
        raise HTTPException(400, f"不認識的圖片模型：{payload.get('model')}")
    if model.loader != "checkpoint":
        # The page builder chains SDXL-specific pieces (regional prompts,
        # ControlNet per panel); none of them exist for the newer families.
        raise HTTPException(400, f"漫畫模式目前只支援 SDXL 系的底模，{model.label} 不行。"
                                 "換一個 SDXL 系的底模，或用一般模式一張一張生。")
    state = image_status(model)
    if not (state["installed"] or on_cloud()):
        raise HTTPException(
            400,
            f"{model.label} 還沒下載完（缺 {', '.join(state['missing'][:3])}）。"
            "請到「模型」分頁下載，或改選已安裝的。",
        )
    layout = resolve_layout(payload)
    if layout is None:
        raise HTTPException(400, f"不認識的分鏡：{payload.get('layout')}")

    panels = [str(p or "") for p in (payload.get("panels") or [])][: layout.count]
    shared = str(payload.get("shared", ""))
    if not any(p.strip() for p in panels) and not shared.strip():
        raise HTTPException(400, "每一格都是空的 —— 至少寫一格要畫什麼，或填共用提詞")
    for text in [*panels, shared]:
        if complaint := prompts.weights_ok(text):
            raise HTTPException(400, complaint)

    settings = images.ImageSettings.from_dict(
        {
            **images.defaults_for(model).to_dict(),
            **{k: v for k, v in payload.items() if v is not None},
            "batch": 1,
            "loras": parse_image_loras(payload.get("loras") or []),
        }
    )
    if settings.upscaler and settings.upscaler not in installed_upscalers():
        raise HTTPException(400, f"還沒下載放大模型 {settings.upscaler}，請到「模型」分頁下載")

    # Composition references, one per panel, produced by a restage. Anything
    # that is not a crop this server wrote is dropped rather than refused: a
    # stale reference should cost that panel its guide, not the whole page.
    controls: list[str] = []
    if settings.controlnet and controlnets.family_of(settings.controlnet) != "sdxl":
        raise HTTPException(400, "漫畫頁只能用 SDXL 的 ControlNet（Anima 的 ControlNet-LLLite 目前只在單張生圖用）。")
    if settings.controlnet:
        if settings.controlnet not in installed_controlnets():
            raise HTTPException(
                400,
                f"還沒下載 ControlNet 模型 {settings.controlnet}，請到「模型」分頁下載",
            )
        raw = [str(c or "") for c in (payload.get("controls") or [])][: layout.count]
        controls = [c if control_path(c) else "" for c in raw]
        if raw and not any(controls):
            raise HTTPException(
                400,
                "構圖參考圖都不見了（超過保存時間，或 app 重開過）。"
                "請回到「分鏡克隆」重新上傳一次原稿。",
            )

    full_color = bool(payload.get("full_color", True))
    negative = comics.negative_for(
        str(payload["negative"]) if "negative" in payload else model.negative,
        full_color=full_color,
        # Lettering is drawn afterwards, so the model is told not to attempt it -
        # unless the user wants the model's own (unreadable) sound effects.
        draw_text=not bool(payload.get("model_text", False)),
    )
    seed = int(payload.get("seed", -1))
    bubbles = payload.get("bubbles") or []

    record = library.Record(
        id=uuid.uuid4().hex[:12],
        model_id=model.id,
        kind="comic",
        prompt=" / ".join(p.strip() for p in panels if p.strip()) or shared,
        prompt_raw=" / ".join(panels),
        negative=negative,
        negative_custom=True,
        seed=seed if seed >= 0 else random.randint(0, 2**31 - 1),
        tier=layout.label,
        length=layout.count,
        loras=[f"{n}:{m}" for n, m, _ in settings.loras],
        settings={
            **settings.to_dict(),
            "layout": layout.id,
            "custom_panels": [
                {"x": p.x, "y": p.y, "w": p.w, "h": p.h} for p in layout.panels
            ] if layout.id == comics.CUSTOM_ID else [],
            "custom_aspect": layout.aspect,
            "panels": panels,
            "controls": controls,
            "shared": shared,
            "bubbles": bubbles,
            "full_color": full_color,
            "use_prefix": bool(payload.get("use_prefix", True)),
            "gutter": max(0, min(int(payload.get("gutter", 18)), 80)),
            "border": max(0, min(int(payload.get("border", 5)), 20)),
            "page_width": max(768, min(int(payload.get("page_width", 1600)), 3000)),
        },
    )
    record.target = cloud.state.target
    if record.target == "cloud":
        cloud.touch()
    lib.add(record)
    queue.put_nowait((record.id, b""))
    return JSONResponse(public(record))


@app.post("/api/comic/preview")
async def comic_preview(payload: dict = Body(...)) -> FileResponse:
    """The page with placeholder panels, so the layout can be judged instantly.

    Rendering four panels takes minutes; deciding whether the dialogue fits
    should not. This draws the real geometry and the real lettering with grey
    boxes where the art will go.
    """
    layout = resolve_layout(payload)
    if layout is None:
        raise HTTPException(400, f"不認識的分鏡：{payload.get('layout')}")
    bubbles = [
        [comics.Bubble(text=str(b.get("text", "")), at=str(b.get("at", "top-left")))
         for b in (row or []) if str(b.get("text", "")).strip()]
        for row in (payload.get("bubbles") or [])
    ]
    style = comics.PageStyle(
        gutter=max(0, min(int(payload.get("gutter", 18)), 80)),
        border=max(0, min(int(payload.get("border", 5)), 20)),
        width=900,
    )
    page = comics.compose(layout, [], bubbles, style)
    # Returned as bytes rather than written to a shared filename: this fires on
    # every keystroke in a dialogue box, so two overlapping requests would
    # truncate each other's file mid-read, and the file outlived every sweep.
    buf = io.BytesIO()
    page.save(buf, "PNG")
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/prompt/preview")
async def prompt_preview(payload: dict = Body(...)) -> JSONResponse:
    """What a wildcard prompt will actually expand to, before spending a GPU on it."""
    text = str(payload.get("prompt", ""))
    count = max(1, min(int(payload.get("count", 3)), 16))
    return JSONResponse(
        {
            "has_wildcards": prompts.has_wildcards(text),
            "samples": prompts.preview(text, count, seed=int(payload.get("seed", 0))),
            "warning": prompts.weights_ok(text),
        }
    )


# -- health & files ----------------------------------------------------------


# The ComfyUI this app started, if it started one. Two of them would both try
# to take the whole graphics card, and the second would die of an out-of-memory
# error that looks like a model problem. ComfyUI takes a minute or two to
# answer, and the button comes back on a page reload, so "is it already up?"
# cannot be answered by asking it.
_started_comfy: subprocess.Popen | None = None
# The "is it up?" check awaits, so without this two clicks - or a click and a
# retry - can both get past it and each spawn a ComfyUI. Two of them fight over
# the card and the second one usually dies on the port, which reads as "the
# button does not work".
_comfy_start_lock = asyncio.Lock()


# -- WanGP: a separate app for "picture in, finished video out" ----------------

_wangp_lock = asyncio.Lock()


@app.get("/api/wangp")
async def wangp_status() -> JSONResponse:
    return JSONResponse({**wangp.status(config.REPO), "windows": os.name == "nt"})


@app.post("/api/wangp/{action}")
async def wangp_run(action: str) -> JSONResponse:
    """Open a console running wangp-windows.ps1. Install and update ask
    questions there, so they cannot run hidden behind this page."""
    if action not in wangp.ACTIONS:
        raise HTTPException(404, "沒有這個動作")
    if os.name != "nt":
        raise HTTPException(400, "一鍵安裝／啟動只做了 Windows 版。其他系統照 WanGP 官方說明裝："
                                 + wangp.HOME)
    if not ((config.REPO / wangp.SCRIPT).is_file() and (config.REPO / wangp.LAUNCHER).is_file()):
        raise HTTPException(400, "找不到 wangp-windows.ps1 或 wangp.bat。先更新這個 app（update.bat）。")
    async with _wangp_lock:
        state = wangp.status(config.REPO)
        if action == "start":
            if state["running"]:
                return JSONResponse({"already": True, "url": wangp.URL, "message": "WanGP 已經在跑了。"})
            if not state["ready"]:
                raise HTTPException(400, "WanGP 還沒裝好，先按「安裝」。")
        if action == "update" and not state["installed"]:
            raise HTTPException(400, "WanGP 還沒裝，先按「安裝」。")
        try:
            # CREATE_NEW_CONSOLE: the script asks questions and shows progress
            # there, and it has to outlive this request.
            subprocess.Popen(wangp.command(config.REPO, action), cwd=str(config.REPO),
                             creationflags=0x00000010)
        except OSError as exc:
            raise HTTPException(500, f"叫不動 PowerShell：{exc}") from exc
    said = {"install": "開了一個黑視窗在安裝 WanGP，照它的問題回答。要一段時間，裝好會問你要不要啟動。",
            "start": "開了一個黑視窗在啟動 WanGP（第一次比較久），好了會自動開瀏覽器。",
            "update": "開了一個黑視窗在更新 WanGP，照它的選單選 1。"}[action]
    return JSONResponse({"started": True, "url": wangp.URL, "message": said})


@app.post("/api/comfy/start")
async def comfy_start() -> JSONResponse:
    """Start ComfyUI, so the user never has to find a file to double-click.

    Only when it is where this project's own installer puts it and there is an
    interpreter to run it with. Anywhere else, the honest answer is the advice
    text, not a guess at a command line.
    """
    global _started_comfy

    found = comfyboot.find()
    if not found.startable:
        raise HTTPException(400, comfyboot.advice(found, config.COMFY_URL))
    # Held across the whole check-then-spawn, not just the spawn: the check
    # itself awaits, and that gap is the race.
    async with _comfy_start_lock:
        try:
            await client.node_classes(refresh=True)
            return JSONResponse({"already": True, "message": "ComfyUI 本來就在跑了。"})
        except Exception:  # noqa: BLE001 - not running is the expected case here
            pass
        if _started_comfy is not None and _started_comfy.poll() is None:
            # Booting, not dead. Starting a second one here is how you get two
            # processes fighting over the card.
            return JSONResponse({
                "already": True,
                "message": "已經在啟動了，它還在載入 —— 第一次會花一兩分鐘。"
                           "上面那條橫幅載好之後會自己消失。",
            })
        try:
            _started_comfy = await asyncio.to_thread(
                comfyboot.start, found, config.COMFY_ARGS, config.COMFY_URL)
        except comfyboot.StartError as exc:
            raise HTTPException(400, str(exc)) from exc
    return JSONResponse({
        "already": False,
        "message": "開起來了。第一次載入模型會花一兩分鐘 —— "
                   "上面那條橫幅會自己消失，消失了就可以按生成。",
        "comfy": str(found.comfy),
    })


# -- self-test -------------------------------------------------------------------
# One small picture or one second of video per installed model, through the
# same submit functions and worker the pages use. See selftest.py.

SELFTEST = selftest.Store(config.OUTPUT_DIR / ".selftest.json")
_selftest_stop: set[str] = set()
# Seconds to let ComfyUI act on /free before the next case is queued.
SELFTEST_SETTLE = 3.0


def _selftest_tier(model: registry.ModelDef) -> str:
    """The smallest picture this model offers: the test is "does it run", not "how good"."""
    return min(model.tiers, key=lambda t: workflow.tier_budget(model, t))


def _selftest_cases(kinds: set[str], only: set[str] | None = None) -> list[selftest.Case]:
    cases: list[selftest.Case] = []
    if "image" in kinds:
        known = {m.file.name for m in images.IMAGE_MODELS}
        catalogue = list(images.IMAGE_MODELS) + [
            images.custom_model(n) for n in installed_checkpoints() if n not in known]
        for m in catalogue:
            if (only and m.id not in only) or not image_status(m)["installed"]:
                continue
            w, h = m.sizes.get(m.default_size, (1024, 1024))
            what = "改圖" if m.loader == "qwen_edit" else "文生圖"
            cases.append(selftest.Case("image", m.id, m.label, f"{what} {w}×{h} · {m.steps} 步",
                                       vram_hint_gb=m.vram_gb, bytes_hint=m.download_bytes))
    if "video" in kinds:
        for m in registry.runnable():
            if (only and m.id not in only) or not models.model_status(m)["installed"]:
                continue
            params = config.params_for(m, lightning=bool(m.lightning))
            frames = workflow.frames_for_seconds(selftest.VIDEO_SECONDS, params.fps)
            if m.family == "minimax_h3":
                # Its graph snaps the length up onto H3's own 17n+5 grid;
                # say what will come out, not what was asked for.
                frames = workflow.h3_length(workflow.seconds_for_frames(frames, params.fps))
            seconds = round(frames / params.fps, 1) if params.fps else selftest.VIDEO_SECONDS
            fast = "（加速）" if m.lightning else ""
            cases.append(selftest.Case(
                "video", m.id, m.label,
                f"圖生影片 {_selftest_tier(m)} · {frames} 幀（約 {seconds:g} 秒）· {params.steps} 步{fast}",
                vram_hint_gb=m.vram_gb, bytes_hint=m.download_bytes))
    return selftest.order(cases)


def _selftest_picture(run: selftest.Run) -> bytes:
    """What the video cases animate: a picture this run made, else a drawn one."""
    for case in run.cases:
        if case.kind == "image" and case.status == "ok" and case.output:
            path = config.OUTPUT_DIR / case.output
            if path.is_file():
                return path.read_bytes()
    from PIL import ImageDraw

    picture = Image.new("RGB", (832, 480))
    draw = ImageDraw.Draw(picture)
    for y in range(480):
        shade = int(90 + 120 * y / 480)
        draw.line([(0, y), (832, y)], fill=(shade // 2, shade // 2 + 30, shade + 30))
    draw.rectangle([0, 340, 832, 480], fill=(60, 110, 70))
    draw.ellipse([560, 70, 680, 190], fill=(250, 220, 140))
    buf = io.BytesIO()
    picture.save(buf, "PNG")
    return buf.getvalue()


async def _selftest_env() -> dict:
    """The machine as ComfyUI sees it, written onto the run."""
    env: dict = {"comfy_args": config.COMFY_ARGS}
    try:
        stats = await client.system_stats()
    except Exception:  # noqa: BLE001 - the run itself reports a ComfyUI that is down
        return env
    system = stats.get("system") or {}
    _, v_total, _, r_total = selftest.memory_in_use(stats)
    devices = stats.get("devices") or []
    gpus = [d for d in devices if d.get("type") == "cuda"] or devices
    argv, args = list(system.get("argv") or [])[1:], comfy_launch_args(system)
    env.update({
        "gpu": str((gpus[0] if gpus else {}).get("name", "")).split(" : ")[0].replace("cuda:0 ", ""),
        "vram_gb": selftest.gib(v_total), "ram_gb": selftest.gib(r_total),
        "comfy": str(system.get("comfyui_version", "")),
        "torch": str(system.get("pytorch_version", "")),
        "comfy_args": " ".join(args) if argv else config.COMFY_ARGS,
    })
    return env


async def _selftest_submit(run: selftest.Run, case: selftest.Case) -> str:
    try:
        if case.kind == "image":
            model = images.resolve(case.model_id, installed_checkpoints())
            if model is None:
                raise ValueError(f"不認識的圖片模型：{case.model_id}")
            payload: dict = {"model": case.model_id, "seed": selftest.SEED, "batch": 1,
                             "prompt": (selftest.TAG_PROMPT if model.tag_style == "danbooru"
                                        else selftest.PHOTO_PROMPT),
                             # The model's own negative, then the test's.
                             "negative": ", ".join(p for p in (model.negative, selftest.SAFE_NEGATIVE) if p)}
            if model.loader == "qwen_edit":
                # An edit model needs something to edit.
                name = f"selftest-{run.id}.png"
                config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
                (config.STAGING_DIR / name).write_bytes(_selftest_picture(run))
                payload.update(prompt=selftest.EDIT_PROMPT, init_image=name)
            answer = await image_generate(payload)
            return json.loads(answer.body)["id"]
        model = registry.get(case.model_id)
        if model is None:
            raise ValueError(f"不認識的模型：{case.model_id}")
        params = config.params_for(model, lightning=bool(model.lightning))
        record = submit(
            _selftest_picture(run), prompt=selftest.VIDEO_PROMPT, negative="",
            source="自我檢測", model=model, tier=_selftest_tier(model),
            length=workflow.frames_for_seconds(selftest.VIDEO_SECONDS, params.fps),
            seed=selftest.SEED, lightning=bool(model.lightning), loras=[],
            settings={"interpolate": 1, "interpolate_model": "", "upscaler": ""},
        )
        return record.id
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc


async def _selftest_go(run: selftest.Run) -> None:
    async def before(_case: selftest.Case) -> None:
        # Unload the last model so this one is timed from a cold start, the way
        # it is the first time someone picks it. Acted on while ComfyUI is idle.
        try:
            await client.free()
            await asyncio.sleep(SELFTEST_SETTLE)
        except Exception:  # noqa: BLE001 - an older ComfyUI without /free still runs the test
            pass

    async def sample() -> dict | None:
        try:
            return await client.system_stats()
        except Exception:  # noqa: BLE001
            return None

    async def alive() -> bool:
        return await sample() is not None

    async def interrupt() -> None:
        try:
            await client.interrupt()
        except Exception:  # noqa: BLE001
            pass

    try:
        await selftest.drive(
            run,
            submit=lambda case: _selftest_submit(run, case),
            job=lib.get, sample=sample, interrupt=interrupt, alive=alive,
            cancelled=lambda: run.id in _selftest_stop, save=SELFTEST.save, before=before)
    except Exception as exc:  # noqa: BLE001 - never leave a run that says "running" forever
        traceback.print_exc()
        run.status, run.message = "error", f"檢測本身出錯：{type(exc).__name__}: {exc}"
        SELFTEST.save()
    finally:
        _selftest_stop.discard(run.id)


@app.get("/api/selftest")
async def selftest_get() -> JSONResponse:
    latest = SELFTEST.latest()
    plan = _selftest_cases({"image", "video"})
    return JSONResponse({
        "run": latest.public() if latest else None,
        "plan": [{"kind": c.kind, "model_id": c.model_id, "label": c.label, "detail": c.detail}
                 for c in plan],
        "target": cloud.state.target,
    })


@app.post("/api/selftest")
async def selftest_start(payload: dict = Body(default={})) -> JSONResponse:
    if on_cloud():
        raise HTTPException(400, "自我檢測只測這台電腦。先把頁首的「在哪裡跑」切回本機。")
    if SELFTEST.running():
        raise HTTPException(409, "已經在檢測了，等它跑完或按停止。")
    if running or queue.qsize():
        raise HTTPException(409, "還有工作在跑或排隊。等它們跑完再檢測，時間和顯存的數字才不會混在一起。")
    kinds = {k for k in (payload.get("kinds") or ["image", "video"]) if k in ("image", "video")}
    only = {str(m) for m in (payload.get("models") or [])} or None
    cases = _selftest_cases(kinds, only)
    if not cases:
        raise HTTPException(400, "沒有已下載的模型可以測。先到「模型」分頁下載一個。")
    try:
        await client.system_stats()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, comfy_client.explain(exc, config.COMFY_URL))
    run = SELFTEST.add(selftest.new_run(cases, await _selftest_env()))
    task = asyncio.create_task(_selftest_go(run))
    _background.add(task)
    task.add_done_callback(_background.discard)
    return JSONResponse(run.public())


@app.post("/api/selftest/stop")
async def selftest_stop() -> JSONResponse:
    run = SELFTEST.running()
    if run is not None:
        _selftest_stop.add(run.id)
    return JSONResponse({"run": run.public() if run else None})


@app.get("/api/health")
async def health() -> JSONResponse:
    try:
        classes = await client.node_classes()
        comfy_ok, detail = True, f"{len(classes)} node types"
        comfy_where = None
    except Exception:  # noqa: BLE001
        # The header shows this. "ComfyUI is not running, start it like this"
        # belongs there more than a Python class name does - and the "like
        # this" has to name files this install actually has, which means
        # looking rather than guessing.
        comfy_where = comfyboot.find()
        comfy_ok = False
        detail = comfyboot.advice(comfy_where, config.COMFY_URL)
    installed = [m.id for m in registry.MODELS if models.model_status(m)["installed"]]
    return JSONResponse(
        {
            "comfy": {"url": config.COMFY_URL, "ok": comfy_ok, "detail": detail,
                      **({"install": comfy_where.public()} if comfy_where else {})},
            "models_dir": str(config.MODELS_DIR),
            "installed": installed,
            "default_model": effective_default().id,
            "lightning_default": config.LIGHTNING,
            "gpu": await gpu_info(),
            "library": lib.stats(),
            "civitai_key": bool(civitai.api_key()),
            "comfy_args": config.COMFY_ARGS,
            "target": cloud.state.target,
        }
    )


def _serve(folder: Path, name: str) -> FileResponse:
    path = (folder / name).resolve()
    if not path.is_file() or folder.resolve() not in path.parents:
        raise HTTPException(404, "沒有這個檔案")
    return FileResponse(path)


@app.get("/outputs/{name}")
async def output(name: str) -> FileResponse:
    return _serve(config.OUTPUT_DIR, name)


@app.get("/thumbs/{name}")
async def thumb(name: str) -> FileResponse:
    return _serve(lib.thumbs, name)


# -- character LoRA training ---------------------------------------------------
# The app prepares and checks the dataset and writes the config; the trainer
# itself runs outside, on the user's GPU. See training.py for why that line is
# drawn there rather than wrapping a trainer this project has never executed.


@app.get("/api/training")
async def training_meta() -> JSONResponse:
    return JSONResponse({
        "trainers": [
            {"id": t.id, "label": t.label, "trains": list(t.trains),
             "repo": t.repo, "vram_gb": t.vram_gb, "why": t.why,
             "claim": (claims.get(t.claim_id).public() if claims.get(t.claim_id) else None)}
            for t in training.TRAINERS.values()
        ],
        "recipes": [
            {"arch": r.arch, "zh": r.zh, "trainer": r.trainer_id,
             "network_dim": r.network_dim, "network_alpha": r.network_alpha,
             "learning_rate": r.learning_rate, "optimizer": r.optimizer,
             "resolution": r.resolution, "repeats": r.repeats,
             "epochs": r.epochs, "batch_size": r.batch_size, "note": r.note,
             "claim": (claims.get(r.claim_id).public() if claims.get(r.claim_id) else None)}
            for r in training.RECIPES.values()
        ],
        "shot_mix": [{"key": m.key, "zh": m.zh, "share": m.share, "why": m.why}
                     for m in training.SHOT_MIX],
        "claims": claims.public(),
    })


@app.post("/api/training/plan")
async def training_plan(payload: dict = Body(default={})) -> JSONResponse:
    """How many images of which framing, for a target set size."""
    payload = payload if isinstance(payload, dict) else {}
    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    return JSONResponse({"count": max(0, count), "plan": training.plan_for(max(0, count))})


@app.post("/api/training/caption")
async def training_caption(payload: dict = Body(default={})) -> JSONResponse:
    """One caption in the shape the recipes expect."""
    payload = payload if isinstance(payload, dict) else {}
    trigger = str(payload.get("trigger") or "")
    text = training.caption_for(
        trigger,
        shot=str(payload.get("shot") or ""), hair=str(payload.get("hair") or ""),
        eyes=str(payload.get("eyes") or ""),
        expression=str(payload.get("expression") or ""),
        wearing=str(payload.get("wearing") or ""),
        setting=str(payload.get("setting") or ""),
        light=str(payload.get("light") or ""))
    return JSONResponse({"caption": text, "trigger_problem": training.check_trigger(trigger)})


@app.post("/api/training/check")
async def training_check(payload: dict = Body(default={})) -> JSONResponse:
    """Read a training folder off disk and say what is wrong with it.

    The folder is whatever the user typed. This app is local and already reads
    the reference-art folders the same way; nothing is uploaded anywhere.
    """
    payload = payload if isinstance(payload, dict) else {}
    folder = Path(str(payload.get("folder") or "").strip()).expanduser()
    trigger = str(payload.get("trigger") or "")
    arch = str(payload.get("arch") or "sdxl")
    if not str(folder):
        raise HTTPException(400, "要先給一個資料夾")
    if not folder.is_dir():
        raise HTTPException(404, f"找不到這個資料夾：{folder}")
    samples = training.read_dataset(folder)
    findings = training.check_dataset(samples, trigger=trigger, arch=arch)
    recipe = training.RECIPES.get(arch) or training.RECIPES["sdxl"]
    usable = [s for s in samples if s.width and s.height]
    return JSONResponse({
        "folder": str(folder),
        "count": len(usable),
        "samples": [s.public() for s in samples[:200]],
        "truncated": len(samples) > 200,
        "health": training.summary(findings),
        "steps": recipe.steps_for(len(usable)),
        "plan": training.plan_for(len(usable) or 30),
    })


@app.post("/api/training/config")
async def training_config(payload: dict = Body(default={})) -> JSONResponse:
    """The config file text and the command that runs it."""
    payload = payload if isinstance(payload, dict) else {}
    arch = str(payload.get("arch") or "sdxl")
    if arch not in training.RECIPES:
        raise HTTPException(400, f"不認識的架構：{arch}")
    trigger = str(payload.get("trigger") or "").strip()
    if problem := training.check_trigger(trigger):
        raise HTTPException(400, problem)
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(payload.get("name") or trigger)).strip("_")
    if not name:
        raise HTTPException(400, "輸出名稱不能是空的")
    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    override = str(payload.get("trainer") or "")
    if override:
        if override not in training.TRAINERS:
            raise HTTPException(400, f"不認識的訓練器：{override}")
        if arch not in training.TRAINERS[override].trains:
            raise HTTPException(
                400, f"{training.TRAINERS[override].label} 不訓 {arch}")
    job = training.TrainJob(
        trigger=trigger, arch=arch,
        dataset_dir=str(payload.get("dataset_dir") or ""),
        output_dir=str(payload.get("output_dir") or ""),
        output_name=name,
        base_model=str(payload.get("base_model") or ""),
        image_count=max(0, count),
        trainer_override=override,
    )
    return JSONResponse(training.config_for(job))


app.mount("/static", StaticFiles(directory=STATIC), name="static")
# Reference art is served straight off disk. It never leaves the machine - the
# whole app is local - and the paths are content hashes under a per-character
# folder, so there is nothing to guess at.
config.REFS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/refs", StaticFiles(directory=config.REFS_DIR), name="refs")


@app.get("/")
async def index() -> HTMLResponse:
    # no-cache: update.bat replaces this file, and the page must not come back
    # from the browser's cache as the version from before the update.
    return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-cache"})
