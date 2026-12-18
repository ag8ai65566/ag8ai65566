"""Thin async client for the ComfyUI HTTP + websocket API."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass

import aiohttp


class ComfyError(RuntimeError):
    pass


def explain(exc: BaseException, base_url: str = "") -> str:
    """Turn a connection failure into something a person can act on.

    `ClientConnectorError: Cannot connect to host 127.0.0.1:8188 ssl:default
    [The remote computer refused the network connection]` is the exact text a
    user saw under the generate button. Every word of it is true and none of it
    says the one thing that matters: ComfyUI is not running. This app does not
    generate anything itself - it hands the work to ComfyUI - so "it is not
    running" is the single most common failure there is, and it was being
    reported as a Python class name.
    """
    where = base_url or "http://127.0.0.1:8188"
    # Timeout first: in Python 3.11 `asyncio.TimeoutError` *is* `TimeoutError`,
    # which is an OSError subclass - so the connection branch below would
    # otherwise swallow it and tell someone whose ComfyUI is busy loading a
    # model that it is not running.
    if isinstance(exc, asyncio.TimeoutError):
        return (f"等 ComfyUI（{where}）回應等太久了。它可能還在載入模型 —— "
                "第一次載入大模型會花好幾分鐘，等它那邊不再跳訊息之後再試一次。")
    if isinstance(exc, OSError) and getattr(exc, "filename", None):
        # A file this app could not read or write - a thumbnail folder gone,
        # a file locked by another program. Also an OSError, and it used to
        # be reported as "you have not installed ComfyUI" (found on the 3080).
        return f"讀寫檔案時出錯：{exc.strerror or exc}（{exc.filename}）。"
    if isinstance(exc, (aiohttp.ClientConnectorError, ConnectionRefusedError, OSError)):
        # Ask the module that actually looks at the disk. This used to hold its
        # own copy of the advice, naming `run_nvidia_gpu.bat` - a file the
        # portable ComfyUI download has and this project's install does not.
        # Two copies of the same advice means fixing one and leaving the other
        # reachable, which is exactly what happened: the health check was
        # corrected and this path, which fires when ComfyUI dies *during* a
        # generation, kept telling people to find a file they do not have.
        # Imported inside the function so this module stays importable on its
        # own, which the fake ComfyUI in the tests relies on.
        try:
            import comfyboot

            return comfyboot.advice(comfyboot.find(), base_url or "")
        except Exception:  # noqa: BLE001 - advice must never be the thing that fails
            return (f"連不上 ComfyUI（{where}）—— 它應該是沒有啟動。"
                    "先把 ComfyUI 開起來，再回來按一次生成。")
    return f"{type(exc).__name__}: {exc}"


MODEL_SUFFIXES = (".safetensors", ".gguf", ".ckpt", ".pt", ".pth", ".bin", ".onnx", ".sft")


def _raw(text: str, limit: int = 300) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def humanize(node_type: str = "", exception_type: str = "", message: str = "") -> str:
    """ComfyUI's own failure, said in words a person can act on.

    `KSamplerAdvanced: Allocation on device` was what a user saw for the most
    common failure there is on a 10GB card. The English original stays at the
    end in brackets: it is what to search for, and what to paste when asking.
    """
    raw = _raw(f"{node_type}: {message}" if node_type else message)
    text = f"{exception_type} {message}".lower()
    if ("outofmemory" in text.replace(" ", "") or "out of memory" in text
            or "allocation on device" in text):
        head = ("顯示卡的記憶體（顯存）不夠用了。可以：把解析度或秒數調小、改用量化版的模型"
                "（例如 GGUF Q4）、或關掉其他用到顯示卡的程式，再試一次。")
    elif "paging file" in text or "os error 1455" in text:
        head = ("Windows 的虛擬記憶體（分頁檔）不夠，大模型載不進來。把分頁檔調大"
                "（系統 → 進階系統設定 → 效能 → 虛擬記憶體），或改用比較小的模型。")
    elif "defaultcpuallocator" in text or "not enough memory" in text:
        head = "電腦的記憶體（RAM）不夠用了。關掉其他程式，或改用比較小的模型再試。"
    elif "no space left" in text or "errno 28" in text:
        head = "硬碟空間不夠，ComfyUI 存不下結果。清出一些空間後再試一次。"
    elif "interrupt" in text:
        head = "已中斷。"
    elif "filenotfound" in text or "no such file" in text:
        head = "ComfyUI 找不到它要讀的檔案（模型或圖片）。到「模型」分頁確認該下載的都下載了。"
    else:
        head = f"ComfyUI 在「{node_type or '某個步驟'}」這一步出錯了。"
    return f"{head}（原文：{raw}）" if raw and head != "已中斷。" else head


def humanize_history(status: dict) -> str:
    """The same, from a finished job's history entry instead of the socket."""
    for message in (status or {}).get("messages") or []:
        if (isinstance(message, list) and len(message) == 2
                and message[0] == "execution_error" and isinstance(message[1], dict)):
            data = message[1]
            return humanize(str(data.get("node_type") or ""), str(data.get("exception_type") or ""),
                            str(data.get("exception_message") or ""))
        if isinstance(message, list) and message and message[0] == "execution_interrupted":
            return humanize(message="execution interrupted")
    return humanize(message=f"execution failed: {json.dumps(status)[:300]}")


def humanize_rejection(status: int, body: str) -> str:
    """ComfyUI refusing a graph outright (HTTP 400), usually over a missing file."""
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    lines = []
    for node in ((data or {}).get("node_errors") or {}).values():
        cls = str((node or {}).get("class_type") or "")
        for err in (node or {}).get("errors") or []:
            extra = err.get("extra_info") or {}
            name, value = str(extra.get("input_name") or ""), str(extra.get("received_value") or "")
            if err.get("type") == "value_not_in_list" and value.lower().endswith(MODEL_SUFFIXES):
                lines.append(f"ComfyUI 找不到「{value}」（{cls} 的 {name}）。"
                             "到「模型」分頁下載，或確認檔案放在對的資料夾。")
            elif err.get("type") == "value_not_in_list":
                lines.append(f"「{value}」不是 {cls} 的 {name} 能用的值。")
            else:
                lines.append(f"{cls}：{err.get('message') or err.get('type')}"
                             + (f"（{_raw(err.get('details'), 120)}）" if err.get("details") else ""))
    head = "ComfyUI 不接受這個工作：" + ("；".join(dict.fromkeys(lines)) if lines else
                                       str(((data or {}).get("error") or {}).get("message") or "格式不對"))
    return f"{head}（原文 {status}：{_raw(body)}）"


# Combo inputs whose choices are a live directory listing rather than a fixed
# set. /object_info is cached, so a file we uploaded seconds ago will not appear
# in it - checking those values would reject every freshly uploaded image.
DYNAMIC_COMBOS = {("LoadImage", "image"), ("LoadImageMask", "image")}


def combo_choices(entry: list) -> list | None:
    """The allowed values of a combo input, or None if this input is not one.

    /object_info describes combos in three different shapes and a single 0.33
    install uses all three at once. The original one puts the choices in slot 0:

        "ckpt_name": [["a.safetensors", "b.safetensors"], {}]

    Most inputs then moved to a tagged form where slot 0 is the literal string
    "COMBO" and the choices moved into the options dict - 468 of the 529 combo
    inputs on 0.33, including UpscaleModelLoader's model_name:

        "model_name": ["COMBO", {"multiselect": false, "options": [...]}]

    And 120 more are COMFY_DYNAMICCOMBO_V3, whose options are objects that
    carry follow-on inputs; the value to send is each object's "key":

        "codec": ["COMFY_DYNAMICCOMBO_V3", {"options": [{"key": "h264", ...}]}]

    Reading only slot 0 makes the last two look like plain scalars, so they are
    never checked and a missing model reaches ComfyUI as a raw execution error
    instead of a sentence saying what to download. Reading them without
    unwrapping "key" is worse: every valid codec looks invalid.
    """
    if not entry:
        return None
    head = entry[0]
    if isinstance(head, list):
        return head
    options = entry[1] if len(entry) > 1 and isinstance(entry[1], dict) else {}
    if not isinstance(head, str) or not head.startswith("COMBO") and "DYNAMICCOMBO" not in head:
        return None
    choices = options.get("options")
    if not isinstance(choices, list):
        return None
    return [c.get("key") if isinstance(c, dict) else c for c in choices]


@dataclass
class OutputFile:
    filename: str
    subfolder: str
    type: str


# Seconds between websocket pings while waiting for a generation.
#
# This was 30, then 600, and is 30 again - and the reason it can be is the
# point. At 30, ComfyUI loading a model bigger than the card could not answer
# the ping (its event loop is blocked for minutes), aiohttp raised, and a job
# that was running perfectly well was thrown away. Raising it to 600 hid that.
# But a rented machine sits behind a proxy that drops any connection idle for
# 100 seconds, so a ten-minute ping interval guarantees a disconnect there.
#
# The real fix is in `run`: a dropped socket is no longer treated as the job
# failing. It reconnects, and asks ComfyUI's history whether the job finished
# while nobody was listening. With that in place a missed pong costs one
# reconnect, so the interval can be short enough to keep a proxy open.
WS_HEARTBEAT = 30.0
# How long ComfyUI may refuse connections outright before `run` gives up
# waiting. Being slow to answer does not count - only being gone does.
GONE_AFTER = 180.0


@dataclass(frozen=True)
class Issue:
    """One thing wrong with a graph, for this ComfyUI.

    `kind` is one of: no-node, missing-input, unexpected-input, no-files,
    bad-choice. The last two carry the literal that was refused in `value`,
    which for a loader node is a filename.
    """

    kind: str
    node: str
    cls: str
    input: str = ""
    value: str = ""
    text: str = ""


class JobVanished(ComfyError):
    """ComfyUI no longer knows the job: not queued, not running, no history."""


class ComfyClient:
    def __init__(self, base_url: str, token: str = "") -> None:
        self.base = base_url.rstrip("/")
        self.client_id = str(uuid.uuid4())
        self._object_info: dict | None = None
        # Only a rented machine has one: its ComfyUI sits behind cloud/gate.py,
        # which refuses anything without it. A local ComfyUI gets no header.
        self.headers = {"X-Wan-Token": token} if token else {}

    def _session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(headers=self.headers)

    # -- lifecycle ----------------------------------------------------------

    async def wait_until_ready(self, timeout: float = 900.0) -> None:
        """ComfyUI can take a while to boot (model scan, custom nodes)."""
        deadline = asyncio.get_event_loop().time() + timeout
        last: Exception | None = None
        while asyncio.get_event_loop().time() < deadline:
            try:
                async with self._session() as s:
                    async with s.get(f"{self.base}/system_stats", timeout=10) as r:
                        if r.status == 200:
                            return
            except Exception as exc:  # noqa: BLE001 - retry on anything
                last = exc
            await asyncio.sleep(2)
        raise ComfyError(explain(last, self.base) if last else
                         f"等 ComfyUI（{self.base}）就緒等超過 {timeout:.0f} 秒。")

    async def system_stats(self) -> dict:
        """Includes per-device vram_total / vram_free, so the UI can report the
        real card instead of asking the user to read Task Manager."""
        async with self._session() as s:
            async with s.get(f"{self.base}/system_stats", timeout=30) as r:
                r.raise_for_status()
                return await r.json()

    async def object_info(self, refresh: bool = False) -> dict:
        if self._object_info is None or refresh:
            async with self._session() as s:
                async with s.get(f"{self.base}/object_info", timeout=120) as r:
                    r.raise_for_status()
                    self._object_info = await r.json()
        return self._object_info

    def invalidate(self) -> None:
        """Drop the cached schema.

        /object_info embeds the *current* contents of every model folder. Once
        cached, a model downloaded afterwards is invisible to validate(), which
        then rejects a graph for a model that is sitting right there on disk.
        Anything that changes models/ must call this.
        """
        self._object_info = None

    async def node_classes(self, refresh: bool = False) -> set[str]:
        return set((await self.object_info(refresh)).keys())

    async def embeddings(self) -> list[str]:
        """Textual-inversion names, usable in a prompt as `embedding:<name>`.

        ComfyUI has a dedicated endpoint for these because they are not a node
        input - they are looked up while the prompt is being tokenised, so they
        appear nowhere in /object_info.
        """
        try:
            async with self._session() as s:
                async with s.get(f"{self.base}/embeddings", timeout=30) as r:
                    if r.status != 200:
                        return []
                    body = await r.json()
        except Exception:  # noqa: BLE001 - an optional nicety, never fatal
            return []
        return [str(name) for name in body] if isinstance(body, list) else []

    # -- validation ---------------------------------------------------------

    async def validate(self, graph: dict) -> list[str]:
        """Check node classes and required inputs against the live schema.

        Returns a list of human-readable problems; empty means the graph should
        be accepted. Catching this here gives a far better error message than
        ComfyUI's own 400 response.
        """
        return [issue.text for issue in await self.diagnose(graph)]

    async def diagnose(self, graph: dict) -> list["Issue"]:
        """The same check as `validate`, as data rather than sentences.

        The rented machine needs this form: "which files does this graph name
        that the machine does not have" is the list of things to download, and
        picking filenames back out of an error message would be a guess.

        A first failure re-reads /object_info once before reporting. The cached
        copy lists the model folders as they were when it was fetched, so a file
        the user dropped in by hand - or any change this app did not make - looks
        missing forever. Re-checking against a fresh copy costs one request on
        the path that was about to fail anyway, and turns a dead end into a job
        that just runs.
        """
        issues = self._diagnose(graph, await self.object_info())
        if issues:
            issues = self._diagnose(graph, await self.object_info(refresh=True))
        return issues

    async def _validate(self, graph: dict, info: dict) -> list[str]:
        return [issue.text for issue in self._diagnose(graph, info)]

    def _diagnose(self, graph: dict, info: dict) -> list["Issue"]:
        issues: list[Issue] = []

        for node_id, node in graph.items():
            cls = node["class_type"]
            schema = info.get(cls)
            if schema is None:
                issues.append(Issue(
                    "no-node", str(node_id), cls,
                    text=f"ComfyUI 沒有「{cls}」這種節點（第 {node_id} 個）—— "
                         "多半是少裝了一個擴充套件，或 ComfyUI 版本太舊。"))
                continue

            spec = schema.get("input", {})
            required = spec.get("required", {})
            optional = spec.get("optional", {})
            known = set(required) | set(optional) | {"hidden"}
            given = set(node["inputs"])
            # ComfyUI's v3 dynamic inputs (an "autogrow" list of pictures, for
            # one) arrive flattened with dots - `images.image_1` fills the
            # `images` input. Count each dotted key towards its head, the way
            # ComfyUI's own validation does (execution.py splits on ".").
            heads = {key.split(".", 1)[0] for key in given if "." in key}

            for missing in set(required) - given - heads:
                issues.append(Issue(
                    "missing-input", str(node_id), cls, missing,
                    text=f"第 {node_id} 個節點（{cls}）少了「{missing}」這個輸入 —— "
                         "這個 app 和 ComfyUI 的版本對不上，兩邊都更新一下。"))
            for unknown in {k for k in given if k.split(".", 1)[0] not in known}:
                issues.append(Issue(
                    "unexpected-input", str(node_id), cls, unknown,
                    text=f"第 {node_id} 個節點（{cls}）不認得「{unknown}」這個輸入 —— "
                         "這個 app 和 ComfyUI 的版本對不上，兩邊都更新一下。"))

            # For combo inputs, check the literal value is one of the choices.
            for name, value in node["inputs"].items():
                if isinstance(value, list) and len(value) == 2 and isinstance(value[1], int):
                    continue  # a link, not a literal
                if (cls, name) in DYNAMIC_COMBOS:
                    continue
                entry = required.get(name) or optional.get(name)
                if not entry:
                    continue
                choices = combo_choices(entry)
                if choices is None:
                    continue
                if not choices:
                    # An empty combo means the folder ComfyUI scans for this
                    # input has no files at all, so nothing could be valid.
                    issues.append(Issue(
                        "no-files", str(node_id), cls, name, str(value),
                        text=f"ComfyUI 找不到「{value}」（{cls} 的 {name}）：那個模型資料夾"
                             "是空的。到「模型」分頁下載。"))
                elif value not in choices:
                    shown = "、".join(str(c) for c in choices[:8])
                    more = " …" if len(choices) > 8 else ""
                    is_file = str(value).lower().endswith(MODEL_SUFFIXES)
                    issues.append(Issue(
                        "bad-choice", str(node_id), cls, name, str(value),
                        text=(f"ComfyUI 找不到「{value}」（{cls} 的 {name}）。到「模型」分頁下載，"
                              f"或確認檔案放在對的資料夾。它現在有：{shown}{more}")
                        if is_file else
                        f"「{value}」不是 {cls} 的 {name} 能用的值。可以用的有：{shown}{more}"))

        return issues

    # -- inputs -------------------------------------------------------------

    async def upload_image(self, data: bytes, filename: str) -> str:
        """Upload into ComfyUI's input dir; returns the name LoadImage expects."""
        form = aiohttp.FormData()
        form.add_field("image", data, filename=filename, content_type="image/png")
        form.add_field("overwrite", "true")
        form.add_field("subfolder", "wan-drop")
        async with self._session() as s:
            async with s.post(f"{self.base}/upload/image", data=form, timeout=120) as r:
                if r.status != 200:
                    raise ComfyError(f"upload failed ({r.status}): {await r.text()}")
                body = await r.json()
        name = body["name"]
        sub = body.get("subfolder") or ""
        return f"{sub}/{name}" if sub else name

    # -- execution ----------------------------------------------------------

    async def queue(self, graph: dict, client_id: str = "") -> str:
        payload = {"prompt": graph, "client_id": client_id or self.client_id}
        async with self._session() as s:
            async with s.post(f"{self.base}/prompt", json=payload, timeout=120) as r:
                text = await r.text()
                if r.status != 200:
                    raise ComfyError(humanize_rejection(r.status, text))
                return json.loads(text)["prompt_id"]

    async def run(self, graph: dict, on_progress=None, on_queued=None,
                  on_node=None) -> list[OutputFile]:
        """Queue the graph and wait for it, reporting progress as 0.0-1.0.

        `on_queued` is called with ComfyUI's prompt id the instant the graph is
        accepted, before any waiting. The caller persists it, because from that
        moment ComfyUI owns a job that will finish whether or not this app is
        still listening - and without the id there is no way back to it.

        The websocket is only how progress arrives; it is not what decides
        whether the job is done. Sockets drop for reasons that have nothing to
        do with the render - ComfyUI too busy loading a model to answer a ping,
        a proxy closing an idle connection - so every drop is followed by one
        question to ComfyUI's history: did it finish? If not, reconnect and
        keep listening.
        """
        ws_url = self.base.replace("https://", "wss://").replace("http://", "ws://")
        # A client id of its own for every run. ComfyUI keeps one socket per
        # id: a second connection under the same id silently takes the first
        # one's place, and whichever closes first deletes the other's entry.
        # The socket left behind still answers pings but never hears another
        # event, so its job waited forever - which is what reading a manga page
        # while a video rendered would have done (found by reading ComfyUI's
        # server.py, 2026-12-18; not seen happen).
        client_id = str(uuid.uuid4())
        address = f"{ws_url}/ws?clientId={client_id}"
        async with self._session() as session:
            # Connected before queueing, so the first events are not missed.
            ws = await session.ws_connect(address, heartbeat=WS_HEARTBEAT)
            try:
                prompt_id = await self.queue(graph, client_id)
                if on_queued:
                    on_queued(prompt_id)
                gone_since = 0.0
                while True:
                    finished = False
                    if ws is not None and not ws.closed:
                        try:
                            finished = await self._listen(ws, prompt_id, on_progress, on_node)
                        except ComfyError:
                            raise
                        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                            finished = False
                    if finished:
                        break
                    # The socket is gone. Ask the one thing that knows.
                    try:
                        state = await self._job_state(prompt_id)
                        gone_since = 0.0
                    except asyncio.TimeoutError:
                        state = "unknown"      # busy, not gone: keep waiting
                        gone_since = 0.0
                    except (aiohttp.ClientError, OSError):
                        state = "unknown"
                        now = asyncio.get_event_loop().time()
                        gone_since = gone_since or now
                        if now - gone_since > GONE_AFTER:
                            raise
                    if state == "done":
                        break
                    if state == "vanished":
                        raise JobVanished(
                            "ComfyUI 那邊已經沒有這個工作了（它可能被重開過）。這一顆要重新生成。")
                    await asyncio.sleep(2)
                    try:
                        if ws is not None:
                            await ws.close()
                        ws = await session.ws_connect(address, heartbeat=WS_HEARTBEAT)
                    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                        ws = None              # poll again next time round
            finally:
                if ws is not None:
                    await ws.close()

        return await self.outputs(prompt_id)

    async def _listen(self, ws, prompt_id: str, on_progress, on_node) -> bool:
        """Read events until this job ends (True) or the socket closes (False)."""
        async for msg in ws:
            if msg.type is not aiohttp.WSMsgType.TEXT:
                continue
            event = json.loads(msg.data)
            kind, data = event.get("type"), event.get("data", {})
            if data.get("prompt_id") not in (None, prompt_id):
                continue

            if kind == "progress" and on_progress:
                maximum = data.get("max") or 1
                on_progress(data.get("value", 0) / maximum)
            elif kind == "executing" and data.get("node") is not None:
                # Which node ComfyUI has moved on to. Only the sampler
                # reports a percentage, so without this the message sat
                # at "生成中 100%" through the VAE decode and the video
                # encode - which on a card too small for the model is
                # the slowest part of the whole job. It looked frozen.
                if on_node:
                    on_node(str(data["node"]))
            elif kind == "execution_error":
                raise ComfyError(humanize(str(data.get("node_type") or ""),
                                         str(data.get("exception_type") or ""),
                                         str(data.get("exception_message") or "")))
            elif kind == "execution_interrupted":
                raise ComfyError(humanize(message="execution interrupted"))
            elif kind == "executing" and data.get("node") is None:
                return True  # this prompt is done
        return False

    async def _job_state(self, prompt_id: str) -> str:
        """"done", "running" or "vanished", from the history and the queue."""
        async with self._session() as s:
            async with s.get(f"{self.base}/history/{prompt_id}", timeout=60) as r:
                r.raise_for_status()
                history = await r.json()
        if history.get(prompt_id):
            return "done"
        return "running" if await self.pending(prompt_id) else "vanished"

    async def collect(self, prompt_id: str) -> list[OutputFile]:
        """The outputs of a job this app stopped watching, if it has finished.

        Returns [] while it is still queued or running, so the caller can keep
        checking. Raises only if ComfyUI says the job itself failed.
        """
        if not prompt_id:
            return []
        return await self.outputs(prompt_id, missing_ok=True)

    async def pending(self, prompt_id: str) -> bool:
        """Is this job still in ComfyUI's queue, running or waiting?"""
        if not prompt_id:
            return False
        async with self._session() as s:
            async with s.get(f"{self.base}/queue", timeout=30) as r:
                r.raise_for_status()
                queue = await r.json()
        for key in ("queue_running", "queue_pending"):
            for item in queue.get(key) or []:
                # Entries are [number, prompt_id, graph, extra, outputs].
                if isinstance(item, list) and len(item) > 1 and item[1] == prompt_id:
                    return True
        return False

    async def outputs(self, prompt_id: str, missing_ok: bool = False) -> list[OutputFile]:
        async with self._session() as s:
            async with s.get(f"{self.base}/history/{prompt_id}", timeout=60) as r:
                r.raise_for_status()
                history = await r.json()

        entry = history.get(prompt_id) or {}
        status = entry.get("status", {})
        if status.get("status_str") == "error":
            raise ComfyError(humanize_history(status))
        # `missing_ok` is for reattaching to a job this app stopped watching:
        # not in the history yet means still queued or running, which is a
        # "check again later", not a failure.
        if missing_ok and not entry:
            return []

        files: list[OutputFile] = []
        # Output keys vary by save node (images / videos / gifs), so scan them all.
        for node_output in (entry.get("outputs") or {}).values():
            for items in node_output.values():
                if not isinstance(items, list):
                    continue
                for item in items:
                    if isinstance(item, dict) and item.get("filename"):
                        files.append(
                            OutputFile(
                                filename=item["filename"],
                                subfolder=item.get("subfolder", ""),
                                type=item.get("type", "output"),
                            )
                        )
        # Drop the preview frames some nodes emit alongside the video.
        videos = [f for f in files if f.filename.lower().endswith((".mp4", ".webm", ".webp", ".gif"))]
        return videos or files

    async def texts(self, prompt_id: str) -> list[str]:
        """The text a finished job produced - what PreviewAny shows.

        `outputs` only collects files, which is right for every picture and
        video job and leaves a text-generation job with nothing: its answer is
        a `text` list in the history, under the node that displayed it.
        """
        async with self._session() as s:
            async with s.get(f"{self.base}/history/{prompt_id}", timeout=60) as r:
                r.raise_for_status()
                history = await r.json()
        entry = history.get(prompt_id) or {}
        if (entry.get("status") or {}).get("status_str") == "error":
            raise ComfyError(humanize_history(entry["status"]))
        out: list[str] = []
        for node_output in (entry.get("outputs") or {}).values():
            for item in node_output.get("text") or []:
                if isinstance(item, str):
                    out.append(item)
        return out

    async def download(self, out: OutputFile) -> bytes:
        params = {"filename": out.filename, "subfolder": out.subfolder, "type": out.type}
        async with self._session() as s:
            async with s.get(f"{self.base}/view", params=params, timeout=300) as r:
                r.raise_for_status()
                return await r.read()

    async def interrupt(self) -> None:
        async with self._session() as s:
            await s.post(f"{self.base}/interrupt", timeout=30)

    async def free(self) -> None:
        """Ask ComfyUI to unload every model and release cached memory.

        ComfyUI's own /free route (the "Unload Models" button). It only takes
        effect between jobs, which is when the self-test calls it.
        """
        async with self._session() as s:
            async with s.post(f"{self.base}/free", json={"unload_models": True, "free_memory": True},
                              timeout=30) as r:
                r.raise_for_status()
