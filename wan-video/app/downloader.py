"""Downloads model files into the ComfyUI models tree, resumably.

Runs as a single background task so two downloads never fight for bandwidth.
Progress is polled by the UI rather than pushed, which keeps this simple and
survives a page reload.
"""

from __future__ import annotations

import asyncio
import errno
import shutil
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

import registry
from registry import ModelDef, ModelFile

CHUNK = 1 << 20  # 1 MiB
HF = "https://huggingface.co"
# Sample images sit beside the weights as <weights>.preview.jpg. ComfyUI's own
# asset browser uses the same convention (<name>.<ext> next to the model), so a
# preview fetched here also shows up if the user opens ComfyUI directly.
PREVIEW_SUFFIX = ".preview.jpg"
MAX_PREVIEW_BYTES = 4 << 20
UA = "wan-video/1.0 (+local ComfyUI front-end)"


@dataclass(frozen=True)
class RemoteFile:
    """A file to fetch from an arbitrary URL, e.g. a CivitAI LoRA.

    Mirrors the parts of ModelFile the fetcher uses, so both kinds flow through
    the same queue, resume logic and progress reporting. `size` may be 0 when
    the source does not tell us up front; the fetcher then trusts Content-Length
    instead of failing the size check.
    """

    url: str
    folder: str
    name: str
    size: int = 0
    headers: tuple[tuple[str, str], ...] = ()
    label: str = ""

    @property
    def header_dict(self) -> dict:
        return dict(self.headers)


def url_for(file: ModelFile | RemoteFile) -> str:
    if isinstance(file, RemoteFile):
        return file.url
    return f"{HF}/{file.repo}/resolve/main/{file.path}"


def hf_token() -> str:
    """Read on every call, so pasting the token in settings works immediately.

    Same reasoning as civitai.api_key(): caching it at import time is what makes
    a settings box feel broken, because the value the process is using is not
    the value the user just saved.
    """
    return (os.environ.get("HF_TOKEN") or "").strip()


KEY_HOSTS = ("civitai.com",)


def key_host(url: str) -> bool:
    """May a CivitAI key be sent to this URL? https to civitai.com only."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in KEY_HOSTS)


def headers_for(file: ModelFile | RemoteFile) -> dict:
    """Auth for the request, if the destination needs any.

    Most Hugging Face repos are anonymous, but a *gated* one - LTX-2.5 is the
    first in this catalogue - answers 401 without a token even though the file
    is free. The token goes only to huggingface.co: a RemoteFile can point
    anywhere, and attaching the user's token to an arbitrary host would leak it.
    """
    if isinstance(file, RemoteFile):
        headers = file.header_dict
        if not key_host(file.url):
            # The URL of a CivitAI download comes from the page. The key that
            # rides with it is CivitAI's, so it goes to CivitAI and nowhere
            # else - whatever the page sent (aiohttp already drops it on a
            # redirect to another host).
            headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        return headers
    token = hf_token()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _auth_error(file: ModelFile | RemoteFile, status: int) -> str:
    """Say which key is missing and what to do, not just "needs an API key".

    The two sources need different things and the fix is different for each, so
    one generic message sends the user to the wrong settings box.
    """
    if isinstance(file, RemoteFile):
        return (f"HTTP {status}：這個來源需要有效的 API key（{file.name}）。"
                "如果是 CivitAI，到「設定」分頁貼上 CivitAI API key。")
    if not hf_token():
        return (f"HTTP {status}：`{file.repo}` 是 Hugging Face 的**閘門式**"
                "（gated）倉庫，要登入才能下載。"
                "到「設定」分頁貼上 Hugging Face access token，"
                f"並先到 https://huggingface.co/{file.repo} 按一次同意授權。")
    return (f"HTTP {status}：token 有了但 `{file.repo}` 還是拒絕。"
            f"多半是還沒在 https://huggingface.co/{file.repo} 頁面上按同意授權 —— "
            "gated 倉庫兩件事都要做。也可能是 token 沒有 read 權限。")


class _Busy(Exception):
    """The server said "not now" (429, 5xx): worth waiting and asking again."""

    def __init__(self, status: int, wait: float) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.wait = wait


# Hugging Face and CivitAI both answer a busy moment with 429 or a 5xx. Every
# one of those used to end the whole download on the spot, in English.
BUSY = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
ATTEMPTS = 6


def _retry_after(response, attempt: int) -> float:
    """The server's Retry-After when it gives one (seconds form), capped."""
    try:
        said = float(response.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        said = 0.0
    return min(max(said, 2.0 ** attempt), 120.0)


def _http_error(file, status: int) -> str:
    """A refusal that waiting will not fix, in words."""
    if status == 404:
        return (f"HTTP 404：伺服器上找不到 {file.name}。可能是作者改了檔名或刪掉了；"
                "到模型頁面確認，或等這個 app 更新。")
    if status == 410:
        return f"HTTP 410：{file.name} 已經被下架了。"
    return f"HTTP {status}：伺服器拒絕下載 {file.name}。"


# Left free on top of what a download needs: ComfyUI writes temp files and
# Windows misbehaves on a full system drive. A judgement, not a measurement.
HEADROOM = 2 * 1024 ** 3


class NotEnoughSpace(RuntimeError):
    """Refused before starting, instead of failing at 90% after an hour."""

    def __init__(self, need: int, free: int, where: Path) -> None:
        self.need, self.free, self.where = need, free, where
        gb = lambda n: f"{n / 1024 ** 3:.1f} GB"  # noqa: E731
        super().__init__(
            f"硬碟空間不夠：這次（連同排隊中的下載）還要 {gb(need)}，"
            f"{where.anchor or where} 只剩 {gb(free)}，而且要再多留 {gb(HEADROOM)} 給 ComfyUI 和系統。"
            "先刪掉用不到的模型（「模型」分頁），或把整個 app 資料夾搬到空間大的硬碟 —— 模型不用重下。")


async def read_capped(response, limit: int) -> bytes:
    """The whole body, or the first `limit + 1` bytes if it is longer.

    aiohttp's `content.read(n)` is not that: it returns *up to* n bytes, as
    soon as the first chunk has arrived - so a capped read that used it kept
    only the first few kilobytes of a picture, and saved it as if complete.
    """
    chunks, total = [], 0
    async for chunk in response.content.iter_chunked(64 * 1024):
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            break
    return b"".join(chunks)


def free_bytes(path: Path) -> int:
    """Free space on the drive that holds `path` (or its nearest existing parent)."""
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


@dataclass
class FileState:
    file: ModelFile | RemoteFile
    done: int = 0
    status: str = "pending"  # pending | downloading | done | error
    message: str = ""

    def public(self) -> dict:
        return {
            "name": self.file.name,
            "folder": self.file.folder,
            "size": self.file.size,
            "done": self.done,
            "status": self.status,
            "message": self.message,
        }


@dataclass
class Download:
    model_id: str
    label: str
    files: list[FileState]
    kind: str = "model"  # model | lora
    status: str = "queued"  # queued | running | done | error | cancelled
    message: str = ""
    started: float = field(default_factory=time.time)
    finished: float | None = None

    @property
    def total(self) -> int:
        return sum(f.file.size for f in self.files)

    @property
    def done_bytes(self) -> int:
        return sum(f.done for f in self.files)

    def public(self) -> dict:
        total = self.total
        elapsed = (self.finished or time.time()) - self.started
        done = self.done_bytes
        rate = done / elapsed if elapsed > 1 and self.status == "running" else 0
        remaining = (total - done) / rate if rate > 0 else None
        return {
            "model": self.model_id,
            "label": self.label,
            # Same shortening as everywhere else, so the progress line names
            # the same thing the picker does - "Wan 2.2 I2V 14B — GGUF Q8",
            # not one of three entries that all read "Wan 2.2 I2V 14B".
            "short": registry.short_label(self.label),
            "kind": self.kind,
            "status": self.status,
            "message": self.message,
            "total": total,
            "done": done,
            "progress": round(done / total, 4) if total else 0,
            "rate": round(rate),
            "eta": round(remaining) if remaining else None,
            "files": [f.public() for f in self.files],
        }


class Manager:
    """Tracks what is installed and runs one download at a time."""

    def __init__(self, models_dir: Path) -> None:
        self.root = models_dir
        self.queue: asyncio.Queue[Download] = asyncio.Queue()
        self.current: Download | None = None
        self.history: dict[str, Download] = {}
        self._cancel = False
        self._worker: asyncio.Task | None = None
        self._sidecars: dict[str, dict] = {}
        # Called whenever models/ changed, so cached ComfyUI schemas get dropped.
        self.on_change: "callable | None" = None

    # -- installed state ----------------------------------------------------

    def path_for(self, file: ModelFile) -> Path:
        return self.root / file.folder / file.name

    def file_status(self, file: ModelFile) -> tuple[str, int]:
        """('missing' | 'partial' | 'ok', bytes_on_disk)."""
        path = self.path_for(file)
        if not path.exists():
            return "missing", 0
        size = path.stat().st_size
        if size == file.size:
            return "ok", size
        return "partial", size

    def model_status(self, model: ModelDef) -> dict:
        states = [(f, *self.file_status(f)) for f in model.all_files]
        required = [(f, s, n) for f, s, n in states if f not in model.lightning]
        on_disk = sum(n for _, _, n in states)
        installed = all(s == "ok" for _, s, _ in required)
        return {
            "installed": installed,
            "partial": not installed and on_disk > 0,
            "bytes_on_disk": on_disk,
            "missing": [f.name for f, s, _ in states if s != "ok"],
        }

    def missing_files(self, model: ModelDef) -> list[ModelFile]:
        return [f for f in model.all_files if self.file_status(f)[0] != "ok"]

    # -- room on the disk -----------------------------------------------------

    def _waiting_bytes(self) -> int:
        """What downloads already queued or running still have to write."""
        left = 0
        for download in self.history.values():
            if download.status not in ("queued", "running"):
                continue
            for state in download.files:
                if state.status != "done" and state.file.size:
                    left += max(0, state.file.size - state.done)
        return left

    def check_space(self, wanted: list[tuple[Path, int]]) -> None:
        """Raise NotEnoughSpace if these files (path, full size) will not fit.

        Bytes already in a matching .part file are not counted again, since
        the download resumes from there. Files of unknown size count as 0: a
        guess would refuse downloads that fit.
        """
        need = 0
        for target, size in wanted:
            if not size:
                continue
            part = target.with_suffix(target.suffix + ".part")
            have = part.stat().st_size if part.is_file() else 0
            need += max(0, size - min(have, size))
        if not need:
            return
        need += self._waiting_bytes()
        free = free_bytes(self.root)
        if need + HEADROOM > free:
            raise NotEnoughSpace(need, free, self.root)

    # -- queueing -----------------------------------------------------------

    def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run())

    def stop(self) -> asyncio.Task | None:
        """Hand the worker task back so the caller can cancel it on shutdown."""
        return self._worker

    def enqueue(self, model: ModelDef) -> Download:
        pending = self.missing_files(model)
        self.check_space([(self.path_for(f), f.size) for f in pending])
        download = Download(
            model_id=model.id,
            label=model.label,
            files=[FileState(f) for f in pending],
        )
        # Files already on disk still count toward the totals, so the bar
        # reflects the model rather than only this session's work.
        for f in model.all_files:
            if f not in pending:
                download.files.append(FileState(f, done=f.size, status="done"))
        if not pending:
            download.status = "done"
            download.finished = time.time()
        self.history[model.id] = download
        if pending:
            self.queue.put_nowait(download)
        self.start()
        return download

    def enqueue_files(
        self,
        *,
        key: str,
        label: str,
        files: list[RemoteFile],
        kind: str = "lora",
        sidecars: dict[str, dict] | None = None,
    ) -> Download:
        """Queue arbitrary remote files, e.g. a CivitAI LoRA.

        `sidecars` maps a filename to metadata written next to it as
        <name>.civitai.json, so trigger words survive past the download.
        """
        pending: list[RemoteFile] = []
        already: list[RemoteFile] = []
        for f in files:
            target = self.root / f.folder / f.name
            # Without a known size, presence alone has to count as installed.
            if target.exists() and (not f.size or target.stat().st_size == f.size):
                already.append(f)
            else:
                pending.append(f)

        self.check_space([(self.root / f.folder / f.name, f.size) for f in pending])
        download = Download(
            model_id=key,
            label=label,
            kind=kind,
            files=[FileState(f) for f in pending]
            + [FileState(f, done=f.size or 1, status="done") for f in already],
        )
        self._sidecars.update(sidecars or {})
        if not pending:
            download.status = "done"
            download.finished = time.time()
        self.history[key] = download
        if pending:
            self.queue.put_nowait(download)
        self.start()
        return download

    # -- LoRAs the user installed -------------------------------------------

    def lora_path(self, name: str) -> Path:
        """Resolve a LoRA filename inside models/loras, refusing escapes."""
        folder = (self.root / "loras").resolve()
        path = (folder / name).resolve()
        if folder != path.parent or not path.name:
            raise ValueError(f"不合法的 LoRA 檔名：{name}")
        return path

    def delete_lora(self, name: str) -> bool:
        path = self.lora_path(name)
        if not path.is_file():
            return False
        path.unlink()
        if self.on_change:
            self.on_change()
        for suffix in (".civitai.json", ".json", PREVIEW_SUFFIX):
            meta = path.with_name(path.name + suffix)
            if meta.is_file():
                meta.unlink()
        return True

    # -- preview images ------------------------------------------------------

    def preview_path(self, folder: str, name: str) -> Path:
        base = (self.root / folder).resolve()
        path = (base / name).resolve()
        if base != path.parent or not path.name:
            raise ValueError(f"不合法的檔名：{name}")
        return path.with_name(path.name + PREVIEW_SUFFIX)

    async def fetch_preview(self, folder: str, name: str, url: str) -> bool:
        """Save one CivitAI sample image next to the weights.

        A wall of identical filenames is the single worst thing about picking a
        LoRA from disk, and CivitAI already hands us sample images in the search
        response. They are small (a few hundred KB), so they are fetched once at
        install time and then served locally forever - no per-render calls out
        to a third party, which also keeps NSFW browsing off the network.
        """
        target = self.preview_path(folder, name)
        if target.is_file():
            return True
        if not url.startswith(("http://", "https://")):
            return False
        timeout = aiohttp.ClientTimeout(total=60, sock_connect=15, sock_read=30)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers={"User-Agent": UA}) as response:
                    if response.status != 200:
                        return False
                    data = await read_capped(response, MAX_PREVIEW_BYTES)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            return False
        if not data or len(data) > MAX_PREVIEW_BYTES:
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return True

    def has_preview(self, folder: str, name: str) -> bool:
        try:
            return self.preview_path(folder, name).is_file()
        except ValueError:
            return False

    def cancel(self) -> bool:
        if self.current and self.current.status == "running":
            self._cancel = True
            return True
        return False

    def state(self) -> dict:
        return {
            "current": self.current.public() if self.current else None,
            "queued": self.queue.qsize(),
            "recent": [d.public() for d in list(self.history.values())[-6:]],
        }

    # -- the worker ---------------------------------------------------------

    async def _run(self) -> None:
        while True:
            download = await self.queue.get()
            self.current = download
            self._cancel = False
            download.status = "running"
            download.started = time.time()
            try:
                async with aiohttp.ClientSession() as session:
                    for state in download.files:
                        if state.status == "done":
                            continue
                        if self._cancel:
                            break
                        await self._fetch(session, state)
                download.status = "cancelled" if self._cancel else "done"
                if self.on_change:
                    self.on_change()
            except asyncio.CancelledError:
                download.status = "cancelled"
                raise
            except Exception as exc:  # noqa: BLE001 - the manager must survive
                download.status = "error"
                # RuntimeError carries a sentence this module wrote for the
                # user (a missing key, a full disk); anything else is a
                # surprise, and its class name helps whoever reads the report.
                download.message = (str(exc) if type(exc) is RuntimeError
                                    else f"{type(exc).__name__}: {exc}")
            finally:
                download.finished = time.time()
                self.current = None
                self.queue.task_done()

    async def _fetch(self, session: aiohttp.ClientSession, state: FileState) -> None:
        target = self.path_for(state.file)
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_suffix(target.suffix + ".part")

        # Resume from whatever a previous run left behind.
        existing = part.stat().st_size if part.exists() else 0
        # Only a *known* size can prove a partial file is too big. CivitAI often
        # omits sizeKB, and size 0 then made every resume look oversized, so the
        # .part was deleted and the download restarted from scratch every time.
        if state.file.size and existing > state.file.size:
            existing = 0
            part.unlink(missing_ok=True)

        state.status = "downloading"
        state.done = existing
        headers = dict(headers_for(state.file))
        if existing:
            headers["Range"] = f"bytes={existing}-"

        for attempt in range(ATTEMPTS):
            try:
                # No total timeout (files run to 30GB), but a stalled socket
                # must fail fast enough to retry rather than wedge the queue.
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)
                async with session.get(url_for(state.file), headers=headers, timeout=timeout) as response:
                    if existing and response.status == 416:
                        break  # already complete
                    if response.status in (401, 403):
                        raise RuntimeError(_auth_error(state.file, response.status))
                    if response.status in BUSY:
                        raise _Busy(response.status, _retry_after(response, attempt))
                    if response.status not in (200, 206):
                        raise RuntimeError(_http_error(state.file, response.status))
                    # Learn the real size when the catalogue did not know it.
                    if not state.file.size:
                        declared = response.content_length or 0
                        if declared:
                            object.__setattr__(state.file, "size", declared + existing)
                    mode = "ab" if response.status == 206 else "wb"
                    if mode == "wb":
                        state.done = 0
                    with part.open(mode) as fh:
                        async for chunk in response.content.iter_chunked(CHUNK):
                            if self._cancel:
                                state.status = "pending"
                                return
                            fh.write(chunk)
                            state.done += len(chunk)
                break
            except (_Busy, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                    # Retrying cannot help, and "[Errno 28]" tells nobody what
                    # to do. The .part file stays, so the next try resumes.
                    state.status = "error"
                    state.message = ("硬碟滿了，下載停在這裡。已經下載的部分會保留：清出空間後再按一次下載，"
                                     "會從停下的地方接著下載。")
                    raise RuntimeError(state.message) from exc
                if attempt == ATTEMPTS - 1:
                    state.status = "error"
                    if isinstance(exc, _Busy):
                        state.message = (f"下載伺服器一直很忙（HTTP {exc.status}），試了 {ATTEMPTS} 次都沒成功。"
                                         "已經下載的部分會保留：過一陣子再按一次下載，會接著下載。")
                    else:
                        state.message = ("網路一直斷線，試了好幾次都沒成功。已經下載的部分會保留："
                                         f"網路穩了再按一次下載，會接著下載。（原文：{type(exc).__name__}: {exc}）")
                    raise RuntimeError(state.message) from exc
                wait = exc.wait if isinstance(exc, _Busy) else 2 ** attempt
                state.message = (f"伺服器忙（HTTP {exc.status}），{wait:.0f} 秒後再試…"
                                 if isinstance(exc, _Busy) else f"連線中斷，{wait:.0f} 秒後接著下載…")
                await asyncio.sleep(wait)
                existing = part.stat().st_size if part.exists() else 0
                state.done = existing
                headers = dict(headers_for(state.file))
                if existing:
                    headers["Range"] = f"bytes={existing}-"

        if self._cancel:
            state.status = "pending"
            return

        actual = part.stat().st_size if part.exists() else 0
        if state.file.size and actual != state.file.size:
            state.status = "error"
            state.message = f"大小不符：拿到 {actual}，應該是 {state.file.size}"
            raise RuntimeError(state.message)
        if not actual:
            state.status = "error"
            state.message = "下載到 0 位元組"
            raise RuntimeError(state.message)

        part.replace(target)
        state.status = "done"
        state.message = ""
        state.done = state.file.size or actual

        # Keep trigger words etc. next to the weights, so the UI can show them
        # for an installed LoRA without going back to CivitAI.
        if meta := self._sidecars.pop(state.file.name, None):
            import json

            target.with_name(target.name + ".civitai.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
            )

    # -- LoRAs the user dropped in themselves -------------------------------

    def list_loras(self) -> list[dict]:
        folder = self.root / "loras"
        if not folder.is_dir():
            return []
        known = {f.name for m in registry.MODELS for f in m.lightning}
        out = []
        for path in sorted(folder.glob("*.safetensors")):
            stat = path.stat()
            entry = {
                "name": path.name,
                "size": stat.st_size,
                "added": stat.st_mtime,
                "builtin": path.name in known,
                "trained_words": [],
                "source": "",
                "base_model": "",
                "label": path.stem,
                "preview": path.with_name(path.name + PREVIEW_SUFFIX).is_file(),
            }
            sidecar = path.with_name(path.name + ".civitai.json")
            if sidecar.is_file():
                import json

                try:
                    meta = json.loads(sidecar.read_text(encoding="utf-8"))
                    entry["trained_words"] = meta.get("trained_words") or []
                    entry["source"] = meta.get("url") or ""
                    entry["base_model"] = meta.get("base_model") or ""
                    entry["label"] = meta.get("name") or path.stem
                except (ValueError, OSError):
                    pass
            out.append(entry)
        return out
