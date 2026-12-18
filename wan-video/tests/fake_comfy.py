"""A stand-in ComfyUI server for testing without a GPU.

The node schemas in schema_core.json were dumped from a real ComfyUI 0.49.2
/object_info (2026-12-18), so the validator here exercises exactly the shapes
the real server enforces. Only the file-listing combos are substituted, since those
depend on what is on disk.

Regenerate the fixture against a running ComfyUI with:
    python3 tests/dump_schema.py http://127.0.0.1:8188
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from aiohttp import WSMsgType, web

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import images  # noqa: E402
import registry  # noqa: E402

SCHEMA = json.loads((Path(__file__).parent / "schema_core.json").read_text())

# (node class, input name) -> which models/<folder> the combo lists
FILE_INPUTS = {
    ("CheckpointLoaderSimple", "ckpt_name"): ("checkpoints",),
    ("UNETLoader", "unet_name"): ("diffusion_models", "unet"),
    ("UnetLoaderGGUF", "unet_name"): ("unet",),
    ("CLIPLoader", "clip_name"): ("text_encoders",),
    ("DualCLIPLoader", "clip_name1"): ("text_encoders",),
    ("DualCLIPLoader", "clip_name2"): ("text_encoders",),
    ("CLIPVisionLoader", "clip_name"): ("clip_vision",),
    ("IPAdapterModelLoader", "ipadapter_file"): ("ipadapter",),
    ("VAELoader", "vae_name"): ("vae",),
    ("LoraLoaderModelOnly", "lora_name"): ("loras",),
    ("CLIPSetLastLayer", "__none__"): (),
    ("LoraLoader", "lora_name"): ("loras",),
    ("LoadImage", "image"): ("__images__",),
    # H3's audio VAE lives in models/vae like every other VAE.
    ("VAEDecodeAudio", "__none__"): (),
    ("UpscaleModelLoader", "model_name"): ("upscale_models",),
    ("FrameInterpolationModelLoader", "model_name"): ("frame_interpolation",),
    ("ControlNetLoader", "control_net_name"): ("controlnet",),
    # Anima's ControlNet-LLLite are model patches with a folder of their own.
    ("ModelPatchLoader", "name"): ("model_patches",),
}

EXTRA_LORAS = ["spicy_style.safetensors", "my_style.safetensors"]
# Post-processing models are not in any ModelDef, so they are listed directly.
import controlnets  # noqa: E402
import upscalers  # noqa: E402
import mangaread  # noqa: E402


def installed_names(folders: tuple[str, ...], only: set[str] | None) -> list[str]:
    """Filenames the fake install exposes for the given models/<folder> dirs."""
    if folders == ("__images__",):
        return ["example.png"]
    if folders == ("upscale_models",):
        return sorted(u.name for u in upscalers.UPSCALERS)
    if folders == ("frame_interpolation",):
        return sorted(i.name for i in upscalers.INTERPOLATORS)
    names: set[str] = set()
    # Every image model's files, whatever folder they live in: the SDXL ones
    # are single checkpoints, the newer families split into three folders.
    names.update(f.name for m in images.IMAGE_MODELS for f in m.all_files
                 if f.folder in folders)
    names.update(f.name for f in images.IPADAPTER_FILES if f.folder in folders)
    names.update(c.file.name for c in controlnets.CONTROLNETS if c.file.folder in folders)
    names.update(r.file.name for r in mangaread.READERS if r.file.folder in folders)
    for model in registry.MODELS:
        if only is not None and model.id not in only:
            continue
        for f in model.all_files:
            if f.folder in folders:
                names.add(f.name)
    if "loras" in folders:
        names.update(EXTRA_LORAS)
    return sorted(names)


def object_info(video_nodes: set[str], installed: set[str] | None = None) -> dict:
    info: dict = {}
    for name, schema in SCHEMA.items():
        if name in ("CreateVideo", "SaveVideo", "VHS_VideoCombine") and name not in video_nodes:
            continue
        spec = {"required": {}, "optional": {}}
        for kind in ("required", "optional"):
            for key, value in (schema["input"].get(kind) or {}).items():
                folders = FILE_INPUTS.get((name, key))
                if folders:
                    rest = value[1] if len(value) > 1 else {}
                    spec[kind][key] = [installed_names(folders, installed), rest]
                else:
                    spec[kind][key] = value
        info[name] = {"input": spec, "output": schema.get("output", [])}

    if "VHS_VideoCombine" in video_nodes:
        info["VHS_VideoCombine"] = {
            "input": {
                "required": {
                    "images": ["IMAGE"],
                    "frame_rate": ["FLOAT", {"default": 8.0}],
                    "loop_count": ["INT", {"default": 0}],
                    "filename_prefix": ["STRING", {"default": "AnimateDiff"}],
                    "format": [["image/gif", "video/h264-mp4", "video/webm"]],
                    "pix_fmt": [["yuv420p", "yuv420p10le"]],
                    "crf": ["INT", {"default": 19}],
                    "save_metadata": ["BOOLEAN", {"default": True}],
                    "pingpong": ["BOOLEAN", {"default": False}],
                    "save_output": ["BOOLEAN", {"default": True}],
                },
                "optional": {"audio": ["AUDIO"]},
            },
            "output": ["VHS_FILENAMES"],
        }
    return info


class FakeComfy:
    """Records what it was asked to do so tests can assert on the graph."""

    def __init__(
        self,
        video_nodes: set[str] | None = None,
        fail: str | None = None,
        installed: set[str] | None = None,
    ) -> None:
        self.video_nodes = video_nodes if video_nodes is not None else {"CreateVideo", "SaveVideo"}
        self.fail = fail
        self.installed = installed
        self.graphs: list[dict] = []
        self.uploads: list[str] = []
        self.video_bytes = b"\x00\x00\x00\x18ftypmp42FAKE-MP4-PAYLOAD"
        self.interrupts = 0
        # What a text-generation job "answers": PreviewAny's text output, as a
        # real ComfyUI puts it in the history. Tests set it per case.
        self.text_reply = ""
        self.frees = 0
        # Who asked: the client_id each prompt came with, and the clientId each
        # socket connected under. ComfyUI routes a job's events by that id.
        self.prompt_clients: list[str] = []
        self.socket_clients: list[str] = []
        self.object_info_calls = 0

    def app(self) -> web.Application:
        app = web.Application()
        app.add_routes(
            [
                web.get("/system_stats", self.stats),
                web.get("/object_info", self.info),
                web.post("/upload/image", self.upload),
                web.post("/prompt", self.prompt),
                web.post("/interrupt", self.interrupt),
                web.get("/ws", self.ws),
                web.get("/history/{pid}", self.history),
                web.post("/free", self.free),
                web.get("/queue", self.queue),
                web.get("/view", self.view),
            ]
        )
        return app

    async def stats(self, _req):
        return web.json_response({"system": {"comfyui_version": "fake-0.33.0"}})

    async def info(self, _req):
        self.object_info_calls += 1
        return web.json_response(object_info(self.video_nodes, self.installed))

    async def upload(self, req):
        data = await req.post()
        field = data["image"]
        self.uploads.append(field.filename)
        return web.json_response(
            {"name": field.filename, "subfolder": data.get("subfolder", ""), "type": "input"}
        )

    async def prompt(self, req):
        body = await req.json()
        self.graphs.append(body["prompt"])
        self.prompt_clients.append(str(body.get("client_id") or ""))
        return web.json_response({"prompt_id": "fake-prompt-1", "number": 1})

    async def free(self, _req):
        self.frees += 1
        return web.json_response({})

    async def interrupt(self, _req):
        self.interrupts += 1
        return web.json_response({})

    async def ws(self, req):
        try:
            return await self._ws(req)
        except ConnectionResetError:
            # The client went away mid-job - a test stopped its server while a
            # job was still running. A real ComfyUI shrugs this off too.
            return web.Response(status=499)

    async def _ws(self, req):
        self.socket_clients.append(req.rel_url.query.get("clientId", ""))
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        before = len(self.graphs)
        for _ in range(200):
            if len(self.graphs) > before:
                break
            await asyncio.sleep(0.02)

        if self.fail == "execution_error":
            await ws.send_json(
                {
                    "type": "execution_error",
                    "data": {
                        "prompt_id": "fake-prompt-1",
                        "node_type": "KSamplerAdvanced",
                        "exception_message": "CUDA out of memory",
                    },
                }
            )
            return ws

        # As a real ComfyUI does: each node is announced as it starts, the
        # loaders before the sampler has said anything about progress. A fake
        # that only sent progress let a crash on the first loader go unseen
        # until the first real GPU run.
        graph = self.graphs[-1] if len(self.graphs) > before else {}
        samplers = [n for n, node in graph.items() if "Sampler" in str(node.get("class_type"))]
        first = [n for n in graph if n not in samplers]
        for node_id in first[:len(first) // 2]:
            await ws.send_json({"type": "executing", "data": {"node": node_id, "prompt_id": "fake-prompt-1"}})
        # One run of progress, however many samplers, as the client tests expect.
        for index, node_id in enumerate(samplers or [None]):
            if node_id is not None:
                await ws.send_json({"type": "executing", "data": {"node": node_id, "prompt_id": "fake-prompt-1"}})
            if index:
                continue
            for step in range(1, 5):
                await ws.send_json(
                    {"type": "progress", "data": {"value": step, "max": 4, "prompt_id": "fake-prompt-1"}}
                )
                await asyncio.sleep(0.01)
        for node_id in first[len(first) // 2:]:
            await ws.send_json({"type": "executing", "data": {"node": node_id, "prompt_id": "fake-prompt-1"}})
        await ws.send_json({"type": "executing", "data": {"node": None, "prompt_id": "fake-prompt-1"}})
        async for msg in ws:
            if msg.type is WSMsgType.ERROR:
                break
        return ws

    async def queue(self, _req):
        """What ComfyUI is still working on. `queued` makes a job look pending."""
        pending = [[0, "fake-prompt-1", {}, {}, []]] if self.fail == "queued" else []
        return web.json_response({"queue_running": [], "queue_pending": pending})

    async def history(self, _req):
        # "queued" means the job has not reached the history yet: still going.
        if self.fail in ("queued", "vanished"):
            return web.json_response({})
        last = self.graphs[-1] if self.graphs else {}
        shown = [n for n, node in last.items() if node.get("class_type") == "PreviewAny"]
        if shown and self.fail != "no_output":
            return web.json_response({"fake-prompt-1": {
                "status": {"status_str": "success", "completed": True},
                "outputs": {shown[0]: {"text": [self.text_reply]}}}})
        outputs = {} if self.fail == "no_output" else {
            "15": {
                "images": [{"filename": "anim_00001.png", "subfolder": "wan", "type": "output"}],
                "videos": [{"filename": "anim_00001.mp4", "subfolder": "wan", "type": "output"}],
            }
        }
        return web.json_response(
            {"fake-prompt-1": {"status": {"status_str": "success", "completed": True}, "outputs": outputs}}
        )

    async def view(self, req):
        assert req.query["filename"].endswith(".mp4"), "should fetch the video, not a frame"
        return web.Response(body=self.video_bytes, content_type="video/mp4")


async def serve(port: int) -> None:
    fake = FakeComfy()
    runner = web.AppRunner(fake.app())
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    print(f"fake comfy on :{port}", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(serve(int(sys.argv[1]) if len(sys.argv) > 1 else 18188))
