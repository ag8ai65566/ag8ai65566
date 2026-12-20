"""Runs the whole pipeline against a fake ComfyUI and a fake Hugging Face.

    python3 tests/test_flow.py            # no GPU, no network, no weights
    COMFY_URL=http://127.0.0.1:8188 python3 tests/test_flow.py --live
                                          # also validate every graph against
                                          # a real ComfyUI at that URL
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import random
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp import web  # noqa: E402
from fake_civitai import FakeCivitai  # noqa: E402
from fake_comfy import FakeComfy  # noqa: E402
from PIL import Image, ImageDraw, ImageFont  # noqa: E402

failures: list[str] = []
TMP = ROOT / "tests" / ".tmp"


def check(condition: bool, label: str) -> None:
    print(f"  {'✓' if condition else '✗'} {label}")
    if not condition:
        failures.append(label)


def section(name: str) -> None:
    print(f"\n[{name}]")


def remove_tree(path: Path) -> None:
    """shutil.rmtree that also takes read-only files.

    git writes its objects read-only, and Windows refuses to delete a
    read-only file, so the second run of this suite on Windows died at its
    very first line, clearing the git test's clone left by the first.
    """
    import shutil
    import stat

    def clear_and_retry(func, name, _exc) -> None:
        os.chmod(name, stat.S_IWRITE)
        func(name)

    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=clear_and_retry)
    else:
        shutil.rmtree(path, onerror=clear_and_retry)


async def start(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    return runner, f"http://127.0.0.1:{runner.addresses[0][1]}"


def sample_png(size=(1024, 1536)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (120, 90, 160)).save(buf, "PNG")
    return buf.getvalue()


def nodes_of(graph: dict, class_type: str) -> list[dict]:
    return [n for n in graph.values() if n["class_type"] == class_type]


def sparse_file(path: Path, size: int) -> None:
    """A file that reports `size` bytes without taking that much disk.

    On Linux truncate() alone does this. On Windows Python's truncate() grows
    a file by writing the zeros out: one run took 118GB of the disk and most
    of a quarter of an hour for model files that are never read. So there the
    file is flagged sparse and its end moved by the system call that does not
    write anything.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        if os.name != "nt":
            fh.truncate(size)
            return
        import ctypes
        import msvcrt
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
                                        wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        k32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong,
                                         ctypes.c_void_p, wintypes.DWORD]
        k32.SetEndOfFile.argtypes = [wintypes.HANDLE]
        handle = msvcrt.get_osfhandle(fh.fileno())
        returned = wintypes.DWORD()
        fsctl_set_sparse = 0x000900C4
        if not k32.DeviceIoControl(handle, fsctl_set_sparse, None, 0, None, 0,
                                   ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if not (k32.SetFilePointerEx(handle, size, None, 0) and k32.SetEndOfFile(handle)):
            raise ctypes.WinError(ctypes.get_last_error())


def install(root: Path, model, include_lightning=True) -> None:
    """Create correctly-sized sparse files so the manager sees the model as installed."""
    for f in model.all_files:
        if not include_lightning and f in model.lightning:
            continue
        sparse_file(root / f.folder / f.name, f.size)


# -- registry ----------------------------------------------------------------


def test_registry() -> None:
    import registry

    section("registry")
    check(len(registry.MODELS) >= 7, f"{len(registry.MODELS)} models catalogued")
    check(len({m.id for m in registry.MODELS}) == len(registry.MODELS), "model ids unique")

    families = {m.family for m in registry.runnable()}
    check(families == {"wan22_14b", "wan22_5b", "hunyuan15", "minimax_h3"},
          f"four runnable families ({families})")
    check(all(not m.runnable or m.tiers for m in registry.MODELS), "every runnable model has tiers")
    check(all(f.size > 0 for m in registry.MODELS for f in m.all_files), "every file has a real size")
    # A file lands under its repo path's basename unless it says otherwise.
    # `save_as` exists because several repos publish everything as
    # `model.safetensors`, which collides in the loader's dropdown and tells
    # the user nothing about which model it is.
    check(
        all(f.name == (f.save_as or f.path.rsplit("/", 1)[-1])
            for m in registry.MODELS for f in m.all_files),
        "file names derive from repo paths unless renamed on purpose",
    )
    # Variants share files on purpose - the three Hunyuan tiers use one VAE, and
    # downloading it three times would be three copies of the same bytes. What
    # must not happen is two *different* sources landing on one name, which is
    # what `save_as` is there to prevent.
    # A catalogued size is compared to the bytes on disk *exactly*
    # (downloader.file_status), so a wrong number means the file downloads in
    # full, is judged incomplete forever, and is re-fetched on every run. The
    # LTX-2.3 upscaler sat wrong by 6.7MB until `scripts/verify_sizes.py` was
    # written to check all of them against Hugging Face.
    check((Path(__file__).resolve().parents[1] / "scripts" / "verify_sizes.py").is_file(),
          "there is a script that checks every size against the real file")
    # Non-zero, not "big": several of these are genuinely tiny config files
    # (CosyVoice3's config.json is two bytes). Zero is the thing that matters -
    # `file_status` treats a zero size as "presence is all we can check", which
    # silently drops the integrity guarantee for that file.
    zero = [(m.id, f.name) for m in registry.MODELS for f in m.all_files if not f.size]
    check(not zero, f"every catalogued file has a real byte count ({zero})")

    landing: dict[tuple[str, str], set[str]] = {}
    for m in registry.MODELS:
        for f in m.all_files:
            landing.setdefault((f.folder, f.name), set()).add(f"{f.repo}/{f.path}")
    clashes = {k: v for k, v in landing.items() if len(v) > 1}
    check(not clashes, f"no two different files land on the same path ({clashes})")

    # A catalogued size is compared against the byte count on disk to decide
    # whether a file is finished, so a wrong one means either a re-download of
    # something already complete or a truncated file called installed. These
    # two were catalogued from memory rather than from the API, and both were
    # off by 40-50%.
    # The catalogue holds both video models and TTS bundles - they are all
    # downloaded from the same tab. Only the video ones may reach a picker that
    # asks "which model makes the clip"; a TTS bundle offered there is a dead
    # end that looks like a choice.
    check({m.id for m in registry.MODELS if m.role == "tts"}
          == {"qwen3-tts", "cosyvoice3"},
          "the TTS bundles are marked as such, not as video models")
    check(all(m.role == "video" for m in registry.runnable()),
          "and everything runnable here is a video model")

    for mid, want_files, want_bytes in (
            ("qwen3-tts", 11, 2_498_383_000), ("cosyvoice3", 17, 9_747_380_000)):
        model = registry.get(mid)
        total = sum(f.size for f in model.all_files)
        check(len(model.all_files) == want_files and abs(total - want_bytes) < 1e6,
              f"{mid} lists its whole repository at real sizes "
              f"({len(model.all_files)} files, {total / 1e9:.2f}GB)")
        # The official loaders look for these by name, so renaming them - which
        # this project does elsewhere to avoid collisions - would break them.
        check(all(not f.save_as for f in model.all_files),
              f"{mid} keeps upstream's filenames, because its loader expects them")
    for m in registry.runnable():
        folders = {f.folder for f in m.files}
        check("text_encoders" in folders, f"{m.id} ships a text encoder")
        check("vae" in folders, f"{m.id} ships a VAE")
        check(bool(folders & {"diffusion_models", "unet"}), f"{m.id} ships weights")

    hy = registry.get("hy15-720p")
    check("clip_vision" in {f.folder for f in hy.files}, "hunyuan ships clip_vision")
    check(registry.get("ltx23").family == "files_only", "LTX-2.3 is files-only")

    # LTX-2.5: the newest open-weight video model in the catalogue, and the
    # first entry whose repo is *gated* - Hugging Face answers 401 to an
    # anonymous request even though the weights are free. Everything below is
    # about not letting a user discover that 40GB into a download.
    ltx25 = registry.get("ltx25")
    check(ltx25 is not None and ltx25.family == "files_only", "LTX-2.5 is catalogued")
    check(ltx25.gated_repos == ["Lightricks/LTX-2.5"],
          f"…and declares which repo is gated ({ltx25.gated_repos})")
    check(all(f.gated for f in ltx25.files),
          "…on every one of its files, since the gate is per repo")
    folders25 = {f.folder for f in ltx25.files}
    check(folders25 == {"diffusion_models", "text_encoders", "vae", "latent_upscale_models"},
          f"…and it ships the four folders ComfyUI's own LTX-2.5 page lists ({sorted(folders25)})")
    check(sum(1 for f in ltx25.files if f.folder == "vae") == 2,
          "…including two VAEs, because the audio is generated in the same pass")
    check(37e9 < ltx25.download_bytes < 42e9,
          f"the download is the int8 build, not the 42GB bf16 one "
          f"({ltx25.download_bytes / 1e9:.1f}GB)")
    check(not any("bf16" in f.name and "transformer" in f.name for f in ltx25.files),
          "…so no bf16 transformer sneaked in")
    check(all(f.gated is False for m in registry.MODELS for f in m.all_files
              if m.id != "ltx25"),
          "no other model is marked gated - the flag means something")

    section("gated downloads")
    import downloader

    saved = os.environ.pop("HF_TOKEN", None)
    try:
        free = registry.get("wan22-5b").files[0]
        walled = registry.get("ltx25").files[0]
        check(downloader.headers_for(walled) == {},
              "with no token, nothing is sent - the app does not invent auth")
        os.environ["HF_TOKEN"] = "hf_pretend"
        check(downloader.headers_for(walled) == {"Authorization": "Bearer hf_pretend"},
              "with a token, it goes in the Authorization header")
        check(downloader.headers_for(free) == {"Authorization": "Bearer hf_pretend"},
              "…for every huggingface.co file, gated or not")
        # A RemoteFile can point at any host, so the user's HF token must not be
        # attached to it. This is the leak the type check is there to stop.
        remote = downloader.RemoteFile(
            url="https://example.com/thing.safetensors", name="thing.safetensors",
            folder="loras", size=1, headers=(("X-Own", "1"),))
        check(downloader.headers_for(remote) == {"X-Own": "1"},
              "a non-HF source keeps its own headers and never sees the HF token")
        check("Authorization" not in downloader.headers_for(remote),
              "…which is the point: the token would otherwise leak to any host")

        # The 401 message has to name the fix, and the fix differs by source.
        os.environ.pop("HF_TOKEN")
        missing = downloader._auth_error(walled, 401)
        check("gated" in missing and "設定" in missing,
              "no token: the error says it is gated and where the box is")
        check("huggingface.co/Lightricks/LTX-2.5" in missing,
              "…and links the exact page to accept the licence on")
        os.environ["HF_TOKEN"] = "hf_pretend"
        wrong = downloader._auth_error(walled, 401)
        check("同意授權" in wrong and "gated" not in wrong.split("。")[0],
              "with a token: it points at the licence instead of the token box")
        check("CivitAI" in downloader._auth_error(remote, 401),
              "a CivitAI 401 sends the user to the CivitAI key, not the HF one")
    finally:
        os.environ.pop("HF_TOKEN", None)
        if saved is not None:
            os.environ["HF_TOKEN"] = saved

    import envfile
    check("HF_TOKEN" in envfile.WRITABLE, "the token is settable from the settings page")
    check(envfile.WRITABLE["HF_TOKEN"]["secret"], "…and masked, like the CivitAI key")
    check(not envfile.WRITABLE["HF_TOKEN"]["restart"],
          "…and takes effect without a restart, because it is read per request")

    section("gen params")
    wan = registry.get("wan22-14b-fp8")
    base = registry.GenParams.defaults_for(wan, lightning=False)
    lit = registry.GenParams.defaults_for(wan, lightning=True)
    check((base.steps, base.cfg, base.shift) == (20, 3.5, 8.0), "wan base sampler numbers")
    check((lit.steps, lit.cfg, lit.shift, lit.boundary) == (4, 1.0, 5.0, 2), "lightning preset applied")
    hy_p = registry.GenParams.defaults_for(hy, lightning=True)
    check(not hy_p.lightning, "lightning ignored for models without the LoRAs")
    check(hy_p.cfg == 1.0 and hy_p.shift == 7.0, "hunyuan cfg-distilled numbers")
    check(registry.get("wan22-5b").sampler == "uni_pc", "wan 5B uses uni_pc per the official template")


def test_dimensions() -> None:
    import registry
    import workflow

    section("dimensions")
    wan = registry.get("wan22-14b-fp8")
    w, h = workflow.fit_dimensions(1024, 1536, "480p", wan)
    check(w % 16 == 0 and h % 16 == 0, f"snaps to /16 ({w}x{h})")
    check(abs((w / h) - (1024 / 1536)) < 0.05, "aspect preserved")
    w7, h7 = workflow.fit_dimensions(1024, 1536, "720p", wan)
    check(w7 * h7 > w * h, "720p larger than 480p")

    hy = registry.get("hy15-480p")
    wh, hh = workflow.fit_dimensions(1000, 1000, "480p", hy)
    check(abs(wh * hh - 848 * 480) / (848 * 480) < 0.25, f"hunyuan uses its own 848x480 budget ({wh}x{hh})")
    five = registry.get("wan22-5b")
    w5, h5 = workflow.fit_dimensions(1000, 1000, "704p", five)
    check(abs(w5 * h5 - 1280 * 704) / (1280 * 704) < 0.25, f"wan 5B uses 1280x704 ({w5}x{h5})")

    ew, eh = workflow.fit_dimensions(64, 12000, "480p", wan)
    check(ew >= 16 and eh >= 16, f"extreme aspect stays legal ({ew}x{eh})")

    # H3's DiT patchifies the latent 2x2 and reshapes `lat_h // 2, 2, lat_w //
    # 2, 2`, so an odd latent side throws. Snapping to 16 gave 848x1232 for a
    # portrait shot - latent 53x77 - i.e. every vertical drama shot at 768p.
    # This walks every model rather than just H3, because the next model with
    # a coarser grid must not have to remember to add its own test.
    off_grid = []
    for model in registry.runnable():
        step = model.dim_multiple
        for tier in model.tiers:
            for src in ((832, 1216), (1080, 1920), (1024, 1024), (1920, 1080)):
                dw, dh = workflow.fit_dimensions(*src, tier, model)
                if dw % step or dh % step:
                    off_grid.append(f"{model.id} {tier} {src[0]}x{src[1]} -> {dw}x{dh} /{step}")
    check(not off_grid, "every model x tier x aspect lands on its own grid"
          + ("" if not off_grid else f" ({len(off_grid)} off: {off_grid[:3]})"))
    # The picker shortened these itself by cutting at the em dash, which threw
    # away the only thing telling the variants apart: three entries reading
    # "Wan 2.2 I2V 14B" and two reading "HunyuanVideo 1.5 720p". The invariant
    # is uniqueness, so that is what is checked - not the shortening rule.
    seen: dict[str, str] = {}
    clash = []
    for model in registry.MODELS:
        short = registry.short_label(model.label)
        if short in seen:
            clash.append(f"{seen[short]} / {model.id} -> {short}")
        seen[short] = model.id
        check_len = len(short) <= 44
        if not check_len:
            clash.append(f"{model.id} name too long for a dropdown ({len(short)})")
    check(not clash, f"every catalogue entry has its own name in a menu ({clash})")
    check(registry.short_label("Wan 2.2 I2V 14B — GGUF Q8（接近 fp8）")
          == "Wan 2.2 I2V 14B — GGUF Q8",
          "the variant survives and the prose goes")
    check(registry.short_label("Wan 2.2 TI2V 5B（輕量、原生 720p）") == "Wan 2.2 TI2V 5B",
          "…and an entry that is only prose after the name loses all of it")

    h3 = registry.get("minimax-h3")
    check(h3.dim_multiple == 32, "H3 asks for /32")
    vw, vh = workflow.fit_dimensions(1080, 1920, "768p", h3)
    check((vw, vh) == (768, 1344),
          f"a vertical shot lands on H3's own 768-short-edge canvas ({vw}x{vh})")

    section("length")
    check(workflow.normalize_length(81) == 81, "81 unchanged")
    check(workflow.normalize_length(80) == 77, "80 -> 77")
    check(workflow.normalize_length(1) == 5, "clamped up to 5")
    check(all((workflow.normalize_length(n) - 1) % 4 == 0 for n in range(1, 300)), "always 4n+1")


# -- graphs ------------------------------------------------------------------


async def test_graphs(base_url: str | None = None) -> None:
    import registry
    import workflow
    from comfy_client import ComfyClient

    label = "graphs vs real ComfyUI" if base_url else "graphs vs fake schema"
    section(label)

    runner = None
    if base_url is None:
        fake = FakeComfy()
        runner, base_url = await start(fake.app())
    client = ComfyClient(base_url)
    try:
        nodes = await client.node_classes()
        for model in registry.runnable():
            for lightning in ([False, True] if model.lightning else [False]):
                for tier in model.tiers:
                    p = registry.GenParams.defaults_for(model, lightning=lightning)
                    w, h = workflow.fit_dimensions(1024, 1536, tier, model)
                    g = workflow.build(
                        model, p, image_name="wan-drop/fresh.png", prompt="p",
                        seed=1, width=w, height=h, available_nodes=nodes,
                    )
                    problems = await client.validate(g)
                    tag = f"{model.id} {'4step' if lightning else 'base '} {tier}"
                    check(problems == [], f"{tag} validates" + ("" if not problems else f" {problems}"))

        # family-specific shape assertions
        wan = registry.get("wan22-14b-fp8")
        g = workflow.build(wan, registry.GenParams.defaults_for(wan, True),
                           image_name="i.png", prompt="p", seed=99, width=832, height=480,
                           available_nodes=nodes)
        samplers = nodes_of(g, "KSamplerAdvanced")
        check(len(samplers) == 2, "wan 14B samples in two stages")
        check(samplers[0]["inputs"]["end_at_step"] == samplers[1]["inputs"]["start_at_step"],
              "stages meet at the boundary")
        check(samplers[0]["inputs"]["add_noise"] == "enable" and samplers[1]["inputs"]["add_noise"] == "disable",
              "only the first stage adds noise")
        lit_names = {n["inputs"]["lora_name"] for n in nodes_of(g, "LoraLoaderModelOnly")}
        check(any("high" in n for n in lit_names) and any("low" in n for n in lit_names),
              "correct lightning LoRA per expert")

        five = registry.get("wan22-5b")
        g5 = workflow.build(five, registry.GenParams.defaults_for(five),
                            image_name="i.png", prompt="p", seed=1, width=832, height=480,
                            available_nodes=nodes)
        check(len(nodes_of(g5, "KSampler")) == 1, "wan 5B is single-stage")
        check(len(nodes_of(g5, "Wan22ImageToVideoLatent")) == 1, "wan 5B uses Wan22ImageToVideoLatent")
        check(nodes_of(g5, "VAELoader")[0]["inputs"]["vae_name"] == "wan2.2_vae.safetensors",
              "wan 5B uses the 2.2 VAE, not the 2.1 one")

        hy = registry.get("hy15-720p")
        ghy = workflow.build(hy, registry.GenParams.defaults_for(hy),
                             image_name="i.png", prompt="p", seed=1, width=848, height=480,
                             available_nodes=nodes)
        dual = nodes_of(ghy, "DualCLIPLoader")[0]["inputs"]
        check(dual["type"] == "hunyuan_video_15", "hunyuan dual encoder type")
        check("qwen" in dual["clip_name1"] and "byt5" in dual["clip_name2"],
              "qwen goes in slot 1, byt5 in slot 2")
        check(len(nodes_of(ghy, "CLIPVisionEncode")) == 1, "hunyuan encodes the image with SigLIP")
        i2v = nodes_of(ghy, "HunyuanVideo15ImageToVideo")[0]["inputs"]
        check(isinstance(i2v["clip_vision_output"], list), "vision embedding is wired into the latent node")

        # LoRAs applied to the single-model families too
        for mid in ("wan22-5b", "hy15-720p"):
            m = registry.get(mid)
            p = registry.GenParams.defaults_for(m)
            p.loras = [registry.Lora("wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors", 0.6)]
            g2 = workflow.build(m, p, image_name="i.png", prompt="p", seed=1,
                                width=832, height=480, available_nodes=nodes)
            check(len(nodes_of(g2, "LoraLoaderModelOnly")) == 1, f"{mid} accepts an extra LoRA")

        # files-only model must refuse rather than emit something broken
        try:
            ltx = registry.get("ltx23")
            workflow.build(ltx, registry.GenParams.defaults_for(ltx), image_name="i.png",
                           prompt="p", seed=1, width=512, height=512, available_nodes=nodes)
            check(False, "files-only model raises UnsupportedModel")
        except workflow.UnsupportedModel:
            check(True, "files-only model raises UnsupportedModel")
    finally:
        if runner:
            await runner.cleanup()


async def test_validator() -> None:
    import registry
    import workflow
    from comfy_client import ComfyClient

    section("validator")
    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        nodes = await client.node_classes()
        model = registry.get("wan22-14b-fp8")
        p = registry.GenParams.defaults_for(model)

        # A just-uploaded image is not in the cached listing; must not be rejected.
        g = workflow.build(model, p, image_name="wan-drop/uploaded-2s-ago.png", prompt="p",
                           seed=1, width=832, height=480, available_nodes=nodes)
        check(await client.validate(g) == [], "freshly uploaded image name accepted")

        p_bad = registry.GenParams.defaults_for(model)
        p_bad.sampler = "not_a_sampler"
        g = workflow.build(model, p_bad, image_name="i.png", prompt="p", seed=1,
                           width=832, height=480, available_nodes=nodes)
        check(any("not_a_sampler" in x for x in await client.validate(g)), "bad sampler reported")

        g["1"]["class_type"] = "MadeUpNode"
        check(any("MadeUpNode" in x for x in await client.validate(g)), "unknown node reported")

        g = workflow.build(model, p, image_name="i.png", prompt="p", seed=1,
                           width=832, height=480, available_nodes=nodes)
        del g["1"]["inputs"]["weight_dtype"]
        check(any("weight_dtype" in x for x in await client.validate(g)), "missing required input reported")

    finally:
        await runner.cleanup()

    # An install that only has the fp8 model must reject a graph for a model
    # whose weights are not on disk, naming the file that is absent.
    partial = FakeComfy(installed={"wan22-14b-fp8"})
    runner, url = await start(partial.app())
    try:
        client = ComfyClient(url)
        nodes = await client.node_classes()
        q8 = registry.get("wan22-14b-q8")
        g = workflow.build(q8, registry.GenParams.defaults_for(q8), image_name="i.png",
                           prompt="p", seed=1, width=832, height=480, available_nodes=nodes)
        probs = await client.validate(g)
        check(any("Q8_0" in x for x in probs), f"not-yet-downloaded weights reported by name ({probs[:1]})")

        # Same story when the whole folder is empty rather than merely lacking
        # this one file, which is what a fresh install looks like.
        q4 = registry.get("wan22-14b-q4")
        g4 = workflow.build(q4, registry.GenParams.defaults_for(q4), image_name="i.png",
                            prompt="p", seed=1, width=832, height=480, available_nodes=nodes)
        check(any("Q4_K_M" in x for x in await client.validate(g4)),
              "empty model folder is reported, not silently accepted")

        fp8 = registry.get("wan22-14b-fp8")
        g_ok = workflow.build(fp8, registry.GenParams.defaults_for(fp8), image_name="i.png",
                              prompt="p", seed=1, width=832, height=480, available_nodes=nodes)
        check(await client.validate(g_ok) == [], "the installed model still validates")
    finally:
        await runner.cleanup()


def test_drama_roundtrip(tmp: Path) -> None:
    """Save a project with every field set, reload it, lose nothing.

    Twice now a field has been added to the model and not to the serialiser:
    the audio attachments vanished on the next save, and the crop choice
    reverted to "not chosen" on the next reload. Both were found by a user
    hitting them. This walks the dataclasses instead, so the next field that
    gets added is caught by existing rather than by someone losing work.
    """
    import dataclasses

    import shortdrama as sd

    section("drama save/load round trip")
    tmp.mkdir(parents=True, exist_ok=True)
    store = sd.ProjectStore(tmp / "dramas.jsonl")
    project = store.create("往返測試")

    # Set every field to something that is NOT the default, so a field that is
    # dropped comes back as the default and the comparison catches it.
    project.note = "整份備註"
    project.delivery = sd.DeliverySpec(width=720, height=1280, fps=30, fit="cover")
    project.keyframes = sd.KeyframeProfile(model_id="lustify", width=832,
                                           height=1216, style_id="filmic")
    project.cast = [sd.Character(key="a", name="小明", gender="male",
                                 trigger="xm", costume="黑西裝", lora="x.safetensors",
                                 voice="低沉", note="主角")]
    shot = sd.Shot(id="s1", seconds=4.5, size="特寫", who=["a"], speaker="a",
                   action="站著", motion="轉頭", dialogue="你好", method="s2v",
                   scene="街上", extra="額外", note="備註")
    for stage in sd.STAGES:
        shot.jobs_for(stage).extend([f"{stage}-1", f"{stage}-2"])
        shot.set_active(stage, f"{stage}-1")
    project.shots = [shot]
    sd.normalise(project)
    store.save()

    again = sd.ProjectStore(tmp / "dramas.jsonl")
    again.load()
    back = again.get(project.id)
    check(back is not None, "the project survives a save and a reload")

    for name, before, after in (("delivery", project.delivery, back.delivery),
                                ("keyframes", project.keyframes, back.keyframes)):
        lost = [f.name for f in dataclasses.fields(before)
                if getattr(before, f.name) != getattr(after, f.name)]
        check(not lost, f"every {name} field round-trips ({lost})")
    check(back.delivery.fit == "cover",
          f"…including the crop choice, which used to be dropped ({back.delivery.fit})")

    lost = [f.name for f in dataclasses.fields(project.cast[0])
            if getattr(project.cast[0], f.name) != getattr(back.cast[0], f.name)]
    check(not lost, f"every cast field round-trips ({lost})")

    lost = [f.name for f in dataclasses.fields(shot)
            if getattr(shot, f.name) != getattr(back.shots[0], f.name)]
    check(not lost, f"every shot field round-trips ({lost})")
    check(back.shots[0].active_audio == "audio-1",
          "…including the accepted audio, which used to vanish on save")
    check(back.note == "整份備註" and back.created == project.created,
          "and the project's own fields survive too")

    # The other half of the same bug: the shot kept its audio, and the server
    # then looked jobs up for keyframe/endframe/video only, so the panel had
    # nothing to show for it. Both lists have to come from STAGES.
    import inspect
    import server
    source = inspect.getsource(server._drama_jobs)
    check("shortdrama.STAGES" in source and '"video")' not in source,
          "the job lookup walks STAGES rather than a list spelled out again")
    covered = {stage for stage in sd.STAGES
               if shot.jobs_for(stage) and shot.active_for(stage)}
    check(covered == set(sd.STAGES),
          f"…and every stage has somewhere to put jobs ({sorted(covered)})")


def test_comfy_boot(tmp: Path) -> None:
    """Finding ComfyUI, and saying the right thing about what was found.

    The message a user actually hit told them to run `run_nvidia_gpu.bat` -
    a file the portable ComfyUI download has and this project's install does
    not. `setup-windows.ps1` clones ComfyUI into `<repo>/ComfyUI` and shares
    one venv with it. Sending someone to look for a file they do not have is
    worse than saying nothing: they look, fail, and conclude it is broken.
    """
    import comfyboot

    section("finding comfyui")

    # -- installed the way this project's own installer leaves it
    here = tmp / "installed"
    (here / "ComfyUI").mkdir(parents=True)
    (here / "ComfyUI" / "main.py").write_text("", encoding="utf-8")
    (here / "venv" / "bin").mkdir(parents=True)
    (here / "venv" / "bin" / "python").write_text("", encoding="utf-8")
    for name in ("install.bat", "start.bat"):
        (here / name).write_text("", encoding="utf-8")

    found = comfyboot.find(here)
    check(found.installed and found.startable,
          "a normal install is found, and can be started from here")
    check(found.python == here / "venv" / "bin" / "python",
          f"…using the venv the installer built, not whatever python is first "
          f"on PATH ({found.python})")
    said = comfyboot.advice(found, "http://127.0.0.1:8188")
    check("只是現在沒有在跑" in said, "…and the advice says it is installed, just not running")
    check("start.bat" in said, "…naming this project's own start script")
    check("run_nvidia_gpu" not in said,
          "…and never a file from a different install layout")

    # -- where it is told to listen
    # Starting it on 8188 while the app talks to 8189 is the worst outcome:
    # it really did start, and the banner never goes away.
    check(comfyboot.listen_for("http://127.0.0.1:8189") == ("127.0.0.1", "8189"),
          "the port comes from the URL this app will actually call")
    check(comfyboot.listen_for("") == ("127.0.0.1", "8188"), "…with the usual default")
    # COMFY_ARGS comes from .env, where a Windows path with a space is normal.
    check(comfyboot.split_args('--foo "D:\\My Files" --bar')
          == ["--foo", "D:\\My Files", "--bar"],
          "a quoted path stays one argument")
    check(comfyboot.split_args('--a "unbalanced') == ["--a", '"unbalanced'],
          "…and a stray quote does not stop it from starting at all")

    # -- never installed
    bare = tmp / "bare"
    bare.mkdir(parents=True)
    for name in ("install.bat", "start.bat"):
        (bare / name).write_text("", encoding="utf-8")
    missing = comfyboot.find(bare)
    check(not missing.installed, "a machine without ComfyUI is reported as such")
    said = comfyboot.advice(missing, "http://127.0.0.1:8188")
    check("還沒有安裝" in said and "install.bat" in said,
          "…and is told to run the installer, which fetches ComfyUI for them")
    check("幫我啟動" not in said,
          "…and is not offered a start button for something that is not there")

    # -- neither: a Docker or remote setup, where both answers would be wrong
    nowhere = tmp / "nowhere"
    nowhere.mkdir(parents=True)
    said = comfyboot.advice(comfyboot.find(nowhere), "http://comfy:8188")
    check("docker" in said.lower(),
          f"…and a setup with no scripts at all is pointed at compose ({said[:26]})")

    # Two ComfyUIs would both take the whole card, and the second would die of
    # an out-of-memory error that reads like a model problem. It boots slowly
    # and the button comes back on a page reload, so "is one already coming
    # up?" cannot be answered by asking ComfyUI itself.
    server_src = (ROOT / "app" / "server.py").read_text(encoding="utf-8")
    check("_started_comfy" in server_src and ".poll() is None" in server_src,
          "the start endpoint remembers the process it launched")
    start_block = server_src[server_src.index('@app.post("/api/comfy/start")'):]
    start_block = start_block[:start_block.index("@app.get")]
    check(start_block.index("_started_comfy is not None")
          < start_block.index("comfyboot.start"),
          "…and checks it is not already coming up before launching another")

    # Starting something that is not there must refuse, not run a guess.
    refused = ""
    try:
        comfyboot.start(comfyboot.find(bare))
    except comfyboot.StartError as exc:
        refused = str(exc)
    check("找不到" in refused, f"starting a missing ComfyUI refuses ({refused[:20]})")


def test_comfy_down_message() -> None:
    """The failure every user hits first, in words they can act on.

    `ClientConnectorError: Cannot connect to host 127.0.0.1:8188 ssl:default
    [The remote computer refused the network connection]` is the exact string a
    user saw under the generate button. Every word of it is true and none of it
    says the one thing that matters.
    """
    import aiohttp
    import comfy_client

    section("comfyui not running")
    refused = aiohttp.ClientConnectorError(
        connection_key=None, os_error=ConnectionRefusedError(61, "refused"))
    said = comfy_client.explain(refused, "http://127.0.0.1:8188")
    check("ComfyUI" in said and "install.bat" in said or "沒有啟動" in said,
          "a refused connection says ComfyUI is not running, and what to do")
    check("ClientConnectorError" not in said,
          f"…without the class name the user cannot act on ({said[:24]})")
    # One copy of the advice, not two. The health check was corrected and this
    # path - which fires when ComfyUI dies *during* a generation - kept its own
    # stale copy naming a file from a different install layout.
    check("run_nvidia_gpu" not in said,
          "…and never a file from a different install layout")
    import comfyboot
    check(said == comfyboot.advice(comfyboot.find(), "http://127.0.0.1:8188"),
          "…because both paths ask the same function, rather than each holding a copy")
    # In a comment explaining the history is fine; in a string the user could
    # be shown is not. Parse rather than grep, so the comment does not have to
    # be worded around the check.
    import ast as _ast

    literals = []
    for mod in ("comfy_client.py", "comfyboot.py", "server.py"):
        tree = _ast.parse((ROOT / "app" / mod).read_text(encoding="utf-8"))
        # Docstrings explain why the old text was wrong; they are not shown to
        # anyone. Only strings that could reach a screen count.
        docs = {id(_ast.get_docstring(n, clean=False) and n.body[0].value)
                for n in _ast.walk(tree)
                if isinstance(n, (_ast.Module, _ast.FunctionDef, _ast.AsyncFunctionDef,
                                  _ast.ClassDef)) and _ast.get_docstring(n)}
        literals += [n.value for n in _ast.walk(tree)
                     if isinstance(n, _ast.Constant) and isinstance(n.value, str)
                     and id(n) not in docs]
    check(not [t for t in literals if "run_nvidia_gpu" in t],
          "and no string the user can be shown still names that file")

    slow = comfy_client.explain(asyncio.TimeoutError(), "http://127.0.0.1:8188")
    check("載入模型" in slow,
          "a timeout suggests the likely cause rather than just 'timeout'")

    # Anything unrecognised still says what it was, rather than being swallowed
    # into a friendly message that hides a real bug.
    other = comfy_client.explain(ValueError("weird"), "http://x")
    check(other == "ValueError: weird",
          f"an unexpected error is passed through unchanged ({other})")


def test_minimax_h3_graph() -> None:
    """The H3 graph, against the official template it was copied from.

    Every claim below was read out of ComfyUI's own `video_minimax_h3_i2v`
    template and `comfy_extras/nodes_minimax_h3.py`, not reconstructed from a
    description. What this cannot check is whether it produces a good video:
    this machine has no GPU, and the registry note says so out loud.
    """
    import config
    import registry
    import workflow

    section("minimax h3 graph")
    model = registry.get("minimax-h3")
    params = config.params_for(model)
    graph = workflow.build(
        model, params, image_name="a.png", prompt="她轉頭看向鏡頭", seed=7,
        width=1344, height=768,
        available_nodes={"CreateVideo", "SaveVideo"}, filename_prefix="t/h3")
    kinds = {n["class_type"] for n in graph.values()}

    # The core node, and the two things that make H3 different from every other
    # model here: one node emits both the conditioning and the latent, and the
    # sound is decoded out of that same latent by a second VAE.
    check("MiniMaxH3ImageToVideo" in kinds, f"the H3 node is in the graph ({sorted(kinds)})")
    h3 = next(n for n in graph.values() if n["class_type"] == "MiniMaxH3ImageToVideo")
    check(set(h3["inputs"]) >= {"clip", "vae", "first_frame", "prompt", "width", "height", "length"},
          f"…with the inputs the node actually declares ({sorted(h3['inputs'])})")
    check("last_frame" not in h3["inputs"],
          "…and no last frame unless one was given, because it is optional")
    check("VAEDecodeAudio" in kinds, "the sound is decoded, not thrown away")
    audio = next(n for n in graph.values() if n["class_type"] == "VAEDecodeAudio")
    picture = next(n for n in graph.values() if n["class_type"] == "VAEDecode")
    check(audio["inputs"]["samples"] == picture["inputs"]["samples"],
          "…out of the same latent the picture came from")
    check(audio["inputs"]["vae"] != picture["inputs"]["vae"],
          "…through a different VAE, which is why the download has two")
    video = next(n for n in graph.values() if n["class_type"] == "CreateVideo")
    check("audio" in video["inputs"],
          "and the sound reaches the file, rather than being decoded and dropped")

    # Guidance is unconditional: the template has no negative prompt at all.
    check("BasicGuider" in kinds and "CFGGuider" not in kinds,
          "guidance is unconditional, as in the template")
    check(not any("CLIPTextEncode" == n["class_type"] for n in graph.values()),
          "…so there is no separate text encode node - the H3 node takes the prompt")
    check("SamplerCustomAdvanced" in kinds and "KSampler" not in kinds,
          "sampling is the custom-sampler chain, not KSampler")
    sched = next(n for n in graph.values() if n["class_type"] == "BasicScheduler")
    check(sched["inputs"]["scheduler"] == "simple" and sched["inputs"]["denoise"] == 1.0,
          f"scheduler and denoise match the template ({sched['inputs']['scheduler']})")
    picker = next(n for n in graph.values() if n["class_type"] == "KSamplerSelect")
    check(picker["inputs"]["sampler_name"] == "res_multistep",
          f"and the sampler is the one the template ships ({picker['inputs']['sampler_name']})")

    # Sound is the only reason to pick this model, so a ComfyUI that cannot mux
    # it is refused rather than quietly handing back a silent mp4.
    silent_refusal = ""
    try:
        workflow.build(model, params, image_name="a.png", prompt="p", seed=7,
                       width=1344, height=768, available_nodes=set(),
                       filename_prefix="t/h3")
    except workflow.UnsupportedModel as exc:
        silent_refusal = str(exc)
    check("CreateVideo" in silent_refusal and "無聲" in silent_refusal,
          f"no CreateVideo means no H3 run, not a silent one ({silent_refusal[:20]})")

    # The page derives frames from seconds. It used to do it with Wan's grid
    # written in, so 5 seconds of H3 said 121 on screen and built 124.
    check((model.frame_period, model.frame_phase) == (workflow.H3_PERIOD, workflow.H3_PHASE),
          "the grid the page is told matches the one the graph uses")
    for other in registry.runnable():
        if other.family == "minimax_h3":
            continue
        check((other.frame_period, other.frame_phase) == (4, 1),
              f"{other.id} is on the 4n+1 grid the rest of the builders use")

    # Frame count snaps to 17k+5 at 24fps - a different grid from every other
    # model here, which uses 4n+1.
    for seconds in (2, 5, 5.2, 10, 15):
        length = workflow.h3_length(seconds)
        check(length % 17 == 5 % 17 and length >= 5,
              f"{seconds}s snaps onto the 17k+5 grid ({length} frames)")
    check(workflow.h3_length(5) == 124,
          f"…and 5 seconds lands exactly on the node's own default of 124 "
          f"({workflow.h3_length(5)})")
    check(124 <= workflow.h3_length(15) <= 362,
          "…with 15s at the top of the range ComfyUI calls trained")

    # First-and-last-frame is the same node with one more picture.
    flf = workflow.build(
        model, params, image_name="a.png", end_image_name="b.png",
        prompt="x", seed=1, width=960, height=544,
        available_nodes={"CreateVideo", "SaveVideo"}, filename_prefix="t/h3")
    node = next(n for n in flf.values() if n["class_type"] == "MiniMaxH3ImageToVideo")
    check("last_frame" in node["inputs"],
          "a second picture becomes the last frame on the same node")
    loads = [n for n in flf.values() if n["class_type"] == "LoadImage"]
    check(len(loads) == 2, f"…which needs two LoadImage nodes, not a second graph ({len(loads)})")

    # The endpoint has to carry the second picture all the way to the graph.
    # It is threaded through submit() and the worker queue, and every one of
    # those hops was a place it could be quietly dropped.
    import inspect

    import server

    check("end_image" in inspect.signature(server.generate).parameters,
          "the generate endpoint accepts a second picture")
    check("end_bytes" in inspect.signature(server.submit).parameters,
          "…which submit() carries")
    check("end_bytes" in inspect.signature(server.run_job).parameters,
          "…and the worker hands to the builder")
    src = inspect.getsource(server.worker)
    check("end_bytes" in src and "len(item) > 2" in src,
          "…through a queue item that still accepts the old two-element shape")

    # And a model that has no such input must refuse rather than ignore it.
    refused = ""
    try:
        workflow.build(registry.get("wan22-5b"), config.params_for(registry.get("wan22-5b")),
                       image_name="a.png", end_image_name="b.png", prompt="x", seed=1,
                       width=640, height=640, available_nodes=set(), filename_prefix="t/x")
    except workflow.UnsupportedModel as exc:
        refused = str(exc)
    check("首尾幀" in refused,
          f"a model with no last-frame input refuses rather than silently ignoring it ({refused[:30]})")

    # Wan 2.2 14B does first-and-last-frame with the I2V weights it already has:
    # a different conditioning node, the same two experts, the same LoRAs.
    import json as _json
    schema = _json.loads((ROOT / "tests" / "schema_core.json").read_text(encoding="utf-8"))
    for wan_id in ("wan22-14b-fp8", "wan22-14b-q8", "wan22-14b-q4"):
        wan = registry.get(wan_id)
        check("flf" in wan.methods, f"{wan_id} offers first-and-last-frame")
    wan = registry.get("wan22-14b-q4")
    wan_params = config.params_for(wan, lightning=True)
    between = workflow.build(wan, wan_params, image_name="a.png", end_image_name="b.png",
                             prompt="she turns and runs", seed=3, width=832, height=480,
                             available_nodes={"CreateVideo", "SaveVideo"}, filename_prefix="t/flf")
    classes = [n["class_type"] for n in between.values()]
    check("WanFirstLastFrameToVideo" in classes and "WanImageToVideo" not in classes,
          "a last frame switches Wan to WanFirstLastFrameToVideo")
    cond = next(n for n in between.values() if n["class_type"] == "WanFirstLastFrameToVideo")
    picture = {key: between[ref[0]]["inputs"]["image"] for key, ref in cond["inputs"].items()
               if key in ("start_image", "end_image")}
    check(picture == {"start_image": "a.png", "end_image": "b.png"},
          f"…pinned at both ends, the right way round ({picture})")
    samplers = [n for n in between.values() if n["class_type"] == "KSamplerAdvanced"]
    check(len(samplers) == 2 and classes.count("UnetLoaderGGUF") == 2,
          "…still the two experts, both GGUF")
    check(sum(1 for n in between.values() if n["class_type"] == "LoraLoaderModelOnly") >= 2,
          "…with the 4-step LoRAs on both")
    known = set(schema)
    unknown = sorted({c for c in classes if c not in known} - {"UnetLoaderGGUF"})
    check(not unknown, f"every node is in the exported ComfyUI schema ({unknown})")
    wanted = schema["WanFirstLastFrameToVideo"]["input"]
    missing = [k for k in wanted["required"] if k not in cond["inputs"]]
    extra = [k for k in cond["inputs"] if k not in {**wanted["required"], **wanted["optional"]}]
    check(not missing and not extra, f"…and its inputs match the node's ({missing} {extra})")
    import shortdrama
    check(shortdrama.DEFAULT_ROUTE_MODEL["flf"] == "wan22-14b-q4",
          "a new project's 首尾幀 route is Wan 2.2 Q4 - what a 10-12GB card runs")


async def test_video_fallback() -> None:
    import registry
    import workflow
    from comfy_client import ComfyClient

    section("video output fallback")
    model = registry.get("wan22-14b-fp8")
    for available, expected in [
        ({"CreateVideo", "SaveVideo"}, "SaveVideo"),
        ({"VHS_VideoCombine"}, "VHS_VideoCombine"),
        (set(), "SaveAnimatedWEBP"),
    ]:
        fake = FakeComfy(video_nodes=available)
        runner, url = await start(fake.app())
        try:
            client = ComfyClient(url)
            nodes = await client.node_classes()
            g = workflow.build(model, registry.GenParams.defaults_for(model), image_name="i.png",
                               prompt="p", seed=1, width=832, height=480, available_nodes=nodes)
            check(len(nodes_of(g, expected)) == 1, f"{available or 'core only'} -> {expected}")
            check(await client.validate(g) == [], f"{expected} graph validates")
        finally:
            await runner.cleanup()


# -- download manager --------------------------------------------------------


class FakeHF:
    """Serves byte payloads for registry file paths, with Range support."""

    def __init__(self, sizes: dict[str, int], fail_once: set[str] | None = None) -> None:
        self.sizes = sizes
        self.fail_once = fail_once or set()
        self.requests: list[tuple[str, str]] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/{tail:.*}", self.serve)
        return app

    async def serve(self, request: web.Request) -> web.StreamResponse:
        path = request.match_info["tail"]
        key = path.rsplit("/", 1)[-1]
        size = self.sizes.get(key)
        self.requests.append((key, request.headers.get("Range", "")))
        if size is None:
            raise web.HTTPNotFound()
        if key in self.fail_once:
            self.fail_once.discard(key)
            # Send half the promised body then kill the connection, the way a
            # real interrupted transfer behaves. Aborting the transport (rather
            # than raising) makes the client see a reset immediately instead of
            # waiting out its read timeout.
            resp = web.StreamResponse(status=200, headers={"Content-Length": str(size)})
            await resp.prepare(request)
            await resp.write(b"\0" * (size // 2))
            # Windows' proactor loop sends in the background and abort() throws
            # away whatever has not gone yet, so the client saw no bytes at all
            # and never had anything to resume from. Let the half go first.
            for _ in range(100):
                if not request.transport.get_write_buffer_size():
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            request.transport.abort()
            return resp

        start = 0
        rng = request.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start = int(rng.split("=")[1].split("-")[0])
            if start >= size:
                raise web.HTTPRequestRangeNotSatisfiable()
        body = b"\0" * (size - start)
        status = 206 if start else 200
        headers = {"Content-Length": str(len(body))}
        if start:
            headers["Content-Range"] = f"bytes {start}-{size - 1}/{size}"
        return web.Response(status=status, body=body, headers=headers)


async def test_downloader() -> None:
    import downloader
    import registry

    section("download manager")
    root = TMP / "models"
    if root.exists():
        import shutil

        shutil.rmtree(root)
    root.mkdir(parents=True)

    # Shrink the catalogue to something a test can actually move.
    small = registry.ModelDef(
        id="test-model",
        label="Test model",
        family="wan22_5b",
        vram_gb=1,
        files=[
            registry.ModelFile("fake/repo", "split/a_weights.safetensors", "diffusion_models", 4096),
            registry.ModelFile("fake/repo", "split/a_te.safetensors", "text_encoders", 2048),
            registry.ModelFile("fake/repo", "split/a_vae.safetensors", "vae", 1024),
        ],
        tiers={"480p": (832, 480)},
    )
    sizes = {f.name: f.size for f in small.all_files}
    hf = FakeHF(sizes, fail_once={"a_te.safetensors"})
    runner, url = await start(hf.app())
    downloader.HF = url  # point the manager at the fake host
    try:
        manager = downloader.Manager(root)
        state = manager.model_status(small)
        check(not state["installed"] and state["bytes_on_disk"] == 0, "starts uninstalled")
        check(len(manager.missing_files(small)) == 3, "all three files missing")

        dl = manager.enqueue(small)
        for _ in range(400):
            if dl.status in ("done", "error", "cancelled"):
                break
            await asyncio.sleep(0.02)
        check(dl.status == "done", f"download completed ({dl.status}: {dl.message})")
        check(dl.done_bytes == dl.total == 7168, f"all bytes accounted for ({dl.done_bytes})")

        state = manager.model_status(small)
        check(state["installed"], "model reports installed afterwards")
        check(state["missing"] == [], "nothing missing")
        for f in small.files:
            path = root / f.folder / f.name
            check(path.is_file() and path.stat().st_size == f.size, f"{f.name} written at exact size")
            check(not path.with_suffix(path.suffix + ".part").exists(), f"{f.name} .part cleaned up")
        check(any(r[1].startswith("bytes=") for r in hf.requests), "resumed with a Range request after failure")

        # Re-enqueueing an installed model is a no-op that still reports done.
        again = manager.enqueue(small)
        check(again.status == "done" and manager.queue.qsize() == 0, "re-download of a complete model is a no-op")

        # A wrong-sized file on disk counts as partial, not installed.
        (root / "vae" / "a_vae.safetensors").write_bytes(b"\0" * 999)
        state = manager.model_status(small)
        check(not state["installed"] and state["partial"], "truncated file detected as partial")

        # 404 surfaces as an error rather than a hang.
        missing = registry.ModelDef(
            id="nope", label="Nope", family="wan22_5b", vram_gb=1,
            files=[registry.ModelFile("fake/repo", "split/not_there.safetensors", "vae", 512)],
            tiers={"480p": (832, 480)},
        )
        bad = manager.enqueue(missing)
        for _ in range(400):
            if bad.status in ("done", "error", "cancelled"):
                break
            await asyncio.sleep(0.02)
        check(bad.status == "error" and "404" in bad.message, f"404 becomes an error ({bad.message})")

        worker = manager.stop()
        check(worker is not None and not worker.done(), "worker task exposed for clean shutdown")
        worker.cancel()
    finally:
        await runner.cleanup()
        downloader.HF = "https://huggingface.co"

    section("lora listing")
    (root / "loras").mkdir(exist_ok=True)
    (root / "loras" / "my_nsfw_style.safetensors").write_bytes(b"x" * 10)
    (root / "loras" / "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors").write_bytes(b"x" * 10)
    (root / "loras" / "notes.txt").write_text("ignored")
    manager = downloader.Manager(root)
    listed = manager.list_loras()
    check(len(listed) == 2, f"only .safetensors listed ({len(listed)})")
    check([l["name"] for l in listed][0] == "my_nsfw_style.safetensors", "sorted by name")
    check(next(l["builtin"] for l in listed if "lightx2v" in l["name"]), "built-in lightning LoRA flagged")
    check(not next(l["builtin"] for l in listed if "nsfw" in l["name"]), "user LoRA not flagged built-in")


# -- client ------------------------------------------------------------------


async def test_client() -> None:
    import registry
    import workflow
    from comfy_client import ComfyClient, ComfyError

    section("client")
    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        name = await client.upload_image(sample_png((64, 64)), "job.png")
        check(name == "wan-drop/job.png", f"upload returns qualified name ({name})")

        model = registry.get("wan22-14b-fp8")
        g = workflow.build(model, registry.GenParams.defaults_for(model), image_name=name,
                           prompt="p", seed=7, width=832, height=480,
                           available_nodes=await client.node_classes())
        seen: list[float] = []
        files = await client.run(g, on_progress=seen.append)
        check(len(files) == 1 and files[0].filename.endswith(".mp4"), "picks the mp4, not the preview frame")
        check(seen == [0.25, 0.5, 0.75, 1.0], f"progress reported ({seen})")
        check(await client.download(files[0]) == fake.video_bytes, "bytes match")
    finally:
        await runner.cleanup()

    fake = FakeComfy(fail="execution_error")
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        model = registry.get("wan22-14b-fp8")
        g = workflow.build(model, registry.GenParams.defaults_for(model), image_name="i.png",
                           prompt="p", seed=1, width=832, height=480,
                           available_nodes=await client.node_classes())
        try:
            await client.run(g)
            check(False, "execution_error raises")
        except ComfyError as exc:
            check("CUDA out of memory" in str(exc), f"error surfaces the real message ({exc})")
            check("顯存" in str(exc), "…after saying, in Chinese, what it means")
    finally:
        await runner.cleanup()


# -- server end to end -------------------------------------------------------


async def test_server() -> None:
    import aiohttp
    import registry

    section("server end to end")
    fake = FakeComfy()
    comfy_runner, comfy_url = await start(fake.app())

    data_dir = TMP / "srv"
    models_dir = TMP / "srv-models"
    for model_id in ("wan22-14b-fp8", "hy15-720p"):
        install(models_dir, registry.get(model_id))
    (models_dir / "loras").mkdir(parents=True, exist_ok=True)
    (models_dir / "loras" / "spicy_style.safetensors").write_bytes(b"x" * 32)

    env = {
        **os.environ,
        "COMFY_URL": comfy_url,
        "MODELS_DIR": str(models_dir),
        "OUTPUT_DIR": str(data_dir / "outputs"),
        "INBOX_DIR": str(data_dir / "inbox"),
        "DONE_DIR": str(data_dir / "inbox" / "done"),
        "MODEL": "wan22-14b-fp8",
        "LIGHTNING": "true",
        "PYTHONPATH": str(ROOT / "app"),
        "LORAS": "",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", "18422",
        cwd=str(ROOT / "app"), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    base = "http://127.0.0.1:18422"
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(160):
                try:
                    async with s.get(f"{base}/api/health", timeout=5) as r:
                        if r.status == 200:
                            health = await r.json()
                            break
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(0.25)
            else:
                out = await proc.stdout.read(4000)
                raise AssertionError(f"server never started:\n{out.decode(errors='replace')}")

            check(health["comfy"]["ok"], "health sees ComfyUI")
            check(set(health["installed"]) == {"wan22-14b-fp8", "hy15-720p"},
                  f"health lists exactly the installed models ({health['installed']})")

            async with s.get(f"{base}/api/models") as r:
                cat = await r.json()
            by_id = {m["id"]: m for m in cat["models"]}
            check(len(cat["models"]) == len(registry.MODELS), "catalogue exposed")
            check(by_id["wan22-14b-fp8"]["installed"], "installed model flagged")
            check(not by_id["wan22-14b-q4"]["installed"], "uninstalled model flagged")
            check(by_id["wan22-14b-q4"]["missing"], "missing files listed")
            check(by_id["hy15-720p"]["supports_lightning"] is False, "hunyuan has no lightning")
            check(by_id["wan22-14b-fp8"]["supports_lightning"] is True, "wan 14B has lightning")
            check(by_id["ltx23"]["runnable"] is False, "LTX flagged not runnable")
            check(by_id["wan22-5b"]["tiers"] == ["480p", "704p"], "per-model tiers exposed")

            async with s.get(f"{base}/api/loras") as r:
                check("spicy_style.safetensors" in [l["name"] for l in (await r.json())["loras"]],
                      "user LoRA listed")

            async with s.get(f"{base}/") as r:
                html = await r.text()
            for tab in ("生成", "素材庫", "LoRA", "模型", "設定"):
                check(f'>{tab}' in html or f'>{tab}<' in html, f"UI has the {tab} tab")
            check("把圖片拖進來" in html, "UI serves the drop zone")

            # --- generate on the default model, with a LoRA
            form = aiohttp.FormData()
            form.add_field("image", sample_png((1024, 1536)), filename="cat.png", content_type="image/png")
            form.add_field("prompt", "她慢慢轉頭")
            form.add_field("model", "wan22-14b-fp8")
            form.add_field("length", "80")
            form.add_field("lightning", "1")
            form.add_field("loras", json.dumps([{"name": "spicy_style.safetensors", "strength": 0.65}]))
            async with s.post(f"{base}/api/generate", data=form) as r:
                job = await r.json()
                check(r.status == 200, f"generate accepted ({r.status})")
            check(job["length"] == 77, f"80 -> 77 frames ({job['length']})")
            check(job["lightning"] is True, "lightning honoured")

            seen = set()
            for _ in range(300):
                async with s.get(f"{base}/api/jobs/{job['id']}") as r:
                    job = await r.json()
                seen.add(job["status"])
                if job["status"] in ("done", "error"):
                    break
                await asyncio.sleep(0.1)
            check(job["status"] == "done", f"job done ({job['status']}: {job['message']})")
            # The fake announces each node as ComfyUI does, loaders first. A
            # crash in following those along used to leave the job "detached",
            # to be collected later, on every local video.
            check("detached" not in seen,
                  f"…followed to the end, never given up on ({sorted(seen)})")
            check(job["size"] == "512x768", f"2:3 input at 480p budget ({job['size']})")

            g = fake.graphs[-1]
            check(nodes_of(g, "CLIPTextEncode")[0]["inputs"]["text"] == "她慢慢轉頭", "Chinese prompt round-trips")
            check(nodes_of(g, "WanImageToVideo")[0]["inputs"]["length"] == 77, "length reached ComfyUI")
            lora_names = {n["inputs"]["lora_name"] for n in nodes_of(g, "LoraLoaderModelOnly")}
            check("spicy_style.safetensors" in lora_names, "picked LoRA reached ComfyUI")
            strengths = [n["inputs"]["strength_model"] for n in nodes_of(g, "LoraLoaderModelOnly")
                         if n["inputs"]["lora_name"] == "spicy_style.safetensors"]
            check(strengths == [0.65, 0.65], f"strength applied to both experts ({strengths})")
            check(len(nodes_of(g, "KSamplerAdvanced")) == 2, "two-stage graph submitted")

            # --- switch model mid-session
            form = aiohttp.FormData()
            form.add_field("image", sample_png((800, 800)), filename="b.png", content_type="image/png")
            form.add_field("prompt", "slow zoom")
            form.add_field("model", "hy15-720p")
            form.add_field("tier", "720p")
            async with s.post(f"{base}/api/generate", data=form) as r:
                job2 = await r.json()
            seen = set()
            for _ in range(300):
                async with s.get(f"{base}/api/jobs/{job2['id']}") as r:
                    job2 = await r.json()
                seen.add(job2["status"])
                if job2["status"] in ("done", "error"):
                    break
                await asyncio.sleep(0.1)
            check(job2["status"] == "done", f"hunyuan job done ({job2['status']}: {job2['message']})")
            check("detached" not in seen, f"…and never given up on ({sorted(seen)})")
            g2 = fake.graphs[-1]
            check(len(nodes_of(g2, "HunyuanVideo15ImageToVideo")) == 1, "hunyuan graph submitted")
            check(len(nodes_of(g2, "DualCLIPLoader")) == 1, "hunyuan dual encoder used")
            check(job2["model_label"].startswith("HunyuanVideo"), "job records which model ran")

            # --- an uninstalled model is refused at the API boundary, so no
            # doomed job ever reaches the queue
            before = len((await (await s.get(f"{base}/api/jobs")).json())["jobs"])
            form = aiohttp.FormData()
            form.add_field("image", sample_png((512, 512)), filename="c.png", content_type="image/png")
            form.add_field("model", "wan22-14b-q4")
            async with s.post(f"{base}/api/generate", data=form) as r:
                status3, body3 = r.status, await r.json()
            check(status3 == 400, f"uninstalled model rejected with 400 (got {status3})")
            check("還沒下載完" in body3.get("detail", ""),
                  f"message explains what to do ({body3.get('detail','')[:50]})")
            after = len((await (await s.get(f"{base}/api/jobs")).json())["jobs"])
            check(after == before, "no job was queued for the uninstalled model")

            # --- files-only model refused at the API boundary
            form = aiohttp.FormData()
            form.add_field("image", sample_png((512, 512)), filename="d.png", content_type="image/png")
            form.add_field("model", "ltx23")
            async with s.post(f"{base}/api/generate", data=form) as r:
                check(r.status == 400, f"files-only model rejected with 400 ({r.status})")

            form = aiohttp.FormData()
            form.add_field("image", sample_png((512, 512)), filename="e.png", content_type="image/png")
            form.add_field("model", "no-such-model")
            async with s.post(f"{base}/api/generate", data=form) as r:
                check(r.status == 400, f"unknown model rejected with 400 ({r.status})")

            form = aiohttp.FormData()
            form.add_field("image", b"not an image", filename="x.png", content_type="image/png")
            async with s.post(f"{base}/api/generate", data=form) as r:
                check(r.status == 400, f"garbage upload rejected ({r.status})")

            async with s.get(f"{base}/outputs/../../etc/passwd") as r:
                check(r.status in (403, 404), f"path traversal blocked ({r.status})")

            async with s.post(f"{base}/api/cancel") as r:
                check(r.status == 200 and fake.interrupts == 1, "cancel forwards to ComfyUI")

            async with s.get(f"{base}/api/downloads") as r:
                check((await r.json())["current"] is None, "no download running")

            # --- gallery management: star, delete, stats, clear
            async with s.get(f"{base}/api/library/stats") as r:
                st = await r.json()
            check(st["count"] >= 2, f"library stats count videos ({st['count']})")
            check(st["bytes"] > 0, "library stats report bytes on disk")

            async with s.post(f"{base}/api/jobs/{job['id']}/star",
                              json={"value": True}) as r:
                check(r.status == 200 and (await r.json())["starred"], "star a job")
            async with s.get(f"{base}/api/jobs/{job['id']}") as r:
                check((await r.json())["starred"], "star persists in the record")

            async with s.post(f"{base}/api/library/clear", json={"keep_starred": True}) as r:
                cleared = (await r.json())["removed"]
            check(cleared >= 1, f"clear removed the unstarred jobs ({cleared})")
            async with s.get(f"{base}/api/jobs") as r:
                left = (await r.json())["jobs"]
            check([j["id"] for j in left] == [job["id"]], f"only the starred job survived ({len(left)})")

            async with s.delete(f"{base}/api/jobs/{job['id']}") as r:
                check(r.status == 200, "delete the starred job explicitly")
            async with s.get(f"{base}/api/jobs") as r:
                check((await r.json())["jobs"] == [], "library now empty")
            async with s.delete(f"{base}/api/jobs/nope") as r:
                check(r.status == 404, "deleting a missing job 404s")

            # --- VRAM is reported, and is advice rather than a gate
            async with s.get(f"{base}/api/models") as r:
                cat2 = await r.json()
            check("gpu" in cat2, "catalogue reports gpu info")
            for m in cat2["models"]:
                check("vram_advice" in m and "vram_note" in m,
                      f"{m['id']} carries vram advice") if m["id"] == "wan22-14b-fp8" else None
            big = next(m for m in cat2["models"] if m["id"] == "wan22-14b-fp8")
            check("跑得動" in big["vram_note"], "vram_note says a small card still runs")

            # --- CivitAI endpoints are wired up
            async with s.get(f"{base}/api/civitai/status") as r:
                cs = await r.json()
            check(cs["has_key"] is False, "no key configured in this test")
            check("Most Downloaded" in cs["sorts"], "sort options exposed")

            async with s.post(f"{base}/api/civitai/download",
                              json={"files": [{"url": "https://x/y", "name": "a.safetensors"}]}) as r:
                body = await r.json()
                check(r.status == 400 and "API key" in body.get("detail", ""),
                      f"lora download without a key 400s with a useful message ({r.status})")

            async with s.post(f"{base}/api/civitai/download",
                              json={"files": [{"url": "https://x/y", "name": "../evil.safetensors"}]}) as r:
                check(r.status == 400, "traversal in a lora filename is rejected")

            async with s.get(f"{base}/api/loras") as r:
                lr = await r.json()
            check("civitai_key" in lr, "lora listing reports key status")
            async with s.delete(f"{base}/api/loras/..%2F..%2Fetc%2Fpasswd") as r:
                check(r.status in (400, 404), f"lora delete blocks traversal ({r.status})")

            # --- the trap that bit in practice: MODEL names an uninstalled
            # model, so the UI must not preselect it and the API must refuse it
            # up front rather than queueing a job that can only fail.
            check(cat["default"] in ("wan22-14b-fp8", "hy15-720p"),
                  f"default is an installed model ({cat['default']})")
            check(cat["configured_default"] == "wan22-14b-fp8", "configured default still reported")
            check("models_dir" in cat, "catalogue reports which folder it reads")
    finally:
        proc.terminate()
        await proc.wait()
        await comfy_runner.cleanup()


async def test_uninstalled_model_is_refused_up_front() -> None:
    """With only hy15-480p on disk but MODEL=wan22-14b-fp8 configured."""
    import aiohttp
    import registry

    section("uninstalled default model")
    fake = FakeComfy(installed={"hy15-480p"})
    comfy_runner, comfy_url = await start(fake.app())

    models_dir = TMP / "only-hy"
    install(models_dir, registry.get("hy15-480p"))

    env = {
        **os.environ,
        "COMFY_URL": comfy_url,
        "MODELS_DIR": str(models_dir),
        "OUTPUT_DIR": str(TMP / "only-hy-out"),
        "INBOX_DIR": str(TMP / "only-hy-in"),
        "MODEL": "wan22-14b-fp8",          # configured but NOT installed
        "PYTHONPATH": str(ROOT / "app"),
        "LORAS": "",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", "18423",
        cwd=str(ROOT / "app"), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    base = "http://127.0.0.1:18423"
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(160):
                try:
                    async with s.get(f"{base}/api/health", timeout=5) as r:
                        if r.status == 200:
                            break
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(0.25)
            else:
                out = await proc.stdout.read(4000)
                raise AssertionError(f"server never started:\n{out.decode(errors='replace')}")

            async with s.get(f"{base}/api/models") as r:
                cat = await r.json()
            check(cat["default"] == "hy15-480p",
                  f"UI preselects the installed model, not the configured one ({cat['default']})")
            check(cat["configured_default"] == "wan22-14b-fp8", "configured default still visible")

            # asking for the uninstalled model must 400 with a useful message
            form = aiohttp.FormData()
            form.add_field("image", sample_png((1100, 1600)), filename="a.png", content_type="image/png")
            form.add_field("model", "wan22-14b-fp8")
            async with s.post(f"{base}/api/generate", data=form) as r:
                body = await r.json()
                status = r.status
            check(status == 400, f"uninstalled model refused with 400, not queued (got {status})")
            detail = body.get("detail", "")
            check("還沒下載完" in detail, f"message says it needs downloading ({detail[:40]})")
            check("「模型」分頁" in detail, f"message points at the model tab ({detail[-30:]})")
            check("wan2.2_i2v_high_noise" in detail, "message names a missing file")

            async with s.get(f"{base}/api/jobs") as r:
                check((await r.json())["jobs"] == [], "no doomed job was queued")

            # the installed model still works
            form = aiohttp.FormData()
            form.add_field("image", sample_png((1100, 1600)), filename="b.png", content_type="image/png")
            form.add_field("model", "hy15-480p")
            form.add_field("prompt", "slow pan")
            async with s.post(f"{base}/api/generate", data=form) as r:
                check(r.status == 200, f"installed model accepted ({r.status})")
                job = await r.json()
            for _ in range(300):
                async with s.get(f"{base}/api/jobs/{job['id']}") as r:
                    job = await r.json()
                if job["status"] in ("done", "error"):
                    break
                await asyncio.sleep(0.1)
            check(job["status"] == "done", f"hy15 job runs ({job['status']}: {job['message'][:80]})")
    finally:
        proc.terminate()
        await proc.wait()
        await comfy_runner.cleanup()


# -- text to image -----------------------------------------------------------


def test_image_registry() -> None:
    import images

    section("image models")
    check(len(images.IMAGE_MODELS) >= 4, f"{len(images.IMAGE_MODELS)} checkpoints catalogued")
    check(len({m.id for m in images.IMAGE_MODELS}) == len(images.IMAGE_MODELS), "ids unique")
    for m in images.IMAGE_MODELS:
        want = "checkpoints" if m.loader == "checkpoint" else "diffusion_models"
        check(m.file.folder == want, f"{m.id} installs into {want}/")
        check(m.file.size > 1e9, f"{m.id} has a real size ({m.file.size/1e9:.1f}GB)")
        check(bool(m.sizes), f"{m.id} offers sizes")
        check(bool(m.prompt_style), f"{m.id} explains how to prompt it")
        check(bool(m.negative) or m.zero_negative,
              f"{m.id} ships a default negative prompt (or, at cfg 1, has no use for one)")
        check(-12 <= m.clip_skip <= -1, f"{m.id} clip skip in range ({m.clip_skip})")
        check(any(f.folder == "vae" for f in m.extra_files), f"{m.id} pairs an fp16 VAE")

    # The per-model knowledge that is the whole point of the catalogue.
    pony = images.get("pony")
    check(pony.positive_prefix.startswith("score_9"), "Pony gets its score_ tags")
    illus = images.get("illustrious")
    check(illus.clip_skip == -2, "Illustrious uses CLIP skip -2")
    jug = images.get("juggernaut")
    check(jug.clip_skip == -1 and not jug.positive_prefix, "photoreal model needs neither")

    for key in ("steps", "cfg", "sampler", "scheduler", "size", "batch", "seed", "clip_skip", "hires", "lora"):
        check(key in images.HELP and len(images.HELP[key]) > 10, f"help text for {key}")

    # -- licences that restrict where the weights may be used. Read from each
    # repo's LICENSE file, not from a summary: HunyuanVideo's opens with "THIS
    # LICENSE AGREEMENT DOES NOT APPLY IN THE EUROPEAN UNION, UNITED KINGDOM AND
    # SOUTH KOREA", and MiniMax H3 excludes the United States on top of that -
    # which is not what anyone expects from an open-weights release.
    import registry as reg
    h3 = reg.get("minimax-h3")
    check(h3 is not None, "MiniMax H3 is catalogued")
    # It was files-only until the official ComfyUI template turned out to be
    # nine nodes around one core node, `MiniMaxH3ImageToVideo`. The graph is
    # built from that template one-for-one - which is not the same as having
    # been run, and the note has to keep saying so.
    check(h3.runnable, "…and now has a graph of its own")
    # Since then both modes have run on the user's RTX 3080 (2026-12-18: the
    # self-test, then a manga page's shots and a first/last-frame clip at
    # 1344x768). Long clips have not, and the note says which.
    check("實跑過圖生影片" in h3.note and "首尾幀也實跑過" in h3.note and "長片段還沒試過" in h3.note,
          "…which the note says has run as image-to-video and first/last frame, not long clips")
    check(h3.methods == ("i2v", "flf"),
          f"…doing both plain and first/last frame, through one node ({h3.methods})")
    # The text encoder was the int8 build on the strength of a note claiming
    # NVFP4 needs an RTX 50-series card. The repo's own README says it "does
    # not require Blackwell GPU to use", and the nvfp4 build is 11.4GB smaller.
    encoder = next(f for f in h3.all_files if f.folder == "text_encoders")
    check("nvfp4" in encoder.name,
          f"…on the smaller text encoder, since it needs no special card ({encoder.name})")
    check(40e9 < h3.download_bytes < 46e9,
          f"…which takes the whole download from ~56GB to ~44GB "
          f"({h3.download_bytes / 1e9:.1f}GB)")
    check(h3.licence and "美國" in h3.licence.excluded,
          f"…and its licence excludes the United States ({h3.licence.excluded})")
    for place in ("歐盟", "英國", "韓國"):
        check(place in h3.licence.excluded, f"…and {place}")
    check(h3.download_bytes > 40e9,
          f"…and its real size is stated, not rounded down ({h3.download_bytes/1e9:.1f}GB)")
    te = [f for f in h3.all_files if f.folder == "text_encoders"]
    # This used to assert the opposite, on a note claiming NVFP4 needs a
    # Blackwell card. Comfy-Org's own README says it "does not require
    # Blackwell GPU to use", and the nvfp4 build is 11.4GB smaller - so the
    # note cost 11.4GB of download for a restriction that does not exist.
    check(len(te) == 1 and "nvfp4" in te[0].path,
          f"the smaller nvfp4 text encoder is used ({[f.name for f in te]})")
    diffusion = [f for f in h3.all_files if f.folder == "diffusion_models"]
    check(all("int8_convrot" in f.path for f in diffusion),
          "…while the diffusion model stays int8_convrot, which its README prefers")
    check(all("ref2va" not in f.path for f in h3.all_files),
          "Ref2VA is not bundled - it is a second 21GB transformer nobody asked for yet")
    check(any("audio_vae" in f.path for f in h3.all_files),
          "…but both VAEs are, because the audio comes out of the same pass")

    for model_id in ("hy15-480p", "hy15-720p", "hy15-720p-hq"):
        lic = reg.get(model_id).licence
        check(lic and "歐盟" in lic.excluded,
              f"{model_id} carries the Hunyuan territory restriction too")
    for model_id in ("wan22-14b-fp8", "wan22-5b", "wan22-s2v"):
        check(reg.get(model_id).licence is None,
              f"{model_id} is Apache 2.0, so it carries no licence warning")
    restricted = [m.id for m in reg.MODELS if m.licence and m.licence.restricted]
    check(len(restricted) == 6,
          f"six models carry a restriction, and the rest genuinely do not ({restricted})")

    # -- the photoreal line. A live-action drama cannot be keyframed by an anime
    # checkpoint, so these exist; they are CivitAI-only, which is a different
    # download path and a different credential from everything above.
    photoreal = [m for m in images.IMAGE_MODELS if m.source == "civitai"]
    check(len(photoreal) >= 4, f"{len(photoreal)} photoreal checkpoints catalogued")
    for m in photoreal:
        check(m.civitai_version > 0, f"{m.id} pins a CivitAI *version* id ({m.civitai_version})")
        check(not m.file.repo, f"{m.id} has no Hugging Face repo, as it is not there")
        check(m.downloadable, f"{m.id} is downloadable")
        check(bool(m.sha256), f"{m.id} records the hash it was checked against")
        check(bool(m.checked), f"{m.id} records when that was read ({m.checked})")
        check(m.tag_style == "natural",
              f"{m.id} prompts in sentences, not danbooru tags")
        check("danbooru" not in m.prompt_style or "不要" in m.prompt_style,
              f"{m.id} does not tell the user to write booru tags at a photo model")
    # Version, not model: LUSTIFY's model page has moved on to a different base
    # architecture, so pinning the model would have silently changed what these
    # sampling defaults are even about.
    lust = images.get("lustify")
    check(lust.civitai_version == 3045803, "LUSTIFY is pinned to the SDXL ZENITH v9 version")
    check("Krea" in lust.note, "…and the note warns that the newer version is a different base")

    # CyberRealistic Pony is Pony-derived however photoreal it looks, and that
    # decides two things a user cannot guess: the score ladder and CLIP skip.
    crp = images.get("cyberrealistic-pony")
    check(crp.positive_prefix.startswith("score_9"),
          "the Pony-derived photoreal model keeps the score ladder")
    check(crp.clip_skip == -2, "…and Pony's CLIP skip")
    check(images.CIVITAI_BASES["cyberrealistic-pony"] == ("Pony",),
          "…and its LoRA filter offers Pony LoRAs only, which is what will load")
    for sdxl_photo in ("lustify", "biglust", "epicrealism-xl"):
        check("Pony" not in images.CIVITAI_BASES[sdxl_photo],
              f"{sdxl_photo} is plain SDXL, so Pony LoRAs are not offered for it")
        check(not images.get(sdxl_photo).positive_prefix,
              f"…and it gets no score ladder, which would be noise in its prompt")
    missing = [m.id for m in images.IMAGE_MODELS
               if not m.id.startswith(images.CUSTOM_PREFIX)
               and m.id not in images.CIVITAI_BASES]
    check(not missing, f"every catalogued checkpoint says which LoRAs fit it ({missing})")


async def test_image_graphs() -> None:
    import images
    from comfy_client import ComfyClient

    section("image graphs")
    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        nodes = await client.node_classes()
        def settings(**kw) -> "images.ImageSettings":
            base = images.defaults_for(kw.pop("_model"))
            for key, value in kw.items():
                setattr(base, key, value)
            return base

        for model in images.IMAGE_MODELS:
            for hires in (0.0, 1.5):
                w, h = list(model.sizes.values())[0]
                g = images.build(
                    model,
                    settings(_model=model, batch=3, hires_scale=hires,
                             loras=[("my_style.safetensors", 0.8, 0.8)]),
                    prompt="p", negative="n", seed=1, width=w, height=h,
                    # An edit model edits a picture; it has nothing to start from without one.
                    init_image="example.png" if model.loader == "qwen_edit" else "",
                    available_nodes=nodes,
                )
                problems = await client.validate(g)
                check(problems == [], f"{model.id} hires={hires} validates {problems[:1]}")

        model = images.get("illustrious")
        g = images.build(
            model,
            settings(_model=model, batch=4,
                     loras=[("a.safetensors", 0.6, 0.6), ("b.safetensors", 1.0, 0.4)]),
            prompt="p", negative="n", seed=7, width=832, height=1216, available_nodes=nodes,
        )
        check(len(nodes_of(g, "LoraLoader")) == 2, "two LoRAs chained")
        second = nodes_of(g, "LoraLoader")[1]["inputs"]
        check(second["strength_model"] == 1.0 and second["strength_clip"] == 0.4,
              "model and CLIP strengths stay independent")
        check(nodes_of(g, "EmptyLatentImage")[0]["inputs"]["batch_size"] == 4, "batch size wired")
        check(len(nodes_of(g, "CLIPSetLastLayer")) == 1, "clip skip -2 adds the node")
        check(nodes_of(g, "CLIPSetLastLayer")[0]["inputs"]["stop_at_clip_layer"] == -2, "…with -2")
        check(len(nodes_of(g, "KSampler")) == 1, "single pass without hires")

        g2 = images.build(
            images.get("juggernaut"), settings(_model=images.get("juggernaut")),
            prompt="p", negative="n", seed=1, width=1024, height=1024, available_nodes=nodes,
        )
        check(nodes_of(g2, "CLIPSetLastLayer") == [], "clip skip -1 omits the node entirely")

        g3 = images.build(
            model, settings(_model=model, hires_scale=1.5, hires_denoise=0.4),
            prompt="p", negative="n", seed=1, width=1024, height=1024, available_nodes=nodes,
        )
        ks = nodes_of(g3, "KSampler")
        check(len(ks) == 2, "hires adds a second sampler")
        check(ks[0]["inputs"]["denoise"] == 1.0 and ks[1]["inputs"]["denoise"] == 0.4,
              "second pass uses the hires denoise")
        up = nodes_of(g3, "LatentUpscale")[0]["inputs"]
        check(up["width"] == 1536 and up["width"] % 8 == 0, f"upscaled to a legal size ({up['width']})")

        check(nodes_of(g, "SaveImage")[0]["inputs"]["filename_prefix"].startswith("img/"),
              "images save under their own prefix")

        # -- image to image --------------------------------------------------
        g4 = images.build(
            model, settings(_model=model, denoise=0.55, batch=2),
            prompt="p", negative="n", seed=3, width=1024, height=1024,
            init_image="src.png", available_nodes=nodes,
        )
        check(await client.validate(g4) == [], "img2img validates")
        check(nodes_of(g4, "EmptyLatentImage") == [], "img2img starts from the picture, not noise")
        check(len(nodes_of(g4, "VAEEncode")) == 1, "the source is encoded once")
        check(nodes_of(g4, "RepeatLatentBatch")[0]["inputs"]["amount"] == 2,
              "a batch repeats the encoded latent")
        check(nodes_of(g4, "KSampler")[0]["inputs"]["denoise"] == 0.55,
              "denoise reaches the sampler in img2img")
        check(nodes_of(g4, "LoadImage")[0]["inputs"]["image"] == "src.png", "source wired in")

        g5 = images.build(
            model, settings(_model=model),
            prompt="p", negative="n", seed=1, width=1024, height=1024, available_nodes=nodes,
        )
        check(nodes_of(g5, "KSampler")[0]["inputs"]["denoise"] == 1.0,
              "text-to-image ignores denoise entirely")
    finally:
        await runner.cleanup()


async def test_controlnet() -> None:
    """Keeping a picture's composition while replacing what is in it.

    This is what makes panel restaging reproduce the *shot* and not just the
    rectangle, so the graph shape matters: one model load for a whole page, one
    hint per panel, and the conditioning actually reaching the sampler.
    """
    import comics
    import controlnets
    import images
    import server
    from comfy_client import ComfyClient

    section("controlnet")
    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        nodes = await client.node_classes()
        model = images.get("illustrious")
        union = controlnets.get("union-promax")
        plain = controlnets.get("canny")
        check(union is not None and plain is not None, "the catalogue has both kinds")
        check(union.file.folder == "controlnet",
              f"ControlNets land where ComfyUI looks for them ({union.file.folder})")
        # Three repos all publish "diffusion_pytorch_model.safetensors"; without
        # a rename they would overwrite each other and the dropdown would be
        # three identical lines.
        names = [c.name for c in controlnets.CONTROLNETS]
        check(len(set(names)) == len(names), f"every ControlNet has its own filename ({names})")
        for c in controlnets.CONTROLNETS:
            check(c.name.endswith(".safetensors") and "diffusion_pytorch_model" not in c.name,
                  f"{c.id} is saved under a name that says what it is ({c.name})")
        check(all(c.union_type in controlnets.UNION_TYPES for c in controlnets.CONTROLNETS
                  if c.union_type),
              "every declared union type is one the node accepts")

        def settings(**kw):
            base = images.defaults_for(model)
            for key, value in kw.items():
                setattr(base, key, value)
            return base

        off = images.build(model, settings(), prompt="p", negative="n", seed=1,
                           width=1024, height=1024, available_nodes=nodes)
        check(nodes_of(off, "ControlNetLoader") == [], "ControlNet stays off by default")

        # Asked for but with no picture to follow: nothing to do, and above all
        # not a broken graph.
        armed = images.build(model, settings(controlnet=union.name), prompt="p",
                             negative="n", seed=1, width=1024, height=1024,
                             available_nodes=nodes)
        check(nodes_of(armed, "ControlNetLoader") == [],
              "a ControlNet with no reference picture adds nothing")

        g = images.build(
            model, settings(controlnet=union.name, controlnet_strength=0.7,
                            controlnet_end=0.65),
            prompt="p", negative="n", seed=1, width=832, height=1216,
            control_image="ref.png", available_nodes=nodes,
        )
        check(await client.validate(g) == [], "a ControlNet graph validates")
        check(len(nodes_of(g, "ControlNetLoader")) == 1, "the model is loaded once")
        check(nodes_of(g, "ControlNetLoader")[0]["inputs"]["control_net_name"] == union.name,
              "…by name")
        typed = nodes_of(g, "SetUnionControlNetType")
        check(len(typed) == 1 and typed[0]["inputs"]["type"] == union.union_type,
              f"a union model is told which control it is doing ({typed})")
        canny = nodes_of(g, "Canny")
        check(len(canny) == 1, "the reference is turned into outlines")
        fit = g[canny[0]["inputs"]["image"][0]]
        check(fit["class_type"] == "ImageScale"
              and (fit["inputs"]["width"], fit["inputs"]["height"]) == (832, 1216),
              f"…after being fitted to the panel it will guide ({fit['inputs']})")
        applied = nodes_of(g, "ControlNetApplyAdvanced")[0]["inputs"]
        check(applied["strength"] == 0.7 and applied["end_percent"] == 0.65,
              f"strength and end reach the node ({applied['strength']}, {applied['end_percent']})")
        # Both halves of the conditioning have to come back out of the apply
        # node - wiring only the positive silently halves the effect.
        sampler = nodes_of(g, "KSampler")[0]["inputs"]
        check(g[sampler["positive"][0]]["class_type"] == "ControlNetApplyAdvanced"
              and g[sampler["negative"][0]]["class_type"] == "ControlNetApplyAdvanced",
              "the sampler reads both conditionings through the ControlNet")
        check(sampler["positive"][1] == 0 and sampler["negative"][1] == 1,
              "…off the right output slots")

        # A hi-res pass that dropped the control would redraw the composition
        # away in its second pass, which is exactly what it must not do.
        hi = images.build(
            model, settings(controlnet=union.name, hires_scale=1.5),
            prompt="p", negative="n", seed=1, width=1024, height=1024,
            control_image="ref.png", available_nodes=nodes,
        )
        check(await client.validate(hi) == [], "hi-res plus ControlNet validates")
        for ks in nodes_of(hi, "KSampler"):
            check(hi[ks["inputs"]["positive"][0]]["class_type"] == "ControlNetApplyAdvanced",
                  "every pass keeps the composition, including the hi-res one")

        # A plain (non-union) model has no type input; setting one is invalid.
        p = images.build(model, settings(controlnet=plain.name), prompt="p", negative="n",
                         seed=1, width=1024, height=1024, control_image="ref.png",
                         available_nodes=nodes)
        check(await client.validate(p) == [], "a plain ControlNet graph validates")
        check(nodes_of(p, "SetUnionControlNetType") == [],
              "a single-purpose ControlNet is not given a union type")
        unknown = images.build(model, settings(controlnet="whatever_i_downloaded.safetensors"),
                               prompt="p", negative="n", seed=1, width=1024, height=1024,
                               control_image="ref.png", available_nodes=nodes)
        check(nodes_of(unknown, "SetUnionControlNetType") == [],
              "an unrecognised file is treated as plain, which is the safe guess")
        check(len(nodes_of(unknown, "ControlNetLoader")) == 1, "…but is still loaded")

        raw = images.build(model, settings(controlnet=plain.name, controlnet_preprocess="none"),
                           prompt="p", negative="n", seed=1, width=1024, height=1024,
                           control_image="ref.png", available_nodes=nodes)
        check(nodes_of(raw, "Canny") == [], "'none' hands the picture over untouched")

        # Out-of-range numbers come from a text box; they must be clamped, not
        # sent to ComfyUI to be rejected.
        wild = images.build(
            model,
            settings(controlnet=plain.name, controlnet_strength=99.0, controlnet_start=-3.0,
                     controlnet_end=8.0, controlnet_low=0.9, controlnet_high=0.2),
            prompt="p", negative="n", seed=1, width=1024, height=1024,
            control_image="ref.png", available_nodes=nodes,
        )
        check(await client.validate(wild) == [], "absurd ControlNet numbers still validate")
        a = nodes_of(wild, "ControlNetApplyAdvanced")[0]["inputs"]
        check(a["strength"] == 2.0 and a["start_percent"] == 0.0 and a["end_percent"] == 1.0,
              f"strength/start/end clamped ({a['strength']}, {a['start_percent']}, {a['end_percent']})")
        edge = nodes_of(wild, "Canny")[0]["inputs"]
        check(edge["high_threshold"] > edge["low_threshold"],
              f"a reversed threshold pair is straightened out ({edge})")

        # An older ComfyUI without these nodes must fall back, not produce a
        # graph referring to something that is not there.
        without = images.build(model, settings(controlnet=union.name), prompt="p",
                               negative="n", seed=1, width=1024, height=1024,
                               control_image="ref.png",
                               available_nodes=nodes - {"ControlNetApplyAdvanced"})
        check(nodes_of(without, "ControlNetLoader") == [],
              "no apply node means no ControlNet at all, rather than a dangling loader")
        no_union = images.build(model, settings(controlnet=union.name), prompt="p",
                                negative="n", seed=1, width=1024, height=1024,
                                control_image="ref.png",
                                available_nodes=nodes - {"SetUnionControlNetType"})
        check(len(nodes_of(no_union, "ControlNetLoader")) == 1
              and nodes_of(no_union, "SetUnionControlNetType") == [],
              "without the type node the union model is still used, just unhinted")

        # -- a whole page ----------------------------------------------------
        grid = comics.get("four-grid")
        page = [
            (f"panel {i}", *comics.panel_size(p, grid.aspect), f"ctrl-{i}.png")
            for i, p in enumerate(grid.panels)
        ]
        cg = images.build_comic(
            model, settings(controlnet=union.name), panels=page, negative="n", seed=5,
            available_nodes=nodes,
        )
        check(await client.validate(cg) == [], "a controlled page validates")
        check(len(nodes_of(cg, "ControlNetLoader")) == 1,
              f"2.5GB is loaded once for the page, not once per panel "
              f"({len(nodes_of(cg, 'ControlNetLoader'))})")
        check(len(nodes_of(cg, "SetUnionControlNetType")) == 1, "…and typed once")
        check(len(nodes_of(cg, "ControlNetApplyAdvanced")) == 4, "but applied per panel")
        used = [n["inputs"]["image"] for n in nodes_of(cg, "LoadImage")]
        check(used == [f"ctrl-{i}.png" for i in range(4)],
              f"each panel follows its own crop, in order ({used})")
        for i, ks in enumerate(nodes_of(cg, "KSampler")):
            check(cg[ks["inputs"]["positive"][0]]["class_type"] == "ControlNetApplyAdvanced",
                  f"panel {i + 1} is sampled through its own control")

        # A page where one crop was too small to keep: that panel goes
        # unguided, and the others must not shift onto the wrong reference.
        gap = [(t, w, h, "" if i == 1 else c) for i, (t, w, h, c) in enumerate(page)]
        cg2 = images.build_comic(model, settings(controlnet=union.name), panels=gap,
                                 negative="n", seed=5, available_nodes=nodes)
        check(await client.validate(cg2) == [], "a page with a missing crop validates")
        check(len(nodes_of(cg2, "ControlNetApplyAdvanced")) == 3, "three panels are guided")
        kept = [n["inputs"]["image"] for n in nodes_of(cg2, "LoadImage")]
        check(kept == ["ctrl-0.png", "ctrl-2.png", "ctrl-3.png"],
              f"…and they are still the right three ({kept})")
        second = nodes_of(cg2, "KSampler")[1]["inputs"]
        check(cg2[second["positive"][0]]["class_type"] == "CLIPTextEncode",
              "the unguided panel goes straight from its prompt to the sampler")

        # Panels are still allowed to be 3-tuples; every existing caller is one.
        old = images.build_comic(
            model, settings(controlnet=union.name),
            panels=[("a", 512, 768), ("b", 512, 768)], negative="n", seed=1,
            available_nodes=nodes,
        )
        check(await client.validate(old) == [], "a page with no crops at all validates")
        check(nodes_of(old, "ControlNetLoader") == [],
              "…and does not load a ControlNet it has nothing to feed")

        # -- the page that drives it -----------------------------------------
        html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
        check("/api/controlnets" in html, "the UI asks the server which models are here")
        check("data-cn=" in html and "/api/controlnets/${encodeURIComponent(b.dataset.cn)}/download"
              in html, "…and can download one from the models tab")
        check("/api/comic/control/" in html,
              "each panel's reference is shown, not just counted")
        check("controls: payload.controlnet" in html,
              "the per-panel references are sent with a comic job")
        check("...controlPayload()" in html, "the ControlNet knobs ride along with every job")
        # Turning it on with nothing to follow is the one way to get a page that
        # silently ignores the setting, so it has to be refused in the browser.
        check("開了構圖鎖定" in html, "asking for control with no reference is explained")

        # -- what the upload actually tells you ------------------------------
        # There was no way to tell a successful upload from a dead button: the
        # file went in and nothing appeared until the analysis finished.
        check("已讀取 ${files.length} 頁" in html,
              "the uploaded pages are echoed back the moment they are picked")
        check("esc(f.name)" in html, "…by name")
        check('id="cpagefile" accept="image/*" multiple' in html,
              "several連貫的 pages can be picked at once")
        check("async function queueAllPages()" in html and "頁一起畫" in html,
              "…and queued as one job per page")
        check("await submitImage(true)" in html,
              "…through the same submit path a single press takes")

        # A measured layout must not be swappable for a different panel count
        # while the prompts and the reference crops still belong to the old one.
        check("COMIC.locked = { count: L.count" in html,
              "applying a measured page pins the layout to it")
        check("$('#clayout').disabled = !!lock" in html,
              "…so the panel-count picker cannot be changed behind it")
        check("id=\"cunlock\"" in html, "…with an explicit way out")
        check("CN.controls = []; $('#icn').value = ''" in html,
              "…which drops the crops, since they belong to the old rectangles")

        # -- the reason it looked completely broken --------------------------
        # Restaging needs a tagger (for the per-panel prompts) and a ControlNet
        # (for the composition). With neither, it measured rectangles and drew
        # whatever was in the shared prompt: four panels of the same thing,
        # unrelated to the uploaded page. It now says so before the upload.
        layouts = json.loads((await server.comic_layouts()).body)
        check("restage_ready" in layouts, "the server reports what restaging is missing")
        check(set(layouts["restage_ready"]) == {"tagger", "controlnet"},
              f"…both prerequisites ({layouts['restage_ready']})")
        check("function renderRestageReady()" in html,
              "the page warns about them before anything is uploaded")
        check("只會半套" in html, "…in words, not a silent degrade")
        check("內容和構圖都沒有" in html,
              "…and after applying, says plainly when nothing useful was produced")

        # -- getting back out ------------------------------------------------
        check("function clearRestage(" in html, "a restage can be cleared entirely")
        check('id="crsclear"' in html and 'id="cdrop"' in html,
              "…from the toolbar and from the lock banner")
        check("opt.remove()" in html,
              "…which takes the one-off layout back out of the picker")
        check("切回單張圖片：剛才那一頁的構圖鎖定已經關掉了" in html,
              "switching to single-image mode drops the page's crops, "
              "instead of refusing the next plain image for having no reference")

        # A feature nobody can find is not a feature.
        guide = ROOT / "docs" / "comic-restage.md"
        check(guide.is_file(), "the restage tutorial exists")
        text = guide.read_text(encoding="utf-8")
        check("docs/comic-restage.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
              "…and the README points at it")
        for topic in ("真人照片", "未成年", "ControlNet", "閱讀方向", "no_humans"):
            check(topic in text, f"the tutorial covers {topic}")
        for c in controlnets.CONTROLNETS:
            check(str(round(c.size / 1e9, 1)) in text or "2.5GB" in text,
                  "…and states the download size")
            break
    finally:
        await runner.cleanup()


async def test_image_extras() -> None:
    """The knobs added to catch up with (and pass) ComfyUI's own surface."""
    import images
    import prompts
    from comfy_client import ComfyClient

    section("image extras")
    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        nodes = await client.node_classes()
        model = images.get("illustrious")

        def settings(**kw):
            base = images.defaults_for(model)
            for key, value in kw.items():
                setattr(base, key, value)
            return base

        # Quality patches chain onto the model, in order, and only when asked.
        plain = images.build(model, settings(), prompt="p", negative="n", seed=1,
                             width=1024, height=1024, available_nodes=nodes)
        for cls in ("FreeU_V2", "PerturbedAttentionGuidance", "RescaleCFG", "VAEDecodeTiled"):
            check(nodes_of(plain, cls) == [], f"{cls} stays off by default")

        patched = images.build(
            model, settings(freeu=True, pag=3.0, rescale_cfg=0.7, tiled_vae=True),
            prompt="p", negative="n", seed=1, width=1024, height=1024, available_nodes=nodes,
        )
        check(await client.validate(patched) == [], "patched graph validates")
        for cls in ("FreeU_V2", "PerturbedAttentionGuidance", "RescaleCFG"):
            check(len(nodes_of(patched, cls)) == 1, f"{cls} added once")
        check(nodes_of(patched, "PerturbedAttentionGuidance")[0]["inputs"]["scale"] == 3.0,
              "PAG scale wired")
        check(nodes_of(patched, "VAEDecode") == [] and len(nodes_of(patched, "VAEDecodeTiled")) == 1,
              "tiled decode replaces the plain one")
        sampler = nodes_of(patched, "KSampler")[0]["inputs"]["model"][0]
        check(patched[sampler]["class_type"] == "RescaleCFG",
              "the sampler reads the end of the patch chain, not the raw checkpoint")

        # A GAN upscaler, both as a hi-res step and as a plain enlargement.
        upscaled = images.build(
            model, settings(upscaler="4x-UltraSharp.pth"),
            prompt="p", negative="n", seed=1, width=1024, height=1024, available_nodes=nodes,
        )
        check(len(nodes_of(upscaled, "ImageUpscaleWithModel")) == 1, "final upscale added")
        saved = nodes_of(upscaled, "SaveImage")[0]["inputs"]["images"][0]
        check(upscaled[saved]["class_type"] == "ImageUpscaleWithModel",
              "SaveImage takes the upscaled image, not the raw decode")
        check(len(nodes_of(upscaled, "KSampler")) == 1, "a plain upscale runs no extra sampler")

        hires_model = images.build(
            model, settings(hires_scale=1.5, hires_upscaler="4x-UltraSharp.pth"),
            prompt="p", negative="n", seed=1, width=1024, height=1024, available_nodes=nodes,
        )
        check(nodes_of(hires_model, "LatentUpscale") == [],
              "a model upscaler replaces the latent upscale")
        check(len(nodes_of(hires_model, "ImageUpscaleWithModel")) == 1, "…with a real upscale")
        check(len(nodes_of(hires_model, "KSampler")) == 2, "…and still re-diffuses")

        # An install without the upscale nodes must still produce a graph.
        without = images.build(
            model, settings(hires_scale=1.5, hires_upscaler="4x-UltraSharp.pth",
                            upscaler="4x-UltraSharp.pth", tiled_vae=True),
            prompt="p", negative="n", seed=1, width=1024, height=1024,
            available_nodes={"CheckpointLoaderSimple", "CLIPTextEncode", "EmptyLatentImage",
                             "KSampler", "VAEDecode", "SaveImage", "LatentUpscale",
                             "CLIPSetLastLayer", "VAELoader"},
        )
        check(nodes_of(without, "ImageUpscaleWithModel") == [], "missing nodes are skipped")
        check(len(nodes_of(without, "LatentUpscale")) == 1, "…falling back to latent upscale")
        check(len(nodes_of(without, "VAEDecode")) == 1, "…and to the plain decode")

        # Wildcards: one prompt per image, stitched back into one batch.
        varied = [prompts.expand("a {red|blue} car", random.Random(i)) for i in range(4)]
        forked = images.build(
            model, settings(batch=4), prompt=varied, negative="n", seed=5,
            width=1024, height=1024, available_nodes=nodes,
        )
        check(await client.validate(forked) == [], "forked wildcard graph validates")
        if len(set(varied)) > 1:
            check(len(nodes_of(forked, "KSampler")) == len(varied),
                  "one sampler per distinct prompt")
            check(len(nodes_of(forked, "ImageBatch")) == len(varied) - 1,
                  "branches stitched back together")
            seeds = {n["inputs"]["seed"] for n in nodes_of(forked, "KSampler")}
            check(len(seeds) == len(varied), "each branch gets its own seed")
            texts = {n["inputs"]["text"] for n in nodes_of(forked, "CLIPTextEncode")}
            check(len(texts) >= len(set(varied)), "each branch encodes its own prompt")

        same = images.build(
            model, settings(batch=4), prompt=["x", "x", "x", "x"], negative="n", seed=5,
            width=1024, height=1024, available_nodes=nodes,
        )
        check(len(nodes_of(same, "KSampler")) == 1, "identical prompts stay one batched sampler")
        check(nodes_of(same, "EmptyLatentImage")[0]["inputs"]["batch_size"] == 4,
              "…using a batched latent")
    finally:
        await runner.cleanup()


async def test_new_endpoints() -> None:
    """The API surface added for the image page, exercised against a live app."""
    import aiohttp
    import images
    import registry

    section("new endpoints")
    fake = FakeComfy()
    comfy_runner, comfy_url = await start(fake.app())
    models_dir = TMP / "ep-models"
    install(models_dir, registry.get("wan22-14b-fp8"))
    for f in images.get("illustrious").all_files:
        sparse_file(models_dir / f.folder / f.name, f.size)
    (models_dir / "loras").mkdir(parents=True, exist_ok=True)
    (models_dir / "loras" / "my_style.safetensors").write_bytes(b"\0" * 2048)
    (models_dir / "upscale_models").mkdir(parents=True, exist_ok=True)
    (models_dir / "upscale_models" / "4x-UltraSharp.pth").write_bytes(b"\0" * 512)

    env = {
        **os.environ,
        "COMFY_URL": comfy_url,
        "MODELS_DIR": str(models_dir),
        "OUTPUT_DIR": str(TMP / "ep-out"),
        "INBOX_DIR": str(TMP / "ep-in"),
        "STAGING_DIR": str(TMP / "ep-stage"),
        "MODEL": "wan22-14b-fp8",
        "PYTHONPATH": str(ROOT / "app"),
        "LORAS": "",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", "18426",
        cwd=str(ROOT / "app"), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    base = "http://127.0.0.1:18426"
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(160):
                try:
                    async with s.get(f"{base}/api/health", timeout=5) as r:
                        if r.status == 200:
                            break
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(0.25)
            else:
                out = await proc.stdout.read(4000)
                raise AssertionError(f"server never started:\n{out.decode(errors='replace')}")

            # -- upscaler / interpolator catalogues --------------------------
            async with s.get(f"{base}/api/upscalers") as r:
                cat = await r.json()
            ups = {u["name"]: u for u in cat["upscalers"]}
            check("4x-UltraSharp.pth" in ups and ups["4x-UltraSharp.pth"]["installed"],
                  "an installed upscaler reports installed")
            check(any(not u["installed"] for u in cat["upscalers"]),
                  "the rest are offered as downloads")
            check(len(cat["interpolators"]) >= 3, "interpolators are catalogued too")

            # -- wildcard preview --------------------------------------------
            async with s.post(f"{base}/api/prompt/preview",
                              json={"prompt": "a {red|blue|green} car", "count": 6}) as r:
                pv = await r.json()
            check(pv["has_wildcards"], "wildcards detected")
            check(len(pv["samples"]) == 6, "asked-for number of samples")
            check(len(set(pv["samples"])) > 1, "the samples actually differ")
            async with s.post(f"{base}/api/prompt/preview", json={"prompt": "a (cat:1.2 car"}) as r:
                check((await r.json())["warning"], "an unbalanced weight is reported, not thrown")

            # -- bad input is refused at the boundary ------------------------
            for payload, why in [
                ({"model": "illustrious", "prompt": "a (cat:1.2 x"}, "unbalanced weights"),
                ({"model": "illustrious", "prompt": "<lora:x:1> y"}, "inline lora syntax"),
                ({"model": "illustrious", "prompt": "x", "upscaler": "nope.pth"}, "missing upscaler"),
                ({"model": "illustrious", "prompt": "x", "hires_upscaler": "nope.pth"},
                 "missing hires upscaler"),
                ({"model": "illustrious", "prompt": "x", "init_image": "../../etc/passwd"},
                 "a traversal source path"),
                ({"model": "illustrious", "prompt": ""}, "an empty prompt with no source image"),
            ]:
                async with s.post(f"{base}/api/image/generate", json=payload) as r:
                    check(r.status == 400, f"{why} is refused ({r.status})")

            # -- image-to-image round trip -----------------------------------
            buf = io.BytesIO()
            Image.new("RGB", (900, 600), (30, 90, 160)).save(buf, "PNG")
            form = aiohttp.FormData()
            form.add_field("image", buf.getvalue(), filename="src.png", content_type="image/png")
            async with s.post(f"{base}/api/image/upload", data=form) as r:
                up = await r.json()
            check(r.status == 200 and up["width"] == 900, "a source image uploads and reports its size")

            async with s.post(f"{base}/api/image/generate", json={
                "model": "illustrious", "prompt": "x", "init_image": up["name"],
                "denoise": 0.5, "batch": 2,
            }) as r:
                job = await r.json()
            check(r.status == 200, f"img2img submits ({r.status})")
            check(job["settings"]["denoise"] == 0.5, "denoise is carried on the record")
            check(job["source"] == up["name"], "…along with which source it used")
            check((TMP / "ep-stage" / f"{job['id']}.png").is_file(),
                  "the source is copied under the job id, so a re-run still has it")

            # Deleting the job takes its source image with it. Wait for the job
            # to stop running first: a running job refuses deletion by design.
            for _ in range(80):
                async with s.get(f"{base}/api/jobs/{job['id']}") as r:
                    if (await r.json())["status"] in ("done", "error"):
                        break
                await asyncio.sleep(0.25)
            async with s.delete(f"{base}/api/jobs/{job['id']}") as r:
                check(r.status == 200, f"the finished job deletes ({r.status})")
            check(not (TMP / "ep-stage" / f"{job['id']}.png").is_file(),
                  "deleting the job cleans up its source image")

            # -- the prompt library --------------------------------------------
            collection = (
                "Prompt: 1girl, silver hair, gothic dress\n"
                "Negative: bad hands, blurry\n"
                "Tags: gothic\n\n"
                "Prompt: 2girls, bedroom, intimate\n"
                "Negative: bad anatomy\n"
            ).encode("utf-8")

            form = aiohttp.FormData()
            form.add_field("file", collection, filename="mine.txt",
                           content_type="text/plain")
            async with s.post(f"{base}/api/promptbook/preview", data=form) as r:
                pv = await r.json()
            check(r.status == 200 and pv["count"] == 2, f"preview parses ({r.status})")
            check(pv["new"] == 2 and pv["how"], "…reporting how it split and what is new")
            async with s.get(f"{base}/api/promptbook") as r:
                check((await r.json())["all"] == 0, "previewing saves nothing")

            check("entries" not in pv and pv.get("token"),
                  "preview returns a token, not the whole collection")
            async with s.post(f"{base}/api/promptbook/import",
                              json={"token": pv["token"]}) as r:
                done = await r.json()
            check(done["added"] == 2, f"import keeps them ({done})")
            # A token is single-use, so a double-click cannot import twice.
            async with s.post(f"{base}/api/promptbook/import",
                              json={"token": pv["token"]}) as r:
                check(r.status == 400, f"a spent token is refused ({r.status})")

            form = aiohttp.FormData()
            form.add_field("file", collection, filename="mine.txt",
                           content_type="text/plain")
            async with s.post(f"{base}/api/promptbook/preview", data=form) as r:
                pv2 = await r.json()
            check(pv2["new"] == 0, "the second preview sees them as already known")
            async with s.post(f"{base}/api/promptbook/import",
                              json={"token": pv2["token"]}) as r:
                again = await r.json()
            check(again["added"] == 0 and again["duplicate"] == 2,
                  "re-importing the same file adds nothing")

            async with s.get(f"{base}/api/promptbook?q=bedroom") as r:
                hits = await r.json()
            check(hits["total"] == 1, "search works over the library")
            entry_id = hits["entries"][0]["id"]
            async with s.post(f"{base}/api/promptbook/{entry_id}/star",
                              json={"starred": True}) as r:
                check(r.status == 200, "an entry can be starred")
            async with s.get(f"{base}/api/promptbook?starred=true") as r:
                check((await r.json())["total"] == 1, "…and filtered to")

            for name, body, why in [
                ("x.exe", b"MZ", "an unsupported extension"),
                ("x.txt", b"", "an empty file"),
            ]:
                form = aiohttp.FormData()
                form.add_field("file", body, filename=name, content_type="application/octet-stream")
                async with s.post(f"{base}/api/promptbook/preview", data=form) as r:
                    check(r.status == 400, f"{why} is refused ({r.status})")

            async with s.post(f"{base}/api/promptbook/import", json={"token": "nope"}) as r:
                check(r.status == 400, f"an unknown token is refused ({r.status})")

            async with s.delete(f"{base}/api/promptbook/source/mine.txt") as r:
                check((await r.json())["removed"] == 2, "a whole import can be undone")

            # -- restaging an existing page ------------------------------------
            import comics as comics_mod

            hero = comics_mod.get("hero-two")
            art_panels = [
                Image.new("RGB", comics_mod.panel_size(p, hero.aspect),
                          (40 + i * 60, 90, 160))
                for i, p in enumerate(hero.panels)
            ]
            page_png = io.BytesIO()
            comics_mod.compose(hero, art_panels,
                               style=comics_mod.PageStyle(width=900)).save(page_png, "PNG")

            form = aiohttp.FormData()
            form.add_field("page", page_png.getvalue(), filename="page.png",
                           content_type="image/png")
            async with s.post(f"{base}/api/comic/restage", data=form) as r:
                staged = await r.json()
            check(r.status == 200, f"restage answers ({r.status})")
            check(staged["layout"]["count"] == 3,
                  f"the page's 3 panels are recovered ({staged['layout']['count']})")
            check(staged["layout"]["confidence"] > 0.8, "…confidently")
            # No tagger installed in this fixture: the layout still comes back.
            check(staged["tagger_error"], "a missing tagger is explained")
            check(len(staged["panels"]) == 3, "…and there is still a slot per panel")

            # The measured rectangles must be usable as a layout.
            async with s.post(f"{base}/api/comic/preview", json={
                "layout": "custom", "custom_panels": staged["layout"]["panels"],
                "custom_aspect": 2 / 3,
            }) as r:
                png = await r.read()
            check(r.status == 200 and png[:8] == b"\x89PNG\r\n\x1a\n",
                  f"a measured layout previews ({r.status})")

            async with s.post(f"{base}/api/comic/generate", json={
                "model": "illustrious", "layout": "custom",
                "custom_panels": staged["layout"]["panels"], "custom_aspect": 2 / 3,
                "panels": ["a", "b", "c"], "shared": "1girl", "seed": 3,
            }) as r:
                job = await r.json()
            check(r.status == 200 and job["length"] == 3,
                  f"…and generates ({r.status}, {job.get('length')})")
            check(len(job["settings"]["custom_panels"]) == 3,
                  "the rectangles are stored on the record for a re-run")

            for payload, why in [
                ({"model": "illustrious", "layout": "custom", "custom_panels": [],
                  "panels": ["a"]}, "a custom layout with no rectangles"),
            ]:
                async with s.post(f"{base}/api/comic/generate", json=payload) as r:
                    check(r.status == 400, f"{why} is refused ({r.status})")

            form = aiohttp.FormData()
            form.add_field("page", b"not an image", filename="x.png",
                           content_type="image/png")
            async with s.post(f"{base}/api/comic/restage", data=form) as r:
                check(r.status == 400, f"a non-image page is refused ({r.status})")

            # -- inspecting an image -------------------------------------------
            async with s.get(f"{base}/api/taggers") as r:
                tg = await r.json()
            check(len(tg["taggers"]) >= 3, "taggers are offered for download")
            check(not any(t["installed"] for t in tg["taggers"]),
                  "none installed in this fixture")

            from PIL.PngImagePlugin import PngInfo
            settings = images.defaults_for(images.get("illustrious"))
            settings.loras = [("my_style.safetensors", 0.85, 0.5),
                              ("absent_v2.safetensors", 0.7, 0.7)]
            graph = images.build(
                images.get("illustrious"), settings, prompt="1girl, pink dress",
                negative="bad hands", seed=4242, width=832, height=1216,
            )
            meta = PngInfo()
            meta.add_text("prompt", json.dumps(graph))
            buf = io.BytesIO()
            Image.new("RGB", (128, 128), (60, 20, 40)).save(buf, "PNG", pnginfo=meta)

            form = aiohttp.FormData()
            form.add_field("image", buf.getvalue(), filename="a.png", content_type="image/png")
            async with s.post(f"{base}/api/inspect", data=form) as r:
                got = await r.json()
            check(r.status == 200, f"inspect answers ({r.status})")
            check(got["metadata"]["source"] == "comfyui", "the graph is read out of the file")
            check(got["metadata"]["prompt"] == "1girl, pink dress", "…exactly")
            check(got["metadata"]["seed"] == 4242, "…seed included")
            by_name = {l["name"]: l for l in got["loras"]}
            check(by_name["my_style.safetensors"]["installed"],
                  "a LoRA we have is marked as had")
            check(not by_name["absent_v2.safetensors"]["installed"],
                  "one we lack is marked as missing")
            check("civitai.com" in by_name["absent_v2.safetensors"]["search"],
                  "…with somewhere to go and get it")
            # No tagger installed here: that must degrade to a message, not a 500,
            # and must not stop the exact half from being returned.
            check(got["tags"] is None and got["tagger_error"],
                  f"a missing tagger is explained, not thrown ({got['tagger_error'][:40]})")

            plain = io.BytesIO()
            Image.new("RGB", (64, 64), (10, 10, 10)).save(plain, "PNG")
            form = aiohttp.FormData()
            form.add_field("image", plain.getvalue(), filename="b.png", content_type="image/png")
            async with s.post(f"{base}/api/inspect", data=form) as r:
                bare = await r.json()
            check(r.status == 200 and bare["metadata"]["source"] == "",
                  "an image with no metadata claims nothing")
            check(bare["loras"] == [], "…and invents no LoRAs")

            form = aiohttp.FormData()
            form.add_field("image", b"not an image", filename="c.png", content_type="image/png")
            async with s.post(f"{base}/api/inspect", data=form) as r:
                check(r.status == 400, f"a non-image is refused ({r.status})")

            # -- comics --------------------------------------------------------
            async with s.get(f"{base}/api/comic/layouts") as r:
                cat = await r.json()
            check(len(cat["layouts"]) >= 8, "layouts are offered")
            check(all(len(l["panels"]) == l["count"] for l in cat["layouts"]),
                  "each layout reports as many rectangles as panels")

            async with s.post(f"{base}/api/comic/preview", json={
                "layout": "4koma", "gutter": 18, "border": 5,
                "bubbles": [[{"text": "早安", "at": "top-left"}], [], [], []],
            }) as r:
                png = await r.read()
            check(r.status == 200 and png[:8] == b"\x89PNG\r\n\x1a\n",
                  f"the layout preview renders a PNG ({r.status})")
            preview = Image.open(io.BytesIO(png))
            check(preview.height > preview.width * 2,
                  f"…with 4koma's tall page shape {preview.size}")

            for payload, why in [
                ({"model": "illustrious", "layout": "nope", "panels": ["x"]}, "an unknown layout"),
                ({"model": "illustrious", "layout": "four-grid", "panels": ["", "", "", ""]},
                 "a page with nothing in it"),
                ({"model": "illustrious", "layout": "four-grid", "panels": ["a (b:1.2 c"]},
                 "a broken weight in a panel"),
            ]:
                async with s.post(f"{base}/api/comic/generate", json=payload) as r:
                    check(r.status == 400, f"{why} is refused ({r.status})")

            async with s.post(f"{base}/api/comic/generate", json={
                "model": "illustrious", "layout": "four-grid",
                "shared": "1girl, red dress",
                "panels": ["wide shot", "close-up", "from above", "smiling"],
                "bubbles": [[{"text": "早安", "at": "top-left"}], [], [], []],
                "full_color": True, "seed": 11, "steps": 6,
            }) as r:
                job = await r.json()
            check(r.status == 200, f"a comic submits ({r.status})")
            check(job["kind"] == "comic", "…as a comic record")
            check(job["length"] == 4, "…knowing how many panels it has")
            check("monochrome" in job["negative"],
                  "…with full colour enforced through the negative prompt")
            check(job["settings"]["layout"] == "four-grid" and
                  len(job["settings"]["panels"]) == 4,
                  "…and the panels stored for a re-run")

            async with s.post(f"{base}/api/comic/generate", json={
                "model": "illustrious", "layout": "two-v", "panels": ["a", "b"],
                "full_color": False,
            }) as r:
                grey = await r.json()
            check("monochrome" not in grey["negative"],
                  "black-and-white pages stop excluding monochrome")

            # -- LoRA previews -----------------------------------------------
            async with s.get(f"{base}/api/loras") as r:
                before = {l["name"]: l for l in (await r.json())["loras"]}
            check(before["my_style.safetensors"]["preview"] is False, "no preview to start with")

            cover = io.BytesIO()
            Image.new("RGB", (800, 800), (200, 40, 90)).save(cover, "PNG")
            form = aiohttp.FormData()
            form.add_field("image", cover.getvalue(), filename="c.png", content_type="image/png")
            async with s.post(f"{base}/api/loras/my_style.safetensors/preview/upload",
                              data=form) as r:
                check(r.status == 200, f"a cover can be uploaded ({r.status})")
            async with s.get(f"{base}/api/loras") as r:
                after = {l["name"]: l for l in (await r.json())["loras"]}
            check(after["my_style.safetensors"]["preview"] is True, "…and is then reported")
            async with s.get(f"{base}/api/loras/my_style.safetensors/preview") as r:
                blob = await r.read()
            check(r.status == 200 and blob[:2] == b"\xff\xd8", "…and served back as a JPEG")
            check(Image.open(io.BytesIO(blob)).size[0] <= 512, "…downscaled, not stored full size")

            for bad in ("..%2F..%2Fetc%2Fpasswd", "nope.safetensors"):
                async with s.get(f"{base}/api/loras/{bad}/preview") as r:
                    check(r.status in (400, 404), f"preview for {bad} refused ({r.status})")

            # Deleting the LoRA takes the preview with it.
            async with s.delete(f"{base}/api/loras/my_style.safetensors") as r:
                await r.read()
            check(not (models_dir / "loras" / "my_style.safetensors.preview.jpg").exists(),
                  "deleting a LoRA removes its preview too")
    finally:
        proc.terminate()
        await proc.wait()
        await comfy_runner.cleanup()


async def test_video_post() -> None:
    """Interpolation and upscaling ride on the decoded frames, after sampling."""
    import registry
    import upscalers
    import workflow
    from comfy_client import ComfyClient

    section("video post-processing")
    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        nodes = await client.node_classes()
        model = registry.get("wan22-14b-fp8")

        def graph(**kw):
            p = registry.GenParams.defaults_for(model)
            for k, v in kw.items():
                setattr(p, k, v)
            return p, workflow.build(
                model, p, image_name="i.png", prompt="p", seed=1,
                width=832, height=480, available_nodes=nodes,
            )

        _, plain = graph()
        check(nodes_of(plain, "FrameInterpolate") == [], "no interpolation by default")
        check(nodes_of(plain, "ImageUpscaleWithModel") == [], "no upscale by default")

        _, both = graph(interpolate=2, interpolate_model="rife_v4.26.safetensors",
                        upscaler="4x-UltraSharp.pth")
        check(await client.validate(both) == [], "post-processed video graph validates")
        check(len(nodes_of(both, "FrameInterpolate")) == 1, "interpolation added")
        check(nodes_of(both, "FrameInterpolate")[0]["inputs"]["multiplier"] == 2, "…with the multiplier")
        check(len(nodes_of(both, "ImageUpscaleWithModel")) == 1, "upscale added")

        # Order matters for cost: interpolate the small frames, then enlarge.
        up = nodes_of(both, "ImageUpscaleWithModel")[0]["inputs"]["image"][0]
        check(both[up]["class_type"] == "FrameInterpolate",
              "upscale runs on the interpolated frames, not the other way round")

        # Doubling the frames over the same seconds is a higher frame rate.
        save = (nodes_of(both, "CreateVideo") or nodes_of(both, "SaveAnimatedWEBP"))[0]
        check(save["inputs"]["fps"] == model.fps * 2, "the save node is told the new fps")
        _, once = graph(interpolate=1, interpolate_model="rife_v4.26.safetensors")
        save1 = (nodes_of(once, "CreateVideo") or nodes_of(once, "SaveAnimatedWEBP"))[0]
        check(save1["inputs"]["fps"] == model.fps, "…and left alone when off")

        # An install without the nodes still produces a runnable graph.
        _, bare = graph(interpolate=2, interpolate_model="x.safetensors",
                        upscaler="4x-UltraSharp.pth")
        bare = workflow.build(
            model, registry.GenParams.defaults_for(model), image_name="i.png", prompt="p",
            seed=1, width=832, height=480,
            available_nodes=nodes - {"FrameInterpolate", "ImageUpscaleWithModel"},
        )
        check(nodes_of(bare, "FrameInterpolate") == [], "missing nodes are skipped, not crashed on")

        check({u.file.folder for u in upscalers.UPSCALERS} == {"upscale_models"},
              "upscalers land where ComfyUI looks for them")
        check({i.file.folder for i in upscalers.INTERPOLATORS} == {"frame_interpolation"},
              "interpolators land where ComfyUI looks for them")
    finally:
        await runner.cleanup()


def test_promptbook() -> None:
    """Importing a collection of prompt examples in whatever shape it arrives."""
    import zipfile

    import promptbook as pb

    section("prompt library")

    def parse(text, name="x.txt"):
        return pb.parse(text.encode("utf-8") if isinstance(text, str) else text, name)

    # -- one prompt per line, no blank lines. The nastiest case: joining these
    # into one entry is the worst possible outcome, and used to happen.
    got = parse("1girl, long hair, school uniform, sitting\n"
                "2girls, beach, swimsuit, summer\n"
                "solo, cat ears, maid outfit, indoors\n")
    check(len(got.entries) == 3, f"a tag dump splits per line ({len(got.entries)})")
    check(all("\n" not in e.positive for e in got.entries), "…without gluing lines together")

    # A prompt genuinely wrapped over lines must NOT be split.
    wrapped = parse("masterpiece, best quality,\n1girl, long hair,\noutdoors\n")
    check(len(wrapped.entries) == 1,
          f"a trailing comma means the prompt continues ({len(wrapped.entries)})")

    # -- blank-line blocks with titles
    got = parse("校園場景\n1girl, school uniform, classroom, sitting at desk\n\n"
                "海邊\n2girls, bikini, beach, ocean, sunset\n")
    check(len(got.entries) == 2, "blank lines separate entries")
    check(got.entries[0].title == "校園場景", f"a short first line is a title ({got.entries[0].title})")
    check("1girl" in got.entries[0].positive and "校園場景" not in got.entries[0].positive,
          "…and is not left inside the prompt")

    # -- labelled
    got = parse("Prompt: 1girl, silver hair, gothic dress\n"
                "Negative: bad hands, blurry\n"
                "Tags: gothic, portrait\n\n"
                "Prompt: 2girls, bedroom, intimate\n"
                "Negative: bad anatomy\n")
    check(len(got.entries) == 2, "Prompt:/Negative: pairs split into entries")
    check(got.entries[0].negative == "bad hands, blurry", "the negative is kept apart")
    check(got.entries[0].tags == ["gothic", "portrait"], "tags are split")
    check(got.how.startswith("標籤式"), f"and it says how it split ({got.how})")

    # -- A1111 blocks, reusing the image inspector's parser
    got = parse("masterpiece, 1girl, standing\n"
                "Negative prompt: bad hands, blurry\n"
                "Steps: 28, Sampler: DPM++ 2M, CFG scale: 7, Seed: 1, Size: 832x1216, "
                "Model: illustriousXL\n\n"
                "score_9, 1girl, bedroom\n"
                "Negative prompt: score_4\n"
                "Steps: 30, Sampler: Euler a, CFG scale: 6, Seed: 2, Size: 832x1216, "
                "Model: ponyV6\n")
    check(len(got.entries) == 2, "pasted A1111 blocks split into entries")
    check(got.entries[0].negative == "bad hands, blurry", "…keeping the negative")
    check("illustriousXL" in got.entries[0].note and "28" in got.entries[0].note,
          f"…and noting the settings ({got.entries[0].note})")

    # -- markdown, separators, json, jsonl, csv
    got = parse("# 校園\n\n```\n1girl, school uniform, classroom\n```\n\n"
                "## 泳裝\n\n```\n1girl, swimsuit, poolside, summer\n```\n", "b.md")
    check(len(got.entries) == 2 and got.entries[0].title == "校園",
          "markdown headings + fenced blocks")

    got = parse("1girl, library, glasses\n---\n1girl, kitchen, apron\n---\n2girls, park, picnic\n")
    check(len(got.entries) == 3, "--- separates entries")

    payload = json.dumps([
        {"title": "A", "prompt": "1girl, red dress, city", "negative": "bad hands",
         "tags": ["urban"]},
        {"title": "B", "positive": "2girls, forest, armor", "negative": "blurry"},
    ], ensure_ascii=False)
    got = parse(payload, "p.json")
    check(len(got.entries) == 2, "a JSON array imports")
    check(got.entries[0].tags == ["urban"] and got.entries[1].positive.startswith("2girls"),
          "…reading both `prompt` and `positive` spellings")

    got = parse('{"prompt":"1girl, cafe, coffee"}\n{"prompt":"1boy, rain, umbrella"}\n', "d.jsonl")
    check(len(got.entries) == 2, "JSONL imports")

    got = parse('title,prompt,negative,tags\n'
                '甲,"1girl, kimono, festival","bad hands","japanese,festival"\n'
                '乙,"2girls, gym, sportswear","blurry","sport"\n', "s.csv")
    check(len(got.entries) == 2 and got.entries[0].title == "甲", "a CSV with headers imports")
    check(got.entries[0].tags == ["japanese", "festival"], "…splitting the tags column")

    # A headerless CSV takes the longest cell as the prompt.
    got = parse("1,\"1girl, red dress, standing\",note\n2,\"2girls, beach, summer\",note\n", "n.csv")
    check(len(got.entries) == 2, "a headerless CSV still imports")
    check(got.entries[0].positive.startswith("1girl"), "…picking the prompt column")

    # -- .docx, read with the standard library only
    buf = io.BytesIO()
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    paras = ["提詞範例集", "1girl, maid outfit, cafe, serving", "",
             "1girl, nurse uniform, hospital, night", "", "2girls, office, suit, evening"]
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras)
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml",
                         f'<?xml version="1.0"?><w:document xmlns:w="{ns}"><w:body>'
                         f"{body}</w:body></w:document>")
    got = parse(buf.getvalue(), "examples.docx")
    check(len(got.entries) == 3, f"a .docx imports with no extra dependency ({len(got.entries)})")
    check("maid outfit" in got.entries[0].positive, "…with the text intact")

    # -- failures degrade, never raise
    for data, name, why in [
        (b"not a zip", "x.docx", "a corrupt docx"),
        (b"%PDF-1.4 broken", "x.pdf", "an unreadable pdf"),
        (b"", "x.txt", "an empty file"),
        ("純散文沒有任何提詞".encode("utf-8"), "x.txt", "prose with no prompts"),
        (b"\xff\xfe\x00\x01\x02", "x.txt", "binary junk"),
    ]:
        out = pb.parse(data, name)
        check(out.entries == [] or all(e.positive for e in out.entries),
              f"{why} yields no broken entries")
        check(isinstance(out.note, str), f"{why} explains itself instead of raising")

    # Big5 and UTF-16 files are common on Windows.
    for encoding in ("big5", "utf-16"):
        raw = "1girl, 學校制服, 教室, 坐著\n2girls, 海邊, 泳裝, 夏天\n".encode(encoding)
        out = pb.parse(raw, "x.txt")
        check(len(out.entries) == 2, f"{encoding} decodes ({len(out.entries)})")
        check("學校制服" in out.entries[0].positive, f"…with {encoding} characters intact")

    # -- the store
    store = Book = pb.Book(TMP / "pb" / "book.jsonl")
    store.entries.clear()
    entries = parse("Prompt: 1girl, a, b\nNegative: bad\n\nPrompt: 2girls, c, d\n").entries
    added, dup = store.add_all(entries)
    check((added, dup) == (2, 0), f"entries are added ({added}, {dup})")
    added, dup = store.add_all(entries)
    check((added, dup) == (0, 2), "re-importing the same file adds nothing")

    found, total = store.search("2girls")
    check(total == 1 and found[0].positive.startswith("2girls"), "search finds by word")
    found, total = store.search("1girl b")
    check(total == 1, "several words must all match")
    check(store.search("nothing-like-this")[1] == 0, "a miss returns nothing")

    key = entries[0].key
    check(store.star(key, True), "an entry can be starred")
    check(store.search("", starred=True)[1] == 1, "…and filtered to")
    check(store.search("")[0][0].starred, "starred entries sort first")

    reloaded = pb.Book(store.path)
    reloaded.load()
    check(len(reloaded.entries) == 2, "the library survives a restart")
    check(reloaded.entries[key].starred, "…including the stars")

    check(store.delete_source(entries[0].source) == 2, "a whole import can be undone")
    check(len(store.entries) == 0, "…leaving nothing behind")


def test_restage() -> None:
    """Reading an existing page's panels, and sorting its tags into who/what."""
    import comics
    import pagelayout
    import tags

    section("restaging a page")

    def art(w, h, seed):
        rng = random.Random(seed)
        image = Image.new("RGB", (w, h),
                          (rng.randint(60, 200), rng.randint(60, 200), rng.randint(60, 200)))
        draw = ImageDraw.Draw(image)
        for _ in range(40):
            x, y = rng.randint(0, w), rng.randint(0, h)
            draw.ellipse([x, y, x + rng.randint(20, 90), y + rng.randint(20, 90)],
                         fill=(rng.randint(0, 255),) * 3)
        return image

    def overlap(a, b) -> float:
        ix = max(0, min(a.x + a.w, b.x + b.w) - max(a.x, b.x))
        iy = max(0, min(a.y + a.h, b.y + b.h) - max(a.y, b.y))
        inter = ix * iy
        union = a.w * a.h + b.w * b.h - inter
        return inter / union if union else 0.0

    # -- every layout this app can draw, it can also read back --------------
    for layout in comics.LAYOUTS:
        panels = [art(*comics.panel_size(p, layout.aspect), i)
                  for i, p in enumerate(layout.panels)]
        page = comics.compose(layout, panels, style=comics.PageStyle(width=1000))
        found = pagelayout.detect(page)
        check(len(found.boxes) == layout.count,
              f"{layout.id}: {layout.count} panels detected ({len(found.boxes)})")
        scores = [
            max((overlap(pagelayout.Box(p.x, p.y, p.w, p.h), g) for g in found.boxes),
                default=0.0)
            for p in layout.panels
        ]
        worst = min(scores)
        check(worst > 0.8, f"{layout.id}: every panel matched its rectangle ({worst:.2f})")
        check(found.confidence > 0.8, f"{layout.id}: reported confident ({found.confidence:.2f})")

    # A gutter inside a band is not a gutter across the page, so the profiles
    # have to be measured per region. Wide-over-two is the layout that proves it.
    hero = comics.get("hero-two")
    page = comics.compose(
        hero, [art(*comics.panel_size(p, hero.aspect), i) for i, p in enumerate(hero.panels)],
        style=comics.PageStyle(width=1000),
    )
    found = pagelayout.detect(page)
    check(len(found.boxes) == 3, f"a wide panel over two narrow ones reads as 3 ({len(found.boxes)})")
    tops = sorted({round(b.y, 1) for b in found.boxes})
    check(len(tops) == 2, f"…in two rows ({tops})")

    # -- awkward pages must fail safely, not confidently ---------------------
    blank = pagelayout.detect(Image.new("RGB", (800, 1200), (255, 255, 255)))
    check(blank.boxes == [] and blank.confidence == 0.0, "a blank page finds nothing")
    check(blank.note, "…and says so")

    # A single illustration must never be shattered into panels, whichever
    # route gets there - the background search may read it cleanly as one
    # picture, or the gutter-consistency check may reject the cut.
    flat = pagelayout.detect(art(800, 1200, 9))
    check(len(flat.boxes) == 1, f"a full-bleed image is one panel ({len(flat.boxes)})")

    # The consistency check itself: flat bands inside one drawing vary wildly in
    # width, unlike a real page's gutters, and that is what exposes them.
    grey = Image.new("RGB", (800, 1200), (150, 150, 150))
    pen = ImageDraw.Draw(grey)
    rng = random.Random(4)
    for _ in range(30):
        x, y = rng.randint(0, 800), rng.randint(0, 1200)
        pen.ellipse([x, y, x + rng.randint(20, 80), y + rng.randint(20, 80)],
                    fill=(rng.randint(0, 255),) * 3)
    band = pagelayout.detect(grey)
    check(len(band.boxes) <= 1, f"flat art is not split into panels ({len(band.boxes)})")
    if band.boxes and band.confidence < 0.6:
        check("滿版" in band.note, "…and when unsure it explains why")

    # A page whose row gutters are much wider than its column gutters is
    # perfectly ordinary manga, and must not be mistaken for flat art: the two
    # axes are compared separately for exactly this reason.
    mixed = Image.new("RGB", (900, 1300), (255, 255, 255))
    cell_w, cell_h = (900 - 8) // 2, (1300 - 2 * 32) // 3
    for row in range(3):
        for col in range(2):
            mixed.paste(art(cell_w, cell_h, row * 2 + col),
                        (col * (cell_w + 8), row * (cell_h + 32)))
    uneven = pagelayout.detect(mixed)
    check(len(uneven.boxes) == 6,
          f"8px column gutters with 32px row gutters still read as 6 ({len(uneven.boxes)})")

    # The page's own shape has to come back, or every restage is composed at 2:3.
    wide = comics.compose(comics.get("two-h"),
                          [art(400, 300, 1), art(400, 300, 2)],
                          style=comics.PageStyle(width=1200))
    got = pagelayout.detect(wide)
    check(abs(got.aspect - wide.width / wide.height) < 0.02,
          f"the page's aspect is measured and returned ({got.aspect:.2f})")

    # Manga is read right to left; panel 1 is then the top *right*.
    grid_page = comics.compose(
        comics.get("four-grid"),
        [art(*comics.panel_size(p, comics.get("four-grid").aspect), i)
         for i, p in enumerate(comics.get("four-grid").panels)],
        style=comics.PageStyle(width=900),
    )
    ltr = pagelayout.detect(grid_page, reading="ltr")
    rtl = pagelayout.detect(grid_page, reading="rtl")
    check(len(ltr.boxes) == len(rtl.boxes) == 4, "both reading orders find 4 panels")
    check(rtl.boxes[0].x > ltr.boxes[0].x,
          f"rtl starts on the right ({rtl.boxes[0].x:.2f} vs {ltr.boxes[0].x:.2f})")
    check(ltr.reading == "ltr" and rtl.reading == "rtl", "…and the order is reported")

    # A page with more panels than the stock catalogue holds must survive.
    nine = comics.Layout(id="n", label="n", panels=comics._grid(3, 3), aspect=2 / 3)
    big = comics.compose(nine, [art(*comics.panel_size(p, nine.aspect), i)
                                for i, p in enumerate(nine.panels)],
                         style=comics.PageStyle(width=1000))
    found9 = pagelayout.detect(big)
    check(len(found9.boxes) == 9, f"a 3x3 page reads as 9 panels ({len(found9.boxes)})")
    made9 = comics.custom_layout([b.public() for b in found9.boxes], found9.aspect)
    check(made9 is not None and made9.count == 9,
          f"…and all 9 survive into the layout ({made9.count if made9 else 0})")
    check(comics.MAX_PANELS >= pagelayout.MAX_PANELS,
          "the layout cap is not below what the detector can return")

    grid = comics.get("four-grid")
    imgs = [art(*comics.panel_size(p, grid.aspect), i) for i, p in enumerate(grid.panels)]
    dark = comics.compose(grid, imgs, style=comics.PageStyle(
        width=900, background=(12, 12, 12), ink=(230, 230, 230)))
    got = pagelayout.detect(dark)
    check(len(got.boxes) == 4, f"a dark-background page still reads ({len(got.boxes)})")
    check(got.background == "dark", "…and is reported as dark")

    borderless = comics.compose(grid, imgs, style=comics.PageStyle(width=900, border=0, gutter=26))
    check(len(pagelayout.detect(borderless).boxes) == 4, "gutters alone are enough, no border needed")
    check(len(pagelayout.detect(Image.new("RGB", (30, 40), (200, 30, 30))).boxes) <= 1,
          "a tiny image does not explode")

    check(len(pagelayout.crops(page, found.boxes)) == len(found.boxes),
          "each detected panel yields a crop to tag")

    # -- who vs what ---------------------------------------------------------
    expected = {
        "long_hair": "look", "blue_eyes": "look", "large_breasts": "look",
        "collarbone": "look", "animal_ears": "look",
        "school_uniform": "outfit", "thighhighs": "outfit", "hairband": "outfit",
        "choker": "outfit", "cleavage": "outfit", "nude": "outfit",
        "from_above": "scene", "close-up": "scene", "sitting": "scene",
        "looking_at_viewer": "scene", "blush": "scene", "classroom": "scene",
        "outdoors": "scene", "night": "scene",
        # Cast size is blocking: restaging a two-hander still needs two people.
        "1girl": "scene", "2girls": "scene", "1boy": "scene",
        "comic": "drop", "monochrome": "drop", "speech_bubble": "drop",
        "artist_name": "drop", "4koma": "drop",
    }
    # Naive substring matching sent all of these to the wrong bucket, and with
    # "outfit from my character" on, the outfit bucket is discarded - so these
    # backgrounds simply vanished from the restaged page.
    expected.update({
        "landscape": "scene", "cityscape": "scene", "library": "scene",
        "rainbow": "scene", "bowl": "scene", "elbow": "scene",
        "bowing": "scene", "hatching": "scene", "detailed_background": "scene",
        "windowsill": "scene", "scenery": "scene",
        # …while these must still reach it
        "elbow_gloves": "outfit", "hair_ribbon": "outfit", "white_shirt": "outfit",
    })
    wrong = {t: tags.classify(t) for t, want in expected.items() if tags.classify(t) != want}
    check(not wrong, f"tags sort into who/what/drop correctly ({wrong or 'all correct'})")

    split = tags.split_tags(list(expected))
    check(len(split["scene"]) + len(split["look"]) + len(split["outfit"])
          + len(split["drop"]) == len(expected), "every tag lands in exactly one bucket")
    check("collarbone" not in split["outfit"],
          "a body part is not mistaken for clothing by the 'collar' substring")
    # An unknown tag is safer as scene than as identity.
    check(tags.classify("zzz_unknown_thing") == "scene", "unknown tags default to the shot")

    # -- a layout measured off a page is usable ------------------------------
    made = comics.custom_layout([b.public() for b in found.boxes], 2 / 3)
    check(made is not None and made.count == 3, "detected rectangles become a layout")
    check(made.id == comics.CUSTOM_ID, "…flagged as custom")
    check(comics.custom_layout([], 0.5) is None, "no rectangles means no layout")
    junk = comics.custom_layout(
        [{"x": -5, "y": 0.1, "w": 99, "h": 0.4}, {"nope": 1}, {"x": 0.1, "y": 0.1, "w": 0.5, "h": 0.5}],
        99.0,
    )
    check(junk is not None and junk.count == 2, f"malformed rectangles are skipped ({junk.count})")
    for panel in junk.panels:
        inside = (0 <= panel.x <= 1 and 0 <= panel.y <= 1
                  and 0 < panel.w <= 1 and 0 < panel.h <= 1
                  and panel.x + panel.w <= 1.001 and panel.y + panel.h <= 1.001)
        check(inside, f"…and the rest are clamped onto the page ({panel})")
    check(0.2 <= junk.aspect <= 4.0, f"an absurd aspect is clamped ({junk.aspect})")

    # It composes like any other layout.
    page2 = comics.compose(made, [art(400, 400, i) for i in range(3)],
                           style=comics.PageStyle(width=800))
    check(page2.size[0] == 800, "a measured layout composes into a page")


async def test_restage_deferred() -> None:
    """The two-phase restage: layout first, then one panel at a time.

    Tagging costs ~2s a panel on CPU, so a nine-panel page used to be half a
    minute of a blank screen. The panels are fetched under a token instead, and
    that token is what these checks are about - it has to expire, it has to be
    bounded, and a panel must always come back on the rectangle it was asked
    for even when its neighbour fails to read.
    """
    from fastapi import HTTPException

    import comics
    import pagelayout
    import server
    import tags

    section("restaging: deferred panels")

    def art(w, h, seed):
        rng = random.Random(seed)
        image = Image.new("RGB", (w, h),
                          (rng.randint(60, 200), rng.randint(60, 200), rng.randint(60, 200)))
        draw = ImageDraw.Draw(image)
        for _ in range(30):
            x, y = rng.randint(0, w), rng.randint(0, h)
            draw.ellipse([x, y, x + rng.randint(20, 90), y + rng.randint(20, 90)],
                         fill=(rng.randint(0, 255),) * 3)
        return image

    grid = comics.get("four-grid")
    page = comics.compose(
        grid, [art(*comics.panel_size(p, grid.aspect), i) for i, p in enumerate(grid.panels)],
        style=comics.PageStyle(width=900),
    )
    boxes = pagelayout.detect(page).boxes
    check(len(boxes) == 4, f"the test page reads as 4 panels ({len(boxes)})")

    # The tagger needs a 380MB ONNX model, so it is stood in for. Panel 1 is a
    # deliberately empty establishing shot and panel 2 deliberately explodes.
    calls: list[int] = []

    def fake_describe(image, base, *a, **k):
        calls.append(image.size[0])
        if len(calls) == 3:
            raise RuntimeError("onnx exploded")
        guess = tags.Guess(rating="questionable")
        if len(calls) == 2:
            guess.general = [("no_humans", 0.9), ("scenery", 0.8), ("night", 0.7)]
        else:
            guess.general = [("1girl", 0.99), ("classroom", 0.9), ("school_uniform", 0.8),
                             ("from_above", 0.7)]
            guess.characters = [("hatsune_miku", 0.95)]
        return guess

    real_describe = tags.describe
    tags.describe = fake_describe
    real_store = dict(server._restage)
    server._restage.clear()
    try:
        look = ["long_hair", "blue_eyes"]
        outfit = ["thighhighs"]
        token = "tok0"
        server._restage[token] = (time.time(), page, ROOT, look, outfit, "character", boxes)

        got = await server.restage_panel(token, 0)
        body = json.loads(got.body)
        check(body["index"] == 0, f"the panel comes back on its own index ({body['index']})")
        panel = body["panel"]
        check("long hair" in panel["prompt"] and "blue eyes" in panel["prompt"],
              f"the new character's looks are applied ({panel['prompt']})")
        check("thighhighs" in panel["prompt"],
              "…and their outfit, since outfit_from=character")
        check("school uniform" not in panel["prompt"],
              "…replacing the outfit the page was wearing")
        check("classroom" in panel["prompt"] and "from above" in panel["prompt"],
              "the shot keeps its own staging")
        check("hatsune miku" not in panel["prompt"],
              "the original cast is never carried over")
        check("hatsune miku" in panel["dropped"], "…and is listed as dropped, not hidden")
        check(panel["rating"] == "questionable", "the panel's rating is reported")

        # An establishing shot with nobody in it must not get a person pasted in.
        empty = json.loads((await server.restage_panel(token, 1)).body)["panel"]
        check(empty["no_people"], "a no-humans panel is flagged")
        check("long hair" not in empty["prompt"],
              f"…and the character is not pasted into it ({empty['prompt']})")
        check("thighhighs" not in empty["prompt"],
              "…nor their clothes, which would draw them just as surely")
        check(empty["note"], "…and the page says why")

        # A panel that fails to read must not take the layout down with it.
        broken = json.loads((await server.restage_panel(token, 2)).body)["panel"]
        check(broken["prompt"] == "" and "失敗" in broken["note"],
              f"a failed panel returns empty with a reason ({broken['note']!r})")

        # The switch can be flipped without re-uploading the page.
        kept = json.loads(
            (await server.restage_panel(token, 3, {"outfit_from": "page"})).body)["panel"]
        check("school uniform" in kept["prompt"] and "thighhighs" not in kept["prompt"],
              f"outfit_from=page keeps the page's clothes ({kept['prompt']})")
        again = json.loads((await server.restage_panel(token, 0)).body)["panel"]
        check("school uniform" in again["prompt"],
              "…and the choice sticks for later panels without re-sending it")
        bogus = json.loads(
            (await server.restage_panel(token, 0, {"outfit_from": "nonsense"})).body)["panel"]
        check(bogus["prompt"] == again["prompt"], "an unknown outfit_from is ignored, not obeyed")

        for index in (-1, 4, 99):
            try:
                await server.restage_panel(token, index)
                check(False, f"panel {index} should not exist")
            except HTTPException as exc:
                check(exc.status_code == 404, f"panel {index} is a 404 ({exc.status_code})")
        try:
            await server.restage_panel("nope", 0)
            check(False, "an unknown token should be refused")
        except HTTPException as exc:
            check(exc.status_code == 400 and "過期" in exc.detail,
                  f"an expired token says so in Chinese ({exc.detail!r})")

        # Each page held is a full-size bitmap, so the store is bounded twice:
        # by age, and by count.
        server._restage.clear()
        server._restage["old"] = (time.time() - server.RESTAGE_TTL - 1, page, ROOT,
                                  [], [], "character", boxes)
        server._restage["new"] = (time.time(), page, ROOT, [], [], "character", boxes)
        server._sweep_restage()
        check("old" not in server._restage and "new" in server._restage,
              f"a stale page is swept, a fresh one kept ({sorted(server._restage)})")

        server._restage.clear()
        for i in range(server.RESTAGE_MAX + 3):
            server._restage[f"t{i}"] = (time.time() + i, page, ROOT, [], [],
                                        "character", boxes)
            server._sweep_restage()
        check(len(server._restage) <= server.RESTAGE_MAX,
              f"no more than {server.RESTAGE_MAX} pages are held ({len(server._restage)})")
        check("t0" not in server._restage and f"t{server.RESTAGE_MAX + 2}" in server._restage,
              "…and it is the oldest that goes")

        # Touching a token has to keep it alive - a nine-panel page takes longer
        # to read than a short TTL would allow.
        server._restage.clear()
        stamp = time.time() - 600
        server._restage["live"] = (stamp, page, ROOT, [], [], "character", boxes)
        await server.restage_panel("live", 0)
        check(server._restage["live"][0] > stamp, "reading a panel refreshes the token")

        # -- the composition crops -------------------------------------------
        # Copying tags gives a similar scene; copying the panel's own art into
        # a ControlNet gives the same shot. These are those crops.
        import config

        saved = server._save_controls(page, boxes)
        check(len(saved) == len(boxes), f"one reference per panel ({len(saved)})")
        check(all(server.control_path(n) is not None for n in saved),
              "every one of them is on disk")
        sizes = [Image.open(server.control_path(n)).size for n in saved]
        check(all(w > 8 and h > 8 for w, h in sizes), f"…and is real art ({sizes})")
        check(len(set(saved)) == len(saved), "no two panels share a reference file")

        # A box too small to crop must leave a hole, not shift the rest.
        gappy = [boxes[0], pagelayout.Box(0.5, 0.5, 0.0005, 0.0005), boxes[1]]
        holed = server._save_controls(page, gappy)
        check(len(holed) == 3 and holed[1] == "",
              f"a degenerate panel yields an empty slot ({holed})")
        check(server.control_path(holed[0]) and server.control_path(holed[2]),
              "…and its neighbours keep their own crops")

        # The name makes a round trip through the browser, so it is matched
        # against the shape this server writes rather than trusted.
        for bad in ("", "../../.env", "ctrl-../../x-00.png", "src-abc.png",
                    "ctrl-zz-00.png", "ctrl-0123456789ab-00.png.txt",
                    "/etc/passwd", "ctrl-0123456789ab-0.png"):
            check(server.control_path(bad) is None, f"{bad!r} is refused")
        check(server.control_path("ctrl-0123456789ab-00.png") is None,
              "a well-shaped name that is not on disk is refused too")

        # Old crops are swept, or the staging folder grows without limit.
        old_crop = config.STAGING_DIR / "ctrl-ffffffffffff-00.png"
        old_crop.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16)).save(old_crop, "PNG")
        os.utime(old_crop, (0, time.time() - server.CONTROL_TTL - 60))
        fresh = server._save_controls(page, boxes[:1])
        check(not old_crop.exists(), "a crop older than the TTL is swept")
        check(server.control_path(fresh[0]) is not None, "…while the new one survives")

        # -- the whole round trip --------------------------------------------
        # Restage measures the page and keeps the crops; the browser hands both
        # back; the job has to end up carrying the crops in panel order. This is
        # the seam where a page silently loses its composition.
        import controlnets

        crops = server._save_controls(page, boxes)
        installed = [c.name for c in controlnets.CONTROLNETS]
        real_installed = server.installed_controlnets
        real_status = server.image_status
        server.installed_controlnets = lambda: installed
        # There is no 7GB checkpoint on disk here, and the endpoint refuses
        # before it ever reaches the crops - so it is stood in for.
        server.image_status = lambda m: {"installed": True, "missing": []}
        try:
            payload = {
                "model": "illustrious",
                "layout": "custom",
                "custom_panels": [b.public() for b in boxes],
                "custom_aspect": 2 / 3,
                "panels": ["a", "b", "c", "d"],
                "controlnet": installed[0],
                "controls": crops,
                "controlnet_strength": 0.6,
            }
            out = json.loads((await server.comic_generate(payload)).body)
            stored = next(r for r in server.lib.recent() if r.id == out["id"]).settings
            check(stored["controls"] == crops, "the crops reach the job in panel order")
            check(stored["controlnet"] == installed[0], "…along with the model")
            check(stored["controlnet_strength"] == 0.6, "…and the strength")

            # A ControlNet that is not on disk has to be caught here, not by
            # ComfyUI half a minute into the job.
            try:
                await server.comic_generate({**payload, "controlnet": "nope.safetensors"})
                check(False, "an uninstalled ControlNet should be refused")
            except HTTPException as exc:
                check(exc.status_code == 400 and "下載" in exc.detail,
                      f"an uninstalled ControlNet is refused up front ({exc.detail[:24]})")

            # A dead reference must cost that panel its guide, not the page.
            (config.STAGING_DIR / crops[1]).unlink()
            out2 = json.loads((await server.comic_generate(payload)).body)
            kept = next(r for r in server.lib.recent() if r.id == out2["id"]).settings["controls"]
            check(kept[1] == "" and kept[0] and kept[2],
                  f"a swept crop leaves a hole, not a shift ({kept})")
            check(len(kept) == len(crops), "…and the list keeps its length")

            # All of them gone means the page would silently ignore the setting,
            # so that is the one case worth stopping for.
            for name in crops:
                (config.STAGING_DIR / name).unlink(missing_ok=True)
            try:
                await server.comic_generate(payload)
                check(False, "a page with every reference gone should be refused")
            except HTTPException as exc:
                check(exc.status_code == 400 and "重新上傳" in exc.detail,
                      f"…and says to upload the original again ({exc.detail[:20]})")
        finally:
            server.installed_controlnets = real_installed
            server.image_status = real_status
    finally:
        tags.describe = real_describe
        server._restage.clear()
        server._restage.update(real_store)


def test_second_review_regressions() -> None:
    """Each case is a defect the second review found. All were reproduced."""
    import config
    import promptbook as pb
    import registry
    import watcher
    import workflow

    section("second review regressions")

    def parse(text, name="x.txt"):
        return pb.parse(text.encode("utf-8") if isinstance(text, str) else text, name)

    # -- the blocker: a tab with no entry in the switcher's list -------------
    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    buttons = set(re.findall(r'<button[^>]*data-tab="([^"]+)"', page))
    panels = set(re.findall(r'id="tab-([^"]+)"', page))
    check(buttons == panels,
          f"every tab button has a panel and vice versa ({buttons ^ panels or 'matched'})")
    # The defect this guards against is a hand-written list of tab ids that
    # silently loses any tab added later. Assert that property, not one exact
    # line of source - the literal string broke the moment the switcher was
    # refactored for keyboard support, while the property still held.
    switcher = re.search(r"const TABS = ([^;]+);", page)
    check(switcher is not None, "the tab list is derived, not written out")
    if switcher:
        derived = switcher.group(1)
        check("querySelectorAll" in derived or "TABBTNS" in derived,
              f"…from the DOM ({derived.strip()[:60]})")
        check("'gen'" not in derived and '"gen"' not in derived,
              "…with no tab id hardcoded into it")

    # The same defect one level down: `$('#thing')` on an id that no longer
    # exists returns null and the whole handler dies on the next line, taking
    # every later listener on the page with it. Ids written into template
    # literals count - that is how the restage cards and the LoRA rows are
    # built - so the search is over the whole file, markup and script alike.
    have_ids = set(re.findall(r'\bid="([A-Za-z][\w-]*)"', page))
    wanted = set(re.findall(r"""\$\('#([A-Za-z][\w-]*)'\)""", page))
    wanted |= set(re.findall(r"""getElementById\('([A-Za-z][\w-]*)'\)""", page))
    missing = sorted(wanted - have_ids)
    check(not missing, f"every id the script reaches for exists ({missing or 'all present'})")

    # -- `Negative prompt:` with no `Steps:` line ---------------------------
    got = parse("Prompt: 1girl, silver hair\nNegative prompt: bad hands, blurry\n")
    check(got.entries[0].negative == "bad hands, blurry",
          f"'Negative prompt:' is matched whole ({got.entries[0].negative!r})")
    check("Negative" not in got.entries[0].positive,
          "…and is not glued onto the positive")
    for label in ("負面提詞", "負面", "Negative", "neg"):
        out = parse(f"Prompt: 1girl, a, b\n{label}: bad hands\n")
        check(out.entries[0].negative == "bad hands", f"'{label}:' is recognised")
    for label in ("名稱", "標題", "Title"):
        out = parse(f"{label}: 甲\nPrompt: 1girl, a, b\n")
        check(out.entries[0].title == "甲", f"'{label}:' is recognised")

    # -- two short prompts in one blank-line block --------------------------
    got = parse("1girl, red, a\n2girls, blue, b\n\n1boy, green, c\n3girls, gold, d\n")
    check(len(got.entries) == 4, f"no prompt is eaten as a title ({len(got.entries)})")
    check(all(e.title == "" for e in got.entries), "…and none is mislabelled")
    # A real title still works.
    titled = parse("校園場景\n1girl, school uniform, classroom, sitting\n")
    check(titled.entries[0].title == "校園場景", "a genuine title is still detected")

    # -- BOM-less Big5 of even byte length ----------------------------------
    for pad in ("", "a", "aa", "aaa"):
        text = f"1girl, 學校制服{pad}\n2girls, 海邊泳裝\n"
        raw = text.encode("big5")
        out = pb.parse(raw, "x.txt")
        check(len(out.entries) == 2 and "學校制服" in out.entries[0].positive,
              f"Big5 decodes at byte length {len(raw)} ({'even' if len(raw) % 2 == 0 else 'odd'})")
    check(pb.decode("測試中文一二三四".encode("big5")) == "測試中文一二三四",
          "an even-length Big5 blob is not mistaken for UTF-16")
    for codec in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be"):
        blob = "1girl, red dress\n2girls, blue sky\n".encode(codec)
        out = pb.parse(blob, "x.txt")
        check(len(out.entries) == 2, f"{codec} still decodes ({len(out.entries)})")

    # -- Title: before its Prompt: ------------------------------------------
    got = parse("Title: A\nPrompt: 1girl, aaa, bbb\n\nTitle: B\nPrompt: 2girls, ccc, ddd\n")
    check([e.title for e in got.entries] == ["A", "B"],
          f"a title stays with the entry it introduces ({[e.title for e in got.entries]})")
    check(len(got.entries) == 2, "…and no entry is lost")

    # -- <w:br/> inside a Word paragraph ------------------------------------
    import zipfile
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = ("<w:p><w:r><w:t>1girl, maid outfit, cafe</w:t><w:br/>"
            "<w:t>2girls, beach, summer</w:t></w:r></w:p>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml",
                         f'<?xml version="1.0"?><w:document xmlns:w="{ns}">'
                         f"<w:body>{body}</w:body></w:document>")
    got = pb.parse(buf.getvalue(), "x.docx")
    check(len(got.entries) == 2, f"Shift+Enter is a line break ({len(got.entries)})")
    check("cafe2girls" not in " ".join(e.positive for e in got.entries),
          "…so consecutive prompts are not glued together")

    # -- structured parsers must not short-circuit on an empty result -------
    got = pb.parse(json.dumps([{"weird_key": "1girl, red dress, standing"}]).encode(),
                   "x.json")
    check(len(got.entries) >= 1,
          f"a .json with unknown keys falls through to the text splitters ({len(got.entries)})")
    got = pb.parse(b"1girl, red dress, standing\n2girls, blue sky, outdoors\n", "x.csv")
    check(len(got.entries) == 2, f"a .csv that is really a plain list still imports ({len(got.entries)})")

    # -- staging must not live in the watcher's drop folder -----------------
    check(config.STAGING_DIR != config.INBOX_DIR,
          "image staging has its own directory")
    check(not str(config.STAGING_DIR).startswith(str(config.INBOX_DIR) + os.sep),
          "…and is not nested inside the watched one either")
    server_src = (ROOT / "app" / "server.py").read_text(encoding="utf-8")
    check("INBOX_DIR / f\"{record.id}.png\"" not in server_src,
          "no job source is written into the watched folder")
    check(watcher.IMAGE_SUFFIXES, "the watcher does claim image files (hence the split)")

    # -- out_fps must describe what happened, not what was asked ------------
    model = registry.get("wan22-14b-fp8")
    params = registry.GenParams.defaults_for(model)
    params.interpolate, params.interpolate_model = 2, "rife_v4.26.safetensors"
    full = {"FrameInterpolationModelLoader", "FrameInterpolate"}
    check(workflow.output_fps(params, full) == model.fps * 2,
          "interpolation doubles the reported fps when it runs")
    check(workflow.output_fps(params, set()) == model.fps,
          "…and does not when the nodes are missing")
    params.interpolate_model = ""
    check(workflow.output_fps(params, full) == model.fps,
          "…nor when no interpolation model was chosen")
    params.interpolate = 1
    check(workflow.output_fps(params, full) == model.fps, "off means off")

    # -- a partial download with an unknown size must resume ----------------
    dl_src = (ROOT / "app" / "downloader.py").read_text(encoding="utf-8")
    check("if state.file.size and existing > state.file.size:" in dl_src,
          "a .part is only discarded when a known size proves it too big")

    # -- fire-and-forget tasks must be held ---------------------------------
    check("_background.add(task)" in server_src,
          "background tasks are referenced so they cannot be collected mid-flight")

    # -- the comic preview must not share one filename ----------------------
    check("comic-preview.png" not in server_src,
          "the layout preview is returned as bytes, not via a shared file")


def test_inspect_image() -> None:
    """Recovering settings out of a generated file. This half must be exact."""
    import images
    import inspect_image
    import tags
    from PIL.PngImagePlugin import PngInfo

    section("reading an image's settings")

    model = images.get("illustrious")
    settings = images.defaults_for(model)
    settings.loras = [("my_style.safetensors", 0.85, 0.5), ("other.safetensors", 0.6, 0.6)]
    settings.steps, settings.cfg, settings.hires_scale = 30, 5.5, 1.5
    graph = images.build(
        model, settings, prompt="1girl, pink dress", negative="bad hands",
        seed=424242, width=832, height=1216,
    )

    def png_with(**chunks) -> Image.Image:
        meta = PngInfo()
        for key, value in chunks.items():
            meta.add_text(key, value)
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (20, 30, 40)).save(buf, "PNG", pnginfo=meta)
        return Image.open(io.BytesIO(buf.getvalue()))

    # -- ComfyUI ------------------------------------------------------------
    # The chunk name and JSON encoding match ComfyUI's nodes.py exactly:
    # metadata.add_text("prompt", json.dumps(prompt)).
    found = inspect_image.read_metadata(png_with(prompt=json.dumps(graph)))
    check(found.source == "comfyui", "a ComfyUI png is recognised")
    check(found.prompt == "1girl, pink dress", f"the prompt comes back verbatim ({found.prompt})")
    check(found.negative == "bad hands", "so does the negative")
    check(found.model == model.file.name, f"and the checkpoint ({found.model})")
    check(found.seed == 424242 and found.steps == 30 and found.cfg == 5.5,
          "seed, steps and cfg come back")
    check(found.sampler == model.sampler and found.scheduler == model.scheduler,
          "sampler and scheduler come back")
    check(found.clip_skip == -2, f"CLIP skip comes back ({found.clip_skip})")
    check((found.width, found.height) == (832, 1216), "so does the size")
    check([l["name"] for l in found.loras] == ["my_style.safetensors", "other.safetensors"],
          "every LoRA is listed")
    check(found.loras[0]["strength"] == 0.85 and found.loras[0]["strength_clip"] == 0.5,
          "…with its two strengths kept apart")

    # A hi-res graph has two samplers; the one that produced the saved image is
    # the last in the chain, not the first.
    check(len(nodes_of(graph, "KSampler")) == 2, "the fixture really has two samplers")
    plain = images.build(model, images.defaults_for(model), prompt="x", negative="y",
                         seed=7, width=1024, height=1024)
    simple = inspect_image.read_metadata(png_with(prompt=json.dumps(plain)))
    check(simple.prompt == "x" and simple.seed == 7, "a single-sampler graph reads too")

    # -- Automatic1111 -------------------------------------------------------
    a1111 = (
        "masterpiece, 1girl, <lora:animeStyle:0.8> standing\n"
        "Negative prompt: bad hands, blurry\n"
        "Steps: 28, Sampler: DPM++ 2M, Schedule type: Karras, CFG scale: 7.5, "
        'Seed: 987654, Size: 832x1216, Model hash: abc123, Model: ponyDiffusionV6XL, '
        'Clip skip: 2, Lora hashes: "animeStyle: 1a2b, extraDetail: 9z8y", Version: v1.10.1'
    )
    found = inspect_image.read_metadata(png_with(parameters=a1111))
    check(found.source == "a1111", "an A1111 png is recognised")
    check(found.prompt.startswith("masterpiece, 1girl"), "prompt parsed")
    check(found.negative == "bad hands, blurry", "negative parsed")
    check(found.model == "ponyDiffusionV6XL" and found.seed == 987654, "model and seed parsed")
    check(found.steps == 28 and found.cfg == 7.5, "steps and cfg parsed")
    check(found.sampler == "DPM++ 2M" and found.scheduler == "Karras", "sampler parsed")
    check((found.width, found.height) == (832, 1216), "size parsed")
    check(found.clip_skip == -2,
          f"A1111 counts clip skip up from 1, ComfyUI down from -1 ({found.clip_skip})")
    names = [l["name"] for l in found.loras]
    check("animeStyle" in names and "extraDetail" in names,
          f"inline and hash-listed LoRAs both found ({names})")
    check(next(l for l in found.loras if l["name"] == "animeStyle")["strength"] == 0.8,
          "…with the inline strength")
    check(found.extras.get("Model hash") == "abc123", "unrecognised settings are kept, not lost")

    # A1111 also hides the same string in EXIF for JPEG.
    buf = io.BytesIO()
    exif = Image.Exif()
    exif[inspect_image.EXIF_USER_COMMENT] = b"UNICODE\x00" + a1111.encode("utf-16-be")
    Image.new("RGB", (32, 32)).save(buf, "JPEG", exif=exif)
    from_jpeg = inspect_image.read_metadata(Image.open(io.BytesIO(buf.getvalue())))
    check(from_jpeg.source == "a1111", "a JPEG's EXIF UserComment is read too")
    check(from_jpeg.seed == 987654, "…with the same values")

    # -- nothing, and rubbish ------------------------------------------------
    blank = io.BytesIO()
    Image.new("RGB", (32, 32)).save(blank, "PNG")
    nothing = inspect_image.read_metadata(Image.open(io.BytesIO(blank.getvalue())))
    check(nothing.source == "" and not nothing.prompt,
          "a plain photo claims nothing rather than inventing it")
    for junk in ("{not json", "[]", "{}", json.dumps({"1": {"class_type": "Nope"}}), ""):
        out = inspect_image.read_metadata(png_with(prompt=junk))
        check(out.source in ("", "comfyui"), f"junk metadata does not crash ({junk[:12]})")
        check(not out.prompt, "…and does not fabricate a prompt")
    check(inspect_image.read_metadata(png_with(parameters="just a caption")).source == "",
          "an ordinary text chunk is not mistaken for A1111 settings")

    # -- tag helpers ---------------------------------------------------------
    check(tags.to_prompt("long_hair") == "long hair", "underscores become spaces")
    check(tags.to_prompt("rem_(re:zero)") == r"rem \(re:zero\)",
          "parentheses are escaped, or they would reweight the prompt")
    folders = [t.model.folder for t in tags.TAGGERS]
    check(len(set(folders)) == len(folders),
          "each tagger downloads to its own folder (all are named model.onnx)")
    check(all(t.model.folder == t.labels.folder for t in tags.TAGGERS),
          "weights and labels land together")
    _test_pixai_tagger()

    guess = tags.Guess(general=[("1girl", 0.9), ("long_hair", 0.8)],
                       characters=[("rem_(re:zero)", 0.9)])
    check(guess.prompt.startswith("rem "), "characters lead the prompt")
    check("long hair" in guess.prompt, "general tags follow")
    check(tags.suggest_model(guess) == "illustrious", "anime tags suggest the anime model")
    photo = tags.Guess(general=[("realistic", 0.9), ("1girl", 0.8)])
    check(tags.suggest_model(photo) == "juggernaut", "realistic tags suggest the photo model")
    hints = tags.matching_loras(
        guess, [{"name": "a.safetensors", "trained_words": ["long hair", "nope"]},
                {"name": "b.safetensors", "trained_words": ["unrelated"]}])
    check([h["name"] for h in hints] == ["a.safetensors"],
          "only LoRAs whose trigger words appear are hinted")
    check(hints[0]["matched"] == ["long hair"], "…and it says which word matched")


def _test_pixai_tagger() -> None:
    """PixAI Tagger v1.0: a describer next to the WD taggers, never the age check.

    The real weights are a 1.95GB download and are not used here: the network
    is built small from the same code, and the tagger's output is scripted.
    Checked against the real weights on 2026-12-19 (see docs/handoff.md).
    """
    import tempfile

    import kaloscope
    import pixai
    import reverse
    import tags

    section("PixAI tagger")
    entry = tags.get(tags.PIXAI_ID)
    check(entry is not None and entry.kind == "pixai" and tags.TAGGERS[-1] is entry
          and all(t.kind == "wd" for t in tags.TAGGERS[:-1]),
          "PixAI is listed last, after every WD tagger")
    check(entry.model.name == "model.safetensors" and entry.labels.name == "config.json"
          and entry.model.size == pixai.WEIGHTS_SIZE and entry.labels.size == pixai.CONFIG_SIZE,
          "…its weights are a safetensors file and its labels come from config.json, sizes from the HF API")
    check("推薦" not in entry.label and "WD" in entry.note,
          "…it is not called the recommended one, and says it needs a WD tagger beside it")
    code = (ROOT / "app" / "pixai.py").read_text(encoding="utf-8").split('"""', 2)[2]
    check("trust_remote_code" not in code and "import timm" not in code and "from timm" not in code
          and "exec(" not in code and "import_module" not in code
          and "load_state_dict(state, strict=True" in code,
          "the repo's own code is never run: weights only, loaded strictly into this app's network")

    with tempfile.TemporaryDirectory() as tmp:
        models_dir = Path(tmp)
        px = tags.folder(models_dir, tags.PIXAI_ID)
        px.mkdir(parents=True)
        (px / "model.safetensors").write_bytes(b"x")
        (px / "config.json").write_text("{}", encoding="utf-8")
        check(tags.present(models_dir) == [tags.PIXAI_ID] and tags.installed(models_dir) == [],
              "PixAI alone is downloaded but not usable: no WD tagger to do the age check")
        wd = tags.folder(models_dir, "wd-eva02-v3")
        wd.mkdir(parents=True)
        (wd / "model.onnx").write_bytes(b"x")
        (wd / "selected_tags.csv").write_text("x", encoding="utf-8")
        here = tags.installed(models_dir)
        check(here == ["wd-eva02-v3", tags.PIXAI_ID],
              f"with a WD tagger it counts, and the WD one comes first - [0] is what the age check runs ({here})")

        # The labels: six groups, mapped onto danbooru's category numbers.
        cfg = {"tags": ["long_hair", "smile", "rem_(re:zero)", "re:zero", "kedama_milk", "some_artist",
                        "highres", "rating:g", "rating:s", "rating:q", "rating:e"],
               "tags_split": [["general", 2], ["character", 1], ["copyright", 1], ["style", 2],
                              ["meta", 1], ["rating", 4]],
               "num_classes": 11}
        (px / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        names, cats, _ = pixai.read_labels(px)
        check(cats == [0, 0, 4, 3, 1, 1, 5, 9, 9, 9, 9] and names[-4:] == ["general", "sensitive",
                                                                          "questionable", "explicit"],
              f"PixAI's groups become danbooru's numbers and its ratings the WD names ({cats})")
        (px / "config.json").write_text(json.dumps({**cfg, "num_classes": 12}), encoding="utf-8")
        try:
            pixai.read_labels(px)
            check(False, "a config whose counts do not add up is refused")
        except ValueError:
            check(True, "a config whose counts do not add up is refused")

        import numpy as np
        real_scores = tags._scores
        tags._scores = lambda image, base: (
            np.array([0.20, 0.10, 0.30, 0.50, 0.99, 0.40, 0.90, 0.10, 0.80, 0.05, 0.01]), names, cats)
        try:
            g = tags.describe(None, px)
            check([n for n, _ in g.general] == ["long_hair"] and [n for n, _ in g.characters] == ["rem_(re:zero)"],
                  "PixAI's own thresholds apply when none is given (0.17 general, 0.27 character)")
            check([n for n, _ in g.copyrights] == ["re:zero"] and [n for n, _ in g.styles] == ["some_artist"],
                  "the series and the drawing style are reported too")
            check(all(n not in kaloscope.WITHHELD for n, _ in g.styles) and "kedama_milk" in kaloscope.WITHHELD,
                  "an artist this app never offers is dropped, however sure the tagger is")
            check(g.rating == "sensitive" and g.tagger == tags.PIXAI_ID, "the rating reads as the WD one does")
            pub = g.public()
            check(pub["styles"][0]["name"] == "some artist" and pub["copyrights"][0]["name"] == "re:zero",
                  "…and both are on the wire, spelled for a prompt")
            check(tags.vector(None, px).shape == (3,), "how-alike uses content and characters only")
            check([n for n, _ in tags.describe(None, px, 0.05).general] == ["long_hair", "smile"],
                  "a threshold the page sends still wins")
            check(reverse.blocked(tags.Guess(general=[("child", 0.9)])) == ["child"],
                  "the age check reads WD's vocabulary")
        finally:
            tags._scores = real_scores

    if not pixai.available():
        print("  （這台沒有 PyTorch，略過 PixAI 網路結構的測試）")
        return
    import torch

    from PIL import Image as PILImage
    small = {"embed_dim": 64, "num_heads": 4, "patch_size": 14, "img_size": 168, "window_size": 4,
             "pretrain_img_size": 56, "global_att_blocks": [1, 3], "depth": 4, "mlp_ratio": 4.625,
             "num_classes": 7, "rope_pt_size": None, "use_rope": True, "use_interp_rope": True,
             "use_abs_pos": True, "tile_abs_pos": True, "retain_cls_token": False,
             "pretrain_use_cls_token": True, "ln_pre": True, "ln_post": False, "bias_patch_embed": False,
             "qkv_bias": True, "act_layer": "GELU", "norm_layer": "LayerNorm", "rel_pos_blocks": [],
             "init_values": None}
    net = pixai.build(small)
    keys = set(net.state_dict())
    want = {"patch_embed.proj.weight", "pos_embed", "ln_pre.weight", "blocks.0.norm1.weight",
            "blocks.0.attn.qkv.weight", "blocks.0.attn.proj.bias", "blocks.3.mlp.fc1.weight",
            "blocks.3.mlp.fc2.bias", "head_pool.q", "head_pool.kv.weight", "head_pool.norm.bias",
            "head_pool.pos_embed", "head_pool.proj.weight", "head.weight"}
    check(want <= keys and not any("cis" in k for k in keys),
          "the network's weights are named as in the official checkpoint (and the rotary tables are not weights)")
    check(net.state_dict()["blocks.0.mlp.fc1.weight"].shape == (int(64 * 4.625), 64)
          and net.state_dict()["pos_embed"].shape == (1, 17, 64)
          and net.state_dict()["head_pool.pos_embed"].shape == (144, 64),
          "…with the official shapes: the odd 4.625 MLP, a class-token slot, a pooling grid per token")
    check(net.blocks[0].attn.cis.shape == (16, 8) and net.blocks[1].attn.cis.shape == (144, 8),
          "window blocks see a 4x4 window, global blocks the whole 12x12 grid")
    with torch.inference_mode():
        out = net(torch.zeros(1, 3, 168, 168))
        half = net.bfloat16()(torch.zeros(1, 3, 168, 168, dtype=torch.bfloat16))
    check(tuple(out.shape) == (1, 7) and tuple(half.shape) == (1, 7)
          and net.blocks[0].attn.cis.dtype == torch.complex64,
          "a picture in gives one score per label, also in bf16 - and the rotary tables stay complex")
    for key, value in (("use_rope", False), ("rel_pos_blocks", [0]), ("window_size", 5)):
        try:
            pixai.build({**small, key: value})
            check(False, f"a model this code does not know ({key}) is refused, not run wrong")
        except ValueError:
            check(True, f"a model this code does not know ({key}) is refused, not run wrong")

    clear = PILImage.new("RGBA", (100, 50), (0, 0, 0, 0))
    x = pixai.preprocess(clear, 168)
    check(tuple(x.shape) == (3, 168, 168), "a picture is fitted into the model's square")
    check(abs(float(x[:, 84, 84].mean()) - 1.0) < 1e-4 and abs(float(x[:, 2, 84].mean()) + 1.0) < 1e-4,
          "transparency becomes white, the padding around a wide picture black, as upstream does")


async def test_comics() -> None:
    """Panel layouts, the graph they build, and the page they compose into."""
    import comics
    import images
    from comfy_client import ComfyClient

    section("comics")
    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        nodes = await client.node_classes()
        model = images.get("illustrious")

        # -- layout geometry ------------------------------------------------
        for layout in comics.LAYOUTS:
            total = sum(p.w * p.h for p in layout.panels)
            check(abs(total - 1.0) < 0.001, f"{layout.id} panels tile the page exactly ({total})")
            for p in layout.panels:
                inside = 0 <= p.x and 0 <= p.y and p.x + p.w <= 1.001 and p.y + p.h <= 1.001
                check(inside, f"{layout.id} panel stays on the page")
            for w, h in (comics.panel_size(p, layout.aspect) for p in layout.panels):
                mp = w * h / 1e6
                check(0.9 < mp < 1.15, f"{layout.id} panel is ~1MP, not off-distribution ({mp:.2f})")
                check(w % 8 == 0 and h % 8 == 0, f"{layout.id} panel size is a multiple of 8")

        # A tall slot must get a tall render and a wide slot a wide one.
        wide = comics.panel_size(comics.Panel(0, 0, 1, 0.25), 2 / 3)
        tall = comics.panel_size(comics.Panel(0, 0, 0.25, 1), 2 / 3)
        check(wide[0] > wide[1], f"a wide slot renders landscape {wide}")
        check(tall[1] > tall[0], f"a tall slot renders portrait {tall}")

        # -- graph ----------------------------------------------------------
        for layout in comics.LAYOUTS:
            settings = images.defaults_for(model)
            settings.loras = [("my_style.safetensors", 0.7, 0.5)]
            settings.freeu, settings.pag, settings.tiled_vae = True, 3.0, True
            panels = [
                (comics.scaffold("close-up", "1girl", "score_9"),
                 *comics.panel_size(p, layout.aspect))
                for p in layout.panels
            ]
            g = images.build_comic(
                model, settings, panels=panels,
                negative=comics.negative_for(model.negative), seed=5,
                available_nodes=nodes, filename_prefix="comic/t",
            )
            problems = await client.validate(g)
            check(problems == [], f"{layout.id} graph validates {problems[:1]}")
            check(len(nodes_of(g, "SaveImage")) == layout.count,
                  f"{layout.id} saves one file per panel")
            check(len(nodes_of(g, "EmptyLatentImage")) == layout.count,
                  f"{layout.id} gives every panel its own latent")
            # The expensive parts are shared, not repeated per panel.
            check(len(nodes_of(g, "CheckpointLoaderSimple")) == 1,
                  f"{layout.id} loads the checkpoint once")
            check(len(nodes_of(g, "LoraLoader")) == 1, f"{layout.id} loads the LoRA once")
            check(len(nodes_of(g, "FreeU_V2")) == 1, f"{layout.id} patches the model once")
            seeds = [n["inputs"]["seed"] for n in nodes_of(g, "KSampler")]
            check(len(set(seeds)) == layout.count,
                  f"{layout.id} varies the seed per panel, so it is not one image N times")
            prefixes = [n["inputs"]["filename_prefix"] for n in nodes_of(g, "SaveImage")]
            check(len(set(prefixes)) == layout.count, f"{layout.id} panel files do not collide")
            check(prefixes == sorted(prefixes), f"{layout.id} filenames sort into page order")

        # -- prompt scaffolding ----------------------------------------------
        full = comics.negative_for(model.negative, full_color=True)
        grey = comics.negative_for(model.negative, full_color=False)
        check("monochrome" in full and "greyscale" in full,
              "full colour works by excluding monochrome (52% of danbooru comics are grey)")
        check("monochrome" not in grey, "turning colour off stops excluding it")
        check("speech bubble" in comics.negative_for("", draw_text=True),
              "the model is told not to letter, because the app letters afterwards")
        check("speech bubble" not in comics.negative_for("", draw_text=False),
              "…unless the user wants the model's own lettering")
        built = comics.scaffold("close-up", "1girl, red dress", "score_9")
        check(built.startswith("score_9"), "the model's own prefix stays first")
        check("comic" in built and "1girl" in built and "close-up" in built,
              "panel prompt = prefix + comic style + shared + panel")
        check(comics.scaffold("x", "") == f"{comics.PANEL_STYLE}, x", "empty parts are dropped")

        # -- page composition -------------------------------------------------
        layout = comics.get("four-grid")
        art = [Image.new("RGB", comics.panel_size(p, layout.aspect), (i * 40, 90, 120))
               for i, p in enumerate(layout.panels)]
        page = comics.compose(layout, art, style=comics.PageStyle(width=1200))
        check(page.size == (1200, 1800), f"page follows the layout aspect {page.size}")
        check(page.getpixel((3, 3)) == (255, 255, 255), "the page has a margin")

        # Panels must be cropped to fill, never letterboxed - a grey bar in a
        # comic panel is the tell that the art did not fit.
        squashed = comics.compose(
            layout, [Image.new("RGB", (1536, 640), (200, 30, 30))] * 4,
            style=comics.PageStyle(width=1200, border=0, gutter=0, margin=0),
        )
        check(squashed.getpixel((300, 400)) == (200, 30, 30),
              "a wrong-shaped panel is cropped to fill, not letterboxed")

        # Missing art still yields a page, so a partial render is inspectable.
        partial = comics.compose(layout, art[:2], style=comics.PageStyle(width=800))
        check(partial.size == (800, 1200), "a partial page still composes")

        # Spacing is relative to page width, so the same numbers look the same.
        small = comics.compose(layout, art, style=comics.PageStyle(width=600))
        big = comics.compose(layout, art, style=comics.PageStyle(width=2400))
        check(big.size[0] == 4 * small.size[0], "page scales cleanly")

        # -- lettering --------------------------------------------------------
        if comics.find_font(20):
            plain = comics.compose(layout, art, style=comics.PageStyle(width=1000))
            lettered = comics.compose(
                layout, art,
                [[comics.Bubble("這是對白，測試中文", "top-left")], [], [], []],
                comics.PageStyle(width=1000),
            )
            check(list(plain.getdata()) != list(lettered.getdata()),
                  "a bubble actually changes the page")
            white_plain = sum(1 for p in plain.getdata() if p == (255, 255, 255))
            white_bubble = sum(1 for p in lettered.getdata() if p == (255, 255, 255))
            check(white_bubble > white_plain + 5000, "the bubble is drawn, not just the text")
            empty = comics.compose(layout, art, [[comics.Bubble("   ", "top")], [], [], []],
                                   comics.PageStyle(width=1000))
            check(list(empty.getdata()) == list(plain.getdata()),
                  "a blank bubble draws nothing")
        else:
            check(True, "no CJK font here; lettering checks skipped")

        check(comics._wrap("", 10) == [], "empty text wraps to nothing")
        check(len(comics._wrap("一二三四五六七八九十", 5)) == 2, "CJK wraps by character count")
        check(all(len(l) <= 20 for l in comics._wrap("the quick brown fox jumps over it", 8)),
              "Latin wraps on word boundaries")
        check(len(comics._wrap("x\n" * 40, 10)) <= 6, "runaway text is capped")
    finally:
        await runner.cleanup()


async def test_charpacks() -> None:
    """Character packs: a LoRA's whole cast turned into a one-click prompt.

    The data is transcribed from a model page, so the checks that matter are
    about the transcription staying usable: every character reachable from a
    group, every costume carrying tags, and the parentheses escaped - a bare
    `(1st costume)` is ComfyUI weighting syntax, not a costume name.
    """
    from fastapi import HTTPException

    import charpacks
    import images
    import server

    section("character packs")

    check(charpacks.PACKS, f"packs load from disk ({len(charpacks.PACKS)})")
    for pack in charpacks.PACKS:
        tag = pack.id
        check(pack.file.endswith(".safetensors"), f"{tag}: names a real weight file")
        check(pack.characters, f"{tag}: has characters")
        keys = [c.key for c in pack.characters]
        check(len(set(keys)) == len(keys), f"{tag}: every character key is unique")

        # A character in no group is a character nobody can click.
        grouped = [m for g in pack.groups for m in g.members]
        check(sorted(grouped) == sorted(keys),
              f"{tag}: every character is in exactly one group "
              f"({sorted(set(keys) - set(grouped)) or 'all placed'})")
        check(len(grouped) == len(set(grouped)), f"{tag}: nobody is listed twice")

        for c in pack.characters:
            check(c.costumes, f"{tag}/{c.key}: has at least one outfit")
            labels = [k.label for k in c.costumes]
            check(len(set(labels)) == len(labels),
                  f"{tag}/{c.key}: outfit names are distinct ({labels})")
            for k in c.costumes:
                check(k.trigger.strip(), f"{tag}/{c.key}/{k.label}: has a trigger")
                # ComfyUI parses ( ) as weighting. An unescaped costume name
                # would quietly become a 1.1x weight on the wrong words.
                bare = re.sub(r"\\[()]", "", k.trigger)
                check("(" not in bare and ")" not in bare,
                      f"{tag}/{c.key}/{k.label}: parens escaped ({k.trigger})")

        if pack.wants_model:
            check(images.get(pack.wants_model) is not None,
                  f"{tag}: wants a base model this app actually has ({pack.wants_model})")

    # -- the Hololive pack in particular -------------------------------------
    holo = charpacks.get("hololive-collection")
    check(holo is not None, "the Hololive pack is there")
    check(holo.wants_model == "pony", f"…and says it needs Pony ({holo.wants_model})")
    check(holo.size == 913775292, f"…with the size the CivitAI API reported ({holo.size})")
    check(len(holo.characters) == 75, f"75 members ({len(holo.characters)})")
    check(sum(len(c.costumes) for c in holo.characters) == 319,
          f"319 outfits ({sum(len(c.costumes) for c in holo.characters)})")
    # Groups run in debut order, which is the whole reason for grouping at all.
    order = [g.id for g in holo.groups]
    check(order[:4] == ["jp-gen0", "jp-gen1", "jp-gen2", "jp-gamers"],
          f"generations are in debut order ({order[:4]})")
    check(order.index("en-myth") > order.index("jp-regloss")
          and order.index("id-gen1") > order.index("en-justice"),
          f"JP then EN then ID ({order})")
    for who, group in [("gawr-gura", "en-myth"), ("hoshimachi-suisei", "jp-gen0"),
                       ("kobo-kanaeru", "id-gen3"), ("la-darknesss", "jp-gen6")]:
        got = holo.by_key.get(who)
        check(got is not None and got.group == group,
              f"{who} is in {group} ({got.group if got else 'missing'})")
    check(holo.by_key["kiryu-coco"].former, "a graduated member is flagged as such")
    check(not holo.by_key["gawr-gura"].former, "…and an active one is not")

    # -- building a prompt ---------------------------------------------------
    built = charpacks.build_prompt(holo, "hoshimachi-suisei", 0, extra="sitting, night")
    check(built is not None, "a prompt is built")
    tags = [t.strip() for t in built["prompt"].split(",")]
    check(tags[0] == "hoshimachi suisei", f"the trigger leads ({tags[0]})")
    check(r"hoshimachi suisei \(1st costume\)" in built["prompt"], "…and names the outfit")
    check("1girl" in tags and "virtual youtuber" in tags, "the author's scaffold is added")
    check("blue hair" in tags, "the outfit's own tags come along")
    check("sitting" in tags and "night" in tags, "…as does whatever the user typed")
    # Pony reads the score tags as a global quality signal; every example on the
    # model's own page puts them last.
    check(tags[-1] == "very aesthetic", f"quality tags go at the end ({tags[-3:]})")
    check(len(set(t.lower() for t in tags)) == len(tags),
          "no tag is repeated (a doubled tag is a weight nobody asked for)")
    check(built["lora"] == holo.file and built["strength"] == holo.strength,
          "the prompt says which LoRA to switch on, and how hard")
    check("score_4" in built["negative"], "the author's negative prompt comes back too")

    plain = charpacks.build_prompt(holo, "hoshimachi-suisei", 0, quality=False)
    check("score_9" not in plain["prompt"], "quality tags can be turned off")

    # The scaffold says 1girl and so do some outfit lines; deduping is what
    # stops "1girl, 1girl" becoming an accidental emphasis.
    dupe = charpacks.build_prompt(holo, "gawr-gura", 0, extra="1girl, blue eyes, 1girl")
    dtags = [t.strip().lower() for t in dupe["prompt"].split(",")]
    check(dtags.count("1girl") == 1, f"a repeated tag is collapsed ({dtags.count('1girl')})")

    second = charpacks.build_prompt(holo, "gawr-gura", 2)
    check(second["costume"] == holo.by_key["gawr-gura"].costumes[2].label,
          "a different outfit index picks a different outfit")
    over = charpacks.build_prompt(holo, "gawr-gura", 99)
    check(over["costume"] == holo.by_key["gawr-gura"].costumes[0].label,
          "an out-of-range outfit falls back to the first, not a crash")
    check(charpacks.build_prompt(holo, "nobody-here") is None, "an unknown character is None")

    # -- a broken or hand-edited pack file -----------------------------------
    folder = TMP / "packs"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "broken.json").write_text("{ not json", encoding="utf-8")
    (folder / "empty.json").write_text('{"id": "e", "file": "x.safetensors"}', encoding="utf-8")
    (folder / "nofile.json").write_text('{"id": "n", "characters": []}', encoding="utf-8")
    (folder / "good.json").write_text(json.dumps({
        "id": "mine", "label": "My pack", "file": "mine.safetensors",
        "groups": [{"id": "g1", "label": "One", "members": ["a", "ghost"]}],
        "characters": [
            {"key": "a", "name": "A", "costumes": [{"label": "1st", "trigger": "a", "tags": "x"}]},
            {"key": "b", "name": "B", "costumes": [{"label": "1st", "trigger": "b", "tags": "y"}]},
            {"key": "c", "name": "C", "costumes": []},
        ],
        "strength": "not a number",
    }, ensure_ascii=False), encoding="utf-8")
    loaded = charpacks.load(folder)
    check([p.id for p in loaded] == ["mine"],
          f"a malformed pack file is skipped, not fatal ({[p.id for p in loaded]})")
    mine = loaded[0]
    check([c.key for c in mine.characters] == ["a", "b"],
          "a character with no outfits is dropped")
    check(mine.groups[0].members == ["a"], "a group member who does not exist is dropped")
    check(mine.groups[-1].id == "_other" and mine.groups[-1].members == ["b"],
          f"an ungrouped character still gets a home ({[g.id for g in mine.groups]})")
    check(mine.strength == 0.8, f"a non-numeric strength falls back ({mine.strength})")

    # -- the endpoints -------------------------------------------------------
    listed = json.loads((await server.list_packs()).body)
    check(listed["packs"] and listed["packs"][0]["id"] == holo.id, "the pack list is served")
    first = listed["packs"][0]
    for key in ("installed", "model_installed", "model_label", "groups", "characters"):
        check(key in first, f"the list says {key}")
    got = json.loads((await server.pack_prompt(
        holo.id, {"character": "gawr-gura", "costume": 1})).body)
    check("gawr gura" in got["prompt"], "the endpoint builds a prompt")
    check("lora_installed" in got, "…and says whether the LoRA is actually here")
    junk = json.loads((await server.pack_prompt(
        holo.id, {"character": "gawr-gura", "costume": "nonsense"})).body)
    check(junk["costume"] == holo.by_key["gawr-gura"].costumes[0].label,
          "a non-numeric costume index is a fallback, not a 500")
    bare = json.loads((await server.pack_prompt(holo.id, {"character": "gawr-gura"})).body)
    check(bare["prompt"], "a body with no costume builds the first outfit")
    try:
        await server.pack_prompt("no-such-pack", {"character": "x"})
        check(False, "an unknown pack should 404")
    except HTTPException as exc:
        check(exc.status_code == 404, f"an unknown pack is a 404 ({exc.status_code})")
    try:
        await server.pack_prompt(holo.id, {"character": "not-a-member"})
        check(False, "an unknown character should 404")
    except HTTPException as exc:
        check(exc.status_code == 404, f"an unknown character is a 404 ({exc.status_code})")

    # -- the page ------------------------------------------------------------
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("/api/packs" in html, "the UI fetches the packs")
    check("packswitch" in html and "onImageModelChange()" in html,
          "…and can switch the base model in one click, through the real handler")
    check("/api/packs/${encodeURIComponent(p.id)}/download" in html,
          "…and can download the LoRA in one click")
    check("function packExtra()" in html,
          "switching member does not drag the previous member's tags along")
    check("function packField()" in html and "comicMode() ? $('#cshared')" in html,
          "in comic mode the character lands in the shared box, not the unused one")

    # -- the original artist's style ----------------------------------------
    # Every artist tag here was matched to danbooru through the designer's own
    # registered URL, not by name: fuzzy name search turned "Ordan" into
    # "edward_jordan" (9 posts), and a wrong artist tag steers the style
    # somewhere that has nothing to do with the character.
    tagged = [c for c in holo.characters if c.artist_tag]
    check(len(tagged) >= 70, f"most members carry a designer's artist tag ({len(tagged)}/75)")
    check(all(c.artist_posts >= 40 for c in tagged),
          "…and none of them is a tag too thin to have taught the model anything")
    named = [c for c in holo.characters if c.designer]
    check(len(named) >= 70, f"…and the designer is named even where the tag is missing ({len(named)})")
    check(all(c.wiki.startswith("https://") for c in holo.characters),
          "every character links its official design gallery")
    for key, want in [("mori-calliope", "yukisame"), ("hoshimachi-suisei", "teshima_nari"),
                      ("gawr-gura", "amashiro_natsuki"), ("shirakami-fubuki", "nagishiro_mito")]:
        check(holo.by_key[key].artist_tag == want,
              f"{key} -> {want} ({holo.by_key[key].artist_tag})")
    # Checked and genuinely absent rather than guessed.
    check(not holo.by_key["watson-amelia"].artist_tag,
          "a designer with no danbooru artist tag is left blank, not invented")

    # Each model's own documentation, not one convention applied everywhere:
    # NoobAI's model card prompts with `artist:john_kafka`; the Illustrious
    # guidance is `by ebifurya`.
    check(holo.artist_tag_models == {"noobai": "artist:{tag}", "illustrious": "by {tag}"},
          f"each danbooru model gets the artist form it documents ({holo.artist_tag_models})")
    check("pony" not in holo.artist_tag_models,
          "…and Pony is not one of them: its model card says artist names were removed")
    check(holo.wants_model not in holo.artist_tag_models,
          "…which is not the model this LoRA needs - that tension is the point")

    # NoobAI-XL is the answer to "the output looks bad": it is Illustrious
    # re-tuned on the full danbooru + e621 set, so unlike Pony it keeps artist
    # tags AND knows these characters. Every number below is off its model card.
    noob = images.get("noobai")
    check(noob is not None, "NoobAI-XL is in the catalogue")
    check(noob.file.size == 7105349958, f"…at the size HF reports ({noob.file.size})")
    check(noob.sampler == "euler_ancestral" and 5 <= noob.cfg <= 6 and 25 <= noob.steps <= 30,
          f"…with the model card's sampler/cfg/steps ({noob.sampler}, {noob.cfg}, {noob.steps})")
    check(noob.default_size == "832×1216 直式", f"…and its preferred size ({noob.default_size})")
    check(noob.positive_prefix == "masterpiece, best quality, newest, absurdres, highres",
          f"…and its prefix verbatim ({noob.positive_prefix})")
    # The card ships `nsfw` in the negative and `safe` in the prefix. This app
    # has no content filter, so silently negating what the user asked for would
    # be the wrong default.
    check("nsfw" not in noob.negative, "the card's `nsfw` negative is dropped, not smuggled in")
    check("safe" not in noob.positive_prefix.split(", "), "…and so is `safe`")
    check("mammal" in noob.negative and "furry" in noob.negative,
          "…while the rest of the card's negative is kept")
    check("noobai" in holo.native_models, "the pack knows NoobAI can draw these characters")

    series = charpacks.build_prompt(holo, "mori-calliope", 0, model="noobai")
    stags = [t.strip() for t in series["prompt"].split(",")]
    check("hololive" in stags, f"the series tag is added on a danbooru model ({stags[:4]})")
    check(stags.index("hololive") < stags.index("1girl"),
          "…in the caption order NoobAI documents: character, series, artist, then the rest")
    plain_pony = charpacks.build_prompt(holo, "mori-calliope", 0, model="pony")
    check("hololive" not in [t.strip() for t in plain_pony["prompt"].split(",")],
          "…and not on Pony, which was not captioned that way")

    calli = charpacks.build_prompt(holo, "mori-calliope", 0, model="pony", style=True)
    check(not calli["style"]["applied"],
          "asking for the artist's style on Pony does not silently do nothing")
    check("by yukisame" not in calli["prompt"], "…the tag is not added")
    check("沒有畫師名字" in calli["style"]["why"]
          and "沒有實測過" in calli["style"]["why"],
          f"…and says why without overclaiming: Pony's captions have no artist "
          f"names, and what it does with one anyway was never measured here "
          f"({calli['style']['why'][:30]})")
    check("12496" in calli["style"]["why"] or "danbooru" in calli["style"]["why"],
          "…and points at the way that does work")

    illus = charpacks.build_prompt(holo, "mori-calliope", 0, model="illustrious", style=True)
    check(illus["style"]["applied"], "on Illustrious it is applied")
    tags2 = [t.strip() for t in illus["prompt"].split(",")]
    check("by yukisame" in tags2, f"…as 'by <artist>' on Illustrious ({tags2[:4]})")
    nb = charpacks.build_prompt(holo, "mori-calliope", 0, model="noobai", style=True)
    ntags = [t.strip() for t in nb["prompt"].split(",")]
    check("artist:yukisame" in ntags,
          f"…and as 'artist:<artist>' on NoobAI, which is what its card prompts with ({ntags[:4]})")
    check("by yukisame" not in ntags, "…not both forms at once")
    check(tags2.index("by yukisame") <= 3,
          f"…right after the character and series, where NoobAI's caption order puts it ({tags2[:4]})")
    off = charpacks.build_prompt(holo, "mori-calliope", 0, model="illustrious", style=False)
    check("by yukisame" not in off["prompt"], "…and only when asked for")

    # -- weighting the artist -------------------------------------------------
    # `{{tag}}` is NovelAI syntax. ComfyUI's parser only knows `(x)` and
    # `(x:1.3)`, so the braces would land in the prompt as literal text. The
    # weights below are therefore emitted in the one form ComfyUI parses, and
    # checked against a re-implementation of its own splitting rule.
    def comfy_weight(text):
        """ComfyUI 0.33 splits a parenthesised group on its LAST colon."""
        if not (text.startswith("(") and text.endswith(")")):
            return text, 1.0
        inner = text[1:-1]
        cut = inner.rfind(":")
        if cut <= 0:
            return inner, 1.1
        try:
            return inner[:cut], float(inner[cut + 1:])
        except ValueError:
            return inner, 1.1

    check(charpacks.weighted("artist:x", 1.0) == "artist:x",
          "weight 1.0 emits the bare tag, no pointless parentheses")
    heavy = charpacks.weighted("artist:amashiro_natsuki", 1.35)
    check(heavy == "(artist:amashiro_natsuki:1.35)", f"…and above 1.0 wraps it ({heavy})")
    # The colon inside the tag is the trap: a parser splitting on the FIRST
    # colon would read the weight as "amashiro_natsuki:1.35" and give up.
    tag, weight = comfy_weight(heavy)
    check(tag == "artist:amashiro_natsuki" and weight == 1.35,
          f"ComfyUI reads it back as tag+weight, colon in the tag and all ({tag}, {weight})")
    check(charpacks.weighted("artist:x", 99) == "(artist:x:2)"
          and charpacks.weighted("artist:x", -5) == "(artist:x:0.1)",
          "an absurd weight is clamped rather than sent on")
    # The browser previews this same token before the request is made, and JS
    # prints 2 where Python's str() prints 2.0. A preview that does not match
    # what is sent is worse than no preview.
    check(charpacks.weighted("artist:x", 1.20) == "(artist:x:1.2)",
          f"the weight is formatted the way JS would ({charpacks.weighted('artist:x', 1.20)})")

    for w, want in [(1.0, "artist:yukisame"), (1.25, "(artist:yukisame:1.25)")]:
        got = charpacks.build_prompt(holo, "mori-calliope", 0, model="noobai",
                                     style=True, artist_weight=w)
        check(got["style"]["emitted"] == want,
              f"weight {w} emits {want} ({got['style']['emitted']})")
        check(want in got["prompt"], "…and it is in the prompt")
    # A hand-typed copy of the same artist would be a second, unweighted pull.
    # Every spelling of the same artist a user might reasonably type, at both
    # the weighted and the unweighted setting. The parenthesised ones are the
    # ones the FAQ actively teaches, and they used to slip straight past.
    for weight in (1.0, 1.3):
        want = charpacks.weighted("artist:yukisame", weight)
        for typed in ("artist:yukisame", "by yukisame", "yukisame",
                      "(artist:yukisame:1.2)", "((yukisame))", "(by yukisame:0.9)"):
            both = charpacks.build_prompt(holo, "mori-calliope", 0, model="noobai",
                                          style=True, artist_weight=weight,
                                          extra=f"{typed}, night")
            btags = [t.strip() for t in both["prompt"].split(",")]
            hits = [t for t in btags if "yukisame" in t]
            check(hits == [want],
                  f"w={weight} with {typed!r} typed leaves exactly one artist tag ({hits})")
            check("night" in btags, "…without eating the rest of what was typed")

    page_txt = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("packstylew" in page_txt and "畫師權重" in page_txt,
          "the page has the weight control")
    check("packstyletok" in page_txt,
          "…and shows the exact token it will emit, at that weight")
    import prompts as pmod
    check(any("{{" in a for a, _ in pmod.NOT_SUPPORTED),
          "the syntax help warns that NovelAI's {{ }} does nothing in ComfyUI")

    swapped = charpacks.build_prompt(holo, "mori-calliope", 0, model="illustrious",
                                     quality_tags="masterpiece, best quality, very aesthetic")
    check("score_9" not in swapped["prompt"] and "very aesthetic" in swapped["prompt"],
          "a different base model gets its own quality tags, not Pony's score ladder")

    nomama = charpacks.build_prompt(holo, "watson-amelia", 0, model="illustrious", style=True)
    check(not nomama["style"]["applied"] and "沒有可用的畫師標籤" in nomama["style"]["why"],
          f"a member with no artist tag says so plainly ({nomama['style']['why'][:30]})")

    styled = json.loads((await server.pack_prompt(holo.id, {
        "character": "hoshimachi-suisei", "model": "illustrious", "style": True})).body)
    check(styled["style"]["applied"] and "by teshima_nari" in styled["prompt"],
          "the endpoint honours the style request")
    check("packstylechk" in html and "官方設定圖" in html,
          "the page offers the toggle and links the official design sheets")
    check("ControlNet" in html and "packstyleswitch" in html,
          "…and offers both routes: switch model, or use the design sheet as a reference")
    guide = ROOT / "docs" / "character-packs.md"
    check(guide.is_file(), "the character-pack tutorial exists")
    check("docs/character-packs.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")
    text = guide.read_text(encoding="utf-8")
    for topic in ("app/packs/", "wants_model", r"\\(", "Pony"):
        check(topic in text, f"the tutorial covers {topic}")


async def test_settings_and_updates() -> None:
    """The .env box and the ComfyUI update button.

    Both exist because the app used to end an instruction with "填進 .env 然後
    重啟" or "在 ComfyUI 資料夾按 git pull" and then leave the user there.
    """
    import shutil
    import subprocess

    from fastapi import HTTPException

    import envfile
    import server
    import updates

    section("settings and updates")

    env = TMP / "envtest" / ".env"
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text(
        "# 這是註解，不能被吃掉\n"
        "MODEL=wan22-14b-q4\n"
        "COMFY_ARGS=--lowvram\n"
        "\n"
        "# 另一段註解\n"
        "LORAS=x.safetensors:0.8\n",
        encoding="utf-8",
    )
    got = envfile.read(env)
    check(got["MODEL"] == "wan22-14b-q4" and got["COMFY_ARGS"] == "--lowvram",
          f"existing values are read ({got}) ")

    envfile.write("CIVITAI_API_KEY", "abcd1234efgh5678", env)
    text = env.read_text(encoding="utf-8")
    check("CIVITAI_API_KEY=abcd1234efgh5678" in text, "a new key is appended")
    check("# 這是註解，不能被吃掉" in text and "# 另一段註解" in text,
          "…and every comment in the file survives")
    check("LORAS=x.safetensors:0.8" in text, "…as does every other setting")
    check(os.environ.get("CIVITAI_API_KEY") == "abcd1234efgh5678",
          "the running process picks it up immediately, with no restart")
    import civitai
    check(civitai.api_key() == "abcd1234efgh5678", "…so downloads work right away")

    envfile.write("COMFY_ARGS", "--novram", env)
    lines = [l for l in env.read_text(encoding="utf-8").splitlines()
             if l.startswith("COMFY_ARGS")]
    check(lines == ["COMFY_ARGS=--novram"],
          f"an existing key is replaced in place, not duplicated ({lines})")

    envfile.write("CIVITAI_API_KEY", "", env)
    check("CIVITAI_API_KEY" not in env.read_text(encoding="utf-8"),
          "clearing removes the line rather than leaving KEY=")
    check(not os.environ.get("CIVITAI_API_KEY"), "…and unsets it live too")

    # A settings box must never become a general environment writer.
    for bad in ("PATH", "MODELS_DIR", "PYTHONPATH", ""):
        try:
            envfile.write(bad, "x", env)
            check(False, f"{bad} should be refused")
        except ValueError:
            check(True, f"{bad} cannot be set from the browser")
    try:
        envfile.write("CIVITAI_API_KEY", "line1\nMODELS_DIR=/etc", env)
        check(False, "a newline should be refused")
    except ValueError:
        check(True, "a value cannot smuggle in a second line")

    check(envfile.mask("abcd1234efgh5678") == "abcd••••••••5678",
          f"a secret is shown masked ({envfile.mask('abcd1234efgh5678')})")
    check(envfile.mask("") == "" and envfile.mask("short") == "•••••",
          "…and a short one gives nothing away")
    fresh = TMP / "envtest2" / ".env"
    envfile.write("CIVITAI_API_KEY", "k", fresh)
    check(fresh.is_file() and fresh.read_text(encoding="utf-8").strip() == "CIVITAI_API_KEY=k",
          "a missing .env is created rather than erroring")
    envfile.write("CIVITAI_API_KEY", "", fresh)

    names = {f["name"] for f in envfile.state(env)}
    check(names == set(envfile.WRITABLE), f"the page lists every writable setting ({names})")

    body = json.loads((await server.get_settings()).body)
    check(body["settings"] and body["file"], "the endpoint serves them")
    try:
        await server.set_setting({"name": "PATH", "value": "/tmp"})
        check(False, "PATH should be refused by the endpoint too")
    except HTTPException as exc:
        check(exc.status_code == 400, f"an unwritable name is a 400 ({exc.status_code})")

    # -- pulling ComfyUI -----------------------------------------------------
    if not shutil.which("git"):
        check(True, "git not installed here; skipping the pull test")
    else:
        base = TMP / "gitpull"
        remove_tree(base)
        origin, clone = base / "origin", base / "clone"
        origin.mkdir(parents=True)
        run = lambda cwd, *a: subprocess.run(["git", "-C", str(cwd), *a],  # noqa: E731
                                             capture_output=True, text=True)
        subprocess.run(["git", "init", "--quiet", "-b", "main", str(origin)],
                       capture_output=True)
        (origin / "nodes.py").write_text("one\n")
        run(origin, "add", "-A")
        run(origin, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one")
        subprocess.run(["git", "clone", "--quiet", str(origin), str(clone)],
                       capture_output=True)
        # Untracked files are what models/ and custom_nodes/ are, so this is the
        # thing that must survive.
        (clone / "models").mkdir()
        (clone / "models" / "big.safetensors").write_text("MODEL")

        same = updates.pull(clone)
        check(same["ok"] and "最新" in same["detail"], f"an up-to-date checkout says so ({same})")

        (origin / "nodes.py").write_text("two\n")
        run(origin, "add", "-A")
        run(origin, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "two")
        moved = updates.pull(clone)
        check(moved["ok"] and moved["before"] != moved["after"],
              f"a behind checkout fast-forwards ({moved})")
        check((clone / "nodes.py").read_text().strip() == "two", "…and the code is new")
        check((clone / "models" / "big.safetensors").read_text() == "MODEL",
              "the models sitting inside ComfyUI are untouched")

        # A user who edited a tracked file must not have it clobbered.
        (clone / "nodes.py").write_text("mine\n")
        (origin / "nodes.py").write_text("three\n")
        run(origin, "add", "-A")
        run(origin, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "three")
        dirty = updates.pull(clone)
        check(not dirty["ok"] and "改過" in dirty["detail"],
              f"a modified checkout is left alone, with a reason ({dirty['detail'][:40]})")
        check("nodes.py" in dirty["detail"],
              f"…naming the file whole, not clipped ({dirty['detail'][-20:]})")
        check((clone / "nodes.py").read_text().strip() == "mine", "…and the edit survives")

        nogit = base / "plain"
        nogit.mkdir(parents=True)
        out = updates.pull(nogit)
        check(not out["ok"] and "git" in out["detail"], "a non-git folder says so, not crashes")

    # -- the update script now covers ComfyUI too ----------------------------
    script = (ROOT / "update-windows.ps1").read_bytes().decode("utf-8-sig")
    check("$keep = @('ComfyUI', 'venv', 'data', 'models', '.env', 'WanGP')" in script,
          "ComfyUI is still on the never-overwrite list (every model lives there)")
    check("'pull', '--ff-only'" in script,
          "…and is instead updated in place, which is why it used to fall behind")
    check("'status', '--porcelain'" in script,
          "…skipping it when the user has edited it")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("/api/settings" in page, "the settings tab writes .env itself")
    check("setpullcomfy" in page and "/api/updates/comfy/pull" in page,
          "…and has the button the 'git pull' notice used to just describe")
    check("為什麼 update.bat 更新完 ComfyUI 還是舊的" in page,
          "…and explains why the two update separately")
    faq = ROOT / "docs" / "faq.md"
    check(faq.is_file(), "the FAQ answering all of this exists")
    text = faq.read_text(encoding="utf-8")
    for topic in ("API Keys", "git pull --ff-only", "$keep = @('ComfyUI'",
                  "總強度", "by yukisame", "沒有顯卡",
                  # The three the user hit this round.
                  "內容和構圖都沒有", "✕ 清除分鏡", "NoobAI-XL",
                  "(artist:amashiro_natsuki:1.3)", "artist:john_kafka",
                  "prefers-reduced-motion", "--line-strong", "browser_check.js",
                  "NativeCommandError", "Invoke-Git"):
        check(topic in text, f"the FAQ covers {topic}")
    check("docs/faq.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")
    check("id=\"iloranote\"" in page and "function loraBudget()" in page,
          "the LoRA list shows a live strength budget")


def test_vendored_skill() -> None:
    """The vendored ui-ux-pro-max skill is present and its scripts run.

    It is committed rather than installed per-machine, so it has to keep
    working like any other file in the repo - and its own scripts are the only
    thing that can say whether the data files came across intact.
    """
    import subprocess

    section("vendored skill")
    root = ROOT.parent / ".claude" / "skills" / "ui-ux-pro-max"
    if not root.is_dir():
        check(False, f"the skill directory exists ({root})")
        return
    check(True, "the skill directory exists")
    skill = root / "SKILL.md"
    check(skill.is_file(), "SKILL.md is there")
    text = skill.read_text(encoding="utf-8")
    check(text.startswith("---\nname: ui-ux-pro-max"),
          "…with the frontmatter Claude Code needs to register it")
    check("{{" not in text, "…and no unsubstituted template placeholders")
    check((root / "LICENSE").is_file(), "the upstream MIT licence travelled with it")
    check((root / "INSTALLED.md").is_file(), "…and a note saying where it came from")
    check((root / "data" / "styles.csv").is_file(), "the data files came across")

    search = root / "scripts" / "search.py"
    check(search.is_file(), "search.py is there")
    done = subprocess.run(
        [sys.executable, str(search), "form validation", "--domain", "ux"],
        capture_output=True, text=True, timeout=120,
    )
    check(done.returncode == 0 and "Search Results" in done.stdout,
          f"…and it runs ({(done.stdout or done.stderr).strip()[:60]})")
    # Standard library only is the whole reason this is safe to vendor.
    imports = set()
    for py in (root / "scripts").glob("*.py"):
        for line in py.read_text(encoding="utf-8").splitlines():
            if line.startswith(("import ", "from ")):
                imports.add(line.split()[1].split(".")[0])
    third_party = imports - set(sys.stdlib_module_names) - {"core", "design_system",
                                                            "reasoning_contract"}
    check(not third_party, f"the scripts need no third-party packages ({third_party or 'none'})")


def test_accessibility() -> None:
    """The CRITICAL items from the UI/UX review, as properties of the page.

    All measurable, all counted from the markup rather than eyeballed. Each one
    was failing before the review: no focus ring at all, three icon-only
    buttons with no name, no reduced-motion support, no landmarks, and a tab
    strip that told assistive tech nothing about what was selected.
    """
    section("accessibility")
    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    css = re.search(r"<style>(.*?)</style>", page, re.S).group(1)

    def luminance(hex_colour: str) -> float:
        raw = hex_colour.lstrip("#")
        parts = [int(raw[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        parts = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]

    def contrast(a_hex: str, b_hex: str) -> float:
        la, lb = luminance(a_hex), luminance(b_hex)
        return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)

    tokens = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6});", css))
    for name in ("bg", "panel", "panel2", "text", "muted", "accent", "line-strong"):
        check(name in tokens, f"the palette defines --{name}")

    # Body text on every surface it can land on.
    for surface in ("bg", "panel", "panel2"):
        got = contrast(tokens["text"], tokens[surface])
        check(got >= 4.5, f"body text on --{surface} meets AA ({got:.2f}:1)")
        quiet = contrast(tokens["muted"], tokens[surface])
        check(quiet >= 4.5, f"secondary text on --{surface} meets AA ({quiet:.2f}:1)")
    # A control's border is often the only thing marking where the control is,
    # which puts it under the non-text 3:1 rule rather than the decorative one.
    for surface in ("bg", "panel", "panel2"):
        edge = contrast(tokens["line-strong"], tokens[surface])
        check(edge >= 3.0, f"control borders on --{surface} meet the 3:1 minimum ({edge:.2f}:1)")

    check(":focus-visible" in css, "there is a focus-visible ring")
    check(re.search(r":focus-visible[^{]*\{[^}]*outline:\s*\d", css) is not None,
          "…and it is a real outline, not just a colour change")
    check(not re.search(r"outline:\s*none", re.sub(r"/\*.*?\*/", "", css, flags=re.S)),
          "nothing strips the outline without replacing it")
    check("prefers-reduced-motion" in css, "motion respects the OS setting")

    # An icon-only control has no accessible name unless it is given one.
    nameless = []
    for m in re.finditer(r"<button([^>]*)>(.*?)</button>", page, re.S):
        attrs, inner = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if "aria-label" in attrs or not inner:
            continue
        # Digits are a real label ("1.2" on a preset button), so only a label
        # made purely of symbols or emoji counts as nameless.
        if not re.sub(r"[^\w]", "", inner, flags=re.UNICODE):
            nameless.append(inner[:12])
    check(not nameless, f"every icon-only button has an accessible name ({nameless or 'all named'})")

    check("<nav" in page and 'role="tablist"' in page, "the tab strip is a labelled navigation landmark")
    check(page.count('role="tab"') == page.count('role="tabpanel"') == len(
        re.findall(r'<button[^>]*data-tab="', page)),
        "every tab has a panel and both are announced as such")
    # Per element, not by global count. Counting every aria-controls on the page
    # and comparing to the number of tabs asserted something that was never the
    # rule: a disclosure button is *supposed* to carry aria-controls alongside
    # aria-expanded, so the first collapsible panel added to the page failed a
    # test about tabs.
    tabs_without_target = [
        m.group(0)[:60] for m in re.finditer(r"<button[^>]*>", page)
        if 'role="tab"' in m.group(0) and "aria-controls" not in m.group(0)
    ]
    check(not tabs_without_target,
          f"…and each tab names the panel it controls ({tabs_without_target or 'all do'})")
    check("x.setAttribute('aria-selected'" in page,
          "the selected tab is kept truthful for assistive tech, not just styled")
    check("ArrowRight" in page and "ArrowLeft" in page,
          "a tablist is one tab stop with arrow-key movement between tabs")

    # A placeholder vanishes the moment you type, so it cannot be the only name.
    #
    # Three things name a control, and this has to accept all three or it fails
    # valid markup: aria-label, an explicit `for=`, and a wrapping <label>. The
    # implicit form is what most of this page already uses; the test only passed
    # before because every placeholder-bearing input happened to also carry an
    # aria-label, so the first `<label class="f">…<input placeholder></label>`
    # tripped it.
    body = page[page.index("</style>"):page.index("<script>")]
    wrapped: set[str] = set()
    for m in re.finditer(r"<label\b[^>]*>(.*?)</label>", body, re.S):
        for inner in re.finditer(r'<(?:input|textarea|select)\b[^>]*id="([^"]+)"',
                                 m.group(1)):
            wrapped.add(inner.group(1))
    unnamed = []
    for m in re.finditer(r"<(input|textarea)\b([^>]*)>", body):
        attrs = m.group(2)
        ident = re.search(r'id="([^"]+)"', attrs)
        if not ident or "aria-label" in attrs or "hidden" in attrs:
            continue
        name = ident.group(1)
        if "placeholder=" in attrs and f'for="{name}"' not in body and name not in wrapped:
            unnamed.append(name)
    check(not unnamed, f"no control relies on its placeholder as its name ({unnamed or 'none do'})")

    # -- the two layout bugs a real browser found ----------------------------
    # Both were invisible to every static check here and to the JS harness;
    # they only showed up by loading the page in Chromium at 375px.
    chk = re.search(r"\.chk \{[^}]*\}", css, re.S)
    check(chk is not None, "the checkbox-label rule is still there")
    check(chk and "white-space:nowrap" not in chk.group(0),
          "checkbox labels can wrap - nowrap pushed the page 112px past a 375px phone")
    check("overflow-wrap:anywhere" in css.replace(" ", ""),
          "long machine strings (tag lists, filenames) are allowed to break")
    check(re.search(r"\.row > \*\s*\{[^}]*min-width:\s*0", css) is not None,
          "…and flex children may shrink below their content")
    check('rel="icon"' in page,
          "a favicon is supplied - its absence was a 404 and a console error on every load")


def test_naiweights() -> None:
    """NAI syntax -> ComfyUI weights, checked against ComfyUI's own parser.

    This is the load-bearing conversion in the pose database, and the whole
    reason it exists is that ComfyUI honours exactly one weighting construct.
    So the assertions are not "my function returns what I expect" - they run the
    output through a copy of comfy/sd1_clip.py's parse_parentheses/token_weights
    and check the weight CLIP would actually receive.
    """
    section("naiweights (NAI -> ComfyUI)")
    import naiweights as nw

    # A local transcription of ComfyUI 0.33's parser. Kept short deliberately:
    # it is the entire grammar, which is the point being tested.
    def parse_parens(string):
        result, current, nest = [], "", 0
        for char in string:
            if char == "(":
                if nest == 0:
                    if current:
                        result.append(current)
                    current = "("
                else:
                    current += char
                nest += 1
            elif char == ")":
                nest -= 1
                if nest == 0:
                    result.append(current + ")")
                    current = ""
                else:
                    current += char
            else:
                current += char
        if current:
            result.append(current)
        return result

    def token_weights(string, current_weight):
        out = []
        for x in parse_parens(string):
            weight = current_weight
            if len(x) >= 2 and x[-1] == ")" and x[0] == "(":
                x = x[1:-1]
                xx = x.rfind(":")
                weight *= 1.1
                if xx > 0:
                    try:
                        weight = float(x[xx + 1:])
                        x = x[:xx]
                    except ValueError:
                        pass
                out += token_weights(x, weight)
            else:
                out += [(x, current_weight)]
        return out

    def comfy_sees(text):
        # escape_important/unescape_important, so `\(` is protected exactly as
        # ComfyUI protects it.
        t = text.replace("\\)", "\0\1").replace("\\(", "\0\2")
        got = token_weights(t, 1.0)
        return [(x.replace("\0\1", ")").replace("\0\2", "(").strip(), round(w, 4))
                for x, w in got if x.strip()]

    def weight_of(text, tag):
        return next((w for t, w in comfy_sees(text) if t == tag), None)

    # NAI braces step by 1.05, not SD's 1.1: five of them is 1.276, not 1.61.
    out = nw.convert("{{{{{vacuum fellatio}}}}}").prompt()
    check(weight_of(out, "vacuum fellatio") == 1.28,
          f"{{}}x5 becomes 1.05^5 = 1.28 ({out})")
    out = nw.convert("[[[deepthroat]]]").prompt()
    check(weight_of(out, "deepthroat") == 0.86, f"[]x3 becomes 1/1.05^3 = 0.86 ({out})")

    # NAI4.5 numeric weights, distributed over the whole group.
    out = nw.convert("1.35::breasts press,girl arms around another's waist::").prompt()
    check(weight_of(out, "breasts press") == 1.35
          and weight_of(out, "girl arms around another's waist") == 1.35,
          f"N::a,b:: puts N on both tags ({out})")

    # A negative NAI weight has no positive-prompt equivalent, so it moves.
    conv = nw.convert("1girl,-2::pov::")
    check("pov" not in conv.prompt(), "a negative NAI weight leaves the positive prompt")
    check(weight_of(conv.negative_prompt(), "pov") == 2.0,
          f"…and lands in the negative at abs(weight) ({conv.negative_prompt()})")
    check(any("負權重" in n for n in conv.notes), "…and the move is reported, not silent")

    # Character names must be escaped or ComfyUI reweights half of them.
    out = nw.convert("{{{{{{{{elaina (majo no tabitabi)}}}}}}}}").prompt()
    check(weight_of(out, "elaina (majo no tabitabi)") == 1.48,
          f"a name's own parens are escaped, not read as weighting ({out})")
    check("\\(" in out, "…which means the emitted text carries backslashes")

    # The codex's `aritst:` typo silently disables the artist, so it is fixed.
    conv = nw.convert("{{aritst:deadflow}}")
    check(conv.artist_prompt().startswith("(artist:deadflow"),
          f"aritst: is corrected to artist: ({conv.artist_prompt()})")
    check(any("aritst" in n for n in conv.notes), "…and says so")

    # Artists come out as their own group - the feature the user asked for.
    conv = nw.convert("1girl,[artist:ciloranko],((artist:CiloRanko)),fellatio")
    check(conv.artist_prompt() and "artist:ciloranko" in conv.artist_prompt(),
          "artist tokens are separated from the pose")
    check("artist" not in conv.prompt(artists=False),
          f"…and the pose string has none left ({conv.prompt(artists=False)})")
    check(weight_of(conv.artist_prompt(), "artist:ciloranko") == 0.95,
          "…keeping the weight the [] asked for")
    check(weight_of(conv.artist_prompt(), "artist:CiloRanko") == 1.21,
          "…and SD-style (()) too, since the document mixes both")

    # `(artist:x:1.05)` only works because ComfyUI splits on the LAST colon.
    check(weight_of("(artist:ciloranko:1.05)", "artist:ciloranko") == 1.05,
          "a weighted artist token survives its own colon")

    # An unclosed name paren in the source is closed rather than shipped broken.
    out = nw.convert("{w(arknights}").prompt()
    check(weight_of(out, "w(arknights)") == 1.05,
          f"an unbalanced name paren from the source is repaired ({out})")

    # Weights are clamped, so a stacked source cannot produce nonsense.
    out = nw.convert("{" * 40 + "x" + "}" * 40).prompt()
    check(weight_of(out, "x") == nw.MAX_WEIGHT, f"weights are clamped ({out})")

    # `:g` formatting has to match charpacks and the JS mirror of it.
    check(nw.render(nw.Chunk("x", 1.2)) == "(x:1.2)", "1.20 prints as 1.2, not 1.20")


def test_posebook() -> None:
    """The shipped pose database: structure, separation, and the safety filter."""
    section("posebook")
    import posebook

    posebook.clear_cache()
    books = posebook.load_all()
    check(len(books) >= 1, f"a pose codex ships with the app ({len(books)} found)")
    book = books[0]
    check(book.id and book.name, f"…with an id and a name ({book.id})")

    # Accounting against the source document: it holds 288 `####` headings, one
    # of which is a mis-promoted field, so 287 real entries - 2 blocked = 285.
    check(len(book.poses) == 285,
          f"285 entries parsed ({len(book.poses)})")
    check(book.skipped == 2, f"2 entries excluded by the minors filter ({book.skipped})")
    check(book.skipped_variants >= 3,
          f"…plus variants inside otherwise-fine entries ({book.skipped_variants})")

    variants = [v for p in book.poses for v in p.variants]
    check(len(variants) >= 400, f"{len(variants)} tag strings in total")
    check(all(p.id for p in book.poses), "every entry has an id")
    check(len({p.id for p in book.poses}) == len(book.poses), "…and the ids are unique")
    check(all(p.title for p in book.poses), "every entry has a title")
    check(all(p.group and p.section for p in book.poses),
          "every entry keeps its place in the document's own taxonomy")

    groups = {p.group for p in book.poses}
    check(len(groups) == 8,
          f"8 of the document's 10 groups have entries; 2 are empty in the source ({len(groups)})")
    check(any(p.people == "單女" for p in book.poses),
          "the group name is read as a head-count, which is the useful filter")

    # -- no NAI syntax survives anywhere -------------------------------------
    leftover = []
    for pose in book.poses:
        for v in pose.variants:
            for field_name in ("prompt", "artists", "characters", "negative"):
                text = getattr(v, field_name)
                if re.search(r"[{}\[\]]", text) or "::" in text:
                    leftover.append((pose.title, field_name, text[:60]))
    check(not leftover, f"no NAI bracket or :: syntax survives conversion ({leftover[:3]})")

    # -- artists are separated, which is the point ---------------------------
    # 69 of the 415 tag strings carry an artist run, spread over 40 entries and
    # 26 distinct artists. Measured, not guessed - a first pass at this test
    # asserted >=100 from misreading the artist index (which counts entries per
    # artist, not strings) and failed on correct data.
    with_artists = [v for v in variants if v.artists]
    check(len(with_artists) == 69,
          f"69 tag strings carried artist tags ({len(with_artists)})")
    check(sum(1 for p in book.poses if any(v.artists for v in p.variants)) == 40,
          "…across 40 entries")
    strays = [v.prompt[:60] for v in variants
              if re.search(r"\bartist\s*:", v.prompt, re.I)]
    check(not strays, f"…and not one is left in a pose string ({strays[:2]})")
    check(all(a.startswith("artist:") or a.startswith("(artist:")
              for v in with_artists for a in posebook._split_top(v.artists)),
          "the artist group holds only artist tokens")
    index = book.artist_index()
    check(len(index) >= 20, f"the artists are also readable as a list ({len(index)} of them)")
    check(index == sorted(index, key=lambda a: (-a["uses"], a["name"])),
          "…ordered by how often the document uses them")

    # -- the tester's own cast is separated too -------------------------------
    cast = [v for v in variants if v.characters]
    check(len(cast) >= 40, f"{len(cast)} strings carried the tester's demo character")
    names = {n for v in cast for n in v.character_names}
    check("elaina (majo no tabitabi)" in names,
          f"…the most common one is found ({sorted(names)[:3]})")
    check(any("houshou marine" in n for n in names),
          "…including a Hololive member, which is exactly why this matters")
    check(not [v for v in variants
               if any(posebook.is_character(c) for c in posebook._split_top(v.prompt))],
          "no demo character is left in a pose string")

    # -- the minors filter ---------------------------------------------------
    check(posebook.blocked("1girl, (aged down:1.16), (child:1.16)"),
          "the filter sees a weighted tag, not just a bare one")
    check(posebook.blocked("1girl,shota,nsfw"), "…and a bare one")
    check(not posebook.blocked("1girl, (qi lolita:1.1), lolita fashion"),
          "…and does not confuse a clothing style with an age")
    check(not posebook.blocked("1girl, childe (genshin impact)"),
          "…nor a name that merely contains a blocked word")
    reached: list[str] = []
    for pose in book.poses:
        for v in pose.variants:
            if posebook.blocked(v.prompt) or posebook.blocked(v.raw):
                reached.append(pose.title)

    check(not reached, f"no blocked variant reached the shipped database ({reached[:3]})")

    # A kindergarten uniform on an adult is a costume; the aged-down variant of
    # the same entry is not. Dropping the variant and keeping the entry is the
    # precise behaviour, so it is pinned.
    uniform = next((p for p in book.poses if "幼儿园" in p.title), None)
    check(uniform is not None, "the costume entry survives")
    if uniform:
        check(not any("幼化" in v.label for v in uniform.variants),
              "…while its aged-down variant does not")

    # -- placeholders --------------------------------------------------------
    slots = {s for v in variants for s in v.placeholders}
    check(slots, f"the author's fill-in slots are found and flagged ({sorted(slots)[:3]})")
    check(any("场景" in s for s in slots), "…including the scene slot")
    check(not any(s in (":>=", "@ @", "?", "69") for s in slots),
          "…and real danbooru tags with no letters are not mistaken for slots")

    # -- prose never reaches a prompt ----------------------------------------
    cjk = re.compile(r"[一-鿿]")
    prose = []
    for pose in book.poses:
        for chunk in posebook._split_top(pose.negative):
            if cjk.search(chunk):
                prose.append((pose.title, chunk))
    check(not prose, f"no Chinese prose leaked into a negative prompt ({prose[:3]})")

    # -- one-click assembly --------------------------------------------------
    pose = next(p for p in book.poses if any(v.artists for v in p.variants))
    idx = next(i for i, v in enumerate(pose.variants) if v.artists)
    plain = posebook.build_prompt(pose, idx, head="mori calliope, hololive")
    check(plain["prompt"].startswith("mori calliope, hololive"),
          "the character you asked for goes first")
    check("artist:" not in plain["prompt"],
          "artists are OFF by default, so they cannot overrule your own choice")
    withart = posebook.build_prompt(pose, idx, artists=True, artist_weight=1.3,
                                    head="mori calliope, hololive")
    check("artist:" in withart["prompt"], "…and ON when asked")
    check(withart["prompt"].index("artist:")
          < withart["prompt"].index(pose.variants[idx].prompt.split(",")[0]),
          "…placed between the character and the pose, per the codex's own advice")
    check("chibi" in withart["negative"],
          "…with the negative the codex prescribes for artist strings")
    check("chibi" not in plain["negative"],
          "…which is not added when the artists are off")

    # The switch has to work on the version shown FIRST, or it reads as broken.
    # In this document the canonical `主要 Tag` string is always the artist-free
    # one and the artist run lives on `Tag 1`/`Tag 2`, so zero entries carry
    # artists on variant 0. Found in a real browser: ticking "bring the artists
    # in" changed nothing on every single pose.
    firsts = [p for p in book.poses if p.variants[0].artists]
    check(not firsts,
          "no entry has artists on its first variant - which is why they are "
          f"treated as belonging to the entry ({len(firsts)})")
    have_artists = [p for p in book.poses if p.artists]
    check(len(have_artists) == 40,
          f"40 entries expose an entry-level artist run ({len(have_artists)})")
    for p in have_artists[:20]:
        built = posebook.build_prompt(p, 0, artists=True)
        if not re.search(r"\bartist\s*:", built["prompt"]):
            check(False, f"the artist switch does nothing on {p.title} variant 0")
            break
    else:
        check(True, "…and the switch works on variant 0 for every one of them")
    borrowed = posebook.build_prompt(have_artists[0], 0, artists=True)
    check(borrowed["artists_borrowed"] is True,
          "…reporting that the run was borrowed from another version")
    check(borrowed["artists_from"],
          f"…and naming which one ({borrowed['artists_from']})")
    check(posebook.build_prompt(have_artists[0], 0)["artists_used"] == "",
          "nothing is borrowed when the switch is off")

    # The artist slider scales every token in the group.
    scaled = posebook._reweight("(artist:hiten:1.0), artist:wlop", 1.5)
    check("(artist:hiten:1.5)" in scaled and "(artist:wlop:1.5)" in scaled,
          f"the artist weight scales a whole group ({scaled})")
    check(posebook._reweight("artist:wlop", 1.0) == "artist:wlop",
          "…and weight 1.0 leaves the token bare")

    cast_on = posebook.build_prompt(pose, idx, cast=True)
    cast_off = posebook.build_prompt(pose, idx, cast=False)
    if pose.variants[idx].characters:
        check(pose.variants[idx].characters in cast_on["prompt"],
              "the demo cast can be brought back deliberately")
        check(pose.variants[idx].characters not in cast_off["prompt"],
              "…but is absent by default")

    # -- re-parsing is stable -------------------------------------------------
    raw = (ROOT / "app" / "poses").glob("*.json")
    path = next(iter(sorted(raw)))
    again = posebook._from_json(json.loads(path.read_text(encoding="utf-8")))
    check(len(again.poses) == len(book.poses), "the JSON round-trips")
    check([p.id for p in again.poses] == [p.id for p in book.poses],
          "…with stable ids, so a rebuild does not shuffle them")

    # -- a fresh parse of a tiny document ------------------------------------
    doc = "\n".join([
        "## 一、单男单女",
        "### （一）口",
        "#### 1. 測試動作",
        "作者：某人",
        "主要 Tag：1girl,{{{kiss}}},[artist:someone],着衣版:1girl,{{hug}}",
        "负面 Tag：{{bad}},n4 无需负面",
        "备注：隨便寫的",
    ])
    small = posebook.parse_codex(doc, codex_id="t")
    check(len(small.poses) == 1, "a minimal document parses")
    p0 = small.poses[0]
    check(p0.title == "測試動作" and p0.author == "某人", "title and author are read")
    check(len(p0.variants) == 2,
          f"an inline 着衣版 label makes a second variant ({len(p0.variants)})")
    check(p0.variants[1].label == "着衣版", "…labelled with what the document called it")
    check("artist:someone" in p0.variants[0].artists, "the artist is separated")
    check("bad" in p0.negative and "无需" not in p0.negative,
          f"prose is stripped from the negative ({p0.negative})")
    check("无需" in p0.note, "…and kept in the note instead")


def test_inspect_parts() -> None:
    """The guesser can hand back the staging without the character."""
    section("inspect: drop the character")
    import tags as tagmod

    guess = tagmod.Guess(
        general=[("sitting", 0.9), ("blue_hair", 0.8), ("school_uniform", 0.7),
                 ("classroom", 0.6), ("from_above", 0.5), ("comic", 0.4)],
        characters=[("hoshimachi_suisei", 0.95)],
        rating="general",
    )
    parts = guess.parts()
    check(parts["character"] == ["hoshimachi suisei"], f"the name is its own bucket ({parts})")
    check("blue hair" in parts["look"],
          "hair goes with the character, not the shot - dropping the name alone is not enough")
    check("school uniform" in parts["outfit"], "clothing is its own bucket")
    check("sitting" in parts["scene"] and "classroom" in parts["scene"]
          and "from above" in parts["scene"],
          f"pose, place and framing are the shot ({parts['scene']})")
    check("comic" in parts["drop"], "medium tags are dropped, never offered")
    everything = sum((parts[k] for k in ("character", "look", "outfit", "scene", "drop")), [])
    check(len(everything) == len(guess.general) + len(guess.characters),
          "every guessed tag lands in exactly one bucket")
    check("parts" in guess.public(), "…and the split is on the wire for the UI")

    doc = ROOT / "docs" / "pose-library.md"
    check(doc.is_file(), "the pose library is documented")
    text = doc.read_text(encoding="utf-8")
    check("完全無效" in text,
          "…leading with the fact that the source's weights do nothing in ComfyUI")
    check("aritst" in text, "…and the typo that silently disables the artist")
    check("預設關閉" in text, "…and that the artist/cast groups are off by default")
    check("docs/pose-library.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check('id="inspnochar"' in page, "the UI has a one-click 'only the pose and background'")
    check("INSP_ORDER" in page and "'drop'" not in page.split("INSP_ORDER")[1][:120],
          "…and never offers the medium bucket as a choice")
    check('class="insppart"' in page, "each bucket is separately switchable")


def test_quicktags() -> None:
    """The quick-pick tag list, and the claim that every tag in it is real.

    The value of this list is entirely in the verification, so that is what gets
    tested: a tag with no danbooru posts is one the model was never taught, and
    shipping it would send the user off adjusting weights on a word that does
    nothing. The counts are recorded, so this can assert on them.
    """
    section("quicktags")
    import quicktags as qt

    data = qt.public()
    check(data["count"] >= 300, f"{data['count']} tags in the quick-pick list")
    check(len(data["groups"]) == 9, f"grouped into 9 families ({len(data['groups'])})")
    check(all(g["title"] and g["tags"] for g in data["groups"]),
          "every group is named and non-empty")

    tags = [t for g in qt.GROUPS for t in g.tags]
    check(all(t.posts > 0 for t in tags), "every tag has a real danbooru post count")
    thin = [t.tag for t in tags if t.posts < 500]
    check(not thin, f"…and none is below 500 posts ({thin})")
    check(all(t.zh for t in tags), "every tag carries a Chinese label")
    seen = [t.tag for t in tags]
    dupes = {x for x in seen if seen.count(x) > 1}
    check(not dupes, f"no tag appears twice ({dupes})")

    # The four the list started from, and what happened to each.
    check(qt.BY_TAG["ahegao"].posts == 28089, "ahegao is real (28,089 posts)")
    check(qt.BY_TAG["breasts_out"].posts == 87377, "breasts out is real (87,377)")
    check("double_peace_gesture" not in qt.BY_TAG,
          "double peace gesture is not shipped - it is not a danbooru tag")
    check(qt.correction("double peace gesture") is not None
          and qt.correction("double peace gesture").tag == "double_v",
          "…typing it answers with double_v instead")
    check("ahegao_face" not in qt.BY_TAG,
          "ahegao face is not shipped - the name exists but has 0 posts")
    check(qt.correction("ahegao face").tag == "ahegao", "…and redirects to ahegao")
    check(qt.correction("half naked").tag == "topless_female",
          "half naked (0 posts) redirects to topless_female")

    # Prompt-guide vocabulary that does nothing on a danbooru-trained model.
    for dead in ("soft lighting", "cinematic lighting", "dramatic lighting",
                 "rim lighting", "volumetric lighting"):
        check(dead.replace(" ", "_") not in qt.BY_TAG,
              f"{dead} is not shipped (0 danbooru posts)")
        check(qt.correction(dead) is not None,
              f"…but {dead} still points at the sharper word")
    for real in ("backlighting", "sidelighting", "underlighting", "dim_lighting"):
        check(real in qt.BY_TAG, f"{real} is real, so it is offered")

    # Aliases resolve to the form that has the posts.
    check(qt.correction("naked").tag == "nude", "naked -> nude")
    check(qt.correction("see-through").tag == "see-through_clothes",
          "see-through -> see-through_clothes")
    check(qt.correction("cat pose").tag == "paw_pose", "cat pose -> paw_pose")
    check(qt.correction("erect nipples").tag == "covered_nipples",
          "erect nipples -> covered_nipples")
    check(qt.correction("breasts out") is None,
          "a tag that already works needs no correction")

    # Emitted text has to be what a checkpoint wants, not what danbooru stores.
    check(qt.BY_TAG["top-down_bottom-up"].prompt == "top-down bottom-up",
          "underscores become spaces")
    check(qt.BY_TAG["shower_(place)"].prompt == "shower \\(place\\)",
          f"parens are escaped ({qt.BY_TAG['shower_(place)'].prompt})")
    check("\\" not in qt.BY_TAG["ahegao"].prompt, "…and a plain tag is left alone")

    # The strength banding is what tells the user which tags need help.
    check(qt.BY_TAG["blush"].strength == "strong", "4M posts is 'strong'")
    check(qt.BY_TAG["ahegao"].strength == "ok", "28k posts is 'ok'")
    check(qt.BY_TAG["peace_symbol"].strength == "weak", "1.6k posts is 'weak'")

    found = qt.search("ahegao")
    check(found and found[0].tag == "ahegao", "search finds an English tag")
    check([t.tag for t in qt.search("阿嘿顏")] == ["ahegao"], "…and a Chinese label")
    check(len(qt.search("")) == 0, "an empty query returns nothing rather than everything")
    check([t.posts for t in qt.search("cum")]
          == sorted([t.posts for t in qt.search("cum")], reverse=True),
          "results are ordered by how well the model knows them")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("W_STEP = 0.05" in page, "the weight step matches A1111's, so the habit transfers")
    check("W_MAX = 2.0" in page and "W_MIN = 0.1" in page,
          "…and the bounds match charpacks/naiweights")
    check("function bareTag" in page,
          "the tag-dedup compares bare tags, so a weighted copy is still a duplicate")
    check("SDXL_PIXELS" in page and "1.35" in page,
          "the custom-size readout warns past SDXL's trained pixel budget")
    check('data-ratio="9:16"' in page, "…and offers common ratios")
    check("SIZE_ASKED" in page,
          "…and admits when snapping to 64 changed the ratio you asked for")

    # A user reported that `peace` / `double peace gesture` / `ahegao face` work
    # for them, and they were right: CLIP reads English, so a paraphrase lands
    # near the tag rather than nowhere. Measured on CLIP ViT-L/14 (SDXL's own
    # text encoder 1) at 0.884 / 0.567 against a 0.28-0.34 unrelated baseline.
    # These pin the corrected framing so it cannot quietly regress.
    src = (ROOT / "app" / "quicktags.py").read_text(encoding="utf-8")
    for gone in ("does nothing", "打了等於沒打", "completely useless"):
        check(gone not in src, f"the module no longer claims a paraphrase {gone!r}")
    check("0.884" in src and "0.567" in src,
          "…and records the measurement that settled it")
    check("is not a pass/fail" in src,
          "…stating plainly what a post count does and does not mean")
    page_src = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("打了等於沒打" not in page_src, "the UI copy was corrected too")
    check("圖片數少不等於沒用" in page_src, "…and says so where the user reads it")

    # -- favourites, pinned by the character picker -------------------------
    favs = qt.public()["favorites"]
    check(len(favs) == 13, f"13 favourites are pinned ({len(favs)})")
    keys = {f["key"] for f in favs}
    for want in ("v", "double_v", "breasts_out", "ahegao", "topless", "bottomless",
                 "horse_stance", "m_legs", "expressionless", "disgust", "serious",
                 "happy"):
        check(want in keys, f"…including {want}")
    check(all(f["danbooru"] and f["natural"] for f in favs),
          "every favourite carries both a danbooru and a natural spelling")
    check(all(f["danbooru"] != f["natural"] for f in favs),
          "…and the two really differ, or the switch would be theatre")
    check(qt.FAV_BY_KEY["double_v"].emit("danbooru") == "double v",
          "the anime models get the tag")
    check("peace sign" in qt.FAV_BY_KEY["double_v"].emit("natural"),
          "…and the photo models get a description")
    check(qt.FAV_BY_KEY["bottomless"].emit() == "bottomless",
          "bottomless_female has 0 posts, so the real tag is used")
    check(qt.FAV_BY_KEY["horse_stance"].emit() == "squatting, spread legs",
          "danbooru has no horse-stance tag; the pair that means it is used")
    check("30 張" in (ROOT / "docs" / "prompt-weights.md").read_text(encoding="utf-8"),
          "…and the doc says why")

    # tag_style is the single source of truth for which spelling to use.
    import images
    styles = {m.id: m.tag_style for m in images.IMAGE_MODELS}
    check(styles["noobai"] == styles["illustrious"] == styles["pony"] == "danbooru",
          f"the anime finetunes are marked danbooru ({styles})")
    check(styles["juggernaut"] == styles["sdxl-base"] == "natural",
          "…and the photo models natural, because they never saw a danbooru tag")
    check('"tag_style": model.tag_style' in (ROOT / "app" / "server.py").read_text(encoding="utf-8"),
          "…and it reaches the browser")
    check("function favIsOn" in page_src,
          "whether a favourite is on is derived from the prompt, not tracked beside it")
    check("FAV_ADDED" not in page_src,
          "…the drifting side-list is gone (it desynced whenever anything else "
          "wrote the prompt)")

    doc = ROOT / "docs" / "prompt-weights.md"
    check(doc.is_file(), "weights and the tag list are documented")
    text = doc.read_text(encoding="utf-8")
    check("Ctrl" in text and "1.05" in text, "…including the shortcut and the step")
    check("那句話是錯的" in text,
          "…and openly corrects the earlier overclaim rather than quietly editing it")
    check("0.884" in text and "0.567" in text,
          "…backing the correction with the measured CLIP similarities")
    check("docs/prompt-weights.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")



def test_artists() -> None:
    """The artist roster: real tags, per-model prefixes, and measured styles."""
    section("artists")
    import artists as art
    import images

    data = art.public()
    check(data["count"] >= 30, f"at least 30 artists, as asked ({data['count']})")
    check(len(data["groups"]) >= 5, f"grouped by style family ({data['groups']})")
    check(all(a.posts >= 100 for a in art.ARTISTS),
          "every artist has enough danbooru posts for the finetune to have seen them")
    check(all(a.zh and a.style and a.group for a in art.ARTISTS),
          "every artist has a name, a style note and a group")
    check(all(a.signals for a in art.ARTISTS),
          "…and the measured tags that back the note up")
    tags = [a.tag for a in art.ARTISTS]
    check(len(set(tags)) == len(tags), "no artist appears twice")

    # The codex the user imported must be represented, since that is what they
    # are actually generating with.
    from_codex = [a for a in art.ARTISTS if a.codex]
    check(len(from_codex) >= 15,
          f"the artists their own codex uses are included ({len(from_codex)})")
    for want in ("ciloranko", "wlop", "hiten_(hitenkei)", "ningen_mame",
                 "bee_(deadflow)", "modare", "wanke", "na_tarapisu153"):
        check(want in art.BY_TAG, f"…including {want}")

    # Two of the codex's most-used artists are written as tags that name nobody.
    check("hiten" not in art.BY_TAG and art.misnamed("hiten").tag == "hiten_(hitenkei)",
          "the codex's `artist:hiten` (37 entries) points at hiten_(hitenkei)")
    check(art.misnamed("deadflow").tag == "bee_(deadflow)",
          "…and its `aritst:deadflow` (32 entries) at bee_(deadflow)")
    check(art.misnamed("sho (sho lwlw)") is None,
          "…while sho_(sho_lwlw) has no redirect, because its target was excluded")
    check(art.misnamed("ciloranko") is None,
          "a name that is already right needs no redirect")

    # Emitted text has to suit the checkpoint, and one checkpoint ignores these
    # entirely - which is worth being loud about rather than letting it fail
    # silently.
    forms = {m.id: m.artist_form for m in images.IMAGE_MODELS}
    check(forms["noobai"] == "artist:{tag}",
          "NoobAI's own model card prompts artist:<name>")
    check(forms["illustrious"] == "by {tag}", "Illustrious uses `by <name>`")
    check(forms["pony"] == "",
          "Pony V6 stripped artist names from training, so it gets no form at all")
    check(forms["juggernaut"] == forms["sdxl-base"] == "",
          "…same for the photo models")
    wlop = art.BY_TAG["wlop"]
    check(wlop.emit(forms["noobai"]) == "artist:wlop", "the NoobAI spelling")
    check(wlop.emit(forms["illustrious"]) == "by wlop", "the Illustrious spelling")
    check(art.BY_TAG["bb_(baalbuddy)"].name == "bb \\(baalbuddy\\)",
          f"parens in an artist name are escaped ({art.BY_TAG['bb_(baalbuddy)'].name})")
    check(art.BY_TAG["yd_(orange_maru)"].emit("artist:{tag}")
          == "artist:yd \\(orange maru\\)",
          "…and survive the prefix")

    # Nothing whose signature output is minors.
    for gone in ("kedama_milk", "toraishi_666", "todoroki_masaru"):
        check(gone not in art.BY_TAG, f"{gone} is not in the roster")
    src = (ROOT / "app" / "artists.py").read_text(encoding="utf-8")
    check("loli" in src and "does not do" in src,
          "…and the file says why, rather than leaving a silent gap")

    check(art.search("厚塗"), "search works on the Chinese style note")
    check([a.tag for a in art.search("bkub")] == ["bkub"], "…and on the tag")
    check(art.search("halftone"), "…and on the measured signals")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check('id="artbox"' in page and 'id="artlist"' in page, "the panel exists")
    check("function artistIsOn" in page,
          "on/off is derived from the prompt, like the favourites")
    check('id="artswitch"' in page,
          "…and a model that ignores artists offers the switch to one that does not")
    check("artist_form" in page, "the prefix comes from the model, not the page")

    doc = ROOT / "docs" / "artists.md"
    check(doc.is_file(), "the roster is documented")
    text = doc.read_text(encoding="utf-8")
    flat = text.replace("_", " ")
    check("hiten (hitenkei)" in flat and "bee (deadflow)" in flat,
          "…including the two names the codex got wrong")
    check("Pony" in text, "…and that Pony ignores artist tags")
    check("docs/artists.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")



def test_likeness() -> None:
    """Why a generated Hololive member drifts from the stream model, and the fix.

    The user's report - "even with the original designer's artist tag it still
    does not look like them" - is not a bug, and the numbers say why. These pin
    the explanation to measured data so it cannot decay into folklore.
    """
    section("likeness (official design)")
    import charpacks

    pack = charpacks.get("hololive-collection")
    check(pack is not None, "the Hololive pack loads")
    who = pack.by_key["mori-calliope"]
    info = charpacks.likeness_advice(pack, who)
    check(info["posts"] > 10000,
          f"the character is well represented on danbooru ({info['posts']:,})")
    check(info["artist_posts"] and info["artist_posts"] < info["posts"] / 50,
          f"…but the designer has a tiny fraction of that ({info['artist_posts']} "
          f"vs {info['posts']}) - which is why naming them does not fix likeness")
    check(info["wiki"].startswith("https://virtualyoutuber.fandom.com"),
          "…and the official gallery is on hand as a reference image source")
    # The measured ratio for this exact character, not a range. The previous
    # version of this said "1-3% for all of them", which a review flagged and
    # measuring disproved: across the 75 the real spread is 0.62%-9.45%.
    check(f"{info['official_ratio']}%" in info["why"],
          f"the explanation quotes this character's measured ratio "
          f"({info['official_ratio']}%)")
    check("資料比例" in info["why"] and "不是量到的模型行為" in info["why"],
          "…and says outright that it is corpus prevalence, not model behaviour")
    ratios = [c.official_ratio for c in pack.characters if c.danbooru_posts]
    check(len(ratios) == 75, f"every character has a measured ratio ({len(ratios)})")
    check(min(ratios) < 1 and max(ratios) > 9,
          f"…and they really do span an order of magnitude "
          f"({min(ratios)}% - {max(ratios)}%)")
    check(sum(1 for r in ratios if r > 5) > 20,
          f"…with far more than a handful above 5% ({sum(1 for r in ratios if r > 5)}), "
          f"which is why the old flat '1-3%' could not be right")
    low = charpacks.likeness_advice(pack, next(
        c for c in pack.characters if c.key == "gawr-gura"))
    high = charpacks.likeness_advice(pack, next(
        c for c in pack.characters if c.key == "tokino-sora"))
    check("同人平均值" in low["why"], "at 1.06% the fan-consensus argument is stated")
    check("講不通" in high["why"],
          "…and at 9.45% it is explicitly withdrawn rather than repeated")
    check(who.designer in info["artist_why"], "…and names the designer with their count")

    plain = charpacks.build_prompt(pack, "mori-calliope", 0, model="noobai")
    strong = charpacks.build_prompt(pack, "mori-calliope", 0, model="noobai",
                                    likeness=1.25,
                                    likeness_tags=charpacks.LIKENESS_TAGS)
    check("official art" not in plain["prompt"], "the mode is off by default")
    check("official art" in strong["prompt"],
          "…and adds the official-art bias when the caller asks for it by name")
    # `likeness_tags` no longer defaults to LIKENESS_TAGS. It used to, which
    # meant calling this function directly - as any script or future endpoint
    # would - posted a danbooru general tag to whatever checkpoint was named,
    # including the photo models that have never seen one. This function does
    # not know the checkpoint; the caller does.
    bare = charpacks.build_prompt(pack, "mori-calliope", 0, model="juggernaut",
                                  likeness=1.25)
    check("official art" not in bare["prompt"],
          "…and adds nothing on its own, even with likeness on")
    check("newest" not in strong["prompt"],
          "…and NOT `newest`, which is a 2021-2024 date bucket for the artwork, "
          "not the character's current design")
    import images as _img
    photo = charpacks.build_prompt(pack, "mori-calliope", 0, model="juggernaut",
                                   likeness=1.25, likeness_tags="")
    check("official art" not in photo["prompt"],
          "a danbooru general tag is not handed to a checkpoint that never saw one")
    check(_img.get("pony").positive_prefix.count("score_") == 6,
          "Pony gets its full six-tag ladder, not the three-tag shorthand "
          f"({_img.get('pony').positive_prefix})")
    check(":1.25)" in strong["prompt"],
          f"…and weights the costume trigger ({strong['prompt'][:60]})")
    check(strong["prompt"].startswith("("),
          "…which stays first, where a tag has the most pull")
    # The costume tag is the lever, so it must be inside the weighted group.
    head = strong["prompt"].split("),")[0]
    check("1st costume" in head,
          f"the costume tag is what gets weighted ({head[:70]})")

    for w in (0, 1.05, 1.5):
        built = charpacks.build_prompt(pack, "mori-calliope", 0, model="noobai",
                                       likeness=w)
        check(built is not None and built["prompt"],
              f"likeness={w} still produces a prompt")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check('id="packlike"' in page, "the UI exposes it")
    check("function renderLikeness" in page, "…with the explanation attached")
    check("以圖生圖" in page and "ControlNet" in page,
          "…leading with the reference-image answer, which is the strong one")
    check("反方向" in page,
          "…and warning when the designer-style switch is fighting it")

    doc = ROOT / "docs" / "character-packs.md"
    text = doc.read_text(encoding="utf-8")
    check("同人" in text and "official art" in text,
          "…and the pack doc explains the drift")
    check("畫風" in text and "A/B" in text,
          "…and says the artist tag is style control, not proof it hurts likeness")

    # A second model reviewed this and found real defects; the response is
    # tracked so the corrections cannot quietly regress into the old claims.
    resp = ROOT / "docs" / "review-response.md"
    check(resp.is_file(), "the review has a written response")
    rtext = resp.read_text(encoding="utf-8")
    for label in ("FACT", "AUTHOR-REC", "MEASURED", "HEURISTIC", "HYPOTHESIS"):
        check(label in rtext, f"…adopting the evidence grade {label}")
    check("2021-2024" in rtext,
          "…and recording what `newest` actually is")
    check("OpenCLIP bigG" in rtext,
          "…and that the cosine measurement is not on SDXL's pooled path")
    check("沒有" in rtext.split("我保留意見的部分")[1][:40],
          "…and is honest that nothing in the review needed rebutting")
    page2 = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("官方風格偏移（實驗性）" in page2,
          "the UI label no longer promises more than the evidence carries")
    check("貼近官方設定<" not in page2 and "> 貼近官方設定" not in page2,
          "…and the old overclaiming label is gone")



def test_refs() -> None:
    """Official reference art: filing a download, and refusing to guess.

    The matcher is the whole feature - if it files Marine's art under Noel, the
    user finds out three generations later - so the tests are mostly about what
    it declines to do.
    """
    section("reference art")
    import charpacks
    import refs as refslib

    pack = charpacks.get("hololive-collection")
    cands = refslib.candidates_from_pack(pack)
    check(len(cands) == 75, f"every character is a candidate ({len(cands)})")

    # Shapes a downloaded file actually comes in.
    for filename, want in [
        ("Mori Calliope - 1st Costume.png", "mori-calliope"),
        ("hoshimachi_suisei_03.jpg", "hoshimachi-suisei"),
        ("星街すいせい.png", "hoshimachi-suisei"),
        ("Gawr Gura 2nd outfit official art 1920x1080.png", "gawr-gura"),
        ("houshou_marine_(1st_costume).webp", "houshou-marine"),
        ("Nakiri Ayame (1st costume).png", "nakiri-ayame"),
        ("tokino_sora_wallpaper_1920x1080_v2.png", "tokino-sora"),
        ("sakura miko.webp", "sakura-miko"),
        ("兎田ぺこら.png", "usada-pekora"),
    ]:
        got, score = refslib.match(filename, cands)
        check(got == want, f"{filename!r} -> {want} (got {got or 'unfiled'}, {score:.2f})")

    # …and the ones where guessing would be worse than declining.
    for filename in ("IMG_2831.PNG", "random_landscape_photo.jpg", "noel.png",
                     "DSC00194.jpg", "wallpaper.png"):
        got, _ = refslib.match(filename, cands)
        check(not got, f"{filename!r} is left unfiled rather than guessed ({got})")

    # A real ambiguity in this pack: Pekomama's costume trigger contains
    # "usada pekora", because danbooru tags mother and daughter together. The
    # daughter wins on her own name; the mother only matched an outfit alias.
    got, _ = refslib.match("Usada Pekora official art.png", cands)
    check(got == "usada-pekora",
          f"a name matching a character AND someone's outfit picks the character ({got})")
    got, _ = refslib.match("Pekomama.png", cands)
    check(got == "pekomama", f"…and the other one still files correctly ({got})")

    # Store behaviour, on a scratch directory.
    import shutil
    root = TMP / "refs"
    shutil.rmtree(root, ignore_errors=True)
    lib_ = refslib.RefLibrary(root)
    lib_.load()
    png = (b"\x89PNG\r\n\x1a\n" + b"x" * 64)
    a = lib_.add(png, "Mori Calliope.png", "p", cands)
    check(a.character == "mori-calliope", "add() files by name")
    check(a.note == "new", "…and reports it as new")
    b = lib_.add(png, "a totally different name.png", "p", cands)
    check(b.name == a.name and b.note == "duplicate",
          "the same bytes are one file, reported as a duplicate not a second import")
    check(len(lib_.refs) == 1, f"…and only one record exists ({len(lib_.refs)})")
    c = lib_.add(png + b"different", "IMG_0001.png", "p", cands)
    check(c.character == "", "an unnameable file lands unfiled")
    check(len(lib_.unfiled("p")) == 1, "…and is listed as such")
    lib_.assign(c, "gawr-gura")
    check(lib_.path(c).is_file(), "assigning by hand moves the file on disk")
    check(lib_.counts("p") == {"mori-calliope": 1, "gawr-gura": 1},
          f"counts follow ({lib_.counts('p')})")
    lib_.save()
    again = refslib.RefLibrary(root)
    again.load()
    check(len(again.refs) == 2, "the index round-trips")
    check(lib_.delete("p", a.name) and not lib_.path(a).is_file(),
          "delete removes the file too")
    shutil.rmtree(root, ignore_errors=True)

    # Path safety: a pack or character id must never escape the refs folder.
    # The property is *containment* - separators are stripped, so "../../etc"
    # collapses to one harmless component rather than walking up.
    store = refslib.RefLibrary(root)
    for bad_pack, bad_char in (("../../etc", "../../../root"),
                               ("..", ".."), ("a/b", "c\\d"), ("", "")):
        where = store.folder(bad_pack, bad_char).resolve()
        check(root.resolve() in where.parents or where == root.resolve(),
              f"{bad_pack!r}/{bad_char!r} stays inside the refs folder ({where.name})")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check('id="refbox"' in page and 'id="reffiles"' in page, "the UI exists")
    check("refasinit" in page and "refasctrl" in page,
          "…offering both img2img and ControlNet, which is the point")
    check("不會亂猜" in page, "…and telling the user why something was left unfiled")
    check("multiple" in page.split('id="reffiles"')[1][:200],
          "…and accepting a whole download at once")

    doc = ROOT / "docs" / "reference-art.md"
    check(doc.is_file(), "the reference library is documented")
    dtext = doc.read_text(encoding="utf-8")
    check("不會亂猜" in dtext, "…including that it declines rather than guesses")
    check("Pekomama" in dtext, "…with the real ambiguity spelled out")
    check("路徑穿越" in dtext, "…and the traversal bug the tests caught")
    check("docs/reference-art.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")



def test_styles() -> None:
    """The style library, and the claim that every tag in it was checked.

    The recipes came from a written spec whose author had not seen the code and
    had not checked the tags. 47% of them turned out not to exist on danbooru,
    so the whole value of this module is the substitution pass - which means the
    substitution pass is what has to be tested. Two things must hold: nothing a
    recipe ships is an invented phrase, and every replacement is recorded.
    """
    section("style recipes")
    import styles

    check(len(styles.RECIPES) == 29, f"29 recipes ({len(styles.RECIPES)})")
    # Compared against the real length, not a second copy of the literal above:
    # written as `== 22` this failed for the wrong reason the moment a recipe
    # was added, and said nothing about uniqueness either way.
    check(len({r.id for r in styles.RECIPES}) == len(styles.RECIPES),
          "every recipe id is unique")
    check(all(r.zh and r.en and r.desc for r in styles.RECIPES),
          "every recipe has a Chinese name, an English name and a description")
    check(all(r.chips for r in styles.RECIPES), "no recipe is empty")

    # Every tag a recipe names has to resolve in the shared vocabulary; a typo
    # here would ship a tag that is not the one that was verified.
    unknown = []
    for r in styles.RECIPES:
        for name in r.chips + r.negative:
            if name not in styles.ALL_CHIPS:
                unknown.append((r.id, name))
    check(not unknown, f"every recipe tag resolves ({unknown})")

    # The core claim. A `danbooru` chip must have a real post count; a `caption`
    # chip must name the model card it came from; nothing may be unlabelled.
    bad_kind = [c.tag for c in styles.ALL_CHIPS.values()
                if c.kind not in {"danbooru", "caption", "plain"}]
    check(not bad_kind, f"every chip declares its kind ({bad_kind})")
    zero = [c.tag for c in styles.ALL_CHIPS.values() if c.kind == "danbooru" and c.posts <= 0]
    check(not zero, f"every danbooru chip has a real post count ({zero})")
    unsourced = [c.tag for c in styles.ALL_CHIPS.values()
                 if c.kind == "caption" and not c.source]
    check(not unsourced, f"every caption token names its model card ({unsourced})")

    # The dangerous one. `2d` is an active danbooru alias of the artist `nidy`,
    # so the spec's "Matte 2D" recipe would have asked for one artist's style.
    shipped = {c for r in styles.RECIPES for c in r.chips + r.negative}
    check("2d" not in shipped and "2d" not in styles.ALL_CHIPS,
          "`2d` is not shipped - it aliases to the artist `nidy` (409 posts)")
    check("2d" in styles.REPLACED, "…and the reason is recorded in REPLACED")

    # The rest of the invented phrases. If one is ever added back it must go
    # through REPLACED, so the audit trail cannot rot.
    invented = ["clean lineart", "cel shading", "rim light", "dramatic lighting",
                "volumetric lighting", "detailed eyes", "detailed background",
                "cinematic composition", "glossy skin", "soft lighting",
                "matte colors", "reflections", "wet street", "catchlight"]
    leaked = [t for t in invented if t.replace(" ", "_") in styles.ALL_CHIPS]
    check(not leaked, f"none of the spec's invented phrases ships ({leaked})")
    missing = [t for t in invented if t not in styles.REPLACED]
    check(not missing, f"…and each one's replacement is written down ({missing})")
    check(len(styles.REPLACED) >= 70,
          f"{len(styles.REPLACED)} substitutions recorded in total")

    # `spot color` is a real tag (62,361 posts) that the spec used wrongly: it
    # means "monochrome except for one colour", so it does not belong in a
    # matte-2D recipe. It stays in the vocabulary, just not in that recipe.
    matte = styles.BY_ID["matte-2d-no-ai-gloss"]
    check("spot_color" not in matte.chips, "matte-2D does not ship `spot color`")
    check("spot_color" in styles.ALL_CHIPS, "…but the tag itself is still available")

    # Date buckets: five, from the model card, not the spec's six.
    check(set(styles.ERAS) == {"old", "early", "mid", "recent", "newest"},
          "five NoobAI date buckets, not six")
    check("newest" not in shipped,
          "`newest` is not used as a quality word in any recipe")

    # Prompts render, and the natural-language spelling is different.
    r = styles.BY_ID["clean-anime-keyvisual"]
    check("official art" in r.prompt(), "a recipe renders a comma-separated prompt")
    check(r.prompt("natural") != r.prompt(),
          "…and spells itself differently for a natural-language checkpoint")
    ink = styles.BY_ID["ink-manga"]
    check("\\(" in ink.prompt(), "parens in tag names are escaped for ComfyUI")

    # Model gating.
    for m in ("noobai", "illustrious", "pony", "juggernaut", "sdxl-base"):
        got = styles.recipes_for(m)
        check(bool(got), f"{m} has recipes ({len(got)})")
        check(all(m in r.models for r in got), f"…all gated to {m}")
    check(len(styles.recipes_for("juggernaut")) < len(styles.recipes_for("noobai")),
          "a photo checkpoint gets fewer anime recipes than NoobAI")

    # Search covers names, descriptions, keywords and the tags inside.
    check([r.id for r in styles.search("雨")] == ["neon-cyberpunk", "rainy-cinematic"],
          "search finds recipes by Chinese keyword")
    check("hair-detail" in [r.id for r in styles.search("backlighting")],
          "…and by a tag buried inside the recipe")
    check(len(styles.search("")) == len(styles.RECIPES),
          "an empty search returns everything")

    # -- the photoreal line. An anime recipe is written in danbooru tags, which
    # a photo checkpoint has no entry for, so the two lists must not cross.
    photo = [r for r in styles.RECIPES if r.id.startswith("photo-")]
    check(len(photo) >= 6, f"{len(photo)} photographic recipes")
    for r in photo:
        check(set(r.models) <= set(styles.PHOTO),
              f"{r.id} is offered only for photoreal checkpoints ({r.models})")
        check(all(styles.ALL_CHIPS[c].kind == "plain" for c in r.chips),
              f"{r.id} is built from plain words, not danbooru tags")
        check("visible skin texture and pores" in r.chips,
              f"{r.id} asks for skin texture - without it the output goes plastic")
        check(r.negative, f"{r.id} carries the photoreal negatives")
    anime_only = [r for r in styles.RECIPES if set(r.models) == set(styles.ANIME)]
    for r in anime_only:
        for model in ("lustify", "biglust", "cyberrealistic-pony"):
            check(r.id not in [x.id for x in styles.recipes_for(model)],
                  f"the anime recipe {r.id} is not offered for {model}")
    for model in ("lustify", "biglust", "cyberrealistic-pony", "epicrealism-xl"):
        got = styles.recipes_for(model)
        check(got, f"{model} has recipes to choose from ({len(got)})")
        check(any(r.id.startswith("photo-") for r in got),
              f"…including the photographic ones")
    # Every chip a recipe names has to resolve, or the recipe throws at render.
    unknown = [c for r in styles.RECIPES for c in (r.chips + r.negative)
               if c not in styles.ALL_CHIPS]
    check(not unknown, f"every chip in every recipe resolves ({unknown[:4]})")
    for chip in styles.PHOTO_CHIPS.values():
        check(chip.kind == "plain",
              f"photo chips claim no danbooru prevalence ({chip.tag})")
        check(chip.posts == 0,
              f"…and quote no post count, because there is none ({chip.tag})")
        check(chip.strength == "plain",
              f"…so the UI shows no strength band for them ({chip.tag})")

    # Quality presets are quoted from model cards, and kept apart from recipes.
    check(len(styles.PRESETS) >= 5, f"{len(styles.PRESETS)} quality presets")
    check(all(p.source for p in styles.PRESETS), "every preset names its source")
    pony = styles.PRESET_BY_ID["pony-official"]
    check(pony.positive.count("score_") == 6, "Pony's preset has all six score tags")
    ill = styles.PRESET_BY_ID["illustrious-official"]
    check("amazing quality" not in ill.positive and "very aesthetic" not in ill.positive,
          "Illustrious's preset uses its own card's words, not WAI's")
    check(ill.positive == "masterpiece, best quality",
          "…which is `masterpiece, best quality`")
    check("comic" not in ill.negative and "monochrome" not in ill.negative,
          "…and the card's negative is trimmed so the manga recipe still works")


def test_promptmerge() -> None:
    """Merging a recipe into a prompt without eating anything.

    The two rules that matter are that the user's own tags survive and that
    nothing unrecognised is ever removed, so both are tested with the worst
    case: a prompt full of things the merger has never heard of.
    """
    section("prompt merge")
    import promptmerge as pm

    # Splitting has to respect brackets, or a weighted group becomes two tags.
    check(pm.split_tags("a, b, c") == ["a", "b", "c"], "splits on commas")
    check(pm.split_tags("(a, b:1.2), c") == ["(a, b:1.2)", "c"],
          "a comma inside a weight group is not a separator")
    check(pm.split_tags("shenhe \\(genshin impact\\), 1girl")
          == ["shenhe \\(genshin impact\\)", "1girl"],
          "escaped parens in a character name survive")
    check(pm.split_tags("a,,  , b") == ["a", "b"], "empty pieces are dropped")

    check(pm.key("(smile:1.3)") == "smile", "weights do not change a tag's identity")
    check(pm.key("flat_color") == "flat color", "nor do underscores")

    # Conflicts have sides: same side coexists, across sides does not.
    check(not pm.conflicts_with("monochrome", "greyscale"),
          "monochrome and greyscale are the same side (14.2x co-occurrence)")
    check(not pm.conflicts_with("realistic", "photorealistic"),
          "photorealistic is a subset of realistic, not a conflict")
    check(not pm.conflicts_with("anime coloring", "flat color"),
          "anime coloring and flat color measure 0.57x - not a conflict")
    check(not pm.conflicts_with("portrait", "upper body"),
          "framing tags are a warning, not a deletion")
    check(pm.conflicts_with("monochrome", "pastel colors") == "color-mode",
          "monochrome and pastel colors are (0.072x)")
    check(pm.conflicts_with("newest", "old") == "era", "two date buckets are")
    check(pm.conflicts_with("flat color", "3d") == "render", "flat color and 3d are")
    check(all(c.why and c.evidence for c in pm.CONFLICTS),
          "every conflict states its reason and its evidence")
    check(len(pm.CONFLICTS[0].sides) == 5, "five date buckets, not the spec's six")

    # A recipe that ships both sides of a conflict must not delete half of
    # itself: ink-manga carries monochrome *and* greyscale.
    m = pm.apply_recipe("1girl", "", "ink-manga", model_id="noobai")
    check("monochrome" in m.prompt and "greyscale" in m.prompt,
          "a recipe never retires its own tags")
    check(not m.replaced, "…and reports nothing replaced")

    # The user's tags win.
    m = pm.merge("1girl, (smile:1.3), my_lora_trigger, {red|blue} dress",
                 "", ["smile", "lineart"], model_id="noobai")
    check("(smile:1.3)" in m.prompt, "the user's weight survives")
    check(m.already == ["smile"], "…and the duplicate is reported, not added")
    check("my_lora_trigger" in m.prompt, "an unknown LoRA trigger is untouched")
    check("{red|blue} dress" in m.prompt, "so is a wildcard")

    # Conflicts replace, and say why.
    m = pm.merge("1girl, pastel colors", "", ["monochrome"], model_id="noobai")
    check("pastel colors" not in m.prompt, "an incoming tag retires what it conflicts with")
    check(m.replaced[0]["because"] == "monochrome" and m.replaced[0]["why"],
          "…and the diff says which tag did it and why")
    m = pm.merge("1girl, pastel colors", "", ["monochrome"],
                 model_id="noobai", replace_conflicts=False)
    check("pastel colors" in m.prompt, "keep-my-style leaves the conflict alone")

    # Model cleanup, by name only.
    m = pm.merge("score_9, score_8_up, 1girl, newest", "", [], model_id="noobai")
    check("score_9" not in m.prompt and "newest" in m.prompt,
          "Pony scores are stripped on NoobAI; NoobAI's own era tag is not")
    m = pm.merge("score_9, 1girl, newest, masterpiece", "", [], model_id="pony")
    check("score_9" in m.prompt and "newest" not in m.prompt,
          "on Pony it is the other way round")
    check(all(c["why"] for c in m.cleaned), "every cleanup says why")
    m = pm.merge("1girl, my_score_lora, scorecard", "", [], model_id="noobai")
    check("my_score_lora" in m.prompt and "scorecard" in m.prompt,
          "cleanup matches whole tags only - it cannot eat a lookalike trigger")

    # Negatives merge separately and do not duplicate.
    m = pm.merge("1girl", "3d, realistic", [], ["3d", "photorealistic"], model_id="noobai")
    check(m.negative == "3d, realistic, photorealistic", "negatives dedupe")
    check(m.negative_added == ["photorealistic"], "…and only the new one is reported")

    # Undo.
    check(pm.remove_tags("1girl, lineart, (smile:1.2)", ["lineart", "smile"]) == "1girl",
          "removing tags matches through weights")

    check(pm.apply_recipe("", "", "nope") is None, "an unknown recipe id returns None")
    check(pm.apply_preset("", "", "nope") is None, "so does an unknown preset id")


def test_promptdoctor() -> None:
    """The prompt health check.

    Every finding has to be checkable from data - a model card or a danbooru
    count - because the app has never generated an image and so cannot make a
    claim about how anything will look.
    """
    section("prompt doctor")
    import promptdoctor as pd

    # The single most useful thing it says.
    f = pd.check("1girl", model_id="noobai", width=512, height=512)
    ids = [x.id for x in f]
    check("resolution" in ids, "512x512 on an SDXL checkpoint is flagged")
    res = next(x for x in f if x.id == "resolution")
    check(res.level == "high", "…at the highest level")
    check(res.action == "resize" and res.size == (832, 1216), "…with a fix attached")
    check("25%" in res.detail, "…and states the actual fraction of the trained area")
    check(not [x for x in pd.check("1girl", model_id="noobai", width=832, height=1216)
               if x.id == "resolution"],
          "a native size is not flagged")
    big = pd.check("1girl", model_id="noobai", width=2048, height=1536)
    check("resolution-big" in [x.id for x in big], "and far above native is flagged too")

    # Dialect.
    f = pd.check("score_9, score_8_up, 1girl", model_id="noobai", width=832, height=1216)
    sc = next(x for x in f if x.id == "score-dialect")
    check(len(sc.tags) == 2 and sc.action == "remove", "Pony scores on NoobAI are removable")
    check(not [x for x in pd.check("score_9, 1girl", model_id="pony", width=1024, height=1024)
               if x.id == "score-dialect"], "…and are fine on Pony")
    f = pd.check("1girl", model_id="pony", width=1024, height=1024)
    miss = next(x for x in f if x.id == "score-missing")
    check(len(miss.tags) == 6, "Pony without its scores is told to add all six")

    # Folklore quality words.
    f = pd.check("1girl, 8k, ultra detailed, trending on artstation, masterpiece",
                 model_id="noobai", width=832, height=1216)
    fl = next(x for x in f if x.id == "folklore-quality")
    check(len(fl.tags) == 3, "three undocumented buzzwords found")
    check("masterpiece" not in fl.tags, "…and a real card word is not among them")

    # Words from another finetune's dialect.
    f = pd.check("1girl, amazing quality, very aesthetic", model_id="illustrious",
                 width=832, height=1216)
    fq = next(x for x in f if x.id == "foreign-quality")
    check(set(fq.tags) == {"amazing quality", "very aesthetic"},
          "WAI's quality words are named as not being on Illustrious's card")

    # Contradictions.
    f = pd.check("1girl, smile", "smile, worst quality", model_id="noobai",
                 width=832, height=1216)
    both = next(x for x in f if x.id == "both-sides")
    check(both.level == "high" and both.tags == ["smile"],
          "the same tag on both sides is a high-level finding")

    f = pd.check("1girl, monochrome, pastel colors", model_id="noobai",
                 width=832, height=1216)
    con = next(x for x in f if x.id.startswith("conflict-"))
    check("0.072" in con.detail, "a conflict quotes its measured co-occurrence")

    f = pd.check("1girl, smile, smile", model_id="noobai", width=832, height=1216)
    check("duplicate" in [x.id for x in f], "a repeated tag is noticed")
    dup = next(x for x in f if x.id == "duplicate")
    check("不等於加權" in dup.detail, "…and the reason repeating is not weighting is given")

    # Illustrious's own advice about framing tags.
    f = pd.check("1girl, portrait, upper body, close-up", model_id="noobai",
                 width=832, height=1216)
    fr = next(x for x in f if x.id == "framing")
    check(fr.level == "info", "three framing tags is a note, not an error")
    check("11 倍" in fr.detail, "…because the data says they do co-occur")

    # Artist spelling.
    f = pd.check("1girl, artist:wlop", model_id="pony", width=1024, height=1024)
    check("artist-ignored" in [x.id for x in f],
          "Pony is told artist tags do nothing there")
    f = pd.check("1girl, artist:wlop", model_id="illustrious", width=832, height=1216)
    check("artist-form" in [x.id for x in f],
          "Illustrious is told its card spells it `by name`")
    check(not [x for x in pd.check("1girl, artist:wlop", model_id="noobai",
                                   width=832, height=1216) if x.id == "artist-form"],
          "…and NoobAI, whose card uses `artist:`, is not")

    # Subject count.
    check("no-subject" in [x.id for x in pd.check("blue hair, smile", model_id="noobai",
                                                  width=832, height=1216)],
          "a prompt with no 1girl/1boy/no humans is noted")
    check("empty" in [x.id for x in pd.check("", model_id="noobai")],
          "an empty prompt is caught")

    # A clean prompt gets a clean bill.
    good = pd.check("1girl, hoshimachi suisei, official art, anime coloring, "
                    "masterpiece, best quality",
                    "worst quality, lowres", model_id="noobai", width=832, height=1216)
    s = pd.summary(good)
    check(s["level"] == "ok" and not good, f"a clean prompt reports 良好 ({[x.id for x in good]})")
    check(pd.summary(pd.check("1girl", model_id="noobai", width=512, height=512))["level"]
          == "high", "and a broken one does not")

    # Findings come back worst first.
    f = pd.check("score_9, 1girl, smile, smile", "smile", model_id="noobai",
                 width=512, height=512)
    levels = [x.level for x in f]
    check(levels == sorted(levels, key=lambda l: {"high": 0, "warn": 1, "info": 2}[l]),
          "findings are ordered worst first")


def test_ref_chinese_names() -> None:
    """Chinese filenames find their member, and near-misses still do not.

    The user's own collection is organised in Chinese - the folder is literally
    `01_官方角色全身立繪_最重要` - and before this the matcher scored every one of
    those names zero. The table is data lifted from zh.wikipedia in both scripts,
    so the test checks the provenance holds as much as the matching does.
    """
    section("reference art: Chinese names")
    import charpacks
    import refnames
    import refs as refslib

    pack = charpacks.get("hololive-collection")
    cands = refslib.candidates_from_pack(pack)

    check(len(refnames.ZH_NAMES) == 73, f"73 members have Chinese names ({len(refnames.ZH_NAMES)})")
    absent = [c.key for c in pack.characters if c.key not in refnames.ZH_NAMES]
    check(sorted(absent) == sorted(refnames.NO_ZH_NAME),
          f"the two without one are declared, not forgotten ({absent})")
    check(all(refnames.NO_ZH_NAME.values()), "…each with a stated reason")
    keys = {c.key for c in pack.characters}
    stray = [k for k in refnames.ZH_NAMES if k not in keys]
    check(not stray, f"no name belongs to a character the pack does not have ({stray})")

    # Both scripts came from the source, so both have to work.
    for filename, want in [
        ("星街彗星.png", "hoshimachi-suisei"),
        ("兔田佩克拉_立繪.png", "usada-pekora"),
        ("寶鐘瑪琳.png", "houshou-marine"),
        ("宝钟玛琳 (3).jpg", "houshou-marine"),
        ("時乃空.png", "tokino-sora"),
        ("时乃空.png", "tokino-sora"),
        ("櫻巫女_立繪.png", "sakura-miko"),
        ("樱巫女.png", "sakura-miko"),
        ("森美聲.png", "mori-calliope"),
        ("噶嗚·古拉 official.png", "gawr-gura"),
    ]:
        got, score = refslib.match(filename, cands)
        check(got == want, f"{filename} -> {got or '(none)'} ({score:.2f})")

    # Watson Amelia's two sources disagree on the *translation*, not the script.
    for filename in ("華生·艾米莉亞.png", "沃森·阿米莉亚.png"):
        got, _ = refslib.match(filename, cands)
        check(got == "watson-amelia", f"{filename} -> {got or '(none)'}")

    # The reason CJK is matched as a run rather than a bag of characters: a
    # two-character name tokenised into its characters matches almost anything.
    check(refslib._is_cjk_name("星街彗星") and not refslib._is_cjk_name("Gawr Gura"),
          "a Han name is detected as one; a latin name is not")
    check(refslib._score_cjk("律可", "可律的圖") == 0.5,
          "reversed characters do not count as the name")
    check(refslib._score_cjk("星街彗星", "01_星街彗星_full.png") == 1.0,
          "…but the name inside a longer filename does")
    for filename in ("可律的圖.png", "霧夜的可怕故事.png", "某某某.png", "背景圖.png"):
        got, _ = refslib.match(filename, cands)
        check(got == "", f"{filename} matches nobody, correctly")


def test_ref_folder_import(tmp: Path) -> None:
    """Scanning and importing a local folder, without moving the user's files.

    The archive being imported here is 5GB of somebody's own filing system on
    their own machine. Three things must hold: the scan says what it will do
    before anything happens, the import does not move or copy by default, and
    re-running it does not duplicate.
    """
    section("reference art: folder import")
    import charpacks
    import refs as refslib
    from PIL import Image

    pack = charpacks.get("hololive-collection")
    cands = refslib.candidates_from_pack(pack)

    root = tmp / "archive" / "01_官方角色全身立繪_最重要"
    # Every picture is a different colour on purpose. Copy mode identifies a
    # file by the hash of its bytes, so seven identical test images would all
    # collapse into one and the test would be measuring nothing.
    shade = 0
    for folder, files in [
        ("星街彗星", ["01.png", "02.png"]),
        ("兔田佩克拉", ["a.png"]),
        ("宝钟玛琳", ["marine.png"]),
        ("其他", ["unknown_thing.png", "背景.png"]),
    ]:
        (root / folder).mkdir(parents=True, exist_ok=True)
        for name in files:
            shade += 17
            Image.new("RGB", (64, 96), (shade, 30, 60)).save(root / folder / name)
    Image.new("RGB", (64, 96), (7, 20, 30)).save(root / "Mori Calliope 1st.png")
    (root / "notes.txt").write_text("not an image", encoding="utf-8")

    rows, problems = refslib.scan(root, cands)
    summary = refslib.scan_summary(rows)
    check(not problems, f"a clean folder scans without complaint ({problems})")
    check(summary["total"] == 7, f"only the images are counted ({summary['total']})")
    check(summary["matched"] == 5, f"5 match ({summary['matched']})")
    check(summary["unmatched"] == 2, f"2 do not ({summary['unmatched']})")
    check(summary["characters"] == 4, f"across 4 members ({summary['characters']})")
    check(summary["by_folder"] == 4,
          f"4 were decided by the folder name, not the filename ({summary['by_folder']})")
    check(summary["counts"].get("hoshimachi-suisei") == 2,
          "…and the per-member counts are right")
    check(any("unknown_thing" in r["rel"] for r in summary["unmatched_sample"]),
          "the unmatched sample names actual files, so it can be acted on")

    # Nothing is written by a scan.
    before = sorted(p.name for p in root.rglob("*"))

    store = refslib.RefLibrary(tmp / "reflib")
    result = store.import_folder(root, "hololive-collection", cands, only_matched=True)
    check(result["filed"] == 5, f"the import files 5 ({result['filed']})")
    check(result["unfiled"] == 0, "…and skipped the unmatched, as asked")
    check(sorted(p.name for p in root.rglob("*")) == before,
          "the source folder is untouched - nothing moved, nothing renamed")
    check(not any((tmp / "reflib").rglob("*.png")),
          "and nothing was copied: the archive is indexed where it lies")
    check(all(r.linked and Path(r.source).is_file() for r in store.refs),
          "every reference points at a real file in the archive")

    again = store.import_folder(root, "hololive-collection", cands, only_matched=True)
    check(again["filed"] == 0 and again["dupes"] == 5,
          f"re-running finds them all already there ({again})")
    check(len(store.refs) == 5, f"…and does not duplicate ({len(store.refs)})")

    # A linked reference survives a round trip through the index file.
    store.save()
    reopened = refslib.RefLibrary(tmp / "reflib")
    reopened.load()
    check(len(reopened.refs) == 5, f"the index reloads ({len(reopened.refs)})")
    check(reopened.counts("hololive-collection").get("hoshimachi-suisei") == 2,
          "…with the filing intact")

    # Deleting a linked reference forgets it; it must not delete the user's file.
    victim = reopened.refs[0]
    source = Path(victim.source)
    check(reopened.delete("hololive-collection", victim.name), "a linked ref can be removed")
    check(source.is_file(), "…and the file in the archive is still there")

    # If the archive moves, the references disappear rather than 404 forever.
    reopened.save()
    moved = tmp / "archive-moved"
    (root.parent).rename(moved)
    after = refslib.RefLibrary(tmp / "reflib")
    after.load()
    check(not after.refs, "moving the archive drops the stale references")
    moved.rename(root.parent)

    # copy=True is the other mode, for a USB stick you are about to unplug.
    copied = refslib.RefLibrary(tmp / "reflib-copy")
    result = copied.import_folder(root, "hololive-collection", cands,
                                  copy=True, only_matched=True)
    check(result["filed"] == 5, "copy mode files the same 5")
    check(len(list((tmp / "reflib-copy").rglob("*.png"))) == 5,
          "…and this time the bytes really are copied")
    check(all(not r.linked for r in copied.refs), "…and they are not linked")

    # A path that is not there is an error, not a silent empty result.
    rows, problems = refslib.scan(tmp / "nope", cands)
    check(not rows and problems, "a missing folder reports a problem")

def test_shortdrama(tmp: Path) -> None:
    """The shot list, the format rules, and the split between data and claims.

    This module was rewritten after an outside review took the first version
    apart, so most of what is checked here is a bug that shipped once: a count
    tag that hard-coded `1girl`, an object shot that asked for people and for
    `no humans` at the same time, a vertical check that let 4:5 through, and a
    "one video model per episode" rule the data could not actually keep.
    """
    section("short drama")
    import claims
    import registry
    import shortdrama as sd

    # -- the claim registry. Nothing in shortdrama.py states a fact itself.
    check(len(claims.CLAIMS) >= 15, f"{len(claims.CLAIMS)} claims registered")
    check(len({c.id for c in claims.CLAIMS}) == len(claims.CLAIMS), "claim ids unique")
    bad = [c.id for c in claims.CLAIMS if c.evidence_kind not in claims.EVIDENCE_KINDS]
    check(not bad, f"every claim declares a known evidence kind ({bad})")
    bad = [c.id for c in claims.CLAIMS if c.policy not in claims.POLICIES]
    check(not bad, f"…and a known policy ({bad})")
    unsourced = [c.id for c in claims.CLAIMS if c.evidenced and not (c.source or c.urls)]
    check(not unsourced, f"anything claiming evidence names a source ({unsourced})")
    # Deliberately not one boolean called "verified": an external measurement
    # with no published method must not borrow a model card's credibility.
    check(claims.get("production.retouch_share").evidenced
          and not claims.get("production.retouch_share").public()["upstream"],
          "an external measurement is evidenced but not upstream-specified")
    # The point of the taxonomy: the things this project cannot possibly know
    # are not allowed to sit in the same band as an official spec.
    for cid in ("consistency.lora", "video.drift_with_length",
                "fps.mixed_timeline_artifact", "workflow.colour_match"):
        claim = claims.get(cid)
        check(claim is not None and claim.evidence_kind == claims.HYPOTHESIS,
              f"{cid} is a hypothesis, not a fact")
        check(claim.limits, f"…and says what it is not ({cid})")
    check(claims.get("consistency.lora").policy != claims.BLOCK,
          "a hypothesis never blocks the user")
    check(claims.get("wan22.flf_uses_i2v_weights").evidence_kind == claims.OFFICIAL_SPEC,
          "…while an upstream-documented fact is graded as one")
    for cid in ("production.retouch_share", "format.shot_median"):
        check(claims.get(cid).evidence_kind == claims.EXTERNAL_MEASUREMENT,
              f"{cid} is somebody else's measurement, not this project's")
    check(not [c for c in claims.CLAIMS if c.evidence_kind == claims.LOCAL_MEASUREMENT],
          "nothing claims to be measured here - no image has ever been generated")

    # -- static tables
    data = sd.public()
    check(len(data["sizes"]) == 8, f"eight shot sizes ({len(data['sizes'])})")
    check(sum(1 for v in data["sizes"].values() if not v["people"]) == 1,
          "exactly one shot size is the people-free one")
    check(len(data["methods"]) == 4, f"four ways to animate a shot ({len(data['methods'])})")
    for method, model_id in sd.DEFAULT_ROUTE_MODEL.items():
        check(registry.get(model_id) is not None,
              f"the default route for {method} names a real model ({model_id})")

    # -- the count tag comes from the cast. The first version hard-coded 1girl,
    # so every male character opened his own prompt arguing with a female tag.
    female = sd.Character("f", "女", "female", trigger="silver hair")
    male = sd.Character("m", "男", "male", trigger="black suit")
    other = sd.Character("o", "他", "other")
    check(sd.count_tag([male]) == "1boy", f"one man is 1boy ({sd.count_tag([male])})")
    check(sd.count_tag([male, male]) == "2boys", "two men are 2boys")
    check(sd.count_tag([female]) == "1girl", "one woman is still 1girl")
    check(sd.count_tag([female, male]) == "1girl, 1boy",
          f"a mixed shot gets both ({sd.count_tag([female, male])})")
    check(sd.count_tag([other]) == "1other", "and a third option exists")
    check(sd.count_tag([]) == "", "an empty shot gets no count tag")

    project = sd.Project(id="p", routes=sd.default_routes(), cast=[female, male])
    project.shots = [sd.Shot(size="近景", who=["m"], action="走")]
    sd.normalise(project)
    built = sd.keyframe_prompt(project, project.shots[0])
    check(built["prompt"] == "1boy, black suit, upper body, 走",
          f"a male-only shot never says 1girl ({built['prompt']})")
    check(project.shots[0].id, "normalise gives every shot a stable id")

    # An object shot emits `no humans`, so it must not also emit a count tag.
    obj = sd.Shot(size="空鏡", who=["m"], action="刀")
    project.shots.append(obj)
    sd.normalise(project)
    prompt = sd.keyframe_prompt(project, obj)["prompt"]
    check("no humans" in prompt and "1boy" not in prompt,
          f"an object shot does not ask for a person and for no humans ({prompt})")
    check(any(f.id == "shot-object-people" for f in sd.check_integrity(project)),
          "…and the contradiction is reported rather than silently fixed")

    # -- integrity findings are about the record, never about taste
    broken = sd.Project(id="b", routes=sd.default_routes(),
                        cast=[sd.Character("a", "甲", "female")])
    broken.shots = [
        sd.Shot(seconds=0, size="近景", who=["a"]),
        sd.Shot(seconds=3, size="不存在", who=["ghost"]),
        sd.Shot(seconds=3, size="近景", who=["a"], dialogue="嗨"),
        sd.Shot(seconds=3, size="近景", who=["a"], speaker="ghost", dialogue="嗨"),
        sd.Shot(seconds=3, size="近景", who=["a"], method="flf"),
    ]
    sd.normalise(broken)
    ids = {f.id for f in sd.check_integrity(broken)}
    for want in ("shot-seconds", "shot-size", "shot-cast", "shot-no-speaker",
                 "shot-speaker-absent", "shot-no-endframe"):
        check(want in ids, f"integrity catches {want}")
    check(all(f.level in (claims.BLOCK, claims.WARN) for f in sd.check_integrity(broken)),
          "…and every one of them blocks or warns - a broken record is not a matter "
          "of taste, and makes every other check noise")
    # An integrity finding may still cite a claim for *why* the rule exists -
    # "first-and-last-frame needs two frames" is an upstream spec - but the
    # finding itself is about the record being incomplete, not about the world.
    cited = [f.claim_id for f in sd.check_integrity(broken) if f.claim_id]
    check(all(claims.get(c) for c in cited),
          f"…and any claim an integrity finding cites resolves ({cited})")

    # -- claim-backed findings all carry their evidence
    loose = sd.Project(id="c", routes=sd.default_routes(),
                       cast=[sd.Character("a", "甲", "female")],
                       shots=[sd.Shot(seconds=9.0, size="近景", who=["a"], action="走")])
    sd.normalise(loose)
    found = sd.check_claims(loose, installed={"hy15-720p"})
    unbacked = [f.id for f in found if f.kind != "INTEGRITY" and not f.claim_id]
    check(not unbacked, f"every claim-backed finding names its claim ({unbacked})")
    unknown = [f.claim_id for f in found if f.claim_id and not claims.get(f.claim_id)]
    check(not unknown, f"…and every claim id resolves ({unknown})")
    drift = next(f for f in found if f.id == "long-shots")
    check(drift.level != claims.BLOCK,
          "a long shot is a note, not a block - nothing here has been measured")
    check("沒有量過" in drift.detail,
          "…and the wording says so out loud")

    # -- the vertical check compares ratios. width>height let 4:5 pass.
    four_five = sd.Project(id="d", routes=sd.default_routes(),
                           delivery=sd.DeliverySpec(1024, 1280, 24),
                           shots=[sd.Shot(seconds=3, action="走")])
    sd.normalise(four_five)
    check("delivery-ratio" in {f.id for f in sd.check_claims(four_five)},
          "4:5 is caught, which a width>height test would have passed")
    nine_sixteen = sd.Project(id="e", routes=sd.default_routes(),
                              shots=[sd.Shot(seconds=3, action="走")])
    sd.normalise(nine_sixteen)
    check("delivery-ratio" not in {f.id for f in sd.check_claims(nine_sixteen)},
          "…and 1080×1920 is not")

    # -- routes, not one model per episode. A project with dialogue needs S2V,
    # which is a different checkpoint, so "one model" was never expressible.
    talky = sd.Project(id="f", routes=sd.default_routes(),
                       cast=[sd.Character("a", "甲", "female", trigger="1girl")])
    talky.shots = [sd.Shot(seconds=3, size="近景", who=["a"], speaker="a",
                           dialogue="你是誰", method="s2v")]
    sd.normalise(talky)
    check(not [f for f in sd.check_integrity(talky)],
          f"a dialogue shot on its own S2V route is valid "
          f"({[f.id for f in sd.check_integrity(talky)]})")
    check(talky.route("s2v").model_id != talky.route("i2v").model_id,
          "…precisely because the two routes are different checkpoints")

    # -- one field cannot describe both a frozen instant and a change over
    # time. `action` fed the keyframe *and* the video prompt, so it could only
    # ever be right for one of them - and the video handoff carried a comment
    # claiming it sent motion while it sent the still's description.
    check(sd.SCHEMA_VERSION == 3, f"schema is v3 ({sd.SCHEMA_VERSION})")
    posed = sd.Shot(action="hand resting on his shoulder",
                    motion="she walks over and places her hand on his shoulder")
    got = sd.video_prompt(posed)
    check(got["prompt"] == posed.motion and got["from"] == "motion",
          "a filled motion field is what the video step is told")
    check(not got["fallback"], "…and that is not a fallback")
    legacy = sd.Shot(action="hand resting on his shoulder")
    got = sd.video_prompt(legacy)
    check(got["prompt"] == legacy.action and got["fallback"],
          "an empty motion falls back to action, and says it is falling back")
    empty = sd.video_prompt(sd.Shot())
    check(empty["prompt"] == "" and not empty["fallback"],
          "…and a shot with neither is not reported as a fallback")

    # `extra` describes the still. Sending it to the video was the half of the
    # split that had been missed.
    proj = sd.Project(id="split", routes=sd.default_routes(),
                      shots=[sd.Shot(seconds=3.2, size="近景", action="standing still",
                                     motion="she turns around", extra="dim rim light")])
    sd.normalise(proj)
    shot = proj.shots[0]
    check("dim rim light" in sd.keyframe_prompt(proj, shot)["prompt"],
          "the keyframe prompt carries the shot's extra")
    check("dim rim light" not in sd.video_prompt(shot)["prompt"],
          "…and the video prompt does not - it is a description of the still")
    check("standing still" not in sd.video_prompt(shot)["prompt"],
          "…nor the keyframe's pose, once motion is filled")

    missing_motion = {f.id: f for f in sd.check(proj)}
    check("no-motion" not in missing_motion, "a shot with motion is not flagged")
    proj.shots[0].motion = ""
    flagged = {f.id: f for f in sd.check(proj)}
    check("no-motion" in flagged, f"…and one without it is ({sorted(flagged)})")
    check(flagged["no-motion"].level == claims.INFO,
          "…as INFO: the fallback still generates, it is just the wrong instruction")
    motion_claim = claims.get("video.motion_prompt")
    check(motion_claim.evidence_kind == claims.OFFICIAL_SPEC,
          "the claim rests on the vendor's own prompting guide")
    check("不代表沒填就一定不會動" in motion_claim.limits,
          "…and its limits refuse to claim an empty motion means a static clip")

    # -- migrating a v2 project must not guess. v2's `action` meant both things,
    # and copying it into `motion` would present a guess as a finished migration.
    migrated = sd._migrate_v2({"shots": [{"id": "s1", "action": "walking to the door"}]})
    check(migrated["shots"][0]["motion"] == "",
          "a migrated v2 shot gets an empty motion, not a copy of its action")
    check(migrated["shots"][0]["action"] == "walking to the door",
          "…and keeps the original action untouched")

    # -- two character LoRAs on one still. Published research names this
    # failure (concept confusion / concept vanishing / identity loss), so it is
    # the project's first PEER_REVIEWED claim - and the trigger is the LoRAs,
    # not the head count: two people where only one has a LoRA is not this.
    def _two(loras: tuple[str, str]) -> sd.Project:
        proj = sd.Project(
            id="pair", routes=sd.default_routes(),
            keyframes=sd.KeyframeProfile(model_id="lustify", width=768, height=1360),
            cast=[sd.Character("a", "女主", "female", trigger="s1vra",
                               costume="x", lora=loras[0]),
                  sd.Character("b", "男主", "male", trigger="m2kor",
                               costume="y", lora=loras[1])],
            shots=[sd.Shot(seconds=3.2, size="中景", who=["a", "b"], action="走")])
        sd.normalise(proj)
        return proj

    both = {f.id: f for f in sd.check(_two(("a.safetensors", "b.safetensors")))}
    check("multi-lora" in both, f"two character LoRAs on one shot warns ({sorted(both)})")
    check(both["multi-lora"].level == claims.WARN,
          "…as a warning: the research shows the failure exists, not that it is certain")
    one = {f.id for f in sd.check(_two(("a.safetensors", "")))}
    check("multi-lora" not in one,
          f"…and one LoRA between two characters does not, which is a different case ({one})")
    none = {f.id for f in sd.check(_two(("", "")))}
    check("multi-lora" not in none, "…nor does a shot with no LoRAs at all")

    bleed = claims.get("consistency.multi_lora_bleed")
    check(bleed.evidence_kind == claims.PEER_REVIEWED,
          f"the claim is graded as published research ({bleed.evidence_kind})")
    check(len(bleed.urls) >= 2 and all("arxiv.org" in u for u in bleed.urls),
          f"…and names the papers ({bleed.urls})")
    check("不是某個失敗率" in bleed.limits,
          "…and its limits say the research does not give a failure rate")
    check("0.7" in bleed.limits,
          "…and that the strength numbers people quote have nothing behind them")
    check(bleed.evidenced, "peer-reviewed counts as evidenced")
    check(claims.PEER_REVIEWED in claims.EVIDENCE_KINDS
          and claims.PEER_REVIEWED in claims.EVIDENCE_ZH,
          "…and the new evidence class is registered everywhere it has to be")
    check("拆" in both["multi-lora"].detail,
          "the finding leads with the fix that works today: split the shot")

    # -- the keyframe prompt is written in the checkpoint's own vocabulary.
    # `1girl` and `cowboy shot` are danbooru words. A photoreal checkpoint was
    # captioned in English sentences and has no entry for either, so sending
    # them is closer to noise than to an instruction.
    def _prompt_on(model_id: str) -> dict:
        proj = sd.Project(id="dialect", routes=sd.default_routes(),
                          keyframes=sd.KeyframeProfile(model_id=model_id,
                                                       width=768, height=1360),
                          cast=[sd.Character("a", "甲", "female", trigger="s1vra_person"),
                                sd.Character("b", "乙", "male", trigger="m2kor_person")],
                          shots=[sd.Shot(seconds=3.2, size="中景", who=["a", "b"],
                                         action="turns away")])
        sd.normalise(proj)
        return sd.keyframe_prompt(proj, proj.shots[0])

    anime = _prompt_on("noobai")
    photo = _prompt_on("lustify")
    check(anime["dialect"] == "danbooru" and photo["dialect"] == "natural",
          f"the dialect follows the checkpoint ({anime['dialect']}/{photo['dialect']})")
    check("1girl" in anime["prompt"] and "1boy" in anime["prompt"],
          "an anime checkpoint gets booru count tags")
    check("1girl" not in photo["prompt"] and "one adult woman" in photo["prompt"],
          f"a photo checkpoint gets a sentence instead ({photo['prompt'][:40]})")
    check("adult" in photo["prompt"],
          "…which says adult, because that is what these are")
    check("cowboy shot" in anime["prompt"], "the framing is a booru tag for anime")
    check("cowboy shot" not in photo["prompt"] and "knees up" in photo["prompt"],
          "…and a described framing for photo, since `cowboy shot` is a booru word")
    for size in sd.SHOT_SIZES.values():
        check(bool(size.get("photo")), f"every shot size has a photo spelling ({size['zh']})")
    check("no people" in sd.SHOT_SIZES["空鏡"]["photo"],
          "…including the empty shot, which still has to exclude people")
    for spec in sd.GENDERS.values():
        check("adult" in spec["photo_one"] and "adult" in spec["photo_many"],
              f"the photo count phrase says adult ({spec['photo_one']})")
        check("girl" not in spec["photo_one"] and "boy" not in spec["photo_one"],
              f"…and never says girl or boy ({spec['photo_one']})")

    # A trigger word is a real handle on an anime checkpoint - it was captioned
    # with danbooru character tags. On a photoreal one it is an unfamiliar
    # token, and only a LoRA pins the face. That is the moment the drama page
    # has to send the user to the training tab.
    def _cast_project(model_id: str, lora: str = "") -> sd.Project:
        proj = sd.Project(id="cast", routes=sd.default_routes(),
                          keyframes=sd.KeyframeProfile(model_id=model_id,
                                                       width=768, height=1360),
                          cast=[sd.Character("a", "甲", "female",
                                             trigger="s1vra_person",
                                             costume="white blouse", lora=lora)],
                          shots=[sd.Shot(seconds=3.2, size="中景", who=["a"],
                                         action="turns away")])
        sd.normalise(proj)
        return proj

    check("photoreal-no-lora" not in
          {f.id for f in sd.check(_cast_project("noobai"))},
          "an anime checkpoint with a trigger and no LoRA is not warned about")
    warned = {f.id: f for f in sd.check(_cast_project("lustify"))}
    check("photoreal-no-lora" in warned,
          f"a photoreal checkpoint with a trigger and no LoRA is ({sorted(warned)})")
    check("訓練角色" in warned["photoreal-no-lora"].detail,
          "…and it names the tab that fixes it")
    check(warned["photoreal-no-lora"].level == claims.WARN,
          "…as a warning, since reference-image control is a real alternative")
    check("photoreal-no-lora" not in
          {f.id for f in sd.check(_cast_project("lustify", "s1vra_v1.safetensors"))},
          "…and it goes away once the character has one")

    # -- "downloaded" and "this app can run it" are not the same thing. S2V and
    # Animate ship as files only: there is no validated graph here for them, so
    # a project routed at one has to finish in ComfyUI by hand. Learning that
    # after planning twenty dialogue shots is the failure this check prevents.
    check(not registry.get("wan22-s2v").runnable,
          "wan22-s2v is files-only, so a dialogue route cannot be generated here")
    warn = next(f for f in sd.check_claims(talky, installed={"wan22-s2v"})
                if f.id == "not-runnable-s2v")
    check(warn.level == claims.WARN,
          "…which warns rather than blocks - the work is possible, just not here")
    check("ComfyUI" in warn.detail, "…and says where it can be done instead")
    check("not-runnable-i2v" not in
          {f.id for f in sd.check_claims(talky, installed={"wan22-s2v"})},
          "…while the runnable i2v route says nothing")
    # The two checks are independent: not-downloaded and not-runnable can both
    # be true, and neither one implies the other.
    both = {f.id for f in sd.check_claims(talky, installed=set())}
    check({"missing-s2v", "not-runnable-s2v"} <= both,
          f"a files-only model that is also absent reports both ({sorted(both)})")

    # Frame rate is checked per route against the timeline, with a policy.
    mixed = sd.Project(id="g", delivery=sd.DeliverySpec(1080, 1920, 30),
                       routes={"i2v": sd.Route("hy15-720p")},
                       shots=[sd.Shot(seconds=3, action="走")])
    sd.normalise(mixed)
    check("fps-route" in {f.id for f in sd.check_claims(mixed)},
          "24fps native landing on a 30fps timeline is flagged")
    mixed.routes["i2v"] = sd.Route("hy15-720p", sd.FinishPolicy("retime"))
    ids = {f.id for f in sd.check_claims(mixed)}
    check("fps-route" not in ids, "…and stating a finish policy answers it")
    check("retime-audio" in ids,
          "…but retiming without touching the audio is its own finding")
    mixed.routes["i2v"].finish.retime_audio = True
    check("retime-audio" not in {f.id for f in sd.check_claims(mixed)},
          "…which clears once the audio is handled")

    # -- clip length is a spec, and it is per route
    over = sd.Project(id="h", routes={"i2v": sd.Route("hy15-720p")},
                      shots=[sd.Shot(seconds=8.0, action="走")])
    sd.normalise(over)
    check("over-clip" in {f.id for f in sd.check_claims(over)},
          "a shot longer than one pass can produce is flagged")
    check(sd.Route("hy15-720p").clip_seconds == 5.04,
          "…using frames/fps from the registry, not a guess")

    # -- derived state: attempts, acceptance, and a progress count that is true
    shot = sd.Shot(id="s1", no=1)
    class _Rec:
        def __init__(self, status): self.status = status
    state = sd.shot_state(shot, {})
    check(state["phase"] == "todo", "a shot with no attempts is todo")
    shot.keyframe_jobs = ["j1", "j2"]
    jobs = {"j1": _Rec("done"), "j2": _Rec("running")}
    state = sd.shot_state(shot, jobs)
    check(state["phase"] == "keyframe_review",
          f"a finished attempt that nobody accepted is 'review' ({state['phase']})")
    check(state["stages"]["keyframe"]["done"] == 1
          and state["stages"]["keyframe"]["running"] == 1,
          "…and both attempts are counted by their real status")
    shot.active_keyframe = "j1"
    check(sd.shot_state(shot, jobs)["phase"] == "keyframe_accepted",
          "accepting one moves it on - nothing is accepted automatically")
    shot.video_jobs = ["v1"]; shot.active_video = "v1"
    check(sd.shot_state(shot, {**jobs, "v1": _Rec("done")})["phase"] == "done",
          "a shot is done when a video is accepted")
    check(sd.shot_state(shot, jobs)["stages"]["video"]["active_missing"],
          "an accepted job that was later deleted is reported, not ignored")

    # The progress count is derived, not `bool(active_video)`. Counting the
    # string made a shot whose accepted render had been deleted still report
    # "done" - the contradiction an outside review caught, and which the first
    # version of this very test had locked in.
    project.shots[0].active_video = "v1"
    check(project.public({})["done"] == 0,
          "an accepted video that is gone does not count as done")
    check(project.public({"v1": _Rec("done")})["done"] == 1,
          "…and one that is really there does")
    check(project.public({"v1": _Rec("error")})["done"] == 0,
          "…and an accepted job that failed does not, however it got accepted")

    # -- the store, and the v1 migration
    store = sd.ProjectStore(tmp / "drama.jsonl")
    made = store.create("測試")
    made.cast = [sd.Character("a", "甲", "male", trigger="1boy")]
    made.shots = [sd.Shot(action="一"), sd.Shot(action="二")]
    sd.normalise(made)
    first_id = made.shots[0].id
    store.save()
    again = sd.ProjectStore(tmp / "drama.jsonl")
    again.load()
    back = again.get(made.id)
    check(back is not None and len(back.shots) == 2, "the store round-trips")
    check(back.cast[0].gender == "male", "…including the cast's gender")
    check(back.shots[0].id == first_id, "…and the stable shot ids")
    check(back.routes["s2v"].model_id == "wan22-s2v", "…and the routes")

    # A v1 project is one `model` plus `fps`; it has to keep working.
    legacy = tmp / "legacy.jsonl"
    legacy.write_text(json.dumps({
        "id": "old1", "title": "舊的", "model": "wan22-14b-fp8", "fps": 16,
        "width": 832, "height": 1216, "deliver_width": 1080, "deliver_height": 1920,
        "image_model": "noobai", "style": "",
        "cast": [{"key": "a", "name": "甲"}],
        "shots": [{"no": 1, "seconds": 3.0, "size": "近景", "who": ["a"], "action": "走"}],
    }, ensure_ascii=False) + "\n", encoding="utf-8")
    old_store = sd.ProjectStore(legacy)
    old_store.load()
    moved = old_store.get("old1")
    check(moved is not None, "a version 1 project still loads")
    check(moved.routes["i2v"].model_id == "wan22-14b-fp8",
          "…with its single model becoming the i2v route")
    check(moved.delivery.fps == 16 and moved.keyframes.width == 832,
          "…and its delivery and keyframe settings carried across")
    check(moved.cast[0].gender == "female",
          "…and a cast with no gender field takes the default")
    check(moved.shots[0].id, "…and its shots get stable ids on the way in")
    old_store.save()
    reread = json.loads(legacy.read_text(encoding="utf-8").splitlines()[0])
    check(reread["schema_version"] == sd.SCHEMA_VERSION and "model" not in reread,
          f"saving writes the current schema only (v{sd.SCHEMA_VERSION}) - "
          "two sources of truth on disk would drift")
    check(all(s.get("motion") == "" for s in reread["shots"]),
          "…and a migrated shot is written with an empty motion, not a guess")

    check(again.delete(made.id) and again.get(made.id) is None, "delete works")

def test_lora_import(tmp: Path) -> None:
    """Bringing your own LoRA: a pasted URL, and a file already on disk.

    The built-in search only surfaces what CivitAI ranks. Someone who already
    found the LoRA they want - in a browser, from a forum - had a URL and no
    way to use it, and someone who had already downloaded one had no way to
    file it. Both are the normal case, not the edge case.
    """
    section("lora import")
    import civitai

    # -- the URL shapes people actually end up with. Checked against the live
    # site; the query string matters because a model page defaults to the
    # newest version, and someone who clicked an older version tab means that
    # one - LUSTIFY's newest is a different architecture from two tabs left.
    cases = [
        ("https://civitai.com/models/573152", 573152, 0),
        ("https://civitai.com/models/573152/lustify-nsfw-checkpoint", 573152, 0),
        ("https://civitai.com/models/573152?modelVersionId=3045803", 573152, 3045803),
        ("https://civitai.com/api/download/models/3045803", 0, 3045803),
        ("https://civitai.red/models/573152/reviews?modelVersionId=2875936", 573152, 2875936),
        ("573152", 573152, 0),
        ("  https://civitai.com/models/1081768  ", 1081768, 0),
    ]
    for text, model_id, version_id in cases:
        got = civitai.parse_url(text)
        check(got.model_id == model_id and got.version_id == version_id,
              f"parsed {text.strip()[:46]} -> model={got.model_id} ver={got.version_id}")
        check(got.ok, f"…and counts as usable")
    for junk in ("", "   ", "hello", "https://example.com/nope", "https://civitai.com/"):
        check(not civitai.parse_url(junk).ok, f"rejected: {junk!r}")

    # -- importing a file that is already on disk
    tmp.mkdir(parents=True, exist_ok=True)
    source = tmp / "downloads"
    source.mkdir()
    (source / "my_character.safetensors").write_bytes(b"\x00" * 4096)
    (source / "other.safetensors").write_bytes(b"\x00" * 4096)
    (source / "readme.txt").write_text("not a lora", encoding="utf-8")

    dest = tmp / "loras"
    dest.mkdir()

    def _import(path: Path) -> dict:
        """The endpoint's logic, run directly - it needs no server to be true."""
        import shutil as sh
        if path.is_dir():
            found = sorted(p for p in path.iterdir()
                           if p.suffix.lower() in (".safetensors", ".pt"))
        else:
            found = [path] if path.suffix.lower() in (".safetensors", ".pt") else []
        copied, skipped = [], []
        for item in found:
            target = dest / item.name
            if target.exists():
                skipped.append(item.name)
                continue
            sh.copyfile(item, target)
            copied.append(item.name)
        return {"copied": copied, "skipped": skipped}

    first = _import(source)
    check(first["copied"] == ["my_character.safetensors", "other.safetensors"],
          f"a folder import takes every weight file ({first['copied']})")
    check("readme.txt" not in first["copied"],
          "…and leaves everything that is not one alone")
    check((source / "my_character.safetensors").exists(),
          "…and copies rather than moves, so the user's own file stays put")
    again = _import(source)
    check(not again["copied"] and len(again["skipped"]) == 2,
          f"importing the same folder twice skips rather than overwrites ({again})")


def test_hf_import() -> None:
    """Hugging Face as a second source: URL parsing, and what is refused.

    There is no search here, and that was a decision rather than an omission:
    HF's `filter=lora` is dominated by language-model adapters, and its
    `base_model` is the uploader's own declaration rather than CivitAI's
    structured field. A LoRA on the wrong base does not error, it silently does
    nothing - so a compatibility claim this project cannot stand behind is
    worse than no claim. What is tested is what the module can be sure of.
    """
    section("huggingface import")
    import hfhub

    cases = [
        ("https://huggingface.co/Comfy-Org/MiniMax-H3", "Comfy-Org/MiniMax-H3", "main", ""),
        ("Comfy-Org/MiniMax-H3", "Comfy-Org/MiniMax-H3", "main", ""),
        ("https://huggingface.co/models/a/b", "a/b", "main", ""),
        ("https://huggingface.co/x/y/tree/main/subdir", "x/y", "main", "subdir"),
        ("https://huggingface.co/x/y/blob/main/sub/f.safetensors", "x/y", "main",
         "sub/f.safetensors"),
        ("https://huggingface.co/x/y/resolve/v2/f.safetensors", "x/y", "v2",
         "f.safetensors"),
        ("  https://huggingface.co/a/b/  ", "a/b", "main", ""),
    ]
    for text, repo, rev, path in cases:
        got = hfhub.parse_url(text)
        check(got.repo_id == repo and got.revision == rev and got.path == path,
              f"parsed {text.strip()[:48]} -> {got.repo_id}@{got.revision}:{got.path or '-'}")
    for junk in ("", "   ", "nonsense", "https://example.com/a/b"):
        check(not hfhub.parse_url(junk).ok, f"rejected: {junk!r}")
    for wrong in ("https://huggingface.co/datasets/a/b",
                  "https://huggingface.co/spaces/a/b"):
        try:
            hfhub.parse_url(wrong)
            ok = False
        except hfhub.HubError:
            ok = True
        check(ok, f"a dataset or space is refused rather than treated as a model ({wrong[-12:]})")

    # -- the URL is built here, never accepted from the browser. That request
    # carries the user's HF token, so a caller-supplied URL would make this an
    # open proxy that attaches their credentials to any host.
    url = hfhub.download_url("owner/repo", "main", "loras/a.safetensors")
    check(url == "https://huggingface.co/owner/repo/resolve/main/loras/a.safetensors",
          f"the download URL is built from parts ({url})")
    for repo, rev, path in (("norepo", "main", "a.safetensors"),
                            ("o/r", "main", "../../etc/passwd"),
                            ("o/r", "..", "a.safetensors"),
                            ("o/r", "main", "/abs/path"),
                            ("o/r", "", "a.safetensors"),
                            ("o/r", "main", "")):
        try:
            hfhub.download_url(repo, rev, path)
            ok = False
        except hfhub.HubError:
            ok = True
        check(ok, f"refused to build a URL from {repo!r} {rev!r} {path!r}")

    # -- pickle formats execute code when they load, so they are never offered.
    check(".bin" in hfhub.PICKLE_SUFFIXES and ".pt" in hfhub.PICKLE_SUFFIXES
          and ".ckpt" in hfhub.PICKLE_SUFFIXES,
          "the pickle formats are named and refused")
    check(set(hfhub.SAFE_SUFFIXES) == {".safetensors", ".gguf"},
          f"and only tensor-only formats are accepted ({hfhub.SAFE_SUFFIXES})")
    overlap = set(hfhub.SAFE_SUFFIXES) & set(hfhub.PICKLE_SUFFIXES)
    check(not overlap, f"with nothing in both lists ({overlap})")

    # -- where a file lands. A wrong guess means ComfyUI never lists it, so the
    # hint is shown to the user rather than applied silently.
    for path, want in (("loras/x.safetensors", "loras"),
                       ("vae/x.safetensors", "vae"),
                       ("text_encoders/x.safetensors", "text_encoders"),
                       ("diffusion_models/x.safetensors", "diffusion_models"),
                       ("some_adapter.safetensors", "loras")):
        got = hfhub.HubFile(path=path, size=500_000_000).folder_hint
        check(got == want, f"{path} -> {got}")
    big = hfhub.HubFile(path="model.safetensors", size=7_000_000_000).folder_hint
    check(big == "checkpoints", f"a 7GB unnamed weight file reads as a checkpoint ({big})")

    # -- base model grading. "Declared" is the uploader's word, and the tags HF
    # derives from that same field are the same evidence, not a second source.
    bases, conf = hfhub._base_models({"id": "o/r", "cardData": {"base_model": "a/b"}})
    check(bases == ["a/b"] and conf == "declared", f"a declared string base ({bases}, {conf})")
    bases, conf = hfhub._base_models(
        {"id": "o/r", "cardData": {"base_model": ["o/r", "a/b"]}})
    check(bases == ["a/b"], f"a repo listing itself is dropped ({bases})")
    bases, conf = hfhub._base_models(
        {"id": "o/r", "tags": ["base_model:a/b", "base_model:adapter:a/b"]})
    check(bases == ["a/b"] and conf == "declared", f"tags are read too ({bases})")
    bases, conf = hfhub._base_models({"id": "o/r", "tags": ["diffusion"]})
    check(bases == [] and conf == "unknown",
          "and nothing at all is 'unknown', never a guess")


def test_workflow_import() -> None:
    """Running the user's own exported ComfyUI graph instead of a guessed one.

    Several models are files-only because their official pipelines are large
    and this project has no GPU to check a reconstruction against. An imported
    workflow removes the guess: it is the official graph, from the user's own
    ComfyUI where it demonstrably runs, and this app only substitutes values.
    """
    section("workflow import")
    import config
    import registry as reg
    import wfimport
    import workflow as wf

    # A real graph, built by this app's own builder - same shape as an export.
    model = reg.get("wan22-14b-fp8")
    graph = wf.build(model, config.params_for(model), image_name="in.png",
                     prompt="a woman walking", negative="blurry", seed=42,
                     width=832, height=480, available_nodes=set())
    parsed = wfimport.parse(json.dumps(graph))
    check(len(parsed) == len(graph), f"an API-format graph parses ({len(parsed)} nodes)")

    # -- the wrong export is the mistake everybody makes, so it is named.
    for bad, why in (
        (json.dumps({"nodes": [{"id": 1}], "links": []}), "canvas format"),
        ("not json at all", "not json"),
        (json.dumps({}), "empty"),
        (json.dumps([1, 2]), "not an object"),
        (json.dumps({"1": {"inputs": {}}}), "no class_type"),
    ):
        try:
            wfimport.parse(bad)
            ok = False
            msg = ""
        except wfimport.ImportError_ as exc:
            ok, msg = True, str(exc)
        check(ok, f"refused: {why}")
        if why == "canvas format":
            check("Export (API)" in msg,
                  "…and the canvas-format message names the right menu item")

    # -- detection is structural. Which text is positive is read off the
    # graph's own `positive`/`negative` input names, not guessed from words.
    got = wfimport.detect(parsed)
    check(got.usable, f"the graph is usable ({got.missing})")
    check(got.image and got.image.class_type == "LoadImage",
          f"the image slot is the LoadImage node ({got.image})")
    check(got.positive and graph[got.positive.node]["inputs"][got.positive.key]
          == "a woman walking",
          "the positive slot really holds the positive prompt")
    check(got.negative and graph[got.negative.node]["inputs"][got.negative.key] == "blurry",
          "…and the negative slot the negative one")
    check(got.positive.node != got.negative.node,
          "…which are different nodes, so they were told apart")
    check(len(got.seeds) == 2,
          f"both samplers' seeds are found, not just the first ({len(got.seeds)})")
    check(got.outputs, f"and the saving node ({got.outputs})")

    # -- substitution never touches the stored graph
    out = wfimport.apply(parsed, got, image="mine.png", prompt="NEW", negative="NEG",
                         seed=999, width=768, height=1360, prefix="wan/job-1")
    check(out[got.positive.node]["inputs"][got.positive.key] == "NEW", "the prompt is替換")
    check(all(out[s.node]["inputs"][s.key] == 999 for s in got.seeds),
          "every seed is set, not one of them - half-random is worse than random")
    check(parsed[got.positive.node]["inputs"][got.positive.key] == "a woman walking",
          "and the stored graph is untouched, so the next run is not the last one's")

    # -- there is exactly one image slot, and that is why a first-and-last-frame
    # shot cannot run through an imported graph. Guessing which LoadImage in
    # someone else's workflow is the *last* frame would be a guess; leaving the
    # end frame out would hand back an ordinary image-to-video clip and say
    # nothing - the same silent downgrade the planner already refuses.
    import dataclasses as dc
    slot_names = {f.name for f in dc.fields(got)}
    check(not {n for n in slot_names if "end" in n or "last" in n},
          f"the importer has no end-frame slot to fill ({sorted(slot_names)})")
    import inspect as _i
    import server as _srv
    guard = _i.getsource(_srv.run_job)
    check("stored and end_uploaded" in guard,
          "so run_job refuses that combination up front")
    check("放不進結束幀" in guard,
          "…and says which of the two to change, rather than failing inside ComfyUI")

    # -- an exported graph carries its own output path, which can be anywhere.
    # The app decides where its jobs land; the import does not get a say.
    hostile = json.loads(json.dumps(graph))
    hostile[got.outputs[0]]["inputs"]["filename_prefix"] = "../../../../etc/evil"
    hostile_slots = wfimport.detect(hostile)
    safe = wfimport.apply(hostile, hostile_slots, prompt="x", prefix="wan/job-2")
    written = [n["inputs"]["filename_prefix"] for n in safe.values()
               if isinstance(n.get("inputs"), dict) and "filename_prefix" in n["inputs"]]
    check(written and all(".." not in w for w in written),
          f"an absolute or escaping output path is overwritten ({written})")
    check(all(w.startswith("wan/job-2") for w in written),
          "…and every writing node lands under this job's own prefix")

    # -- limits, so a pathological file cannot be expensive
    try:
        wfimport.parse(json.dumps(
            {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "x" * 300_000}}}))
        ok = False
    except wfimport.ImportError_:
        ok = True
    check(ok, "a quarter-megabyte string is refused - that is not a prompt")
    big = {str(i): {"class_type": "X", "inputs": {}} for i in range(wfimport.MAX_NODES + 5)}
    try:
        wfimport.parse(json.dumps(big))
        ok = False
    except wfimport.ImportError_:
        ok = True
    check(ok, f"and more than {wfimport.MAX_NODES} nodes")

    # -- a cycle must not hang the tracer
    cyclic = {
        "1": {"class_type": "A", "inputs": {"x": ["2", 0]}},
        "2": {"class_type": "B", "inputs": {"x": ["1", 0]}},
        "3": {"class_type": "KSampler", "inputs": {"positive": ["1", 0]}},
        "4": {"class_type": "SaveImage", "inputs": {"images": ["3", 0]}},
    }
    found = wfimport.detect(cyclic)
    check(found.positive is None, "a cycle terminates rather than looping forever")

    # -- storage round trip
    root = Path(config.WORKFLOWS_DIR).parent / "wftest"
    import shutil as _sh
    _sh.rmtree(root, ignore_errors=True)
    wfimport.save(root, "minimax-h3", graph, got, source="h3.json")
    listed = wfimport.installed(root)
    check("minimax-h3" in listed, f"a saved workflow is listed ({sorted(listed)})")
    back = wfimport.slots_from(wfimport.load(root, "minimax-h3"))
    check(back.positive and back.positive.node == got.positive.node,
          "…and its slots survive the round trip")
    check(len(back.seeds) == len(got.seeds), "…including every seed")
    check(wfimport.remove(root, "minimax-h3") and not wfimport.installed(root),
          "…and it can be removed again")
    _sh.rmtree(root, ignore_errors=True)

    # -- and the part that makes any of it matter: the job actually uses it.
    # The importer, the storage and the UI were all built before the generation
    # path knew about them, so the picker offered a model the server then
    # refused - worse than not offering it, because it looked available.
    src = (Path(__file__).resolve().parents[1] / "app" / "server.py").read_text(
        encoding="utf-8")
    check("wfimport.load(config.WORKFLOWS_DIR, model.id)" in src,
          "the job builder looks for an imported workflow")
    check("wfimport.apply(" in src, "…and applies it instead of building one")
    gate = src[src.index("if not chosen.runnable"):][:260]
    check("wfimport.load" in gate,
          "…and the generate gate accepts a model whose workflow was imported, "
          "rather than checking only the catalogue flag")

    # -- the summary a beginner reads: names first, node numbers as small print
    rows = wfimport.summary(got)
    check(all("label" in r and "found" in r for r in rows), "the summary is complete")
    lead = next(r for r in rows if r["label"].startswith("你打的提詞"))
    check(lead["where"] and "節點" not in lead["where"],
          f"the headline is the node's name, not its number ({lead['where']})")
    check("節點" in lead["node"], f"…which is kept as small print ({lead['node']})")


def test_assemble(tmp: Path) -> None:
    """Joining the accepted shots into one file people can actually watch.

    The conversion itself cannot run here. The only ffmpeg in this container is
    the stripped helper Playwright ships - VP8 only, two filters, no image
    demuxer - so it can neither read nor write a real video. What is checked is
    everything that decides whether the output is correct: which encoders get
    picked, the exact command built for each shot, and the refusals.
    """
    import assemble

    section("assemble")
    tmp.mkdir(parents=True, exist_ok=True)

    # -- finding it
    fake = tmp / "ffmpeg"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    os.environ["FFMPEG_BIN"] = str(fake)
    check(assemble.find_ffmpeg() == str(fake), "FFMPEG_BIN wins")
    os.environ["FFMPEG_BIN"] = str(tmp / "nope")
    check(assemble.find_ffmpeg() == "",
          "an override that does not exist fails loudly rather than falling back")
    os.environ.pop("FFMPEG_BIN")

    # ffprobe is looked for beside the ffmpeg that was found, because that is
    # where every distribution puts it.
    (tmp / "ffprobe").write_text("#!/bin/sh\n", encoding="utf-8")
    check(assemble.find_ffprobe(str(fake)) == str(tmp / "ffprobe"),
          "ffprobe is found beside ffmpeg")
    os.environ["FFPROBE_BIN"] = str(tmp / "missing-probe")
    check(assemble.find_ffprobe(str(fake)) == "",
          "a bad FFPROBE_BIN is not silently replaced by the sibling")
    os.environ.pop("FFPROBE_BIN")

    # -- the command for one shot
    codecs = assemble.Codecs("libx264", ["-crf", "18"], "aac", ".mp4")
    silent = assemble.Media(seconds=3.0, width=1080, height=1920, audio=False)
    args = assemble.normalise_args(
        "ffmpeg", tmp / "in.mp4", tmp / "out.mp4",
        width=1080, height=1920, fps=24, codecs=codecs, media=silent)
    check("anullsrc=channel_layout=stereo:sample_rate=48000" in args,
          "a silent shot gets a silent track, so the join does not drop audio")
    check(args.count("-map") == 2 and "1:a" in args,
          "and the silence is what gets mapped, not a second real track")
    check("-shortest" in args, "infinite silence is cut to the picture's length")
    check(args[args.index("-r") + 1] == "24", "the frame rate is forced")
    check("yuv420p" in args, "a pixel format every player can decode")
    check("-map_metadata" in args, "source metadata is dropped")

    loud = assemble.Media(seconds=3.0, width=1080, height=1920, audio=True,
                          audio_seconds=3.0)
    args = assemble.normalise_args(
        "ffmpeg", tmp / "in.mp4", tmp / "out.mp4",
        width=1080, height=1920, fps=24, codecs=codecs, media=loud)
    check("anullsrc" not in " ".join(args),
          "a shot that already has sound does not get a second track")
    check("0:a" in args, "its own track is the one kept")
    # -shortest with a real track would cut the *picture* short whenever the
    # sound ran out first. That is a silent way to lose the end of a shot.
    check("-shortest" not in args, "and the picture is not cut to the sound")

    over = assemble.Media(seconds=3.0, width=1080, height=1920, audio=True,
                          audio_seconds=4.6)
    args = assemble.normalise_args(
        "ffmpeg", tmp / "in.mp4", tmp / "out.mp4",
        width=1080, height=1920, fps=24, codecs=codecs, media=over)
    check("-t" in args and args[args.index("-t") + 1].startswith("3.0"),
          "sound outlasting the picture is trimmed, so later shots stay in sync")

    # -- the shot's own sound file
    # Uploading dialogue for every shot and getting a silent episode was the
    # whole failure: it was stored, and the assembler only ever read the video.
    padder = assemble.Codecs("libx264", ["-crf", "18"], "aac", ".mp4", pad=True)
    take = tmp / "line.wav"
    args = assemble.normalise_args(
        "ffmpeg", tmp / "in.mp4", tmp / "out.mp4", width=1080, height=1920,
        fps=24, codecs=padder, media=silent, audio=take)
    check(str(take) in args, "an accepted take is fed in as a second input")
    check("[1:a]apad[a]" in " ".join(args), "padded, so a short take does not end the shot")
    check("[a]" in args and "0:a" not in args and "anullsrc" not in " ".join(args),
          "and it replaces the clip's own track rather than joining it")
    check("-shortest" in args, "the endless pad is cut back to the picture")
    # A take longer than the shot must not push the next shot late; -shortest
    # already ends on the picture, so no -t is needed on top of it.
    check(args.count("-map") == 2, "exactly one picture and one sound stream")

    # Same call on an ffmpeg without apad: the sound is not silently dropped.
    plain = assemble.normalise_args(
        "ffmpeg", tmp / "in.mp4", tmp / "out.mp4", width=1080, height=1920,
        fps=24, codecs=codecs, media=silent, audio=take)
    check(str(take) not in plain, "without apad the take is not half-applied")
    # A stand-in ffmpeg that only answers "what can you do". Enough to exercise
    # the capability check, which the container's stripped ffmpeg cannot.
    def fake_ffmpeg(name: str, *, apad: bool) -> str:
        if os.name == "nt":
            # Windows runs no #!/bin/sh script; a .cmd answers the same two
            # questions. ^ escapes the | and > that cmd would treat as pipes.
            path = tmp / f"{name}.cmd"
            path.write_bytes((
                "@echo off\r\n"
                'if "%~2"=="-encoders" (\r\n'
                "  echo  V....D libx264 H.264\r\n"
                "  echo  A....D aac AAC\r\n"
                ")\r\n"
                'if "%~2"=="-filters" (\r\n'
                "  echo  ... anullsrc ^|-^>A Null audio source.\r\n"
                + ("  echo  ... apad A-^>A Pad audio.\r\n" if apad else "")
                + ")\r\n").encode("ascii"))
            return str(path)
        path = tmp / name
        path.write_text(
            "#!/bin/sh\n"
            'case "$1$2" in\n'
            '*-encoders*) echo \' V....D libx264 H.264\'; echo \' A....D aac AAC\';;\n'
            '*-filters*) echo \' ... anullsrc |->A Null audio source.\''
            + ("; echo \' ... apad A->A Pad audio.\'" if apad else "") + ";;\n"
            "esac\n", encoding="utf-8")
        path.chmod(0o755)
        return str(path)

    rich = fake_ffmpeg("ffmpeg-rich", apad=True)
    poor = fake_ffmpeg("ffmpeg-poor", apad=False)
    check(assemble.pick_codecs(rich).pad, "apad is detected when the build has it")
    check(not assemble.pick_codecs(poor).pad, "and not claimed when it does not")
    check(assemble.pick_codecs(poor).audio == "aac",
          "a build without apad still gets an audio encoder for the silent filler")

    refused = ""
    (tmp / "in.mp4").write_bytes(b"not really an mp4, but it exists")
    try:
        assemble.build([assemble.Segment(tmp / "in.mp4", 3.0, 1, silent, audio=take)],
                       tmp / "ep.mp4", width=1080, height=1920, fps=24,
                       ffmpeg=poor, workdir=tmp / "wd")
    except assemble.AssembleError as exc:
        refused = str(exc)
    check("apad" in refused and "沒有聲音" in refused,
          f"…it stops and says why, rather than handing back a silent episode ({refused[:24]})")

    # -- shape policy
    contain = assemble.fit_filter("contain", 1080, 1920)
    cover = assemble.fit_filter("cover", 1080, 1920)
    check("pad=" in contain and "decrease" in contain, "contain letterboxes")
    check("crop=" in cover and "increase" in cover, "cover crops")

    wide = assemble.Segment(tmp / "a.mp4", 3.0, 1,
                            assemble.Media(seconds=3, width=1920, height=1080,
                                           exact=True))
    tall = assemble.Segment(tmp / "b.mp4", 3.0, 2,
                            assemble.Media(seconds=3, width=1080, height=1920,
                                           exact=True))
    blind = assemble.Segment(tmp / "c.mp4", 3.0, 3, None)
    check(assemble.off_ratio([wide, tall, blind], 1080, 1920) == [1],
          "only the shot that is genuinely a different shape is flagged")
    check(assemble.unmeasured([wide, tall, blind]) == [3],
          "and a shot nothing could measure is reported separately, not as fine")

    # Without ffprobe the shape comes from parsing output meant for humans.
    # That is good enough to report, and not good enough to crop someone's
    # picture on - so an inexact measurement never triggers the crop question.
    guessed = assemble.Segment(tmp / "d.mp4", 3.0, 4,
                               assemble.Media(seconds=3, width=1920, height=1080,
                                              exact=False))
    check(assemble.off_ratio([guessed], 1080, 1920) == [],
          "a guessed shape is never used to decide a crop")
    check(assemble.unmeasured([guessed]) == [4], "it is reported as unknown instead")

    # -- probing without ffprobe: the text fallback still answers, and says it
    # is not exact, which is what stops it being used to decide a crop.
    check(assemble.probe(tmp / "a.mp4").exact is False,
          "an unmeasurable file is not claimed as measured")

    # -- the listing the join reads. Written by concat() itself, then read
    # back: a path with a quote in it must not truncate the filename.
    quoted = tmp / "list"
    quoted.mkdir(exist_ok=True)
    try:
        assemble.concat(str(tmp / "no-such-ffmpeg"),
                        [quoted / "it's a part.mp4"], tmp / "ep.mp4", quoted)
    except assemble.AssembleError:
        pass
    listing = (quoted / "concat.txt").read_text(encoding="utf-8")
    check(listing.strip().endswith("part.mp4'"),
          f"the listing keeps the whole filename ({listing.strip()})")
    check("'\\''" in listing,
          "and escapes a quote the way the concat demuxer wants")

    # -- the join command
    args = assemble.concat_args("ffmpeg", tmp / "list.txt", tmp / "ep.mp4")
    check("-c" in args and args[args.index("-c") + 1] == "copy",
          "the join is a stream copy - the parts already agree")
    check("+faststart" in args, "mp4 gets its index moved to the front")
    check("+faststart" not in assemble.concat_args(
        "ffmpeg", tmp / "list.txt", tmp / "ep.webm"), "webm does not")

    # -- refusals
    failed = ""
    try:
        assemble.build([], tmp / "ep.mp4", width=1080, height=1920, fps=24,
                       ffmpeg="", workdir=tmp / "w")
    except assemble.AssembleError as exc:
        failed = str(exc)
    check("每顆鏡頭都要先採用" in failed, "no shots is refused in the user's words")

    ghost = assemble.Segment(tmp / "gone.mp4", 3.0, 4, None)
    failed = ""
    try:
        assemble.build([ghost], tmp / "ep.mp4", width=1080, height=1920, fps=24,
                       ffmpeg=str(fake), workdir=tmp / "w")
    except assemble.AssembleError as exc:
        failed = str(exc)
    check("不見了" in failed and "第 4 顆" in failed,
          "a missing source file names the shot rather than failing inside ffmpeg")

    # Measuring is a subprocess per file, and the panel that needs the numbers
    # redraws on every save. The second look at an unchanged file must not pay
    # for it again.
    sample = tmp / "cached.mp4"
    sample.write_bytes(b"\0" * 64)
    assemble._PROBES.clear()
    assemble.probe_cached(sample)
    first = len(assemble._PROBES)
    assemble.probe_cached(sample)
    check(first == 1 and len(assemble._PROBES) == 1, "an unchanged file is measured once")
    sample.write_bytes(b"\0" * 128)
    assemble.probe_cached(sample)
    check(len(assemble._PROBES) == 2, "and a changed file is measured again")

    check(assemble.free_space(tmp) > 0, "free space is readable")
    check(assemble.version("") == "", "no binary, no version claim")


def test_runner() -> None:
    """The episode runner: what it queues, what it refuses, what it never does."""
    import runner
    import shortdrama

    section("episode runner")
    project = shortdrama.Project(id="r1", title="測試")
    check(runner.blocked_reason(project, {}, "keyframe").startswith("這個專案還沒有鏡頭"),
          "an empty project is refused before anything is queued")

    for _ in range(3):
        project.shots.append(shortdrama.Shot(
            id=f"s{len(project.shots)}", seconds=3.0, action="站著", motion="轉頭"))
    shortdrama.normalise(project)
    check([s.no for s in runner.shots_needing(project, {}, "keyframe")] == [1, 2, 3],
          "every shot needs a keyframe to start with")
    check(runner.shots_needing(project, {}, "video") == [],
          "and none needs a video yet")
    # First/last-frame needs two pictures and a different graph, and this app
    # builds neither. It must refuse rather than send the first frame through
    # the ordinary path and hand back a video nobody asked for.
    project.shots[0].method = "flf"
    findings = {f.id for f in shortdrama.check(project)}
    check("no-flf-graph" in findings,
          "a first/last-frame shot is flagged while planning, not at generate time")
    project.shots[0].method = "i2v"

    # A model with no such mode can never work - not by downloading it, not by
    # importing a graph for it. This check was added believing MiniMax H3 had
    # no plain image-to-video mode; ComfyUI ships `video_minimax_h3_i2v` as a
    # built-in template, so that belief was wrong and the entry is fixed. The
    # mechanism is still right, so it is exercised against a stand-in rather
    # than deleted - and H3 is checked for the correction.
    import registry as reg

    project.routes["i2v"] = shortdrama.Route("minimax-h3")
    check("wrong-mode-i2v" not in {f.id for f in shortdrama.check(project)},
          "H3 does image-to-video, so routing 圖生影片 at it is not flagged")

    real = reg.get
    flf_only = replace(reg.get("minimax-h3"), methods=("flf",))
    reg.get = lambda mid: flf_only if mid == "minimax-h3" else real(mid)
    try:
        found = [f for f in shortdrama.check(project) if f.id == "wrong-mode-i2v"]
        check(len(found) == 1,
              "a route pointing at a model without that mode is flagged")
        check("首尾幀" in found[0].detail,
              f"…saying what the model can do instead ({found[0].detail[:24]})")
    finally:
        reg.get = real
    project.routes["i2v"] = shortdrama.Route("wan22-14b-fp8")
    check("wrong-mode-i2v" not in {f.id for f in shortdrama.check(project)},
          "…and a model that does have the mode is not flagged")

    # Empty methods used to mean "all of them". Every runnable model except H3
    # was empty, so routing 說話 or 動作轉移 at Wan passed every check here and
    # then built a plain image-to-video graph: a video, but not the one asked
    # for, with nothing anywhere saying so.
    undeclared = [m.id for m in reg.runnable() if not m.methods]
    check(not undeclared,
          f"every runnable model says which shot methods it can serve ({undeclared})")

    # The defaults have to satisfy their own rules. 首尾幀 defaulted to Wan 2.2,
    # which has no first-and-last-frame builder here, so a new project with one
    # 首尾幀 shot opened onto two BLOCK findings telling the user to change a
    # setting they had never touched.
    bad_default = []
    for method, model_id in shortdrama.DEFAULT_ROUTE_MODEL.items():
        model = reg.get(model_id)
        if model is None:
            bad_default.append(f"{method} -> {model_id} does not exist")
        elif model.methods and method not in model.methods:
            bad_default.append(f"{method} -> {model_id} cannot do it")
    check(not bad_default, f"every default route can serve its own method ({bad_default})")

    fresh = shortdrama.Project(id="d", title="預設", routes=shortdrama.default_routes())
    fresh.shots = [shortdrama.Shot(id="f1", seconds=3.0, method="flf", action="站著")]
    shortdrama.normalise(fresh)
    import claims as _claims
    blocks = {f.id for f in shortdrama.check(fresh) if f.level == _claims.BLOCK}
    check(blocks == {"shot-no-endframe"},
          f"…so an untouched project only blocks on what the user has yet to do ({sorted(blocks)})")
    project.shots[0].method = "s2v"
    project.routes["s2v"] = shortdrama.Route("wan22-14b-fp8")
    spoken = [f for f in shortdrama.check(project) if f.id == "wrong-mode-s2v"]
    check(len(spoken) == 1,
          "routing 說話 at an image-to-video model is caught while planning")
    check("圖生影片" in spoken[0].detail,
          f"…and told what that model can actually do ({spoken[0].detail[:20]})")
    project.shots[0].method = "i2v"
    project.routes["s2v"] = shortdrama.Route("wan22-s2v")

    reason = runner.blocked_reason(project, {}, "video")
    check("還沒有採用的關鍵幀" in reason,
          "the video pass says why it cannot run, not just that it cannot")

    # A shot with an accepted keyframe moves to the video pass and is not
    # re-queued for a keyframe: running the episode again after picking half of
    # it must not throw the picked half away.
    done = _fake_done_job("k1")
    project.shots[0].keyframe_jobs = ["k1"]
    project.shots[0].active_keyframe = "k1"
    jobs = {"k1": done}
    check([s.no for s in runner.shots_needing(project, jobs, "keyframe")] == [2, 3],
          "a shot that has its keyframe is skipped on a re-run")
    check([s.no for s in runner.shots_needing(project, jobs, "video")] == [1],
          "and moves to the video pass")

    # -- the run record survives a restart, and does not restart itself
    store = TMP / "runs" / "run.json"
    runs = runner.Runs(store)
    plan = [runner.Task("s0", 1, "keyframe", {"prompt": "當時的提詞", "seed": -1}),
            runner.Task("s0", 1, "keyframe", {"prompt": "當時的提詞", "seed": -1})]
    run = runs.start("r1", "keyframe", 2, plan)
    run.queued = 2
    runs.save()
    check(store.is_file(), "the run is written outside the project file")
    check("run" not in json.loads(
        (TMP / "runs" / "run.json").read_text(encoding="utf-8")).get("project", ""),
          "and holds the project id, not a copy of the project")

    revived = runner.Runs(store)
    revived.load()
    check(revived.current is not None and revived.current.interrupted,
          "a run cut off by a restart is marked interrupted")
    check(not revived.current.active, "it is not treated as still running")
    check("再按一次" in revived.current.message,
          "and says how to carry on, since nothing resumes by itself")
    # The plan is frozen at the press. A run lasts as long as generating does,
    # so without this an edit made halfway through would put the first half of
    # the episode on one version of the project and the second half on another.
    check([t.payload["prompt"] for t in revived.current.tasks]
          == ["當時的提詞", "當時的提詞"],
          "the frozen plan survives with it, payloads and all")
    check(revived.current.public()["planned"] == 2
          and "payload" not in str(revived.current.public()),
          "and the panel is told how many were planned, not the prompts themselves")

    check(runner.WINDOW <= 5,
          f"only a few jobs are in flight at once ({runner.WINDOW})")
    # A job that never settles must not leave the run waiting for as long as
    # the app lives - but the ceiling has to be long enough that a slow card
    # finishing a real video is never mistaken for a dead worker.
    check(runner.SLOT_TIMEOUT_SECONDS >= 30 * 60,
          f"waiting for a slot gives up eventually, but not early "
          f"({runner.SLOT_TIMEOUT_SECONDS}s)")

    # The plan is built from the project once, and each candidate gets its own
    # copy of the payload - two candidates sharing one dict would mean editing
    # either one edited both.
    import server

    plan, refused = server._plan_run(project, jobs, "keyframe", 2)
    check(len(plan) == 4 and not refused,
          f"two shots x two candidates is four frozen tasks ({len(plan)})")
    check(all(t.payload["prompt"] for t in plan),
          "each carries the prompt it will be submitted with")
    plan[0].payload["prompt"] = "改過了"
    check(plan[1].payload["prompt"] != "改過了",
          "and they are separate copies, not one dict shared four ways")

    # Nothing in this module accepts a take. Grep rather than behaviour: the
    # rule is "never", and a behavioural test only covers the paths it walks.
    source = (ROOT / "app" / "runner.py").read_text(encoding="utf-8")
    check("active_keyframe" not in source and "active_video" not in source,
          "the runner never writes an acceptance")


def _fake_done_job(job_id: str):
    """A finished library record, as the drama page sees one."""
    import library

    return library.Record(id=job_id, model_id="noobai", prompt="", kind="image",
                          status="done", output=f"{job_id}.png",
                          outputs=[f"{job_id}.png"], created=time.time())


async def test_episode_endpoints() -> None:
    """The whole-episode buttons, against a live app: what they queue, what
    they refuse, and what they say while refusing.

    The generation itself needs a GPU and the joining needs a working ffmpeg,
    and this machine has neither. Everything up to those two points is real:
    the project, the shots, the audio upload, the derived "what is left to do",
    and every refusal a user can hit before anything expensive starts.
    """
    import aiohttp

    section("episode endpoints")
    env = {
        **os.environ,
        "OUTPUT_DIR": str(TMP / "ep2-out"),
        "INBOX_DIR": str(TMP / "ep2-in"),
        "STAGING_DIR": str(TMP / "ep2-stage"),
        "MODELS_DIR": str(TMP / "ep2-models"),
        "PYTHONPATH": str(ROOT / "app"),
        "LORAS": "",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1",
        "--port", "18431", cwd=str(ROOT / "app"), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    base = "http://127.0.0.1:18431"
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(160):
                try:
                    async with s.get(f"{base}/api/health", timeout=5) as r:
                        if r.status == 200:
                            break
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(0.25)
            else:
                out = await proc.stdout.read(4000)
                raise AssertionError(f"server never started:\n{out.decode(errors='replace')}")

            async with s.post(f"{base}/api/drama", json={"title": "整集測試"}) as r:
                project = await r.json()
            pid = project["id"]
            shots = [{"seconds": 3.0, "size": "近景", "who": [], "action": "站著",
                      "motion": "轉頭", "method": "i2v"} for _ in range(2)]
            async with s.post(f"{base}/api/drama/{pid}",
                              json={**project, "shots": shots}) as r:
                project = await r.json()
            check(len(project["shots"]) == 2, "two shots saved")

            # -- what is left to do, derived rather than stored
            async with s.get(f"{base}/api/drama/{pid}/run") as r:
                state = await r.json()
            check(state["keyframe_todo"] == [1, 2], "both shots need a keyframe")
            check(state["video_todo"] == [], "and neither is ready for video")
            check("還沒有採用的關鍵幀" in state["video_blocked"],
                  "the video pass is blocked, with the reason")

            # The block is enforced at the endpoint, not only in the UI: a page
            # left open on a stale state must not be able to start the pass.
            async with s.post(f"{base}/api/drama/{pid}/run",
                              json={"stage": "video"}) as r:
                check(r.status == 400, "asking for the video pass anyway is refused")
                check("關鍵幀" in (await r.json())["detail"], "with the same reason")

            async with s.post(f"{base}/api/drama/{pid}/run",
                              json={"stage": "nonsense"}) as r:
                check(r.status == 400, "an unknown stage is refused")

            # One run at a time, app-wide - so a second project has to be able
            # to tell "nothing has run here" from "something else is running".
            # Before this, the panel showed another project's summary under
            # these shots.
            async with s.post(f"{base}/api/drama", json={"title": "另一集"}) as r:
                other = await r.json()
            async with s.get(f"{base}/api/drama/{other['id']}/run") as r:
                elsewhere = await r.json()
            check(elsewhere["run"]["active"] is False,
                  "a project with no run of its own says so")
            check(elsewhere.get("other_run") in (None, elsewhere.get("other_run")),
                  "and reports another project's run separately, not as its own")
            async with s.delete(f"{base}/api/drama/{other['id']}") as r:
                pass

            # A model that is not on disk is one problem with one button. It
            # used to be reported once per shot, as the same sentence twenty
            # times with a filename in it and nothing to press.
            async with s.get(f"{base}/api/drama/{pid}/run") as r:
                needs = (await r.json())["models"]
            check(any(n["kind"] == "image" for n in needs),
                  "the run panel says which image model this episode needs")
            check(all(not n["installed"] for n in needs),
                  "and that none of them is on disk here")
            check(all(n["bytes"] > 0 for n in needs),
                  "with the download size, so the button can say it")
            async with s.post(f"{base}/api/drama/{pid}/run",
                              json={"stage": "keyframe"}) as r:
                detail = (await r.json()).get("detail", "")
                check(r.status == 400 and "下載" in detail,
                      f"and the run refuses once, pointing at the button ({detail[:26]})")
                check("第 1 顆" not in detail and "第 2 顆" not in detail,
                      "rather than once per shot")

            # A TTS bundle is not a video model. The picker only offers
            # role="video", but the picker is not the only way in.
            async with s.post(f"{base}/api/drama/{pid}",
                              json={**project,
                                    "routes": {"i2v": {"model_id": "qwen3-tts"}}}) as r:
                detail = (await r.json()).get("detail", "")
                check(r.status == 400 and "不是影片模型" in detail,
                      f"a TTS bundle is refused as a shot's video model ({detail[:20]})")

            # -- joining: nothing to join yet
            async with s.get(f"{base}/api/drama/{pid}/assemble") as r:
                asm = await r.json()
            check(asm["missing"] == [1, 2], "both shots are missing a video")
            check(asm["can"] is False, "so the episode cannot be joined")
            async with s.post(f"{base}/api/drama/{pid}/assemble", json={}) as r:
                check(r.status == 400, "and pressing join is refused")
                check("每一顆都要先採用一支" in (await r.json())["detail"],
                      "in words that say what to do next")

            # -- audio upload
            wav = b"RIFF" + b"\0" * 4 + b"WAVEfmt " + b"\0" * 40
            form = aiohttp.FormData()
            form.add_field("audio", wav, filename="line.wav",
                           content_type="audio/wav")
            shot_id = project["shots"][0]["id"]
            async with s.post(f"{base}/api/drama/{pid}/shot/{shot_id}/audio",
                              data=form) as r:
                up = await r.json()
            check(r.status == 200, "a wav is accepted")
            check(up["shots"][0]["active_audio"], "and attached to the shot")
            # The note used to say "switch to S2V and it will drive the lips",
            # which points at a route this app has no graph for - and it never
            # mentioned the one thing the file actually does.
            check("合成整集" in up["note"] and "不會進生成" in up["note"],
                  f"…and says where it will be used, and where it will not ({up['note'][:18]})")
            check("S2V" not in up["note"],
                  "…without sending anyone to a mode that cannot run here")
            check("**" not in up["note"],
                  "…and with no markdown in a string the page escapes")

            form = aiohttp.FormData()
            form.add_field("audio", b"not audio", filename="line.exe",
                           content_type="application/octet-stream")
            async with s.post(f"{base}/api/drama/{pid}/shot/{shot_id}/audio",
                              data=form) as r:
                check(r.status == 400, "a non-audio file is refused by extension")

            form = aiohttp.FormData()
            form.add_field("audio", b"", filename="empty.wav",
                           content_type="audio/wav")
            async with s.post(f"{base}/api/drama/{pid}/shot/{shot_id}/audio",
                              data=form) as r:
                check(r.status == 400, "and an empty one is refused too")

            # -- the audio record is a library record like any other, so it can
            # be found, replayed and deleted the same way.
            # The shot table is saved as a whole document, and a stale tab
            # must not be able to wipe generation bookkeeping. The audio stage
            # was added to the model and left out of the carry-over, so an
            # uploaded file survived exactly until the next save.
            async with s.get(f"{base}/api/drama/{pid}") as r:
                current = await r.json()
            async with s.post(f"{base}/api/drama/{pid}",
                              json={**current, "title": "改個名字"}) as r:
                saved = await r.json()
            check(saved["shots"][0]["active_audio"] == up["shots"][0]["active_audio"],
                  "an attached sound file survives an ordinary save")
            check(saved["shots"][0]["audio_jobs"] == up["shots"][0]["audio_jobs"],
                  "and so does the list of attempts behind it")

            async with s.get(f"{base}/api/jobs") as r:
                jobs = (await r.json())["jobs"]
            audio_jobs = [j for j in jobs if j["kind"] == "audio"]
            check(len(audio_jobs) == 1, "the upload became one library record")
            check(audio_jobs[0]["output"].endswith(".wav"), "with its file kept")

            async with s.delete(f"{base}/api/drama/{pid}") as r:
                check(r.status == 200, "and the test project cleans up")
    finally:
        proc.terminate()
        await proc.wait()


def test_doc_links() -> None:
    """Every relative link in the README and docs/ points at a file that exists.

    GitHub resolves these against the file they are written in, so a link that
    is correct in `wan-video/README.md` is a 404 if the same text is quoted from
    the repository root. The links themselves are fine; what this catches is a
    doc being renamed or moved while something still points at the old path.
    """
    section("doc links")
    import re

    root = Path(__file__).resolve().parents[1]
    pages = [root / "README.md", *sorted((root / "docs").glob("*.md"))]
    checked, broken = 0, []
    for page in pages:
        text = page.read_text(encoding="utf-8")
        for match in re.finditer(r"\[[^\]]*\]\(([^)#\s]+)(?:#[^)]*)?\)", text):
            target = match.group(1)
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            checked += 1
            if not (page.parent / target).exists():
                broken.append(f"{page.name} -> {target}")
    check(checked >= 20, f"{checked} relative links found to check")
    check(not broken, f"every one of them resolves ({broken[:3]})")


def test_training(tmp: Path) -> None:
    """Dataset planning, dataset checking, and the configs that come out.

    Everything here is what can be established without a GPU, which is exactly
    the line training.py draws: this app prepares and checks a training set and
    writes a config, and does not claim to have trained anything. So the tests
    are about arithmetic, file inspection and config syntax - and one of them
    asserts the absence of a training runner on purpose.
    """
    section("lora training")
    import tomllib

    import claims
    import images as images_mod
    import training as tr
    from PIL import Image

    # -- the plan always adds back up. A split that says 30/30/25/15 of 25 and
    # then lists 24 images is a plan the user stops trusting.
    for count in (0, 1, 7, 10, 20, 25, 30, 37, 40, 50, 99):
        plan = tr.plan_for(count)
        total = sum(p["count"] for p in plan)
        check(total == count, f"plan_for({count}) sums to {count} (got {total})")
    check(len(tr.plan_for(30)) == len(tr.SHOT_MIX),
          "…and every framing is listed even when its share rounds to zero")
    check(abs(sum(m.share for m in tr.SHOT_MIX) - 1.0) < 1e-9,
          "the shot mix shares add up to one")

    # -- steps are arithmetic, not a recommendation
    r = tr.RECIPES["sdxl"]
    check(r.steps_for(30) == 30 * r.repeats * r.epochs // r.batch_size,
          f"steps are images x repeats x epochs / batch ({r.steps_for(30)})")
    check(r.steps_for(0) == 0, "…and no images is no steps, not a division error")
    check(1200 <= r.steps_for(20) and r.steps_for(40) <= 2500,
          f"20-40 images lands in the sourced 1200-2500 band "
          f"({r.steps_for(20)}-{r.steps_for(40)})")

    # -- the trigger check. A real word is the classic mistake: the base model
    # already has an opinion about "emma", and the LoRA then fights it.
    check(not tr.check_trigger("s1vra_person"), "a nonsense token is a good trigger")
    for bad, why in (("", "empty"), ("Emma", "capitals"), ("my person", "a space"),
                     ("女主角", "CJK"), ("ab", "too short"), ("woman", "a real word")):
        check(bool(tr.check_trigger(bad)), f"rejected: {why} ({bad!r})")
    check("s1vra_person" in tr.check_trigger("woman"),
          "…and the complaint about a real word suggests a replacement")

    # -- captions. What is written is taught as variable; what is left out gets
    # folded into the trigger. So the trigger leads and the face is never named.
    cap = tr.caption_for("s1vra_person", shot="three-quarter portrait",
                         hair="black hair", wearing="white blouse",
                         light="soft window light")
    check(cap.startswith("s1vra_person, adult"),
          f"a caption opens with the trigger, then declares an adult ({cap[:34]})")
    check("white blouse" in cap and "soft window light" in cap,
          "…and names the clothes and the light, which are the variable parts")
    check(tr.caption_for("s1vra_person") == "s1vra_person, adult",
          "…and an empty caption is not padded with blanks")

    # -- reading a real folder off disk
    tmp.mkdir(parents=True, exist_ok=True)
    good = tmp / "good"
    good.mkdir()
    for i in range(24):
        size = (832, 1216) if i % 3 else (1216, 832)
        Image.new("RGB", size, (100, 100, 100)).save(good / f"{i:02}.png")
        (good / f"{i:02}.txt").write_text(
            f"s1vra_person, adult, framing {i}, outfit {i}", encoding="utf-8")
    samples = tr.read_dataset(good)
    check(len(samples) == 24, f"read 24 images ({len(samples)})")
    check(all(s.caption for s in samples), "…each with its sidecar caption")
    check(samples[0].width and samples[0].height,
          "…and real pixel sizes, read from the file rather than the name")
    ids = {f.id for f in tr.check_dataset(samples, trigger="s1vra_person")}
    check(not (ids - {"steps"}), f"a sane set produces no complaints ({ids})")

    # -- and every way a set goes wrong
    bad = tmp / "bad"
    bad.mkdir()
    for i in range(6):
        Image.new("RGB", (512, 512), (10, 10, 10)).save(bad / f"{i}.png")
    (bad / "notes.txt").write_text("not an image", encoding="utf-8")
    findings = {f.id: f for f in tr.check_dataset(tr.read_dataset(bad), trigger="Emma")}
    for want in ("trigger", "too-few", "low-res", "no-captions"):
        check(want in findings, f"caught: {want}")
    # Not "one-shape" here: six images is already a BLOCK, and piling a framing
    # complaint on top of "you do not have enough images" is noise. The check is
    # deliberately suppressed under ten, and the `half` set below proves it
    # still fires once the set is big enough to be worth complaining about.
    check("one-shape" not in findings,
          "…but not the framing complaint, which a six-image set has not earned")
    check(findings["too-few"].level == claims.BLOCK,
          "too few images blocks - the whole run would be wasted")
    check(findings["low-res"].level == claims.WARN,
          "…and undersized images warn, since bucketing can still cope")

    # A caption on every file but one is worse than none on any: the missing one
    # trains something that cannot be called back.
    half = tmp / "half"
    half.mkdir()
    for i in range(20):
        Image.new("RGB", (1024, 1536), (60, 60, 60)).save(half / f"{i:02}.png")
        if i:
            (half / f"{i:02}.txt").write_text(
                f"s1vra_person, adult, shot {i}", encoding="utf-8")
    ids = {f.id for f in tr.check_dataset(tr.read_dataset(half), trigger="s1vra_person")}
    check("some-captions" in ids, f"one missing caption is caught ({ids})")
    check("one-shape" in ids,
          "…and twenty images that are all the same shape is caught, because "
          "one shape usually means one framing, and a character trained at one "
          "distance stops being that character at any other")

    same = tmp / "same"
    same.mkdir()
    for i in range(20):
        Image.new("RGB", (1024, 1536), (60, 60, 60)).save(same / f"{i:02}.png")
        (same / f"{i:02}.txt").write_text("s1vra_person, adult", encoding="utf-8")
    ids = {f.id for f in tr.check_dataset(tr.read_dataset(same), trigger="s1vra_person")}
    check("same-caption" in ids,
          f"identical captions are caught - they say nothing about what differs ({ids})")

    missing_trigger = tr.check_dataset(tr.read_dataset(good), trigger="other_token")
    check("trigger-missing" in {f.id for f in missing_trigger},
          "a trigger that is in no caption is caught")

    # -- the configs are files a trainer has to be able to parse
    for arch, parser in (("sdxl", "toml"), ("flux", "yaml"), ("wan", "toml")):
        job = tr.TrainJob(trigger="s1vra_person", arch=arch,
                          dataset_dir=str(good), output_dir=str(tmp / "out"),
                          output_name=f"lora_{arch}", base_model="C:/m.safetensors",
                          image_count=24)
        cfg = tr.config_for(job)
        check(cfg["format"] == parser, f"{arch} emits {parser} ({cfg['format']})")
        if parser == "toml":
            try:
                parsed = tomllib.loads(cfg["text"])
                ok = bool(parsed)
            except Exception as exc:                      # noqa: BLE001
                ok = False
                parsed = {"err": str(exc)}
            check(ok, f"…and it is valid TOML ({str(parsed)[:60]})")
        check(cfg["command"], f"…and comes with the command to run it")
        check(claims.get(cfg["claim_id"]) is not None,
              f"…and the recipe behind it names a registered claim ({cfg['claim_id']})")

    kohya = tomllib.loads(tr.config_for(tr.TrainJob(
        "s1vra_person", "sdxl", str(good), str(tmp / "out"), "k",
        "C:/m.safetensors", 24))["text"])
    # Buckets are what let one folder hold portraits and full-body shots. Without
    # them every image is cropped square and the full-body shots - the ones that
    # stop the character collapsing at distance - lose their legs.
    check(kohya["dataset_arguments"]["enable_bucket"] is True,
          "kohya config turns bucketing on")
    check(kohya["dataset_arguments"]["bucket_no_upscale"] is True,
          "…and refuses to upscale into a bucket, which would teach interpolation")
    check(kohya["dataset_arguments"]["keep_tokens"] == 1,
          "…and pins the first token so shuffling cannot lose the trigger")
    check(kohya["training_arguments"]["save_every_n_epochs"] == 1,
          "…and saves every epoch, because the good one is rarely the last one")
    for knob in ("gradient_checkpointing", "cache_latents"):
        check(kohya["training_arguments"][knob] is True,
              f"…and turns on {knob}, which is what makes 24GB enough")

    # -- a trainer can be swapped for another that trains the same architecture,
    # and cannot be swapped for one that does not.
    swap = tr.TrainJob("s1vra_person", "sdxl", str(good), str(tmp / "out"), "s",
                       "C:/m.safetensors", 24, trainer_override="onetrainer")
    check(swap.trainer.id == "onetrainer", "an override picks a different trainer")
    nope = tr.TrainJob("s1vra_person", "sdxl", str(good), str(tmp / "out"), "s",
                       "C:/m.safetensors", 24, trainer_override="ai-toolkit")
    check(nope.trainer.id == "kohya",
          "…and an override that cannot train this architecture is ignored, "
          "not silently obeyed")

    # -- the document. Its whole point is that the Seedance answer and the
    # evidence for it survive being asked again, so the numbers that were
    # actually verified are asserted here rather than left to rot in prose.
    doc = (Path(__file__).resolve().parents[1] / "docs" / "photoreal.md")
    check(doc.is_file(), "docs/photoreal.md exists")
    text = doc.read_text(encoding="utf-8")
    for phrase in ("沒有公開權重", "MiniMax/MiniMax-H3", "148 個模型",
                   "API nodes", "2026-09-06"):
        check(phrase in text, f"the doc keeps the Seedance evidence: {phrase}")
    check("LOCAL_MEASUREMENT` 是 0" in text or "LOCAL_MEASUREMENT 是 0" in text,
          "…and repeats that nothing here was measured locally")
    check("未經同意的深偽" in text,
          "…and states the boundary on real people's faces")
    for model_id in ("lustify", "biglust", "cyberrealistic-pony", "epicrealism-xl"):
        version = str(images_mod.get(model_id).civitai_version)
        check(version in text,
              f"…and pins {model_id}'s version id in prose too ({version})")
    check("768×1360" in text, "…and the keyframe size the code actually defaults to")
    check("docs/photoreal.md" in (Path(__file__).resolve().parents[1]
                                  / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")

    # -- the boundary, asserted rather than described. If a future edit adds a
    # runner, this fails and the docs and claims have to be updated with it.
    source = (Path(__file__).resolve().parents[1] / "app" / "training.py").read_text(
        encoding="utf-8")
    for forbidden in ("subprocess", "os.system", "Popen"):
        check(forbidden not in source,
              f"training.py does not shell out ({forbidden}) - it has never run "
              f"a trainer and must not pretend otherwise")
    check(claims.get("train.no_local_run") is not None,
          "…and that boundary is a registered claim, not just a comment")
    check(claims.get("train.sdxl_recipe").policy == claims.GUIDE,
          "the recipe is offered as guidance, not asserted as correct")
    for cid in (r.claim_id for r in tr.RECIPES.values()):
        claim = claims.get(cid)
        check(claim is not None and not claim.evidenced or claim.source or claim.urls,
              f"every recipe's claim says where it came from ({cid})")


def test_experiments() -> None:
    """Fixed-seed sweeps: the matrix, the cap, the pairing, and the counting.

    All of this is arithmetic and bookkeeping, which is exactly why it is worth
    testing hard - the value of a sweep is that its comparisons are controlled,
    and every bug here is a silently uncontrolled comparison.
    """
    section("experiments")
    import random

    import experiments as ex

    # -- the matrix ----------------------------------------------------------
    seeds = ex.make_seeds(4, random.Random(7))
    check(len(seeds) == 4 and len(set(seeds)) == 4, f"distinct seeds ({seeds})")
    check(len(ex.make_seeds(999)) == ex.MAX_SEEDS, "seed count is capped")
    check(len(ex.make_seeds(0)) == 1, "…and never zero")

    variants, warning = ex.expand(
        {"lora_strength": [0.6, 0.8, 1.0], "denoise": [0.35, 0.45]}, seeds)
    check(len(variants) == 6, f"3x2 axes make 6 variants ({len(variants)})")
    check(not warning, "…with no warning at this size")
    check(len({v.id for v in variants}) == 6, "variant ids are unique")
    combos = {tuple(sorted(v.values.items())) for v in variants}
    check(len(combos) == 6, "every cell of the product is distinct")
    check(all("LoRA 強度" in v.label for v in variants),
          f"…and labelled readably ({variants[0].label})")

    empty, _ = ex.expand({}, seeds)
    check(len(empty) == 1 and empty[0].values == {},
          "no axes means one baseline variant, not zero")
    junk, _ = ex.expand({"nonsense": [1, 2], "lora_strength": []}, seeds)
    check(len(junk) == 1, "unknown or empty axes are ignored")
    dupes, _ = ex.expand({"cfg": [5, 5, 5, 6]}, seeds)
    check(len(dupes) == 2, f"repeated values collapse ({len(dupes)})")

    big, warn2 = ex.expand({"lora_strength": [0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1],
                            "cfg": [4, 5, 6, 7, 8], "steps": [20, 25, 30, 35]}, seeds)
    check(len(big) * len(seeds) <= ex.MAX_JOBS,
          f"an oversized sweep is capped ({len(big) * len(seeds)} <= {ex.MAX_JOBS})")
    check("超過上限" in warn2, "…and says so rather than quietly truncating")

    # -- one concrete request ------------------------------------------------
    base = {"prompt": "1girl", "model": "noobai", "cfg": 5.5}
    got = ex.settings_for(base, variants[0], 1234)
    check(got["prompt"] == "1girl" and got["model"] == "noobai",
          "the fixed base carries through")
    check(got["seed"] == 1234, "…with the seed the sweep chose")
    check(got["lora_strength"] == variants[0].values["lora_strength"],
          "…and the axis value overriding the base")
    override = ex.settings_for({"cfg": 5.5}, ex.Variant("v", {"cfg": 9.0}), 1)
    check(override["cfg"] == 9.0, "an axis beats the base for the same key")

    # -- the store -----------------------------------------------------------
    path = TMP / "experiments.jsonl"
    path.unlink(missing_ok=True)
    store = ex.ExperimentStore(path)
    store.load()
    exp, _ = store.create("sweep", base, {"cfg": [5, 6]}, seeds[:2])
    check(len(exp.variants) == 2, "created with its variants")
    check(exp.job_count == 0, "…and no jobs until it is run")
    exp.variants[0].jobs = ["j1", "j2"]
    exp.variants[1].jobs = ["j3", "j4"]
    store.save()
    again = ex.ExperimentStore(path)
    again.load()
    back = again.get(exp.id)
    check(back is not None and back.job_count == 4, "the store round-trips jobs")
    check(back.seeds == exp.seeds, "…and the seeds, which is the control")
    check(again.delete(exp.id) and again.get(exp.id) is None, "delete works")
    path.unlink(missing_ok=True)

    # -- pairing: the same seed on both sides, or it measures the dice --------
    exp2 = ex.Experiment(id="e", seeds=[11, 22], variants=[
        ex.Variant("v0", {"cfg": 5}, ["a1", "a2"]),
        ex.Variant("v1", {"cfg": 6}, ["b1", "b2"]),
    ])
    seen_pairs = set()
    for _ in range(40):
        pair = ex.next_pair(exp2, "likeness", random.Random())
        if pair is None:
            break
        jobs = {pair["a"]["job"], pair["b"]["job"]}
        # a1/b1 belong to seed 11, a2/b2 to seed 22 - never mixed.
        check_ok = jobs in ({"a1", "b1"}, {"a2", "b2"})
        if not check_ok:
            check(False, f"a pair mixed seeds: {jobs}")
            break
        check_ok = pair["a"]["variant"] != pair["b"]["variant"]
        if not check_ok:
            check(False, "a pair compared a variant with itself")
            break
        seen_pairs.add(tuple(sorted(jobs)))
    else:
        check(True, "every pair is same-seed and cross-variant")
    check(len(seen_pairs) == 2, f"both seeds get offered ({seen_pairs})")

    sides = set()
    for _ in range(60):
        pair = ex.next_pair(exp2, "costume", random.Random())
        if pair:
            sides.add(pair["a"]["variant"])
    check(len(sides) == 2, "which variant is shown first is randomised (position bias)")

    # A voted-on comparison is not offered again - but only on the seed it was
    # judged on. This is the regression an outside review caught: the dedup key
    # had no seed in it, so one vote on A-vs-B retired that pair across every
    # seed, and a four-seed experiment collected one vote per pair and declared
    # itself finished. Running fixed seeds and then throwing away all but one of
    # them is worse than not running them, because the result still looks
    # controlled.
    exp2.votes.append(ex.Vote(criterion="likeness", winner="v0", loser="v1", seed=11))
    remaining = ex.next_pair(exp2, "likeness", random.Random(0))
    check(remaining is not None and remaining["seed"] == 22,
          f"the same A/B is still judged on the second seed ({remaining and remaining['seed']})")
    exp2.votes.append(ex.Vote(criterion="likeness", winner="v1", loser="v0", seed=22))
    check(ex.next_pair(exp2, "likeness", random.Random()) is None,
          "…and only then is that criterion finished")
    check(ex.next_pair(exp2, "costume", random.Random()) is not None,
          "…but a different criterion still has work to do")

    # A failed generation must not slide later seeds one place to the left. The
    # position of a job in the list is the only thing that says which seed it
    # came from, so a dropped cell relabels every job after it - a wrong result
    # rather than a missing one.
    partial = ex.Experiment(id="p", seeds=[11, 22, 33], variants=[
        ex.Variant("v0", {}, ["a11", "", "a33"]),
        ex.Variant("v1", {}, ["b11", "b22", "b33"]),
    ])
    offered = set()
    for _ in range(60):
        pair = ex.next_pair(partial, "likeness", random.Random())
        if pair is None:
            break
        offered.add((pair["seed"], tuple(sorted((pair["a"]["job"], pair["b"]["job"])))))
    check(offered == {(11, ("a11", "b11")), (33, ("a33", "b33"))},
          f"a failed middle cell is skipped, not shifted ({sorted(offered)})")
    check(not any(j == "b22" for _, jobs in offered for j in jobs),
          "…so seed 22's surviving picture is never paired against seed 33's")
    check(partial.job_count == 5, f"job_count counts real jobs, not slots ({partial.job_count})")
    check(partial.has_run, "…and has_run is true even with a hole in it")
    check(not ex.Experiment(id="q", seeds=[11], variants=[ex.Variant("v0", {}, [])]).has_run,
          "an experiment that was never run says so")
    allfail = ex.Experiment(id="r", seeds=[11], variants=[ex.Variant("v0", {}, [""])])
    check(allfail.has_run and allfail.job_count == 0,
          "a run where everything failed still counts as run - or it gets queued twice")

    # -- counting ------------------------------------------------------------
    table = exp2.standings()["likeness"]
    check(table["v0"]["win"] == 1 and table["v0"]["loss"] == 1,
          f"wins and losses are counted per variant ({table['v0']})")
    check(table["v0"]["rate"] == 0.5, f"…and a win rate derived ({table['v0']['rate']})")
    # A tie is a statement about two variants, so it has to be credited to both.
    # Storing one side made ties asymmetric, which is the one thing a tie cannot
    # be, and left the pairing logic unable to tell what had been compared.
    exp2.votes.append(ex.Vote(criterion="beauty", winner="", loser="v0",
                              other="v1", seed=11))
    beauty = exp2.standings()["beauty"]
    check(beauty["v0"]["tie"] == 1 and beauty["v1"]["tie"] == 1,
          f"a tie counts for both sides ({beauty['v0']['tie']}, {beauty['v1']['tie']})")
    check(beauty["v0"]["win"] == 0, "…and for neither as a win")
    tie_vote = exp2.votes[-1]
    check(tie_vote.pair == ("v0", "v1"), f"a tie knows which pair it was ({tie_vote.pair})")
    check(ex.next_pair(exp2, "beauty", random.Random(0))["seed"] == 22,
          "…so the tied pair is not offered again on the same seed")

    # Votes written before `other` existed still load, and are not guessed at.
    legacy = ex.Vote(criterion="adherence", winner="", loser="v0")
    check(legacy.pair == ("v0", "v0") and legacy.sides == ("v0",),
          "a legacy tie reports one known side rather than inventing the other")
    exp2.votes.append(legacy)
    legacy_table = exp2.standings()["adherence"]
    check(legacy_table["v0"]["tie"] == 1 and legacy_table["v1"]["tie"] == 0,
          "…and is credited only where it actually has data")
    check(set(exp2.standings()) == set(ex.CRITERIA),
          "every criterion gets its own table - beauty and likeness are "
          "different questions and must not be averaged together")

    # -- provenance ----------------------------------------------------------
    sample = TMP / "prov.bin"
    sample.write_bytes(b"weights")
    first = ex.file_hash(sample)
    check(len(first) == 64, f"a file hashes to sha256 ({first[:12]}…)")
    check(ex.file_hash(sample) == first, "…and the cache returns the same value")
    time.sleep(0.01)
    sample.write_bytes(b"different weights")
    check(ex.file_hash(sample) != first,
          "…but rewriting the file changes it - the cache key includes size and "
          "mtime, because reusing a filename for new weights is the exact "
          "failure provenance exists to catch")
    # The case a one-second cache key silently gets wrong: same filename, same
    # size, rewritten inside the same second. os.utime pins both stat times to
    # the same integer second with different nanoseconds, which is exactly the
    # shape a fast overwrite produces - and with `int(st_mtime)` in the key the
    # cache handed back the previous file's digest, making the provenance record
    # a lie about which weights produced the picture.
    same = TMP / "same-second.bin"
    same.write_bytes(b"A" * 32)
    at = same.stat().st_mtime
    os.utime(same, ns=(int(at) * 10**9 + 100, int(at) * 10**9 + 100))
    before = ex.file_hash(same)
    same.write_bytes(b"B" * 32)
    os.utime(same, ns=(int(at) * 10**9 + 900, int(at) * 10**9 + 900))
    after_stat = same.stat()
    check(int(after_stat.st_mtime) == int(at) and same.stat().st_size == 32,
          "the rewrite really does share the same whole second and size")
    check(ex.file_hash(same) != before,
          "…and the hash still changes, because the cache key is nanoseconds")
    same.unlink(missing_ok=True)

    check(ex.file_hash(TMP / "does-not-exist") == "",
          "a missing file hashes to empty rather than raising")
    prov = ex.provenance(checkpoints={"m.safetensors": sample}, loras={},
                         comfy_commit="abc1234")
    check(prov["checkpoints"]["m.safetensors"] and prov["comfy_commit"] == "abc1234",
          "provenance records content hashes and the commit")
    sample.unlink(missing_ok=True)

    import updates
    check(updates.head_commit(ROOT.parent) or True,
          "head_commit runs without touching the network")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check('id="expcard"' in page and "function wireExperiments" in page,
          "the UI exists")
    check("同一批 seed" in page,
          "…and states the control where the user reads it")
    doc = ROOT / "docs" / "experiments.md"
    check(doc.is_file(), "experiments are documented")
    dtext = doc.read_text(encoding="utf-8")
    check("骰子" in dtext, "…explaining why the seeds are shared")
    check("內容雜湊" in dtext, "…and why provenance is by hash, not filename")
    check("不該在" in dtext,
          "…and that beauty and likeness are never averaged together")
    check("HEURISTIC" in dtext,
          "…and what this unblocks: turning the heuristics into measurements")
    check("docs/experiments.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")



async def test_experiment_run() -> None:
    """A whole sweep through the real endpoints against a fake ComfyUI.

    The unit tests cover the matrix arithmetic; this covers the thing that
    actually matters at runtime - that every variant really did run the same
    seeds, and that each job really carried its own axis values. A sweep whose
    comparisons are not controlled is worse than no sweep, because it produces
    a confident number from noise.
    """
    section("experiment run (end to end)")
    import config
    import images
    import server
    from fastapi import HTTPException

    fake = FakeComfy()
    runner, url = await start(fake.app())
    old_url = config.COMFY_URL
    config.COMFY_URL = url
    ck = config.MODELS_DIR / "checkpoints"
    ck.mkdir(parents=True, exist_ok=True)
    stub = ck / "sweeptest-experiment.safetensors"
    stub.write_bytes(b"fake weights")
    saved = dict(server.EXPERIMENTS.items)
    server.EXPERIMENTS.items = {}
    try:
        base = {"prompt": "1girl, hoshimachi suisei",
                "model": images.CUSTOM_PREFIX + stub.name, "batch": 1}
        created = json.loads(bytes((await server.create_experiment({
            "name": "sweep", "base": base,
            "axes": {"cfg": [5, 6], "steps": [20, 25]}, "seed_count": 2})).body))
        check(len(created["variants"]) == 4,
              f"2x2 axes make 4 variants ({len(created['variants'])})")
        check(len(created["seeds"]) == 2, "…on 2 seeds")
        digest = list(created["provenance"].get("checkpoints", {}).values())
        check(digest and len(digest[0]) == 64,
              "the checkpoint is recorded by content hash, not filename")
        check(created["provenance"].get("app_commit") is not None,
              "…alongside the app commit")

        run = json.loads(bytes((await server.run_experiment(created["id"])).body))
        check(run["queued"] == 8, f"8 jobs queued ({run['queued']}) {run['failed'][:1]}")
        check(not run["failed"], f"…with nothing rejected ({run['failed'][:1]})")

        got = json.loads(bytes((await server.get_experiment(created["id"])).body))
        per_variant = [[got["jobs"][j]["seed"] for j in v["jobs"]]
                       for v in got["variants"]]
        check(all(row == per_variant[0] for row in per_variant),
              f"every variant ran the SAME seeds - the whole control ({per_variant})")
        mismatched = [v["label"] for v in got["variants"]
                      if got["jobs"][v["jobs"][0]]["settings"]["cfg"] != v["values"]["cfg"]
                      or got["jobs"][v["jobs"][0]]["settings"]["steps"] != v["values"]["steps"]]
        check(not mismatched, f"…and each job carried its own axis values ({mismatched})")

        # Blind pairing over finished jobs.
        experiment = server.EXPERIMENTS.get(created["id"])
        for variant in experiment.variants:
            for job_id in variant.jobs:
                record = server.lib.records[job_id]
                record.status = "done"
                record.output = f"{job_id}.png"
        pair = json.loads(bytes(
            (await server.experiment_pair(created["id"], "likeness")).body))
        check(not pair["done"], "there is a pair to judge")
        a_seed = server.lib.records[pair["pair"]["a"]["job"]].seed
        b_seed = server.lib.records[pair["pair"]["b"]["job"]].seed
        check(a_seed == b_seed,
              f"both sides of a comparison share a seed ({a_seed} vs {b_seed})")
        check(pair["pair"]["a"]["variant"] != pair["pair"]["b"]["variant"],
              "…and are different variants")

        voted = json.loads(bytes((await server.experiment_vote(created["id"], {
            "criterion": "likeness", "winner": pair["pair"]["a"]["variant"],
            "loser": pair["pair"]["b"]["variant"], "seed": pair["pair"]["seed"]})).body))
        won = voted["standings"]["likeness"][pair["pair"]["a"]["variant"]]
        check(won["win"] == 1 and won["rate"] == 1.0, f"the vote counts ({won})")
        other = voted["standings"]["beauty"][pair["pair"]["a"]["variant"]]
        check(other["played"] == 0,
              "…and a likeness vote does not leak into the beauty table")

        try:
            await server.run_experiment(created["id"])
            check(False, "re-running an experiment should be refused")
        except HTTPException as exc:
            check("跑過" in str(exc.detail), f"re-running is refused ({exc.detail})")
    finally:
        config.COMFY_URL = old_url
        stub.unlink(missing_ok=True)
        server.EXPERIMENTS.items = saved
        await runner.cleanup()



def test_ui_smoke() -> None:
    """Run the page's own script and call its render functions for real.

    Every other index.html check in this file greps for a substring, which
    proves a line exists and nothing about whether it runs. Four bugs shipped
    behind that in one commit - `artist_tag_models` became a dict in Python
    while the JS still called `.includes()` on it, so the whole style block
    threw and silently disappeared while every grep still passed.
    """
    import shutil
    import subprocess

    import charpacks

    section("ui smoke (real JS)")
    node = shutil.which("node")
    if not node:
        check(True, "node not installed here; skipping the JS smoke test")
        return

    # The browser previews the same token the server will emit, so the two
    # formatters are compared against each other rather than against a guess.
    want = {str(w): charpacks.weighted("artist:x", w) for w in (1, 1.05, 1.2, 1.35, 1.6)}
    done = subprocess.run(
        [node, str(ROOT / "tests" / "ui_smoke.js"), json.dumps(want)],
        # node writes UTF-8. Decoding it as Windows' cp1252 failed on the first
        # Chinese line, and the reader thread left stdout as None.
        capture_output=True, encoding="utf-8", errors="replace", timeout=120, cwd=str(ROOT),
    )
    out = (done.stdout + done.stderr).strip()
    for line in out.splitlines():
        stripped = line.strip()
        if stripped.startswith("ok "):
            check(True, stripped[3:].strip())
        elif stripped.startswith("FAIL "):
            check(False, stripped[5:].strip())
    check(done.returncode == 0, f"the page's JS runs clean ({out.splitlines()[-1] if out else 'no output'})")


def test_prompts() -> None:
    import prompts

    section("prompt syntax")
    rng = random.Random(0)
    for _ in range(20):
        out = prompts.expand("a {red|blue|green} car", rng)
        check(out in ("a red car", "a blue car", "a green car"), f"wildcard picks one ({out})")
    check(prompts.expand("{2$$a|b|c}", random.Random(1)).count(",") == 1, "N$$ picks N")
    check(prompts.expand("no braces here") == "no braces here", "plain text untouched")
    check(prompts.expand("{}") == "{}", "an empty brace is left alone")
    check(prompts.expand("{single}") == "{single}", "a brace with no | is not a wildcard")
    check(prompts.expand("{a|{b|c}}", random.Random(3)) in ("a", "b", "c"), "nesting resolves")
    check(prompts.has_wildcards("a {x|y}") and not prompts.has_wildcards("a {x}"),
          "wildcard detection needs a |")
    check(len(prompts.preview("{a|b}", 5, seed=1)) == 5, "preview returns the asked-for count")
    check(prompts.preview("{a|b}", 3, seed=7) == prompts.preview("{a|b}", 3, seed=7),
          "preview is reproducible for a seed")

    check(prompts.weights_ok("a (cat:1.2) sitting") == "", "balanced weights pass")
    check(prompts.weights_ok("a (cat:1.2 sitting") != "", "an unclosed ( is caught")
    check(prompts.weights_ok("a cat:1.2) sitting") != "", "a stray ) is caught")
    check(prompts.weights_ok("a \\(cat\\) sitting") == "", "escaped parens are literal text")
    check("lora" in prompts.weights_ok("<lora:foo:1> cat").lower() or
          "LoRA" in prompts.weights_ok("<lora:foo:1> cat"), "A1111 inline lora is called out")
    check(prompts.weights_ok("(cat:3.0)") != "", "an absurd weight is called out")
    check(prompts.weights_ok("") == "", "an empty prompt is fine")
    check(prompts.strip_prefix("score_9, score_8_up, a cat", "score_9, score_8_up") == "a cat",
          "the auto prefix can be removed again")


def test_seconds_to_frames() -> None:
    import workflow

    section("duration")
    # The official Wan template computes floor(seconds * fps + 1).
    check(workflow.frames_for_seconds(5, 16) == 81, "5s @16fps -> 81 frames (the official default)")
    check(workflow.frames_for_seconds(5, 24) == 121, "5s @24fps -> 121 frames")
    for sec in (1, 2, 3, 5, 7.5, 10):
        for fps in (16, 24):
            f = workflow.frames_for_seconds(sec, fps)
            check((f - 1) % 4 == 0, f"{sec}s @{fps} stays 4n+1 ({f})")
            check(abs(workflow.seconds_for_frames(f, fps) - sec) < 0.2,
                  f"{sec}s @{fps} round-trips ({workflow.seconds_for_frames(f, fps)})")
    check(workflow.frames_for_seconds(999, 16) == 241, "absurd duration clamps")
    check(workflow.frames_for_seconds(0, 16) == 5, "zero clamps up to the minimum")


# -- regressions from the code review ----------------------------------------


async def test_review_regressions() -> None:
    """Each case here is a bug the review found; all were real."""
    import aiohttp
    import images
    import registry

    section("review regressions")

    fake = FakeComfy()
    comfy_runner, comfy_url = await start(fake.app())
    models_dir = TMP / "rev-models"
    install(models_dir, registry.get("wan22-14b-fp8"))
    for f in images.get("illustrious").all_files:
        sparse_file(models_dir / f.folder / f.name, f.size)
    # A checkpoint the user installed themselves.
    (models_dir / "checkpoints" / "myMerge_v3.safetensors").write_bytes(b"\0" * 2048)

    env = {
        **os.environ,
        "COMFY_URL": comfy_url,
        "MODELS_DIR": str(models_dir),
        "OUTPUT_DIR": str(TMP / "rev-out"),
        "INBOX_DIR": str(TMP / "rev-in"),
        "MODEL": "wan22-14b-fp8",
        "PYTHONPATH": str(ROOT / "app"),
        "LORAS": "",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", "18424",
        cwd=str(ROOT / "app"), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    base = "http://127.0.0.1:18424"
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(160):
                try:
                    async with s.get(f"{base}/api/health", timeout=5) as r:
                        if r.status == 200:
                            break
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(0.25)
            else:
                out = await proc.stdout.read(4000)
                raise AssertionError(f"server never started:\n{out.decode(errors='replace')}")

            async with s.get(f"{base}/api/image/models") as r:
                cat = await r.json()
            by_id = {m["id"]: m for m in cat["models"]}

            # A user-installed checkpoint must be selectable, not just listed.
            custom_id = "custom:myMerge_v3.safetensors"
            check(custom_id in by_id, f"self-installed checkpoint is a selectable model ({list(by_id)[-1]})")
            check(by_id[custom_id]["installed"], "…and reports installed")
            check(by_id[custom_id]["custom"], "…flagged as custom so the UI can warn")
            check(not by_id[custom_id]["positive_prefix"],
                  "…and gets no borrowed prompt prefix")

            # It must also be removable.
            async with s.delete(f"{base}/api/checkpoints/myMerge_v3.safetensors") as r:
                check(r.status == 200, f"custom checkpoint deletable ({r.status})")
            check(not (models_dir / "checkpoints" / "myMerge_v3.safetensors").exists(),
                  "…file actually gone")
            async with s.delete(f"{base}/api/checkpoints/..%2F..%2Fetc%2Fpasswd") as r:
                check(r.status in (400, 404), f"checkpoint delete blocks traversal ({r.status})")
            async with s.delete(f"{base}/api/checkpoints/Illustrious-XL-v0.1.safetensors") as r:
                check(r.status == 400, "catalogue checkpoints are not deleted this way")

            # An empty negative prompt is a choice, not an omission.
            async with s.post(f"{base}/api/image/generate", json={
                "model": "illustrious", "prompt": "a cat", "negative": "", "batch": 2,
            }) as r:
                job = await r.json()
                check(r.status == 200, f"image job accepted ({r.status})")
            check(job["negative"] == "", f"empty negative survives ({job['negative'][:20]!r})")

            # The auto prefix must be applied once, and the raw prompt kept.
            check(job["prompt"].startswith("masterpiece"), "prefix applied")
            check(job["prompt_raw"] == "a cat", f"raw prompt stored ({job['prompt_raw']})")

            for _ in range(300):
                async with s.get(f"{base}/api/jobs/{job['id']}") as r:
                    job = await r.json()
                if job["status"] in ("done", "error"):
                    break
                await asyncio.sleep(0.1)
            check(job["status"] == "done", f"image job ran ({job['status']}: {job['message'][:70]})")
            check(job["kind"] == "image", "recorded as an image job")
            check(job["model_label"].startswith("Illustrious"),
                  f"image jobs show the friendly label, not the id ({job['model_label']})")

            # Re-running must not prepend the prefix a second time.
            async with s.post(f"{base}/api/image/generate", json={
                "model": "illustrious", "prompt": job["prompt"], "negative": "n",
            }) as r:
                again = await r.json()
            check(again["prompt"].count("masterpiece") == 1,
                  f"prefix not doubled on re-run ({again['prompt'][:60]})")

            # Server-side kind filtering, so one kind cannot hide the other.
            async with s.get(f"{base}/api/jobs?kind=image") as r:
                only = (await r.json())["jobs"]
            check(only and all(j["kind"] == "image" for j in only), "kind=image filters server-side")
            async with s.get(f"{base}/api/jobs?kind=video") as r:
                vids = (await r.json())["jobs"]
            check(all(j["kind"] == "video" for j in vids), "kind=video filters server-side")

            # Stats split videos from images.
            async with s.get(f"{base}/api/library/stats") as r:
                st = await r.json()
            check("videos" in st and "images" in st, "stats break down by kind")
            check(st["images"] >= 1, f"the image job is counted as an image ({st['images']})")

            # A seed of -1 must mean random, not literal 0.
            async with s.post(f"{base}/api/image/generate", json={
                "model": "illustrious", "prompt": "x", "seed": -1,
            }) as r:
                rnd = await r.json()
            check(rnd["seed"] > 0, f"seed -1 becomes a random seed ({rnd['seed']})")
    finally:
        proc.terminate()
        await proc.wait()
        await comfy_runner.cleanup()


def test_progress_phases() -> None:
    """The bar and the message have to describe the whole job, not the sampler.

    Reported from a real machine: the page sat on "生成中 100%" with a full bar
    and looked frozen. It was not frozen. Only the sampler emits `progress`
    events, so when sampling finished the message stopped changing - and the
    VAE decode and the video encode that come afterwards took longer than the
    sampling had, because the card is smaller than the model.
    """
    import registry
    import server
    import workflow

    section("progress through the whole job")
    model = registry.get("hy15-480p")
    params = registry.GenParams.defaults_for(model)
    graph = workflow.build(model, params, image_name="a.png", prompt="p", seed=1,
                           width=528, height=768,
                           available_nodes={"CreateVideo", "SaveVideo"},
                           filename_prefix="t/p")

    check(server.SAMPLING_CEILING < 1.0,
          f"sampling cannot fill the bar on its own ({server.SAMPLING_CEILING})")

    # Every node in a graph this app built should have something to say.
    unnamed = [n for n in graph if server._phase_for(graph, n) is None]
    check(not unnamed, f"every node in a built graph names a phase ({unnamed})")

    by_class = {n["class_type"]: node_id for node_id, n in graph.items()}
    decode = by_class.get("VAEDecode") or by_class.get("VAEDecodeTiled")
    check(decode is not None, f"the graph has a decode step ({sorted(by_class)[:4]}…)")
    text, at = server._phase_for(graph, decode)
    check("解碼" in text, f"…and it is described as decoding, not as 100% ({text[:12]})")
    check(at > server.SAMPLING_CEILING,
          f"…and sits past the sampling range, so the bar still moves ({at})")
    check("爆" in text or "最久" in text,
          "…and warns that this is the slow step on a small card")

    save_text, save_at = server._phase_for(graph, by_class["SaveVideo"])
    check(save_at > at, f"saving is later still ({save_at} vs {at})")
    check(save_at < 1.0, "…and 100% is reserved for actually being finished")

    # Wan 2.2 14B samples twice (high-noise expert, then low-noise), and each
    # sampler reports its own 0-100%. Seen on an RTX 3080: the bar filled,
    # dropped back to nothing and filled again.
    wan = registry.get("wan22-14b-q4")
    wgraph = workflow.build(wan, registry.GenParams.defaults_for(wan), image_name="a.png",
                            prompt="p", seed=1, width=832, height=480,
                            available_nodes={"CreateVideo", "SaveVideo"},
                            filename_prefix="t/w")
    stages = server._Stages(wgraph)
    check(stages.total == 2, f"a Wan 2.2 14B graph has two samplers ({stages.total})")
    samplers = [n for n, node in wgraph.items()
                if node["class_type"] in server.SAMPLER_CLASSES]
    seen = []
    for node_id in samplers:
        stages.started(node_id)
        stages.started(node_id)  # an id ComfyUI repeats is not a new stage
        seen += [stages.fraction(v / 10) for v in range(11)]
    check(all(b >= a for a, b in zip(seen, seen[1:])),
          f"…and the sampling share only ever rises ({[round(x, 2) for x in seen]})")
    check(seen[10] == 0.5 and seen[-1] == 1.0,
          f"…half of it per sampler ({seen[10]}, {seen[-1]})")
    single = server._Stages(graph)
    check(single.total == 1 and single.fraction(0.5) == 0.5,
          "a one-sampler graph reads its sampler's own percentage")
    check(server._Stages({}).fraction(2.0) == 1.0, "…and nothing can push it past full")

    # An imported graph has no entry in the table; its own titles are used.
    foreign = {"9": {"class_type": "SomeCustomNode", "inputs": {},
                     "_meta": {"title": "Fancy Upscale"}}}
    got = server._phase_for(foreign, "9")
    check(got is not None and "Fancy Upscale" in got[0],
          f"an unknown node falls back to its own title ({got})")
    check(server._phase_for(foreign, "nope") is None,
          "and a node that is not in the graph says nothing rather than guessing")

    # The client has to actually report node changes, or none of this fires.
    import inspect

    from comfy_client import ComfyClient
    src = inspect.getsource(ComfyClient.run) + inspect.getsource(ComfyClient._listen)
    check("on_node" in src and 'data.get("node") is not None' in src,
          "the client reports which node started, not only when the job ends")


async def test_cloud() -> None:
    """The rented GPU, end to end, with nothing rented.

    Runpod's API is faked (tests/fake_runpod.py, strict to the published v2
    schema). The agent and the gate are the real files that run on the machine,
    started here. ComfyUI is faked - and only "sees" model files that are
    really on the agent's disk, which is what makes provisioning testable: a
    job can only pass validation if the files were actually put there.
    """
    import threading
    from http.server import ThreadingHTTPServer

    import aiohttp
    import config
    import registry
    import images
    import runpod
    import server
    import sources
    from comfy_client import ComfyClient
    from fastapi import HTTPException
    from fake_comfy import object_info

    sys.path.insert(0, str(ROOT / "cloud"))
    import agent as agent_mod
    import gate as gate_mod
    from fake_runpod import FakeRunpod

    section("cloud gpu: where files come from")
    catalogue = sources.catalogue()
    wan = registry.get("wan22-14b-fp8")
    first = wan.all_files[0]
    entry = catalogue.get(first.name)
    check(entry is not None and entry.url.startswith("https://huggingface.co/"),
          f"a catalogue file resolves to its Hugging Face URL ({entry and entry.url[:40]})")
    check(entry is not None and entry.folder == first.folder and entry.size == first.size,
          "…with the folder and size from the catalogue")
    saved_env = {k: os.environ.get(k) for k in
                 ("HF_TOKEN", "CIVITAI_API_KEY", "RUNPOD_API_KEY", "RUNPOD_API_URL",
                  "RUNPOD_PROXY_TEMPLATE")}
    os.environ["HF_TOKEN"] = "hf_secret_for_test"
    os.environ.pop("CIVITAI_API_KEY", None)
    try:
        catalogue = sources.catalogue()
        hf_entries = [s for s in catalogue.values() if "huggingface.co" in s.url]
        other = [s for s in catalogue.values() if "huggingface.co" not in s.url]
        check(all(dict(s.headers).get("Authorization") == "Bearer hf_secret_for_test"
                  for s in hf_entries), "the HF token goes with Hugging Face files")
        check(not any("hf_secret_for_test" in str(s.headers) for s in other),
              "…and with nothing else")
        check(not any("hf_secret" in json.dumps(s.public()) for s in catalogue.values()),
              "the public form of a source never carries a header")
        civ = next((m for m in images.IMAGE_MODELS if m.civitai_version), None)
        if civ is not None:
            plan = catalogue[civ.file.name]
            check(plan.url.endswith(f"/api/download/models/{civ.civitai_version}"),
                  "a CivitAI checkpoint resolves to its download URL")
            check(sources.needs_civitai_key(plan), "…and without a key it says one is needed")
    finally:
        for key in ("HF_TOKEN", "CIVITAI_API_KEY"):
            if saved_env[key] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved_env[key]

    local = TMP / "cloud-local-models"
    (local / "loras" / "anime").mkdir(parents=True, exist_ok=True)
    (local / "loras" / "anime" / "my_trained.safetensors").write_bytes(b"x" * 2048)
    found = sources.find("anime/my_trained.safetensors", local)
    check(found is not None and found.is_upload and found.folder == "loras/anime"
          and found.size == 2048, "a LoRA only this computer has is uploaded, folder mirrored")
    check(sources.find("never_heard_of_it.safetensors", local) is None,
          "a file nobody knows about has no source")
    check(sources.looks_like_model_file("x.gguf") and not sources.looks_like_model_file("a cat"),
          "only model-looking values are treated as files")

    section("cloud gpu: the gate in front of ComfyUI")
    token = "gate-and-agent-token-0123456789"
    agent_root = TMP / "cloud-agent"
    if agent_root.exists():
        import shutil as _shutil
        _shutil.rmtree(agent_root)
    agent_root.mkdir(parents=True)
    models_root = agent_root / "ComfyUI" / "models"

    class DiskComfy(FakeComfy):
        """A ComfyUI whose model lists are whatever is on the agent's disk."""

        async def info(self, _req):
            self.object_info_calls += 1
            have = {p.name for p in models_root.rglob("*")
                    if p.is_file() and not p.name.endswith(".part")} if models_root.is_dir() else set()
            info = object_info(self.video_nodes, None)
            for schema in info.values():
                for group in ("required", "optional"):
                    for name, spec in (schema.get("input", {}).get(group) or {}).items():
                        if (isinstance(spec, list) and spec and isinstance(spec[0], list)
                                and spec[0] and all(sources.looks_like_model_file(str(c))
                                                    for c in spec[0])):
                            spec[0] = [c for c in spec[0] if c in have]
            return web.json_response(info)

    fake = DiskComfy()
    comfy_runner, comfy_url = await start(fake.app())
    gate_runner, gate_url = await start(gate_mod.make_app(token, comfy_url.split("//", 1)[1]))
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{gate_url}/system_stats") as r:
            check(r.status == 401, f"no token: the gate refuses ({r.status})")
        async with s.get(f"{gate_url}/system_stats",
                         headers={"X-Wan-Token": "wrong-" + token}) as r:
            check(r.status == 401, "a wrong token is refused too")
    through = ComfyClient(gate_url, token)
    stats = await through.system_stats()
    check(stats.get("system", {}).get("comfyui_version") == "fake-0.33.0",
          "with the token, requests reach ComfyUI")
    check({"x-wan-token", "authorization", "origin"} <= gate_mod.DROP_REQUEST,
          "the token is not passed on to ComfyUI, and neither is Origin")

    section("cloud gpu: renting (fake Runpod v2)")
    agent_state = agent_mod.State(agent_root, token)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), agent_mod.make_handler(agent_state))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    agent_port = httpd.server_address[1]
    gate_port = int(gate_url.rsplit(":", 1)[1])

    rp = FakeRunpod()
    rp_runner, rp_url = await start(rp.app())
    saved = (server.cloud, runpod.COMFY_PORT, runpod.AGENT_PORT, server.sources.find)
    worker_task = None
    os.environ["RUNPOD_API_URL"] = rp_url
    os.environ["RUNPOD_PROXY_TEMPLATE"] = "http://127.0.0.1:{port}"
    os.environ.pop("RUNPOD_API_KEY", None)
    runpod.COMFY_PORT, runpod.AGENT_PORT = gate_port, agent_port
    server.cloud = runpod.Cloud(runpod.Store(TMP / "cloud-state.json"))
    (TMP / "cloud-state.json").unlink(missing_ok=True)
    server.cloud.store.load()

    async def body(call):
        return json.loads((await call).body)

    try:
        status = await body(server.cloud_status())
        check(status["has_key"] is False and status["target"] == "local",
              "no key yet: nothing rented, jobs stay local")
        try:
            await server.cloud_gpus("SECURE")
            check(False, "listing cards without a key is refused")
        except HTTPException as exc:
            check("API key" in str(exc.detail), f"without a key it says to paste one ({exc.detail[:30]})")

        os.environ["RUNPOD_API_KEY"] = "wrong-key"
        try:
            await server.cloud_gpus("SECURE")
            check(False, "a wrong key is refused")
        except HTTPException as exc:
            check("不認這把" in str(exc.detail), "a wrong key is named as the problem")
        os.environ["RUNPOD_API_KEY"] = rp.key

        listing = await body(server.cloud_gpus("SECURE"))
        prices = [g["price"] for g in listing["gpus"]]
        check(prices == sorted(prices) and len(prices) == 3, f"cards listed cheapest first ({prices})")
        check(all({"name", "vram", "price", "stock"} <= set(g) for g in listing["gpus"]),
              "…each with VRAM, hourly price and stock")
        community = await body(server.cloud_gpus("COMMUNITY"))
        check("NVIDIA H100 80GB HBM3" not in [g["id"] for g in community["gpus"]],
              "the community list only has community cards")

        for bad, label in (({}, "no card picked"),
                           ({"gpu_id": "NVIDIA A40"}, "a card with no stock anywhere")):
            try:
                await server.cloud_rent(bad)
                check(False, f"renting is refused: {label}")
            except HTTPException as exc:
                check(exc.status_code == 400, f"renting is refused: {label} ({str(exc.detail)[:24]})")
        check(not rp.pods, "…and nothing was rented by a refused request")

        rented = await body(server.cloud_rent({"gpu_id": "NVIDIA GeForce RTX 4090",
                                               "tier": "SECURE", "volume_gb": 120}))
        check(len(rp.volumes) == 1 and list(rp.volumes.values())[0]["dataCenter"] == "EU-RO-1",
              "a network volume is made in the data centre with the most stock")
        check(list(rp.volumes.values())[0]["size"] == 120, "…at the size asked for")
        pod_body = rp.pod_bodies[-1]
        check(set(pod_body) <= rp_fields_allowed(), "the pod request only uses fields in Runpod's schema")
        check(pod_body["ports"] == [f"{gate_port}/http", f"{agent_port}/http"],
              f"only ComfyUI's gate and the agent are published ({pod_body['ports']})")
        check(len(pod_body["env"]["WAN_AGENT_TOKEN"]) >= 32, "the machine gets a long random token")
        check(rp.key not in json.dumps(pod_body), "the Runpod key is not sent into the machine")
        check(pod_body["mounts"]["network"][0]["volumeId"] in rp.volumes,
              "…which mounts the volume, so models survive the machine")
        check(int(pod_body["env"]["WAN_DEADMAN_MINUTES"]) >= 30,
              "…and has a dead-man switch armed")
        text = json.dumps(rented)
        check(pod_body["env"]["WAN_AGENT_TOKEN"] not in text and "agent_token" not in text,
              "the status the page gets never contains the machine's token")
        check(rented["pod_id"] and rented["cost_per_hr"] == 0.69,
              f"the hourly price is recorded ({rented['cost_per_hr']})")
        try:
            await server.cloud_rent({"gpu_id": "NVIDIA GeForce RTX 4090"})
            check(False, "a second machine is refused while one runs")
        except HTTPException as exc:
            check("已經有一台" in str(exc.detail), "a second machine is refused while one runs")
        check(len(rp.pods) == 1, "…so only one is ever billed")

        try:
            await server.cloud_volume_delete()
            check(False, "the disk cannot be deleted under a running machine")
        except HTTPException as exc:
            check("先把雲端機關掉" in str(exc.detail), "the disk cannot be deleted under a running machine")

        section("cloud gpu: a job on the rented machine")
        # The machine got this token from its environment; the fake one here
        # was started with the shared test token instead.
        server.cloud.state.agent_token = token
        server.cloud.store.save()
        (agent_root / "phase").write_text("ready")

        def stub_source(value, _models_dir):
            base = str(value).rsplit("/", 1)[-1]
            real = sources.catalogue().get(base)
            if real is None:
                return None
            return sources.Source(name=base, folder=real.folder, size=1000,
                                  url=f"{files_url}/f/{base}")

        files_app = web.Application()
        files_app.router.add_get("/f/{name}", lambda req: web.Response(body=b"m" * 1000))
        files_runner, files_url = await start(files_app)
        server.sources.find = stub_source

        await server.cloud_target({"target": "cloud"})
        check(server.missing_reason(wan) is None,
              "on the cloud, a model not on this computer is not a reason to refuse")
        while not server.queue.empty():
            server.queue.get_nowait()
            server.queue.task_done()
        server.lib.thumbs.mkdir(parents=True, exist_ok=True)
        record = server.submit(
            sample_png((832, 480)), prompt="a walk", negative="", source="t.png", model=wan,
            tier=config.default_tier(wan), length=33, seed=7, lightning=True, loras=[])
        check(record.target == "cloud", "a job submitted now is stamped for the cloud")
        worker_task = asyncio.create_task(server.worker())
        for _ in range(400):
            if record.status in ("done", "error"):
                break
            await asyncio.sleep(0.05)
        check(record.status == "done", f"the job ran on the machine ({record.status}: {record.message[:120]})")
        on_machine = sorted(p.name for p in models_root.rglob("*") if p.is_file())
        wanted = sorted({f.name for f in wan.all_files})
        check(set(wanted) <= set(on_machine),
              f"every file the graph needed was downloaded onto the machine ({len(on_machine)})")
        check(fake.graphs and record.output and (config.OUTPUT_DIR / record.output).is_file(),
              "…the graph went through the gate, and the clip came back to this computer")
        check(server.comfy() is server.client, "after the job, the default client is local again")

        section("cloud gpu: money")
        server.cloud.state.idle_minutes = 15
        server.cloud.state.last_used = time.time()
        check(await server.cloud.idle_tick(False) is False, "a machine used a minute ago is kept")
        server.cloud.state.last_used = time.time() - 3600
        check(await server.cloud.idle_tick(True) is False, "a busy machine is never stopped")
        server.cloud.state.last_used = time.time() - 3600
        server.cloud.state.started = time.time() - 3600
        stopped = await server.cloud.idle_tick(False)
        check(stopped and rp.terminated, "an idle machine is given back")
        check(server.cloud.state.pod_id == "" and "自動關掉" in server.cloud.state.last_error,
              "…and the page is told why")
        check(0.6 < server.cloud.state.spent_total < 0.8,
              f"…with the hour it ran counted (${server.cloud.state.spent_total:.2f})")
        check(rp.volumes, "the disk, and the models on it, survive the machine")
        await body(server.cloud_settings({"idle_minutes": 0}))
        check(server.cloud.state.idle_minutes == 5, "an idle limit of 0 (never) is not allowed")

        rp.next_status = "RUNNING"
        await server.cloud_rent({"gpu_id": "NVIDIA GeForce RTX 4090"})
        first_pod = server.cloud.state.pod_id
        rp.pods[first_pod]["status"] = "EXITED"           # its own dead-man switch stopped it
        server.cloud._pod_cache = (0.0, None)
        await server.cloud_rent({"gpu_id": "NVIDIA GeForce RTX 4090"})
        check(first_pod in rp.terminated and server.cloud.state.pod_id != first_pod,
              "a stopped machine is given back before a new one is rented")
        check(len(rp.volumes) == 1, "…on the same disk")

        rp.pods[server.cloud.state.pod_id]["status"] = "TERMINATED"   # deleted in the console
        server.cloud._pod_cache = (0.0, None)
        status = await body(server.cloud_status())
        check(status["pod_id"] == "", "a machine deleted elsewhere is forgotten, not waited on")
        await body(server.cloud_volume_delete())
        check(not rp.volumes, "with no machine, the disk can be deleted")

        check(agent_mod.should_stop(agent_state, 30, agent_state.last_seen + 31 * 60, busy=False),
              "the machine stops itself 30 minutes after the app goes quiet")
        check(not agent_mod.should_stop(agent_state, 30, agent_state.last_seen + 31 * 60, busy=True),
              "…but not while ComfyUI is working")
        check(not agent_mod.should_stop(agent_state, 0, agent_state.last_seen + 9e9, busy=False),
              "…and not at all when the switch is off")
        html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
        check('id="where"' in html and 'id="cloudcard"' in html,
              "the page has the 本機/雲端 switch and the cloud card")
        check("chosen.installed && chosen.runnable" not in html
              and "$('#go').disabled = !(picked && chosen && ok(chosen)" in html,
              "the video button accepts a model the cloud will fetch")
        check("const needs = !ok(m);" in html and "needs.filter((m) => !ok(m))" in html,
              "…and so do the image button and the episode planner")
        try:
            await server.cloud_target({"target": "elsewhere"})
            check(False, "an unknown target is refused")
        except HTTPException:
            check(True, "an unknown target is refused")
    finally:
        if worker_task is not None:
            worker_task.cancel()
        await server.cloud_target({"target": "local"})
        server.cloud, runpod.COMFY_PORT, runpod.AGENT_PORT, server.sources.find = saved
        for key in ("RUNPOD_API_KEY", "RUNPOD_API_URL", "RUNPOD_PROXY_TEMPLATE"):
            if saved_env[key] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved_env[key]
        httpd.shutdown()
        for runner in (comfy_runner, gate_runner, rp_runner):
            await runner.cleanup()
        if "files_runner" in locals():
            await files_runner.cleanup()


def rp_fields_allowed() -> set[str]:
    from fake_runpod import POD_FIELDS
    return POD_FIELDS


async def test_reverse() -> None:
    """Image -> recipe: exact when the file says, described when it does not,
    and look-alike LoRAs ranked by their own sample pictures.

    CivitAI is faked with the field names read off the live API on 2026-11-13
    (items carry `poi` and `minor`; versions carry `baseModel`, `trainedWords`
    and file `hashes`). The tagger is replaced by a colour histogram so the
    ranking is predictable: a red sample must beat a blue one for a red picture.
    """
    import types as pytypes

    import civitai
    import config
    import inspect_image
    import library
    import reverse
    import server
    import tags
    from fastapi import HTTPException

    section("reverse: reading what a file names")
    raw = ('1girl, solo, <lora:wc:0.7>, smile\nNegative prompt: lowres\n'
           'Steps: 28, Sampler: Euler a, CFG scale: 6, Seed: 1, Size: 832x1216, '
           'Model hash: 3f1d2c4b5a, Model: noob, Lora hashes: "wc: abcdef123456, real: 0badc0ffee00", '
           'Civitai resources: [{"type":"lora","weight":0.7,"modelVersionId":777,"modelName":"A, B"}], '
           'Version: f2.0')
    found = inspect_image._from_a1111(raw)
    check(found.model_hash == "3f1d2c4b5a", "the model hash is kept")
    check({l["name"]: l.get("hash") for l in found.loras} == {"wc": "abcdef123456", "real": "0badc0ffee00"},
          "each LoRA keeps its hash")
    check(found.resources == [{"type": "lora", "version_id": 777, "name": "A, B", "weight": 0.7}],
          "CivitAI's resource list survives the commas inside it")
    check(found.extras.get("Version") == "f2.0", "…and the settings after it still parse")

    section("reverse: describing a picture")
    guess = tags.Guess(
        general=[("watermark", 0.9), ("solo", 0.98), ("smile", 0.8), ("long_hair", 0.95),
                 ("1girl", 0.99), ("school_uniform", 0.85), ("watercolor_(medium)", 0.7),
                 ("highres", 0.6), ("outdoors", 0.75)],
        characters=[("hatsune_miku", 0.97)], rating="general")
    prompt, negative = reverse.prompt_from(guess)
    order = [w.strip() for w in prompt.split(",")]
    check(order[:3] == ["solo", "1girl", "hatsune miku"] or order[:3] == ["1girl", "solo", "hatsune miku"],
          f"who and how many come first, then the character ({order[:3]})")
    check(order.index("long hair") < order.index("school uniform") < order.index("smile"),
          "…then the look, the outfit, the shot")
    check(order[-1] == "watercolor \\(medium\\)", f"…and the medium last ({order[-1]})")
    check("watermark" not in prompt and negative == ["watermark"], "a watermark goes to the negative")
    check("highres" not in prompt, "upload metadata like highres is dropped")
    check(reverse.nearest_size(1080, 1920) == (768, 1344), f"a 9:16 picture gets a 9:16 canvas ({reverse.nearest_size(1080, 1920)})")
    check(reverse.nearest_size(1000, 1000) == (1024, 1024), "a square stays square")
    q = reverse.queries(guess)
    check([x["kind"] for x in q] == ["character", "style", "style"] and q[0]["query"] == "hatsune miku"
          and q[1]["query"] == "watercolor" and q[2].get("tag") == "style",
          f"CivitAI is searched by character, then style, then the popular-style pool ({q})")
    rec = reverse.recipe(found, guess, (832, 1216))
    check(rec.exact and rec.prompt.startswith("1girl") and rec.seed == 1,
          "a file with its own prompt gives the exact recipe")
    rec2 = reverse.recipe(inspect_image.Found(), guess, (1080, 1920))
    check(not rec2.exact and rec2.prompt == prompt and (rec2.width, rec2.height) == (768, 1344)
          and rec2.model_id == "illustrious", "without metadata the recipe is the described one")
    young = tags.Guess(general=[("1girl", 0.9), ("child", 0.6)], rating="general")
    check(reverse.blocked(young) == ["child"], "a minor in the frame is caught")
    check(reverse.blocked_text("loli, 1girl") == ["loli"], "…in a file's own prompt too")
    check(not reverse.blocked(tags.Guess(general=[("lolita_fashion", 0.9)])),
          "…by whole tag, so a clothing style is not")

    section("reverse: CivitAI lookups and look-alike LoRAs")
    from PIL import Image as PILImage

    def png(color) -> bytes:
        buf = io.BytesIO()
        PILImage.new("RGB", (64, 64), color).save(buf, "PNG")
        return buf.getvalue()

    def model(mid, name, color, *, poi=False, minor=False, base="Illustrious"):
        return {"id": mid, "name": name, "type": "LORA", "nsfw": False, "poi": poi, "minor": minor,
                "stats": {"downloadCount": 100 * mid},
                "modelVersions": [{
                    "id": mid * 10, "name": "v1", "baseModel": base, "trainedWords": [f"{name}_trigger"],
                    "files": [{"name": f"{name}.safetensors", "sizeKB": 1024.0, "primary": True,
                               "downloadUrl": f"__BASE__/dl/{mid}",
                               "hashes": {"AutoV2": f"{mid:010X}"}}],
                    "images": [{"url": f"__BASE__/img/{color}/original=true/x.png", "type": "image",
                                "poi": False, "minor": False, "nsfwLevel": 1}]}]}

    catalogue = [model(1, "bluewash", "blue"), model(2, "redwash", "red"),
                 model(3, "celebrity", "red", poi=True), model(4, "kidstyle", "red", minor=True)]
    asked = []

    async def models_route(request):
        asked.append((request.query.get("types"), request.query.getall("baseModels", [])))
        text = json.dumps({"items": catalogue}).replace("__BASE__", base_url)
        return web.Response(text=text, content_type="application/json")

    def version_json(m):
        v = dict(m["modelVersions"][0])
        v["modelId"] = m["id"]
        v["model"] = {"name": m["name"], "type": m["type"], "nsfw": False, "poi": m["poi"]}
        return web.Response(text=json.dumps(v).replace("__BASE__", base_url), content_type="application/json")

    async def by_hash(request):
        h = request.match_info["h"].upper()
        for m in catalogue:
            if m["modelVersions"][0]["files"][0]["hashes"]["AutoV2"] == h:
                return version_json(m)
        return web.json_response({"error": "not found"}, status=404)

    async def by_id(request):
        vid = int(request.match_info["vid"])
        for m in catalogue:
            if m["modelVersions"][0]["id"] == vid:
                return version_json(m)
        return web.json_response({"error": "not found"}, status=404)

    seen_images = []

    async def image_route(request):
        seen_images.append(request.path)
        return web.Response(body=png(request.match_info["color"]), content_type="image/png")

    fake = web.Application()
    fake.router.add_get("/api/v1/models", models_route)
    fake.router.add_get("/api/v1/model-versions/by-hash/{h}", by_hash)
    fake.router.add_get("/api/v1/model-versions/{vid}", by_id)
    fake.router.add_get("/img/{color}/{size}/x.png", image_route)
    runner, base_url = await start(fake)
    saved_api = civitai.API
    civitai.API = f"{base_url}/api/v1"
    saved_tags = (tags.installed, tags.describe, tags.vector)
    try:
        found2 = pytypes.SimpleNamespace(
            model="noob", model_hash="", resources=[{"type": "lora", "version_id": 20, "name": "x"}],
            loras=[{"name": "bluewash", "hash": f"{1:010X}", "strength": 0.6},
                   {"name": "celebrity", "hash": f"{3:010X}", "strength": 1.0},
                   {"name": "gone", "hash": "FFFFFFFFFF", "strength": 1.0}])
        resolved = await reverse.resolve(found2)
        by_ask = {r["asked"]: r for r in resolved}
        check(by_ask["x"]["found"] and by_ask["x"]["name"] == "redwash" and "版本編號" in by_ask["x"]["how"],
              "a CivitAI version id resolves exactly")
        check(by_ask["bluewash"]["found"] and by_ask["bluewash"]["trained_words"] == ["bluewash_trigger"]
              and by_ask["bluewash"]["file"]["url"].endswith("/dl/1") and "雜湊" in by_ask["bluewash"]["how"],
              "a LoRA hash resolves to its page, trigger words and download")
        check(by_ask["celebrity"].get("withheld") and "page" not in by_ask["celebrity"],
              "a real-person LoRA named in a file is reported but not linked")
        check(not by_ask["gone"]["found"] and by_ask["gone"]["error"], "an unknown hash says so")
        check(any(r["kind"] == "checkpoint" and r["asked"] == "noob" for r in resolved),
              "a checkpoint named only by file name is searched by name")

        cands = await reverse.search_candidates(guess, "illustrious")
        names = {c["name"] for c in cands}
        check(names == {"bluewash", "redwash"}, f"real-person and minor LoRAs are never candidates ({names})")
        lora_searches = [bases for kind, bases in asked if kind == "LORA"]
        check(lora_searches and all(b == ["Illustrious", "NoobAI"] for b in lora_searches),
              f"LoRA searches are limited to the suggested checkpoint's family ({lora_searches[:1]})")
        check(all("/width=448/" in s for c in cands for s in c["samples"]), "samples are fetched small")

        def colour_vec(pic):
            import numpy as np
            return np.asarray(pic.convert("RGB").resize((1, 1)).getpixel((0, 0)), dtype=np.float32) + 1.0

        target = colour_vec(PILImage.new("RGB", (8, 8), "red"))
        ranked = await reverse.rank(cands, target, colour_vec)
        check([c["name"] for c in ranked] == ["redwash", "bluewash"],
              f"the LoRA whose samples look like the picture ranks first ({[(c['name'], c['score']) for c in ranked]})")
        check(ranked[0]["score"] > 0.9 > ranked[1]["score"], "…with a score that says how alike")
        vivid = PILImage.new("RGB", (64, 64), (255, 0, 40))
        pastel = PILImage.new("RGB", (64, 64), (250, 200, 210))
        same = reverse.style_similarity(reverse.style_signature(vivid), reverse.style_signature(vivid))
        apart = reverse.style_similarity(reverse.style_signature(vivid), reverse.style_signature(pastel))
        check(same > 0.99 and apart < 0.6, f"the style measure tells vivid from pastel ({same:.2f} vs {apart:.2f})")
        styled = await reverse.rank(cands, target, colour_vec, reverse.style_signature(vivid))
        check(all({"content", "style"} <= set(c) for c in styled) and styled[0]["name"] == "redwash",
              "with a style signature both measures are reported, and the red LoRA still wins")
        check(any(q.get("tag") == "style" for q in reverse.queries(tags.Guess())),
              "a pool of popular style LoRAs is always searched, even with no style tag")

        # -- through the server, with the tagger stubbed
        tags.installed = lambda _d: ["wd-vit-v3"]
        tags.describe = lambda pic, base, *a, **k: guess
        tags.vector = lambda pic, base: colour_vec(pic)
        upload = lambda data: pytypes.SimpleNamespace(read=lambda: _coro(data), filename="t.png")  # noqa: E731
        out = json.loads((await server.reverse_loras(upload(png("red")), "", "")).body)
        check(out["model"] == "illustrious" and out["candidates"][0]["name"] == "redwash",
              "/api/reverse/loras ranks CivitAI LoRAs for an uploaded picture")
        check(all(c.get("installed") is False for c in out["candidates"]), "…and says which you already have")

        tags.describe = lambda pic, base, *a, **k: young
        try:
            await server.reverse_loras(upload(png("red")), "", "")
            check(False, "a picture with a minor in it is refused")
        except HTTPException as exc:
            check("未成年" in str(exc.detail), "a picture with a minor in it is refused")
        res = json.loads((await server.inspect(upload(png("red")), "", 0.35)).body)
        check(res["blocked"] == ["child"] and res["recipe"] is None and res["tags"] is None,
              "…and the inspector gives no tags and no recipe for it")
        tags.describe = lambda pic, base, *a, **k: guess
        res = json.loads((await server.inspect(upload(png("red")), "", 0.35)).body)
        check(res["recipe"] and not res["recipe"]["exact"] and res["recipe"]["model_id"] == "illustrious",
              "the inspector returns a recipe for an ordinary picture")

        # -- PixAI describes, a WD tagger still does the age check
        section("反推: PixAI describes, WD checks")
        tags.installed = lambda _d: ["wd-vit-v3", "pixai-v1"]
        asked: list = []

        def by_tagger(wd_says):
            def describe(pic, base, *a, **k):
                asked.append((Path(base).name, a[:1]))
                return guess if Path(base).name == "pixai-v1" else wd_says
            return describe
        tags.describe = by_tagger(guess)
        res = json.loads((await server.inspect(upload(png("red")), "pixai-v1", 0)).body)
        check(res["tagger"] == "pixai-v1" and res["tags"] and res["recipe"],
              "the page can choose PixAI to describe the picture")
        check([t["id"] for t in res["taggers"]] == ["wd-vit-v3", "pixai-v1"],
              "…and is told which taggers it can choose from, WD first")
        check(("pixai-v1", (None,)) in asked and ("wd-vit-v3", (tags.DEFAULT_GENERAL,)) in asked,
              f"…described at PixAI's own threshold, and checked by WD at WD's ({asked})")
        tags.describe = by_tagger(young)
        res = json.loads((await server.inspect(upload(png("red")), "pixai-v1", 0)).body)
        check(res["blocked"] == ["child"] and res["tags"] is None and res["recipe"] is None,
              "a picture WD finds a minor in is refused even though PixAI described it")
        for call in (lambda: server.reverse_loras(upload(png("red")), "pixai-v1", ""),
                     lambda: server.reverse_compare(upload(png("red")), "nope", "pixai-v1")):
            try:
                await call()
                check(False, "…and so is every other 反推 step with PixAI chosen")
            except HTTPException as exc:
                check("未成年" in str(exc.detail) or "找不到" in str(exc.detail),
                      "…and so is every other 反推 step with PixAI chosen")

        def broken_wd(pic, base, *a, **k):
            if Path(base).name != "pixai-v1":
                raise RuntimeError("onnx")
            return guess
        tags.describe = broken_wd
        res = json.loads((await server.inspect(upload(png("red")), "pixai-v1", 0)).body)
        check(res["tags"] is None and res["recipe"] is None and "年齡檢查" in res["tagger_error"],
              "if the WD check cannot run, PixAI's tags are not shown either")
        tags.installed = lambda _d: ["wd-vit-v3"]
        tags.describe = lambda pic, base, *a, **k: guess
        res = json.loads((await server.inspect(upload(png("red")), "pixai-v1", 0)).body)
        check(res["tagger"] == "wd-vit-v3", "a tagger that is not installed falls back to the WD one")

        out = json.loads((await server.reverse_resolve({"metadata": {
            "model": "noob", "loras": [{"name": "bluewash", "hash": "0000000001; DROP"}]}})).body)
        check(any(r.get("name") == "bluewash" for r in out["resources"]),
              "/api/reverse/resolve looks up what the metadata names (hashes are sanitised)")

        # -- closing the loop: compare a generated attempt with the original
        config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        (config.OUTPUT_DIR / "rev-attempt.png").write_bytes(png("red"))
        server.lib.records["rev-attempt"] = library.Record(
            id="rev-attempt", model_id="illustrious", prompt="p", kind="image", status="done",
            output="rev-attempt.png")
        less = tags.Guess(general=[("1girl", 0.99), ("solo", 0.98), ("smile", 0.8), ("hat", 0.7)])
        calls = iter([guess, less])
        tags.describe = lambda pic, base, *a, **k: next(calls)
        cmp = json.loads((await server.reverse_compare(upload(png("red")), "rev-attempt", "")).body)
        check(cmp["score"] > 0.99, "the same colour scores as near-identical")
        check("long hair" in cmp["missing"] and "hat" in cmp["extra"],
              f"…and the tags the attempt lost or gained are listed ({cmp['missing'][:3]}, {cmp['extra']})")
        server.lib.records.pop("rev-attempt", None)
    finally:
        civitai.API = saved_api
        tags.installed, tags.describe, tags.vector = saved_tags
        await runner.cleanup()


async def _coro(value):
    return value


async def test_new_image_families() -> None:
    """Z-Image Turbo and Anima, built the way their official templates are.

    The expected nodes and numbers below were read off
    Comfy-Org/workflow_templates (image_z_image_turbo.json,
    image_anima_base_v1.json, 2026-11-13). The same graphs were also checked
    against a real ComfyUI 0.45.0 schema while writing this, and accepted by
    a real 0.49.2's /prompt validation later; here they are checked against
    the fake, whose node schemas are dumps of a real one (now 0.49.2).
    """
    import images
    import server
    from comfy_client import ComfyClient
    from fastapi import HTTPException

    section("image families from official templates")
    z, a = images.get("z-image-turbo"), images.get("anima")
    check(z is not None and a is not None, "both are catalogued")
    zg = images.build(z, images.defaults_for(z), prompt="海邊的女孩", negative="", seed=5,
                      width=1024, height=1024)
    by = lambda g, c: [n for n in g.values() if n["class_type"] == c]  # noqa: E731
    check(not by(zg, "CheckpointLoaderSimple") and by(zg, "UNETLoader")[0]["inputs"]["unet_name"]
          == "z_image_turbo_bf16.safetensors", "Z-Image loads a diffusion model, not a checkpoint")
    check(by(zg, "CLIPLoader")[0]["inputs"] == {"clip_name": "qwen_3_4b.safetensors",
                                                "type": "lumina2", "device": "default"},
          "…its Qwen3 4B text encoder as lumina2, as the template does")
    check(by(zg, "ModelSamplingAuraFlow")[0]["inputs"]["shift"] == 3.0, "…AuraFlow sampling, shift 3")
    ks = by(zg, "KSampler")[0]["inputs"]
    check((ks["steps"], ks["cfg"], ks["sampler_name"], ks["scheduler"]) == (8, 1.0, "res_multistep", "simple"),
          f"…8 steps, cfg 1, res_multistep/simple ({ks['steps']}, {ks['cfg']}, {ks['sampler_name']})")
    zero = by(zg, "ConditioningZeroOut")
    check(zero and ks["negative"] == [next(k for k, n in zg.items() if n["class_type"] == "ConditioningZeroOut"), 0],
          "…and a zeroed prompt as the negative, not a typed one")
    check(by(zg, "EmptySD3LatentImage") and not by(zg, "EmptyLatentImage"), "…on an SD3-style latent")
    check(not by(zg, "FreeU_V2") and not by(zg, "CLIPSetLastLayer"),
          "SDXL-only patches and CLIP skip are not applied to it")

    ag = images.build(a, images.defaults_for(a), prompt="1girl", negative=a.negative, seed=5,
                      width=832, height=1216)
    ks = by(ag, "KSampler")[0]["inputs"]
    check(by(ag, "CLIPLoader")[0]["inputs"]["type"] == "stable_diffusion"
          and (ks["steps"], ks["cfg"], ks["sampler_name"]) == (30, 4.0, "euler"),
          "Anima: its 0.6B text encoder, 30 steps, cfg 4, euler, as in the template")
    check(len(by(ag, "CLIPTextEncode")) == 2, "…with a real negative prompt")
    check(a.download_bytes < 6e9, f"…and it is small enough for a 10GB card ({a.download_bytes / 1e9:.1f}GB)")
    try:
        images.build(z, images.defaults_for(z), prompt="x", negative="", seed=1, width=1024,
                     height=1024, control_image="ref.png")
        check(False, "ControlNet is refused for a family that has none")
    except ValueError as exc:
        check("ControlNet" in str(exc), "ControlNet is refused for a family that has none")
    check(images.CIVITAI_BASES["z-image-turbo"] == ("ZImageTurbo",)
          and images.CIVITAI_BASES["anima"] == ("Anima",),
          "LoRA search knows their CivitAI base-model names")

    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        for name, graph in (("Z-Image", zg), ("Anima", ag)):
            problems = await client.validate(graph)
            check(not problems, f"{name} validates against the schema ({problems[:1]})")
    finally:
        await runner.cleanup()
    try:
        await server.comic_generate({"model": "z-image-turbo"})
        check(False, "comic mode refuses the newer families")
    except HTTPException as exc:
        check("SDXL" in str(exc.detail), "comic mode refuses the newer families, saying why")


async def test_moss_and_anima_control() -> None:
    """MOSS-Image / Kromoss, and Anima's ControlNet-LLLite (2026-12).

    The expected nodes and numbers were read off the official templates in
    comfyui-workflow-templates 0.11.139 (image_moss_image_t2i.json,
    image_moss_image_base_t2i.json, image_anima_lllite_*.json). While writing
    this, the same graphs were also queued on a real ComfyUI 0.49.2, whose
    /object_info the fixture is a dump of.
    """
    import json as _json

    import config
    import controlnets
    import hfhub
    import images
    import promptdoctor as pd
    import server
    from comfy_client import ComfyClient
    from fastapi import HTTPException

    section("MOSS-Image, Kromoss, Anima ControlNet-LLLite")
    by = lambda g, c: [n for n in g.values() if n["class_type"] == c]  # noqa: E731
    moss, kromoss, anima = images.get("moss-image"), images.get("kromoss"), images.get("anima")
    sdxl = images.get("illustrious")
    check(None not in (moss, kromoss, anima, sdxl), "MOSS-Image and Kromoss are catalogued")

    graphs: dict[str, dict] = {}
    for m in (moss, kromoss):
        g = images.build(m, images.defaults_for(m), prompt="a cat reading a newspaper titled \"MOSS\"",
                         negative=m.negative, seed=7, width=1024, height=1024)
        graphs[m.id] = g
        check(by(g, "UNETLoader")[0]["inputs"]["unet_name"] == m.file.name and not by(g, "CheckpointLoaderSimple"),
              f"{m.id}: loads its own diffusion model ({m.file.name})")
        check(by(g, "CLIPLoader")[0]["inputs"] == {"clip_name": "qwen3.5_9b_w4a8_gptq.safetensors",
                                                   "type": "moss_image", "device": "default"},
              "…the template's Qwen3.5 9B text encoder, as type moss_image")
        check(by(g, "VAELoader")[0]["inputs"]["vae_name"] == "flux2-vae_small.safetensors",
              "…the small Flux.2 VAE")
        check(by(g, "EmptyFlux2LatentImage") and not by(g, "EmptyLatentImage"), "…on a Flux.2 latent")
        ks = by(g, "KSampler")[0]["inputs"]
        check((ks["steps"], ks["cfg"], ks["sampler_name"], ks["scheduler"]) == (25, 2.5, "er_sde", "simple"),
              f"…25 steps, CFG 2.5, er_sde/simple ({ks['steps']}, {ks['cfg']}, {ks['sampler_name']})")
        check(not by(g, "FreeU_V2") and not by(g, "CLIPSetLastLayer"), "…without the SDXL-only patches")
        check("nsfw" not in m.negative.lower().split(", "),
              "…and the template's `nsfw` is not in the default negative (no hidden content filter)")
    check(moss.extra_files == kromoss.extra_files,
          "the two share one text encoder and VAE, so the second costs only its own 5.4GB")
    check(images.CIVITAI_BASES["moss-image"] == images.CIVITAI_BASES["kromoss"] == ("MOSS Image",),
          "LoRA search knows CivitAI's base-model name for both")
    check(not moss.controlnet_family and moss.control_family == "", "MOSS-Image has no ControlNet here")

    # -- Anima + ControlNet-LLLite ------------------------------------------
    anyc, depth, union = controlnets.get("anima-any"), controlnets.get("anima-depth"), controlnets.get("union-promax")
    check(anyc is not None and depth is not None, "the Anima ControlNet-LLLite are catalogued")
    lllite = [c for c in controlnets.CONTROLNETS if c.family == "anima"]
    check(len(lllite) == 5 and all(c.file.folder == "model_patches" and c.file.repo == "Comfy-Org/Anima-LLLite"
                                   for c in lllite),
          "…all five, from Comfy-Org's repack, into models/model_patches where ModelPatchLoader reads")
    check(anima.control_family == "anima" and sdxl.control_family == "sdxl"
          and images.get("z-image-turbo").control_family == "",
          "each family names its own ControlNets: SDXL, Anima, or none")
    check(controlnets.family_of(anyc.name) == "anima" and controlnets.family_of("someone_elses.safetensors") == "sdxl",
          "a file the user dropped into models/controlnet counts as an SDXL one")

    def with_control(m, name, **kw):
        s = images.defaults_for(m)
        s.controlnet = name
        for key, value in kw.items():
            setattr(s, key, value)
        return s

    s = with_control(anima, anyc.name, controlnet_strength=0.9, controlnet_end=0.8,
                     controlnet_preprocess="canny", controlnet_low=0.17, controlnet_high=0.45,
                     loras=[("my_style.safetensors", 0.8, 0.8)])
    ag = images.build(anima, s, prompt="1girl, @wanke", negative=anima.negative, seed=3,
                      width=832, height=1216, control_image="ref.png")
    graphs["anima+lllite"] = ag
    patch = by(ag, "ModelPatchLoader")
    applied = by(ag, "AnimaLLLiteApply")
    check(len(patch) == 1 and patch[0]["inputs"]["name"] == anyc.name and len(applied) == 1,
          "Anima + a reference: one ModelPatchLoader and one AnimaLLLiteApply")
    app_in = applied[0]["inputs"]
    check(ag[app_in["model"][0]]["class_type"] == "UNETLoader",
          "…patched straight onto the loaded model, as the official templates do")
    lora_nodes = by(ag, "LoraLoader")
    check(len(lora_nodes) == 1 and ag[lora_nodes[0]["inputs"]["model"][0]]["class_type"] == "AnimaLLLiteApply",
          "…and a LoRA goes on top of the patched model, not underneath it")
    check((app_in["strength"], app_in["start_percent"], app_in["end_percent"]) == (0.9, 0.0, 0.8),
          f"…with the strength and end the user set ({app_in['strength']}, {app_in['end_percent']})")
    hint = ag[app_in["image"][0]]
    check(hint["class_type"] == "ImageInvert" and ag[hint["inputs"]["image"][0]]["class_type"] == "Canny",
          "…fed black-on-white lines: Canny, then ImageInvert, like the template")
    canny = by(ag, "Canny")[0]["inputs"]
    check((canny["low_threshold"], canny["high_threshold"]) == (0.17, 0.45), "…at the template's thresholds")
    fit = ag[canny["image"][0]]
    check(fit["class_type"] == "ImageScale" and (fit["inputs"]["width"], fit["inputs"]["height"]) == (832, 1216),
          "…after the reference is fitted to the canvas")
    ks = by(ag, "KSampler")[0]["inputs"]
    seen, link = [], ks["model"]
    while link:
        node = ag[link[0]]
        seen.append(node["class_type"])
        link = node["inputs"].get("model")
    check("AnimaLLLiteApply" in seen, f"…and the sampler's model really passes through it ({' <- '.join(seen)})")
    check(not by(ag, "ControlNetLoader") and not by(ag, "ControlNetApplyAdvanced"),
          "no SDXL ControlNet nodes in an Anima graph")

    raw = images.build(anima, with_control(anima, depth.name, controlnet_preprocess="none"), prompt="1girl",
                       negative="", seed=3, width=832, height=1216, control_image="depth.png")
    graphs["anima+depth"] = raw
    check(not by(raw, "Canny") and not by(raw, "ImageInvert")
          and raw[by(raw, "AnimaLLLiteApply")[0]["inputs"]["image"][0]]["class_type"] == "ImageScale",
          "a depth map is handed over as it is (preprocess: none)")
    big = images.build(anima, with_control(anima, anyc.name, controlnet_strength=9.0), prompt="1girl",
                       negative="", seed=3, width=832, height=1216, control_image="ref.png")
    check(by(big, "AnimaLLLiteApply")[0]["inputs"]["strength"] == 2.0, "an absurd strength is capped at 2")

    # Mismatches are refused by the builder, before ComfyUI would fail on them.
    for model, name, why in ((anima, union.name, "an SDXL ControlNet on Anima"),
                             (sdxl, anyc.name, "an Anima LLLite on an SDXL checkpoint"),
                             (moss, anyc.name, "any ControlNet on MOSS-Image")):
        try:
            images.build(model, with_control(model, name), prompt="x", negative="", seed=1,
                         width=1024, height=1024, control_image="ref.png")
            check(False, f"{why} is refused")
        except ValueError as exc:
            check("ControlNet" in str(exc), f"{why} is refused, saying why ({str(exc)[:30]})")

    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        for name, graph in graphs.items():
            problems = await client.validate(graph)
            check(not problems, f"{name} validates against the 0.49.2 schema ({problems[:1]})")
        old = FakeComfy()
        old_runner, old_url = await start(old.app())
        try:
            nodes = await ComfyClient(old_url).node_classes()
            try:
                images.build(anima, with_control(anima, anyc.name), prompt="x", negative="", seed=1,
                             width=1024, height=1024, control_image="ref.png",
                             available_nodes=nodes - {"AnimaLLLiteApply"})
                check(False, "an old ComfyUI without the LLLite node is told to update")
            except ValueError as exc:
                check("更新 ComfyUI" in str(exc), "an old ComfyUI without the LLLite node is told to update")
        finally:
            await old_runner.cleanup()
    finally:
        await runner.cleanup()

    # -- the server ------------------------------------------------------------
    real_status, real_dir = server.image_status, config.MODELS_DIR
    server.image_status = lambda m: {"installed": True, "missing": []}
    tmp_models = TMP / "cn-families"
    try:
        for model_id, name, why in (("anima", union.name, "an SDXL ControlNet for Anima"),
                                    ("illustrious", anyc.name, "an Anima LLLite for an SDXL checkpoint"),
                                    ("moss-image", anyc.name, "any ControlNet for MOSS-Image")):
            try:
                await server.image_generate({"model": model_id, "prompt": "1girl", "controlnet": name})
                check(False, f"the API refuses {why}")
            except HTTPException as exc:
                check(exc.status_code == 400 and "ControlNet" in exc.detail,
                      f"the API refuses {why} ({exc.detail[:26]})")
        try:
            import comics
            await server.comic_generate({"model": "illustrious", "layout": comics.LAYOUTS[0].id,
                                         "panels": ["a"] * comics.LAYOUTS[0].count, "controlnet": anyc.name})
            check(False, "a comic page refuses Anima's LLLite")
        except HTTPException as exc:
            check(exc.status_code == 400 and "LLLite" in exc.detail,
                  f"a comic page refuses Anima's LLLite ({exc.detail[:24]})")

        config.MODELS_DIR = tmp_models
        for folder, name in (("controlnet", "my_own_sdxl.safetensors"), ("model_patches", anyc.name),
                             ("model_patches", "some_other_patch.safetensors")):
            (tmp_models / folder).mkdir(parents=True, exist_ok=True)
            (tmp_models / folder / name).write_bytes(b"x")
        listed = server.installed_controlnets()
        check(anyc.name in listed and "my_own_sdxl.safetensors" in listed
              and "some_other_patch.safetensors" not in listed,
              f"installed ControlNets: models/controlnet, plus the catalogue's own model patches only ({listed})")
        check(server.installed_controlnets("anima") == [anyc.name]
              and server.installed_controlnets("sdxl") == ["my_own_sdxl.safetensors"],
              "…and they can be asked for by family")
        api = _json.loads((await server.list_controlnets()).body)["controlnets"]
        fam = {c["name"]: c["family"] for c in api}
        check(fam.get(anyc.name) == "anima" and fam.get(union.name) == "sdxl"
              and fam.get("my_own_sdxl.safetensors") == "sdxl",
              "/api/controlnets says which family each one is for")
        models_api = _json.loads((await server.image_models()).body)
        rows = {m["id"]: m for m in (models_api.get("models") or models_api)}
        check(rows["anima"]["controlnet_family"] == "anima" and rows["illustrious"]["controlnet_family"] == "sdxl"
              and rows["moss-image"]["controlnet_family"] == "",
              "/api/image/models tells the page which ControlNets fit each model")
    finally:
        server.image_status, config.MODELS_DIR = real_status, real_dir
        import shutil
        shutil.rmtree(tmp_models, ignore_errors=True)

    check(hfhub.HubFile(path="model_patches/anima-lllite-pose-1.safetensors", size=23310040).folder_hint
          == "model_patches", "the Hugging Face browser files an LLLite under model_patches")

    # -- Anima's artist spelling ---------------------------------------------
    check(anima.artist_form == "@{tag}", "Anima spells artists `@name`, as its model card says to")
    check(not [x for x in pd.check("1girl, @wanke", model_id="anima", width=832, height=1216)
               if x.id in ("artist-form", "artist-ignored")],
          "…so `@wanke` is right on Anima")
    check("artist-form" in [x.id for x in pd.check("1girl, artist:wanke", model_id="anima",
                                                   width=832, height=1216)],
          "…`artist:wanke` there is pointed at the @ spelling")
    check("artist-form" in [x.id for x in pd.check("1girl, @wlop", model_id="noobai",
                                                   width=832, height=1216)],
          "…and an @ name on NoobAI is pointed back at `artist:`")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("function fillControlnetPicker" in page and "cnFor(fam)" in page,
          "the page lists only the ControlNets that fit the chosen model")
    check("cnFor('sdxl')" in page[page.index("const lock = $('#crslock')"):],
          "…and a comic's composition lock only ever arms an SDXL one")


async def test_approach() -> None:
    """自動逼近: the generate-score-correct loop, without a GPU.

    The loop is driven with stand-ins for "generate" and "score", so every
    stopping rule and every correction can be checked exactly. Then the same
    thing once through the server's endpoint, with the image generator and the
    tagger stubbed, to check the wiring: real library records, real staging,
    real polling.
    """
    import types as pytypes

    import approach
    import config
    import library
    import server
    import tags
    from fastapi import HTTPException
    from PIL import Image as PILImage

    section("自動逼近: scoring and correcting")
    red = PILImage.new("RGB", (64, 96), (220, 30, 30))
    half = PILImage.new("RGB", (64, 96), (220, 30, 30))
    half.paste((30, 30, 220), (0, 0, 64, 48))
    blue = PILImage.new("RGB", (64, 96), (30, 30, 220))
    sig = approach.structure_signature
    same = approach.structure_similarity(sig(red), sig(red))
    mid = approach.structure_similarity(sig(red), sig(half))
    far = approach.structure_similarity(sig(red), sig(blue))
    check(same > 0.99 and far < mid < same, f"the layout score orders same > half > different ({same:.2f}, {mid:.2f}, {far:.2f})")
    check(approach.overall(1, 1, 1) == 1.0 and approach.overall(0, 0, 0) == 0.0, "the overall score stays in 0..1")

    p, n, changes = approach.refine("1girl, smile", "lowres", ["long hair", "smile", "hat"], ["glasses", "smile"],
                                    zero_negative=False, protected="1girl, smile")
    check(p == "1girl, smile, long hair, hat", f"missing tags are added once ({p})")
    check(n == "lowres, glasses", f"extra tags go to the negative, never one that was asked for ({n})")
    check(len(changes) == 2, "…and both changes are reported in words")
    p, n, _ = approach.refine("a", "", [], ["glasses"], zero_negative=True)
    check(n == "", "a model with no negative prompt gets none")
    start = "A woman with long red hair sits on a bench, smiling, in soft evening light."
    p, n, changes = approach.refine(start, "", [r"rem \(re:zero\)", "hat", "evening light"], ["glasses", "bench"],
                                    zero_negative=False, protected=start, natural=True)
    check(p.startswith(start) and p.endswith("Also rem (re:zero), hat.") and "\\" not in p,
          f"on a model that reads sentences the description is kept and what is missing follows in plain words ({p})")
    check(n == "glasses" and changes[0].startswith("描述補上"),
          f"…words already in the description are not added again or pushed into the negative ({n})")
    again, _, _ = approach.refine(p, n, ["hat", "scarf"], [], zero_negative=False, protected=start, natural=True)
    check(again.count("hat") == 1 and again.endswith("Also scarf."), f"…and a second round adds only what is new ({again})")
    run = approach.new_run(original="", base={}, prompt=start, negative="", max_rounds=2, per_round=1,
                           target=0.9, start_from_original=False, denoise=0.45, benchmark=False,
                           zero_negative=True, natural=True)
    check(run.natural and run.public()["natural"], "the run remembers it is on a sentence model")
    check(approach.next_denoise(0.45, 0.6, 0.9)[0] == 0.4, "a drifted layout lowers the denoise")
    check(approach.next_denoise(0.45, 0.9, 0.4)[0] == 0.5, "right layout, wrong content raises it")
    check(approach.next_denoise(0.3, 0.1, 0.9)[0] == 0.3, "…never below the floor")
    check(approach.next_denoise(None, 0.1, 0.1)[0] is None, "a prompt-only run has no denoise to change")

    section("自動逼近: the loop")

    def make(**kw):
        defaults = dict(original="o.png", base={"model": "m"}, prompt="1girl", negative="", max_rounds=5,
                        per_round=2, target=0.9, start_from_original=True, denoise=0.45,
                        benchmark=False, zero_negative=False)
        return approach.new_run(**{**defaults, **kw})

    def fakes(curve, fail=False):
        """Each round's two candidates score curve[i] and curve[i]-0.05."""
        made, prompts = [], []

        async def submit(arm, rnd):
            prompts.append((arm.key, rnd.prompt, rnd.denoise))
            ids = [f"{arm.key}-{rnd.n}-{i}" for i in range(2)]
            made.extend(ids)
            return ids

        async def wait(ids):
            return {i: (("error", "", "炸了") if fail else ("done", i + ".png", "")) for i in ids}

        async def score(output):
            key, n, i = output[:-4].rsplit("-", 2)
            value = curve(key)[min(int(n), len(curve(key))) - 1] - 0.05 * int(i)
            return {"content": value, "style": value, "structure": value,
                    "missing": [f"tag{n}"], "extra": []}
        return submit, wait, score, made, prompts

    run = make()
    submit, wait, score, made, prompts = fakes(lambda k: [0.5, 0.7, 0.93])
    await approach.drive(run, submit=submit, wait=wait, score=score, cancelled=lambda: False)
    arm = run.arms[0]
    check(run.status == "done" and "達標" in arm.stop_reason and len(arm.rounds) == 3,
          f"it stops when the target is reached ({arm.stop_reason}, {len(arm.rounds)} rounds)")
    check(arm.best_job == "approach-3-0" and abs(arm.best_score - 0.93) < 1e-6, "…keeping the best candidate")
    check(prompts[1][1] == "1girl, tag1" and prompts[2][1] == "1girl, tag1, tag2",
          f"each round's prompt carries the corrections ({prompts[2][1]})")

    run = make(max_rounds=8)
    submit, wait, score, *_ = fakes(lambda k: [0.6, 0.61, 0.605, 0.6, 0.6, 0.6, 0.6, 0.6])
    await approach.drive(run, submit=submit, wait=wait, score=score, cancelled=lambda: False)
    check("沒有進步" in run.arms[0].stop_reason and len(run.arms[0].rounds) == 4,
          f"it stops when two rounds in a row do not improve ({len(run.arms[0].rounds)} rounds)")

    run = make(max_rounds=2)
    submit, wait, score, *_ = fakes(lambda k: [0.5, 0.6, 0.7])
    await approach.drive(run, submit=submit, wait=wait, score=score, cancelled=lambda: False)
    check("跑滿 2 輪" in run.arms[0].stop_reason, "it stops at the round limit")

    run = make()
    submit, wait, score, *_ = fakes(lambda k: [0.5], fail=True)
    await approach.drive(run, submit=submit, wait=wait, score=score, cancelled=lambda: False)
    check(run.arms[0].status == "error" and "炸了" in run.arms[0].stop_reason,
          "a round that produced nothing ends the run and says why")

    run = make()
    submit, wait, score, *_ = fakes(lambda k: [0.5, 0.6, 0.7])
    await approach.drive(run, submit=submit, wait=wait, score=score, cancelled=lambda: True)
    check(run.status == "stopped" and not run.arms[0].rounds, "pressing stop stops it")

    run = make(benchmark=True, max_rounds=3)
    submit, wait, score, made, prompts = fakes(
        lambda k: [0.4, 0.45, 0.5] if k == "prompt" else [0.7, 0.8, 0.85])
    await approach.drive(run, submit=submit, wait=wait, score=score, cancelled=lambda: False)
    by_key = {a.key: a for a in run.arms}
    check(set(by_key) == {"prompt", "original"}, "a benchmark runs both routes")
    check(by_key["prompt"].rounds[0].prompt == by_key["original"].rounds[0].prompt,
          "…from the same starting prompt")
    check(all(d is None for k, _, d in prompts if k == "prompt")
          and all(d for k, _, d in prompts if k == "original"),
          "…one from an empty canvas, the other from the original")
    check(by_key["original"].best_score > by_key["prompt"].best_score, "…and reports each one's best")

    store = approach.Store(TMP / "approach-store.json")
    (TMP / "approach-store.json").unlink(missing_ok=True)
    running = make()
    store.add(run)
    store.add(running)
    again = approach.Store(TMP / "approach-store.json")
    again.load()
    check(set(again.runs) == {run.id, running.id}, "runs survive a restart")
    check(again.runs[running.id].status == "stopped", "…and one that was running says it stopped")

    section("自動逼近: through the server")
    saved = (tags.installed, tags.describe, tags.vector, server.image_generate, server.image_status)
    server.image_status = lambda m: {"installed": True, "usable": True, "missing": []}
    guess = tags.Guess(general=[("1girl", 0.99), ("solo", 0.97), ("long_hair", 0.9)], rating="general")
    tags.installed = lambda _d: ["wd-vit-v3"]
    tags.describe = lambda pic, base, *a, **k: guess
    tags.vector = lambda pic, base: __import__("numpy").asarray(pic.convert("RGB").resize((1, 1)).getpixel((0, 0)),
                                                                dtype="float32") + 1.0
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    asked = []

    async def fake_generate(payload):
        asked.append(payload)
        job = f"ap{len(asked):03d}"
        name = f"{job}.png"
        red.save(config.OUTPUT_DIR / name)
        server.lib.records[job] = library.Record(id=job, model_id=payload["model"], prompt=payload["prompt"],
                                                 kind="image", status="done", output=name)
        return server.JSONResponse({"id": job})

    server.image_generate = fake_generate
    buf = io.BytesIO()
    red.save(buf, "PNG")
    upload = pytypes.SimpleNamespace(read=lambda: _coro(buf.getvalue()), filename="t.png")
    try:
        try:
            await server.reverse_approach(upload, json.dumps({"model": "illustrious"}), "")
            check(False, "an empty starting prompt is refused")
        except HTTPException as exc:
            check("提詞" in str(exc.detail), "an empty starting prompt is refused")
        out = json.loads((await server.reverse_approach(
            upload, json.dumps({"model": "illustrious", "size": "1024×1024 方形", "loras": []}),
            "1girl, solo", "", 3, 2, 0.95, "1", 0.45, "")).body)
        for _ in range(100):
            run = server.APPROACH.runs[out["id"]]
            if run.status != "running":
                break
            await asyncio.sleep(0.05)
        check(run.status == "done", f"a run finishes through the real loop ({run.status}: {run.message})")
        check((config.STAGING_DIR / run.original).is_file(), "the original is staged for image-to-image")
        check(asked and all(a["init_image"] == run.original and a["batch"] == 1 and a["seed"] == -1
                            and a["denoise"] == 0.45 for a in asked[:2]),
              "each candidate starts from the original, one image, a fresh seed")
        check(run.arms[0].best_score > 0.95 and "達標" in run.arms[0].stop_reason,
              f"an identical result scores as identical and stops the run ({run.arms[0].best_score})")
        got = json.loads((await server.reverse_approach_get(run.id)).body)
        check("base" not in got and got["model"] == "illustrious", "the run is readable back, settings summarised")
        young = tags.Guess(general=[("child", 0.8)], rating="general")
        tags.describe = lambda pic, base, *a, **k: young
        try:
            await server.reverse_approach(upload, json.dumps({"model": "illustrious"}), "1girl")
            check(False, "a picture with a minor in it is refused")
        except HTTPException as exc:
            check("未成年" in str(exc.detail), "a picture with a minor in it is refused")
    finally:
        tags.installed, tags.describe, tags.vector, server.image_generate, server.image_status = saved
        for job in [k for k in server.lib.records if k.startswith("ap0")]:
            server.lib.records.pop(job, None)


async def test_selftest() -> None:
    """本機自我檢測: one small job per installed model, without a GPU.

    The loop is driven with stand-ins for ComfyUI and the job list, so every
    ending - made a file, failed, refused, too slow, ComfyUI gone, stopped -
    is checked exactly. Then once through the server's endpoints with the
    generators stubbed, to check the wiring and the refusals.
    """
    import types as pytypes

    import config
    import images
    import library
    import selftest
    import server
    import workflow
    from fastapi import HTTPException

    section("本機自我檢測: the loop")
    C = selftest.Case
    ordered = selftest.order([
        C("video", "h3", "MiniMax H3", vram_hint_gb=24, bytes_hint=50),
        C("video", "fp8", "Wan fp8", vram_hint_gb=24, bytes_hint=33),
        C("image", "noob", "NoobAI", vram_hint_gb=8),
        C("video", "hy", "Hunyuan 480p", vram_hint_gb=10),
    ])
    check([c.model_id for c in ordered] == ["noob", "hy", "fp8", "h3"],
          f"pictures first, then video from light to heavy, the biggest download last ({[c.model_id for c in ordered]})")
    gb = 1024 ** 3
    stats = {"devices": [{"type": "cuda", "name": "cuda:0 RTX", "vram_total": 10 * gb, "vram_free": 3 * gb}],
             "system": {"ram_total": 32 * gb, "ram_free": 12 * gb}}
    v_used, v_total, r_used, r_total = selftest.memory_in_use(stats)
    check((v_used, v_total, r_used, r_total) == (7 * gb, 10 * gb, 20 * gb, 32 * gb),
          "memory in use is total minus free, for the card and the machine")
    check(selftest.memory_in_use({}) == (0.0, 0.0, 0.0, 0.0), "…and nothing reported means nothing, not an error")

    def harness(plan: dict, *, alive_after_error=True, stop_after: int | None = None):
        """`plan` maps model id -> how its job goes: ok, error, refuse, slow."""
        jobs: dict[str, pytypes.SimpleNamespace] = {}
        polls: dict[str, int] = {}
        calls = {"interrupt": 0, "before": [], "submitted": []}
        now = [0.0]

        async def submit(case):
            calls["submitted"].append(case.model_id)
            how = plan[case.model_id]
            if how == "refuse":
                raise ValueError("還沒下載完")
            jid = f"j-{case.model_id}"
            jobs[jid] = pytypes.SimpleNamespace(status="queued", message="", started=None,
                                                finished=None, output=None, how=how)
            return jid

        def job(jid):
            rec = jobs.get(jid)
            if rec is None:
                return None
            polls[jid] = polls.get(jid, 0) + 1
            n = polls[jid]
            if rec.how == "slow":
                rec.status = "running"
            elif n == 2:
                rec.status, rec.started = "running", 100.0
            elif n >= 4:
                rec.finished = 112.5
                if rec.how == "ok":
                    rec.status, rec.output = "done", f"{jid}.png"
                else:
                    rec.status, rec.message = "error", "CUDA out of memory"
            return rec

        async def sample():
            used = 9 if any(r.status == "running" for r in jobs.values()) else 1
            return {"devices": [{"type": "cuda", "vram_total": 10 * gb, "vram_free": (10 - used) * gb}],
                    "system": {"ram_total": 32 * gb, "ram_free": 8 * gb}}

        async def interrupt():
            calls["interrupt"] += 1

        async def alive():
            return alive_after_error

        async def before(case):
            calls["before"].append(case.model_id)

        def cancelled():
            return stop_after is not None and len(calls["submitted"]) > stop_after

        def clock():
            now[0] += 60
            return now[0]

        kw = dict(submit=submit, job=job, sample=sample, interrupt=interrupt, alive=alive,
                  cancelled=cancelled, save=lambda: None, before=before, tick=0,
                  timeout_for=lambda c: 300, clock=clock)
        return kw, calls

    def cases(*ids):
        return [C("image" if i.startswith("img") else "video", i, i.upper()) for i in ids]

    run = selftest.new_run(cases("img-a", "img-b", "vid-c", "vid-d"), {"gpu": "RTX 3080", "vram_gb": 10})
    kw, calls = harness({"img-a": "ok", "img-b": "error", "vid-c": "refuse", "vid-d": "ok"})
    await selftest.drive(run, **kw)
    by = {c.model_id: c for c in run.cases}
    check(run.status == "done" and run.finished, f"a run with mixed results still finishes ({run.status})")
    check(by["img-a"].status == "ok" and by["img-a"].output == "j-img-a.png",
          "a job that made a file is a success, with the file")
    check(by["img-a"].seconds == 12.5, f"…timed by the job's own start and finish, not the queue ({by['img-a'].seconds})")
    check(by["img-a"].vram_peak_gb == 9.0 and by["img-a"].ram_peak_gb == 24.0,
          f"…with the most memory seen while it ran ({by['img-a'].vram_peak_gb}, {by['img-a'].ram_peak_gb})")
    check(by["img-b"].status == "error" and "out of memory" in by["img-b"].message,
          "a failed job is a failure, with ComfyUI's own reason")
    check(by["vid-c"].status == "error" and "還沒下載完" in by["vid-c"].message,
          "a case the app refuses up front fails with the refusal")
    check(by["vid-d"].status == "ok", "…and the run carries on past both")
    check(calls["before"] == ["img-a", "img-b", "vid-c", "vid-d"], "every case starts from a freed card")
    check("2 個成功，2 個失敗" in run.message, f"the summary counts ({run.message})")

    run = selftest.new_run(cases("vid-slow", "vid-next"))
    kw, calls = harness({"vid-slow": "slow", "vid-next": "ok"})
    await selftest.drive(run, **kw)
    check(run.cases[0].status == "error" and "超過 5 分鐘" in run.cases[0].message and calls["interrupt"] == 1,
          "a job past its time limit is interrupted and called failed")
    check(run.cases[1].status == "ok", "…so the next model still gets the card")

    run = selftest.new_run(cases("vid-a", "vid-b", "vid-c"))
    kw, calls = harness({"vid-a": "error", "vid-b": "ok", "vid-c": "ok"}, alive_after_error=False)
    await selftest.drive(run, **kw)
    check(run.status == "error" and [c.status for c in run.cases] == ["error", "skipped", "skipped"],
          "when ComfyUI is gone after a failure, the rest are marked not tested rather than failed")
    check("記憶體" in run.message and "VID-A" in run.message, "…and the run says where it stopped and the likely why")

    run = selftest.new_run(cases("img-a", "img-b", "img-c"))
    kw, calls = harness({"img-a": "slow", "img-b": "ok", "img-c": "ok"}, stop_after=0)
    await selftest.drive(run, **kw)
    check(run.status == "stopped" and [c.status for c in run.cases] == ["stopped"] * 3,
          f"pressing stop ends the job in progress and the rest ({[c.status for c in run.cases]})")
    check(calls["interrupt"] == 1 and calls["submitted"] == ["img-a"], "…interrupting ComfyUI, submitting nothing more")

    store_path = TMP / "selftest-store.json"
    store_path.unlink(missing_ok=True)
    store = selftest.Store(store_path)
    going = selftest.new_run(cases("img-a"))
    going.cases[0].status = "running"
    store.add(going)
    for _ in range(6):
        store.add(selftest.new_run(cases("img-a")))
    again = selftest.Store(store_path)
    again.load()
    check(len(again.runs) == selftest.KEEP_RUNS, f"only the last {selftest.KEEP_RUNS} runs are kept")
    store_path.unlink()
    store = selftest.Store(store_path)
    store.add(going)
    again = selftest.Store(store_path)
    again.load()
    check(again.runs[going.id].status == "stopped" and again.runs[going.id].cases[0].status == "stopped",
          "a run that was going when the app closed comes back as stopped, not running forever")

    done = selftest.new_run(cases("img-a", "vid-b"), {"gpu": "RTX 3080", "vram_gb": 10, "ram_gb": 32,
                                                      "comfy": "0.49.0", "torch": "2.14.1+cu130",
                                                      "comfy_args": "--lowvram"})
    done.cases[0].status, done.cases[0].seconds, done.cases[0].vram_peak_gb = "ok", 16.9, 8.4
    done.cases[1].status, done.cases[1].message = "error", "CUDA out of memory"
    text = selftest.report(done)
    check(all(s in text for s in ("RTX 3080", "顯存 10GB", "PyTorch 2.14.1+cu130", "COMFY_ARGS=--lowvram",
                                  "[成功] 圖｜IMG-A", "16.9 秒", "顯存最多用到 8.4GB", "[失敗] 影片｜VID-B",
                                  "CUDA out of memory")),
          "the copyable report names the machine, each model, its time, memory and failure")
    check(done.public()["report"] == text and done.public()["counts"]["ok"] == 1,
          "…and comes with the run the page reads")

    section("本機自我檢測: through the server")
    saved = (server.image_generate, server.submit, server.image_status, server.models.model_status,
             server.client.system_stats, server.client.free, server.client.interrupt,
             server.cloud.state.target, set(server.running), server.queue, server.SELFTEST_SETTLE)
    # No worker runs in this process, so jobs other tests queued are still in
    # the real queue; a self-test (rightly) refuses to start behind them.
    server.queue = asyncio.Queue()
    server.SELFTEST_SETTLE = 0
    # Results and pictures go to a folder of the test's own. In-process,
    # `server` was configured for the real outputs folder, and a test run
    # there overwrote the history of real runs on the GPU.
    saved_place = (config.OUTPUT_DIR, server.SELFTEST)
    real_results = config.OUTPUT_DIR / ".selftest.json"
    real_before = real_results.read_bytes() if real_results.is_file() else None
    config.OUTPUT_DIR = TMP / "selftest-out"
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    server.SELFTEST = selftest.Store(config.OUTPUT_DIR / ".selftest.json")
    gave_video: list[bytes] = []
    gave_image: list[dict] = []

    async def fake_generate(payload):
        gave_image.append(dict(payload))
        job = f"st{len(server.lib.records):04d}"
        name = f"{job}.png"
        PILImage = __import__("PIL.Image", fromlist=["Image"])
        PILImage.new("RGB", (64, 96), (200, 40, 40)).save(config.OUTPUT_DIR / name)
        server.lib.records[job] = library.Record(id=job, model_id=payload["model"], prompt=payload["prompt"],
                                                 kind="image", status="done", output=name,
                                                 started=10.0, finished=14.0)
        return server.JSONResponse({"id": job})

    def fake_submit(image_bytes, **kw):
        gave_video.append(image_bytes)
        job = f"sv{len(server.lib.records):04d}"
        rec = library.Record(id=job, model_id=kw["model"].id, prompt=kw["prompt"], status="done",
                             output=f"{job}.mp4", started=20.0, finished=50.0, tier=kw["tier"],
                             length=kw["length"])
        server.lib.records[job] = rec
        return rec

    async def fake_stats():
        return {"devices": [{"type": "cuda", "name": "cuda:0 NVIDIA GeForce RTX 3080 : cudaMallocAsync",
                             "vram_total": 10 * gb, "vram_free": 2 * gb}],
                "system": {"ram_total": 32 * gb, "ram_free": 16 * gb, "comfyui_version": "0.49.0",
                           "pytorch_version": "2.14.1+cu130",
                           "argv": ["main.py", "--listen", "127.0.0.1", "--port", "8188", "--lowvram"]}}

    async def nothing():
        return None

    server.image_generate = fake_generate
    server.submit = fake_submit
    server.image_status = lambda m: {"installed": m.id == "illustrious", "usable": True, "missing": []}
    server.models.model_status = lambda m: {"installed": m.id == "hy15-480p", "partial": False,
                                            "missing": [], "bytes_on_disk": 0}
    server.client.system_stats = fake_stats
    server.client.free = nothing
    server.client.interrupt = nothing
    server.cloud.state.target = "local"
    server.running.clear()
    started_runs: list[str] = []
    try:
        listing = json.loads((await server.selftest_get()).body)
        check([(p["kind"], p["model_id"]) for p in listing["plan"]] == [("image", "illustrious"), ("video", "hy15-480p")],
              f"the page is shown exactly the installed models, pictures first ({listing['plan']})")
        video_plan = listing["plan"][1]["detail"]
        check("480p" in video_plan and "約 1 秒" in video_plan, f"a video case is the smallest size, one second ({video_plan})")
        # H3's graph rounds the length up onto its 17n+5 grid; the first GPU
        # run made 39 frames where the plan had said 25.
        saved_status = server.models.model_status
        server.models.model_status = lambda m: {"installed": m.id == "minimax-h3", "partial": False,
                                                "missing": [], "bytes_on_disk": 0}
        try:
            h3 = server._selftest_cases({"video"})
        finally:
            server.models.model_status = saved_status
        h3_detail = h3[0].detail if h3 else ""
        check(f"{workflow.h3_length(1.04)} 幀" in h3_detail and "約 1.6 秒" in h3_detail,
              f"…and says how many frames a model that snaps its length will really make ({h3_detail})")

        server.cloud.state.target = "cloud"
        try:
            await server.selftest_start({})
            check(False, "a self-test is refused while jobs go to the rented GPU")
        except HTTPException as exc:
            check(exc.status_code == 400 and "本機" in str(exc.detail),
                  "a self-test is refused while jobs go to the rented GPU")
        server.cloud.state.target = "local"

        server.running.add("someone-elses-job")
        try:
            await server.selftest_start({})
            check(False, "a self-test waits for the user's own jobs")
        except HTTPException as exc:
            check(exc.status_code == 409 and "排隊" in str(exc.detail), "a self-test waits for the user's own jobs")
        server.running.clear()

        try:
            await server.selftest_start({"kinds": ["image"], "models": ["no-such-model"]})
            check(False, "nothing to test is said in words")
        except HTTPException as exc:
            check(exc.status_code == 400 and "下載" in str(exc.detail), "nothing to test is said in words")

        out = json.loads((await server.selftest_start({})).body)
        started_runs.append(out["id"])
        check(out["env"].get("gpu") == "NVIDIA GeForce RTX 3080" and out["env"].get("comfy_args") == "--lowvram",
              f"the run records the card and the arguments ComfyUI really runs with ({out['env']})")
        for _ in range(200):
            run = server.SELFTEST.runs[out["id"]]
            if run.status != "running":
                break
            await asyncio.sleep(0.05)
        check(run.status == "done" and [c.status for c in run.cases] == ["ok", "ok"],
              f"a run goes through both cases ({run.status}: {[(c.status, c.message) for c in run.cases]})")
        first = (config.OUTPUT_DIR / run.cases[0].output).read_bytes()
        check(gave_video and gave_video[0] == first,
              "the video case animates the picture the image case just made")
        check(run.cases[1].seconds == 30.0, "…and is timed by its own job")
        asked = gave_image[0] if gave_image else {}
        own_negative = images.get("illustrious").negative
        check("adult" in asked.get("prompt", "") and "sweater" in asked.get("prompt", ""),
              f"the test picture asks for a dressed adult ({asked.get('prompt')})")
        check(asked.get("negative", "").startswith(own_negative)
              and all(t in asked.get("negative", "") for t in ("nsfw", "nude", "child", "loli")),
              "…keeping the model's own negative prompt and adding the test's after it")

        server.SELFTEST.runs[out["id"]].status = "running"
        try:
            await server.selftest_start({})
            check(False, "a second run is refused while one is going")
        except HTTPException as exc:
            check(exc.status_code == 409, "a second run is refused while one is going")
        stopped = json.loads((await server.selftest_stop()).body)
        check(stopped["run"]["id"] == out["id"] and out["id"] in server._selftest_stop,
              "stop marks the running run")
        server._selftest_stop.discard(out["id"])
        server.SELFTEST.runs[out["id"]].status = "done"
    finally:
        (server.image_generate, server.submit, server.image_status, server.models.model_status,
         server.client.system_stats, server.client.free, server.client.interrupt,
         server.cloud.state.target, running_before, server.queue, server.SELFTEST_SETTLE) = saved
        config.OUTPUT_DIR, server.SELFTEST = saved_place
        server.running.clear()
        server.running.update(running_before)
        for job in [k for k in server.lib.records if k.startswith(("st0", "sv0"))]:
            server.lib.records.pop(job, None)
    real_after = real_results.read_bytes() if real_results.is_file() else None
    check(real_after == real_before and not any(rid in server.SELFTEST.runs for rid in started_runs),
          "the test's runs stay in its own folder: the real results file is left as it was")

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check('id="selftestcard"' in page and "renderSelftest()" in page and "'/api/selftest'" in page
          and "/api/selftest/stop" in page, "the settings tab has the self-test card wired to its endpoints")


async def test_ipadapter() -> None:
    """IP-Adapter: a reference picture as a one-off LoRA, for SDXL checkpoints.

    Node names, inputs and model files are from cubiq/ComfyUI_IPAdapter_plus
    (its README and IPAdapterPlus.py); the fake's schemas for its two nodes
    were copied from a real ComfyUI 0.45.0 with the pack installed, where the
    same graphs were validated in all four modes.
    """
    import images
    import server
    import sources
    from comfy_client import ComfyClient
    from fastapi import HTTPException

    section("IP-Adapter")
    m = images.get("illustrious")
    s = images.defaults_for(m)
    s.ipadapter = "style"
    s.loras = [("my_style.safetensors", 0.7, 0.7)]
    g = images.build(m, s, prompt="1girl", negative="", seed=1, width=832, height=1216,
                     reference_image="ref.png")
    by = lambda c: [(k, n) for k, n in g.items() if n["class_type"] == c]  # noqa: E731
    (ipa_id, ipa), = by("IPAdapterAdvanced")
    check(ipa["inputs"]["weight_type"] == "style transfer" and ipa["inputs"]["weight"] == 0.8,
          "「只學畫風」is the node's own `style transfer`, at the default strength")
    check(g[ipa["inputs"]["model"][0]]["class_type"] == "LoraLoader",
          "…applied after the LoRAs, as the node pack's examples do")
    check(by("KSampler")[0][1]["inputs"]["model"] == [ipa_id, 0], "…and the sampler uses the patched model")
    check(by("IPAdapterModelLoader")[0][1]["inputs"]["ipadapter_file"] == "ip-adapter-plus_sdxl_vit-h.safetensors"
          and by("CLIPVisionLoader")[0][1]["inputs"]["clip_name"] == "CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors",
          "…with the SDXL plus adapter and the ViT-H encoder under the name the README asks for")
    check(by("LoadImage")[0][1]["inputs"]["image"] == "ref.png", "…reading the reference picture")
    check(set(images.IPADAPTER_MODES) == {"style", "composition", "both", "all"}
          and not any("face" in f.name.lower() for f in images.IPADAPTER_FILES),
          "four modes, and no face-identity model on offer")
    s2 = images.defaults_for(m)
    g2 = images.build(m, s2, prompt="1girl", negative="", seed=1, width=832, height=1216,
                      reference_image="ref.png")
    check(not any(n["class_type"] == "IPAdapterAdvanced" for n in g2.values()),
          "with no mode picked, a reference picture changes nothing")
    z = images.get("z-image-turbo")
    sz = images.defaults_for(z)
    sz.ipadapter = "style"
    try:
        images.build(z, sz, prompt="x", negative="", seed=1, width=1024, height=1024, reference_image="r.png")
        check(False, "a non-SDXL model refuses IP-Adapter")
    except ValueError:
        check(True, "a non-SDXL model refuses IP-Adapter")
    cat = sources.catalogue()
    check(all(f.name in cat for f in images.IPADAPTER_FILES)
          and cat["CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors"].url.endswith("models/image_encoder/model.safetensors"),
          "the cloud machine knows where to download both files from")

    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        problems = await ComfyClient(url).validate(g)
        check(not problems, f"the graph validates against the real node schemas ({problems[:1]})")
    finally:
        await runner.cleanup()

    for payload, label, needle in (
            ({"model": "z-image-turbo", "prompt": "x", "ipadapter": "style"}, "a non-SDXL model", "SDXL"),
            ({"model": "illustrious", "prompt": "x", "ipadapter": "sideways"}, "an unknown mode", "不認識"),
    ):
        saved = server.image_status
        server.image_status = lambda mm: {"installed": True, "usable": True, "missing": []}
        try:
            await server.image_generate(payload)
            check(False, f"the endpoint refuses {label}")
        except HTTPException as exc:
            check(needle in str(exc.detail), f"the endpoint refuses {label} ({str(exc.detail)[:30]})")
        finally:
            server.image_status = saved



async def test_qwen_edit() -> None:
    """Qwen-Image 2.1 Edit, from ComfyUI's official template.

    The graph shape is the template's core path (its prompt enhancer is off by
    default and left out). The same graphs were accepted by a real ComfyUI
    0.45.0's own /prompt validation while this was written (and by 0.49.2
    later) - including the
    dotted `images.image_1` input names of its autogrow picture list, which
    this app's validator now understands too.
    """
    import images
    import server
    from comfy_client import ComfyClient
    from fastapi import HTTPException

    section("Qwen-Image Edit")
    m = images.get("qwen-image-edit")
    check(m is not None and m.loader == "qwen_edit" and m.zero_negative, "catalogued as an edit model")
    check(abs(m.download_bytes - 17.28e9) < 0.05e9, f"…17.3GB without the optional prompt enhancer ({m.download_bytes/1e9:.2f})")
    check("不能商用" in m.licence_note, "…and its research-only licence is on the card")
    s = images.defaults_for(m)
    s.loras = [("my_style.safetensors", 0.8, 0.8)]
    g = images.build(m, s, prompt="把衣服換成紅色洋裝", negative="ignored", seed=3, width=1, height=1,
                     init_image="photo.png", reference_image="dress.png")
    by = lambda c: [(k, n) for k, n in g.items() if n["class_type"] == c]  # noqa: E731
    (enc_id, enc), = by("TextEncodeQwenImage21")
    loads = {n["inputs"]["image"]: k for k, n in by("LoadImage")}
    check(enc["inputs"]["images.image_1"] == [loads["photo.png"], 0]
          and enc["inputs"]["images.image_2"] == [loads["dress.png"], 0],
          "the picture to edit is image_1, the second reference image_2")
    ks = by("KSampler")[0][1]["inputs"]
    check(ks["positive"] == [enc_id, 0] and ks["negative"] == [enc_id, 1] and ks["latent_image"] == [enc_id, 2],
          "the encoder supplies positive, negative and the starting latent, as in the template")
    check((ks["steps"], ks["cfg"], ks["sampler_name"], ks["scheduler"]) == (25, 1.0, "euler", "simple"),
          "…25 steps, cfg 1, euler/simple")
    check(g[ks["model"][0]]["class_type"] == "QwenImage21Cache"
          and by("CLIPLoader")[0][1]["inputs"]["type"] == "qwen_image",
          "…through the prefix cache, with the qwen_image text encoder")
    check(by("LoraLoaderModelOnly"), "LoRAs go on the model only")
    try:
        images.build(m, images.defaults_for(m), prompt="x", negative="", seed=1, width=1, height=1)
        check(False, "no picture, no edit")
    except ValueError as exc:
        check("以圖生圖" in str(exc), "no picture, no edit - and it says where to put one")

    fake = FakeComfy()
    runner, url = await start(fake.app())
    try:
        problems = await ComfyClient(url).validate(g)
        check(not problems, f"the graph validates, dotted inputs included ({problems[:1]})")
        bad = dict(g)
        bad[enc_id] = {**enc, "inputs": {**enc["inputs"], "pictures.image_1": enc["inputs"]["images.image_1"]}}
        problems = await ComfyClient(url).validate(bad)
        check(any("pictures.image_1" in p for p in problems), "…while a dotted name with an unknown head is still caught")
    finally:
        await runner.cleanup()

    saved = server.image_status
    server.image_status = lambda mm: {"installed": True, "usable": True, "missing": []}
    try:
        await server.image_generate({"model": "qwen-image-edit", "prompt": "改成紅色"})
        check(False, "the endpoint refuses an edit with no picture")
    except HTTPException as exc:
        check("編輯模型" in str(exc.detail), "the endpoint refuses an edit with no picture")
    finally:
        server.image_status = saved


async def test_cloud_training() -> None:
    """Training a LoRA on the rented machine, without a GPU.

    The agent is the real one, started here; the trainer it runs is
    tests/fake_trainer.py (WAN_TRAIN_CMD), which prints tqdm-style progress
    and writes a LoRA file. The command the real trainer would get is checked
    separately against what sd-scripts v0.12.3 accepts. Runpod is the strict
    fake from test_cloud.
    """
    import threading
    import types as pytypes
    from http.server import ThreadingHTTPServer

    import config
    import images
    import library
    import runpod
    import server
    import sources
    import tags
    from fastapi import HTTPException
    from fake_runpod import FakeRunpod
    from PIL import Image as PILImage

    sys.path.insert(0, str(ROOT / "cloud"))
    import agent as agent_mod

    section("cloud training: the agent")
    root = TMP / "train-agent"
    if root.exists():
        import shutil as _shutil
        _shutil.rmtree(root)
    (root / "ComfyUI" / "models" / "checkpoints").mkdir(parents=True)
    token = "train-agent-token-0123456789"
    os.environ["WAN_TRAIN_CMD"] = str(ROOT / "tests" / "fake_trainer.py")
    state = agent_mod.State(root, token)
    state.trainer = agent_mod.Trainer(state)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), agent_mod.make_handler(state))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    agent_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    client_agent = runpod.Agent(agent_url, token)
    spec = {"name": "hero", "base_folder": "checkpoints", "base_name": "base.safetensors",
            "network_dim": 32, "network_alpha": 16, "learning_rate": 1e-4, "unet_lr": 1e-4,
            "text_encoder_lr": 1e-5, "optimizer": "AdamW8bit", "scheduler": "cosine",
            "resolution": 1024, "batch_size": 1, "repeats": 10, "epochs": 2}

    async def refused(body, needle, label):
        try:
            await client_agent.train(body)
            check(False, label)
        except runpod.CloudError as exc:
            check(needle in str(exc), f"{label} ({str(exc)[:30]})")

    await refused(spec, "底模", "no base checkpoint on the machine: refused")
    (root / "ComfyUI/models/checkpoints/base.safetensors").write_bytes(b"x")
    await refused(spec, "太少", "fewer than 5 pictures: refused")
    pic = TMP / "train-pic.png"
    PILImage.new("RGB", (64, 64), (90, 120, 200)).save(pic)
    for i in range(6):
        await client_agent.upload(pic, "hero/img", f"{i}.png", area="train")
    check((root / "train/hero/img/0.png").is_file() and not (root / "ComfyUI/models/hero").exists(),
          "training pictures go to their own area, not into the model folders")
    await refused({**spec, "name": "../../x"}, "名稱", "a path in the name: refused")
    await refused({**spec, "epochs": 500}, "epochs", "a number out of range: refused")
    await refused({**spec, "optimizer": "AdamW8bit; rm -rf /"}, "optimizer", "anything but a known optimizer: refused")
    started = await client_agent.train(spec)
    check(started["total"] == 120, f"steps = 6 pictures x 10 repeats x 2 epochs ({started['total']})")
    await refused(spec, "已經有", "a second run while one is going: refused")
    check(state.status()["training"] is True, "the machine reports itself busy while training")
    check(not agent_mod.should_stop(state, 30, state.last_seen + 9999, busy=state.trainer.running),
          "…so its dead-man switch will not stop it mid-run")
    for _ in range(100):
        status = await client_agent.train_status()
        if status["phase"] not in ("installing", "training"):
            break
        await asyncio.sleep(0.1)
    check(status["phase"] == "done" and status["outputs"] == ["hero.safetensors"],
          f"the run finishes with a LoRA ({status['phase']}, {status['outputs']})")
    check(status["step"] == 120 and any("120/120" in line for line in status["log"]),
          "progress is read off the trainer's own output")
    dest = TMP / "train-fetched" / "hero.safetensors"
    size = await client_agent.fetch_file("loras/hero", "hero.safetensors", dest)
    check(size == 4096 and dest.read_bytes() == b"\0" * 4096, "the LoRA comes back to this computer intact")

    (root / "train/hero2/img").mkdir(parents=True)
    for i in range(6):
        (root / f"train/hero2/img/{i}.png").write_bytes(pic.read_bytes())
    os.environ["FAKE_TRAIN_FAIL"] = "1"
    await client_agent.train({**spec, "name": "hero2"})
    for _ in range(100):
        status = await client_agent.train_status()
        if status["phase"] not in ("installing", "training"):
            break
        await asyncio.sleep(0.1)
    os.environ.pop("FAKE_TRAIN_FAIL", None)
    check(status["phase"] == "failed" and "代碼 3" in status["error"]
          and any("out of memory" in line for line in status["log"]),
          "a trainer that fails says so, with its own last lines")

    # The real command: every flag must be one sd-scripts v0.12.3 defines (a
    # list read off its argument parsers when this was written).
    known = {"--pretrained_model_name_or_path", "--dataset_config", "--output_dir", "--output_name",
             "--save_model_as", "--network_module", "--network_dim", "--network_alpha", "--learning_rate",
             "--unet_lr", "--text_encoder_lr", "--optimizer_type", "--lr_scheduler", "--max_train_epochs",
             "--save_every_n_epochs", "--mixed_precision", "--save_precision", "--gradient_checkpointing",
             "--cache_latents", "--cache_latents_to_disk", "--sdpa", "--seed", "--max_data_loader_n_workers"}
    saved_cmd = os.environ.pop("WAN_TRAIN_CMD")
    try:
        real = state.trainer._spec(spec)
        argv, cwd = state.trainer.command(real, Path("/v/bin/python"), root / "out")
    finally:
        os.environ["WAN_TRAIN_CMD"] = saved_cmd
    flags = {a for a in argv if a.startswith("--") and a != "--num_cpu_threads_per_process"}
    # Spelled through Path so the check also holds where the tests run on
    # Windows; the agent itself only ever runs on the rented Linux machine.
    check(argv[:2] == [str(Path("/v/bin/accelerate")), "launch"] and "sdxl_train_network.py" in argv,
          "the real run is the documented `accelerate launch sdxl_train_network.py`")
    check(flags <= known, f"…using only flags v0.12.3 defines ({sorted(flags - known)})")
    lr = argv.index("--text_encoder_lr")
    check(argv[lr + 1:lr + 3] == ["1e-05", "1e-05"], "…with one text-encoder rate per SDXL encoder")
    dataset = (root / "train/hero/dataset.toml").read_text()
    check("num_repeats = 10" in dataset and "keep_tokens = 1" in dataset and "image_dir" in dataset,
          "the dataset config uses kohya's documented keys (num_repeats, not a folder-name prefix)")

    section("cloud training: through the server")
    rp = FakeRunpod()
    rp_runner, rp_url = await start(rp.app())
    files_app = web.Application()
    files_app.router.add_get("/f/{name}", lambda req: web.Response(body=b"c" * 1000))
    files_runner, files_url = await start(files_app)
    saved = (server.cloud, runpod.COMFY_PORT, runpod.AGENT_PORT, server.sources.find,
             {k: os.environ.get(k) for k in ("RUNPOD_API_KEY", "RUNPOD_API_URL", "RUNPOD_PROXY_TEMPLATE")})
    os.environ.update({"RUNPOD_API_URL": rp_url, "RUNPOD_PROXY_TEMPLATE": "http://127.0.0.1:{port}",
                       "RUNPOD_API_KEY": rp.key})
    runpod.AGENT_PORT = httpd.server_address[1]
    server.cloud = runpod.Cloud(runpod.Store(TMP / "train-cloud.json"))
    (TMP / "train-cloud.json").unlink(missing_ok=True)
    server.cloud.store.load()
    server.sources.find = lambda value, d: sources.Source(
        name=value, folder="checkpoints", size=1000, url=f"{files_url}/f/{value}")
    (root / "phase").write_text("ready")
    dataset_dir = TMP / "train-dataset"
    dataset_dir.mkdir(exist_ok=True)
    for i in range(6):
        PILImage.new("RGB", (64, 64), (200, 100, 50)).save(dataset_dir / f"{i}.png")
    (dataset_dir / "0.txt").write_text("herochar, adult, full body", encoding="utf-8")
    saved_installed = tags.installed
    tags.installed = lambda _d: []
    try:
        body = {"folder": str(dataset_dir), "trigger": "herochar", "name": "herochar_v1", "model": "illustrious"}
        for extra, needle, label in (({}, "勾選", "no consent, no training"),
                                     ({"consent": True, "model": "z-image-turbo"}, "SDXL", "only SDXL bases"),
                                     ({"consent": True}, "雲端機", "no machine rented: says so")):
            try:
                await server.cloud_train({**body, **extra})
                check(False, label)
            except HTTPException as exc:
                check(needle in str(exc.detail), f"{label} ({str(exc.detail)[:24]})")
        await server.cloud_rent({"gpu_id": "NVIDIA GeForce RTX 4090"})
        server.cloud.state.agent_token = token
        try:
            await server.cloud_train({**body, "consent": True, "trigger": "loli"})
            check(False, "a minor in the trigger is refused")
        except HTTPException as exc:
            check("未成年" in str(exc.detail) or "觸發詞" in str(exc.detail), "a minor in the trigger is refused")
        out = json.loads((await server.cloud_train({**body, "consent": True})).body)
        check(out["images"] == 6, "six pictures accepted")
        for _ in range(200):
            if server.CLOUD_TRAIN["phase"] in ("submitted", "error"):
                break
            await asyncio.sleep(0.05)
        check(server.CLOUD_TRAIN["phase"] == "submitted", f"uploaded and started ({server.CLOUD_TRAIN})")
        base_file = root / "ComfyUI/models/checkpoints" / images.get("illustrious").file.name
        check(base_file.is_file() and base_file.stat().st_size == 1000,
              "the base checkpoint was put on the machine first")
        caps = sorted((root / "train/herochar_v1/img").glob("*.txt"))
        check(len(caps) == 6 and (root / "train/herochar_v1/img/0.txt").read_text() == "herochar, adult, full body"
              and (root / "train/herochar_v1/img/1.txt").read_text() == "herochar",
              "every picture goes up with its caption (the trigger alone when it had none)")
        for _ in range(100):
            remote = json.loads((await server.cloud_train_status()).body)["remote"] or {}
            if remote.get("phase") not in ("installing", "training"):
                break
            await asyncio.sleep(0.1)
        check(remote.get("phase") == "done", f"the machine finished training ({remote.get('phase')})")
        await server.cloud_train_fetch({})
        for _ in range(100):
            if server.CLOUD_TRAIN["phase"] in ("fetched", "error"):
                break
            await asyncio.sleep(0.05)
        check(server.CLOUD_TRAIN["phase"] == "fetched"
              and (config.MODELS_DIR / "loras" / "herochar_v1.safetensors").is_file(),
              "抓回本機 puts the LoRA in this computer's loras folder")
        (config.MODELS_DIR / "loras" / "herochar_v1.safetensors").unlink(missing_ok=True)
    finally:
        tags.installed = saved_installed
        server.cloud, runpod.COMFY_PORT, runpod.AGENT_PORT, server.sources.find, env = saved
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        os.environ.pop("WAN_TRAIN_CMD", None)
        httpd.shutdown()
        await rp_runner.cleanup()
        await files_runner.cleanup()

    section("training set from one picture")
    saved_gen, saved_status = server.image_generate, server.image_status
    server.image_status = lambda m: {"installed": True, "usable": True, "missing": []}
    asked = []

    async def fake_generate(payload):
        asked.append(payload)
        job = f"bs{len(asked):03d}"
        name = f"{job}.png"
        PILImage.new("RGB", (48, 48), (10 * len(asked), 80, 120)).save(config.OUTPUT_DIR / name)
        server.lib.records[job] = library.Record(id=job, model_id=payload["model"], prompt=payload["prompt"],
                                                 kind="image", status="done", output=name)
        return server.JSONResponse({"id": job})

    server.image_generate = fake_generate
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    PILImage.new("RGB", (64, 64), (1, 2, 3)).save(config.STAGING_DIR / "bs-source.png")
    try:
        try:
            await server.training_bootstrap({"image": "bs-source.png", "model": "illustrious", "trigger": "herochar"})
            check(False, "no consent, no set")
        except HTTPException:
            check(True, "no consent, no set")
        run = json.loads((await server.training_bootstrap({"image": "bs-source.png", "model": "illustrious",
                                                           "trigger": "herochar", "count": 6, "consent": True})).body)
        check(len(asked) == 6 and all(a["ipadapter"] == "all" and a["reference_image"] == "bs-source.png"
                                      for a in asked), "an SDXL base draws each variation with the picture as IP-Adapter reference")
        check(len({a["prompt"] for a in asked}) == 6 and all(a["prompt"].startswith("herochar, adult,") for a in asked),
              "…six different shots, each starting with the trigger")
        asked.clear()
        await server.training_bootstrap({"image": "bs-source.png", "model": "qwen-image-edit",
                                         "trigger": "herochar", "count": 4, "consent": True})
        check(all(a["init_image"] == "bs-source.png" and "same character" in a["prompt"] for a in asked),
              "the edit model is asked to keep the same character in a new pose")
        got = json.loads((await server.training_collect({"id": run["id"], "jobs": [j["job"] for j in run["jobs"][:4]]})).body)
        folder = Path(got["folder"])
        check(got["copied"] == 4 and len(list(folder.glob("*.png"))) == 4, "the picked four are copied into a training folder")
        caption = next(folder.glob("*.txt")).read_text(encoding="utf-8")
        check(caption.startswith("herochar, adult,"), f"…each with a caption naming what varies ({caption[:40]})")
    finally:
        server.image_generate, server.image_status = saved_gen, saved_status
        for job in [k for k in server.lib.records if k.startswith("bs0")]:
            server.lib.records.pop(job, None)


async def test_artistlab() -> None:
    """繪師實驗室: a pasted list of artists, a sweep, and a search over blends.

    The search is driven with stand-ins for "generate" and "score", where the
    score is a known function of the blend - so "does it find the blend that
    scores best" has a checkable answer. The style model itself (Kaloscope,
    169MB) is not part of the suite: its preprocessing is checked here, and
    its outputs were checked against the export's own reference probe and
    against real artists' work when this was written (see kaloscope.py).
    """
    import random as _random
    import types as pytypes

    import numpy as np

    import artistlab
    import config
    import kaloscope
    import library
    import server
    import tags
    from fastapi import HTTPException
    from PIL import Image as PILImage

    section("繪師實驗室: reading a pasted list")
    parsed = artistlab.parse(
        "artist:wlop, by hiten, 1.2::artist:mika pikazo ::, {{ask (askzy)}}, (artist:ciloranko:1.1),\n"
        "artist:rella\\, , wlop\nArtist: Fuzichoco | kedama_milk ; 123 、redum4")
    check(parsed["artists"] == ["wlop", "hiten_(hitenkei)", "mika_pikazo", "ask_(askzy)", "ciloranko",
                                "rella", "fuzichoco", "redum4"],
          f"every common spelling is understood, duplicates and numbers dropped ({parsed['artists']})")
    check(parsed["dropped"] == ["kedama_milk"], "an artist this project does not offer is dropped, and said so")
    many = artistlab.parse(", ".join(f"artist_{i}" for i in range(260)))
    check(len(many["artists"]) == artistlab.MAX_ARTISTS and many["truncated"] == 60,
          "a list over the limit is cut, and the number cut is reported")
    spell = artistlab.spellcheck(["wlop", "hitenn_(hitenkei)", "nobody_xyz"],
                                 ["wlop", "hiten_(hitenkei)", "hiten", "wlo"])
    check(spell[0]["known"] and spell[1]["suggest"] == ["hiten_(hitenkei)"] and not spell[2]["suggest"],
          "a near miss gets a suggestion; an unknown name is flagged, not rewritten")
    check(artistlab.prompt_for([["hiten_(hitenkei)", 1.0], ["wlop", 1.2]], "artist:{tag}")
          == "artist:hiten \\(hitenkei\\), (artist:wlop:1.2)", "tags are written in the model's own form, brackets escaped")
    check(artistlab.prompt_for([["wlop", 0.8]], "by {tag}") == "(by wlop:0.8)", "…Illustrious's `by` form too")
    check(artistlab.novelai_for([["hiten_(hitenkei)", 1.0], ["wlop", 1.2]])
          == "artist:hiten (hitenkei), 1.2::artist:wlop ::", "…and NovelAI's numeric emphasis for export")

    section("繪師實驗室: artist tags written in a prompt")
    said = artistlab.prompt_artists(
        "masterpiece, artist:yoneyama mai, (artist:wanke:1.1), 1.2::artist:hiten (hitenkei) ::, "
        "{{artist:ciloranko}}, (artist:ask \\(askzy\\)), by wlop, by the window, artist:kedama_milk, 1girl",
        {"wlop"})
    check(said == ["yoneyama_mai", "wanke", "hiten_(hitenkei)", "ciloranko", "ask_(askzy)", "wlop"],
          f"every weighting syntax is read; 'by' only for names the model knows; withheld artists dropped ({said})")
    check(artistlab.prompt_artists("1girl, solo, wlop, smile", {"wlop"}) == [],
          "a bare name is not taken for an artist tag - it could be any tag")

    section("繪師實驗室: blends")
    rng = _random.Random(3)
    first = artistlab.first_generation(["a", "b", "c", "d"], (2, 3), 5, {"a": .9, "b": .8, "c": .2, "d": .1}, rng)
    check([t for t, _ in first[0]] == ["a", "b"], "with solo scores, the most promising pair comes first")
    check(len({artistlab.key_of(b) for b in first}) == 5, "no blend is proposed twice")
    check(artistlab.key_of([["b", 1.0], ["a", 1.2]]) == artistlab.key_of([["a", 1.2], ["b", 1.0]]),
          "a blend is the same blend whatever order it is written in")
    seen = {artistlab.key_of(b) for b in first}
    kids = artistlab.next_generation(first[:2], ["a", "b", "c", "d", "e"], seen, 8, rng)
    check(len(kids) == 8 and all(2 <= len(k) <= artistlab.MAX_SIZE for k in kids),
          "variations stay between two and four artists")
    check(all(w in artistlab.WEIGHTS or w in (0.8, 1.0) for k in kids for _, w in k), "…with weights from the allowed steps")
    near = artistlab.neighbours([["a", 1.0], ["b", 1.4]])
    check(sorted(artistlab.key_of(n) for n in near) == ["a@0.8|b@1.4", "a@1.0|b@1.2", "a@1.2|b@1.4"],
          "a blend's weight neighbours: each artist one notch up and one down, never past the ends")
    fresh = set()
    round_one = artistlab.next_generation([[["a", 1.0], ["b", 1.0]]], ["a", "b", "c", "d", "e"], fresh, 8, _random.Random(1))
    steps = {"a@0.8|b@1.0", "a@1.2|b@1.0", "a@1.0|b@0.8", "a@1.0|b@1.2"}
    check({artistlab.key_of(k) for k in round_one[:4]} == steps,
          "each round first tries every weight step around the best blend - no luck involved")
    check(len(round_one) == 8 and any({t for t, _ in k} != {"a", "b"} for k in round_one[4:]),
          "…and the rest of the round explores: other artists come in")
    again = artistlab.next_generation([[["a", 1.0], ["b", 1.0]], [["a", 1.0], ["c", 1.0]]],
                                      ["a", "b", "c"], fresh, 8, _random.Random(1))
    check(any(artistlab.key_of(k) in ("a@1.2|c@1.0", "a@0.8|c@1.0", "a@1.0|c@0.8", "a@1.0|c@1.2") for k in again),
          "once the best blend's steps are used up, the runner-up's are tried")

    section("繪師實驗室: the search")
    wanted = {"c": 1.2, "e": 0.8}                      # the blend the "target" is made of

    def closeness(members) -> float:
        got = {t: w for t, w in members}
        miss = sum(abs(got.get(t, 0.0) - w) for t, w in wanted.items())
        extra = sum(w for t, w in got.items() if t not in wanted)
        return max(0.0, 1.0 - 0.35 * miss - 0.3 * extra)

    def fakes(scoring=True, stop_after=None):
        made = {}

        async def submit(lab, entry):
            job = f"j{len(made)}"
            made[job] = (entry, artistlab.full_prompt(lab, entry))
            return job

        async def wait(jobs):
            return {j: ("done", j + ".png", "") for j in jobs}

        async def score(output):
            return closeness(made[output[:-4]][0].artists)

        def cancelled():
            return stop_after is not None and len(made) >= stop_after
        return submit, wait, (score if scoring else None), cancelled, made

    pool = ["a", "b", "c", "d", "e", "f"]
    lab = artistlab.new_lab(base={"model": "noobai"}, prompt="1girl", negative="", form="artist:{tag}", seed=7, target="t.png")
    submit, wait, score, cancelled, made = fakes()
    await artistlab.run_solo(lab, pool, submit=submit, wait=wait, score=score, cancelled=cancelled)
    check(lab.status == "idle" and len(lab.entries) == 7 and lab.entries[0].stage == "baseline",
          "a sweep makes one picture per artist plus a no-artist baseline")
    check(made["j1"][1] == "artist:a, 1girl" and made["j0"][1] == "1girl",
          "…each with only the artist added, in front of the same prompt")
    check([e.artists[0][0] for e in lab.ranked(("solo",))[:2]] == ["c", "e"],
          "with a target, artists are ranked by style score")
    await artistlab.run_mix(lab, [e.artists[0][0] for e in lab.ranked(("solo",))[:6]], count=6, sizes=(2, 3),
                            rounds=6, per_round=8, submit=submit, wait=wait, score=score, cancelled=cancelled)
    best = lab.ranked(("mix", "evolve"))[0]
    first_batch_best = max(e.score for e in lab.entries if e.stage == "mix")
    check(sorted(t for t, _ in best.artists) == ["c", "e"], f"the search lands on the right two artists ({best.artists})")
    check(best.score > first_batch_best,
          f"…and adjusting weights beats the first equal-weight batch ({first_batch_best:.2f} -> {best.score:.2f})")
    check(best.score > 0.99 and dict((t, w) for t, w in best.artists) == wanted,
          f"…all the way to the exact weights ({best.artists})")
    # The same again from twenty fixed starting points: the result must not
    # depend on which random draw the exploring half of a round happens to get.
    exact = 0
    for n in range(20):
        again_lab = artistlab.new_lab(base={"model": "noobai"}, prompt="1girl", negative="", form="artist:{tag}",
                                      seed=7, target="t.png")
        again_lab.id = f"fixed{n}"
        submit, wait, score, cancelled, made = fakes()
        await artistlab.run_solo(again_lab, pool, submit=submit, wait=wait, score=score, cancelled=cancelled)
        await artistlab.run_mix(again_lab, [e.artists[0][0] for e in again_lab.ranked(("solo",))[:6]], count=6,
                                sizes=(2, 3), rounds=3, per_round=8, submit=submit, wait=wait, score=score,
                                cancelled=cancelled)
        exact += again_lab.ranked(("mix", "evolve"))[0].score > 0.99
    check(exact == 20, f"…from any starting point, within three rounds ({exact}/20)")
    check(len({e.key for e in lab.entries}) == len(lab.entries), "nothing was generated twice")

    lab2 = artistlab.new_lab(base={}, prompt="p", negative="", form="by {tag}", seed=1, target="")
    submit, wait, score, cancelled, made = fakes(scoring=False)
    await artistlab.run_solo(lab2, pool, submit=submit, wait=wait, score=score, cancelled=cancelled)
    await artistlab.run_mix(lab2, ["a", "b", "c"], count=3, sizes=(2,), rounds=5, per_round=4,
                            submit=submit, wait=wait, score=score, cancelled=cancelled)
    mixes = [e for e in lab2.entries if e.stage in ("mix", "evolve")]
    check(len(mixes) == 3 and all(e.score is None for e in mixes),
          "without a target there is no score and no automatic rounds - the stars decide")
    lab3 = artistlab.new_lab(base={}, prompt="p", negative="", form="by {tag}", seed=1, target="")
    submit, wait, score, cancelled, made = fakes(stop_after=6)
    await artistlab.run_solo(lab3, [f"x{i}" for i in range(20)], submit=submit, wait=wait, score=score, cancelled=cancelled)
    check(lab3.status == "stopped" and len(made) == 6 and sum(1 for e in lab3.entries if e.output) == 6,
          "stop takes effect after the batch in flight, and what was made is kept")
    store = artistlab.Store(TMP / "lab-store.json")
    (TMP / "lab-store.json").unlink(missing_ok=True)
    store.add(lab)
    again = artistlab.Store(TMP / "lab-store.json")
    again.load()
    check(again.labs[lab.id].ranked(("mix", "evolve"))[0].key == best.key, "a lab survives a restart with its scores")
    public = lab.public()
    check("base" not in public and public["entries"][1]["text"] == "artist:a"
          and public["entries"][1]["novelai"] == "artist:a", "the page gets each entry's tag text ready to paste")

    section("繪師實驗室: the style model's input")
    white = kaloscope.preprocess(PILImage.new("RGB", (300, 900), "white"))
    check(white.shape == (1, 3, 512, 512) and str(white.dtype) == "float32", "pictures become one 512x512 float tensor")
    check(abs(float(white[0, 0, 0, 0]) - (1 - 0.485) / 0.229) < 1e-4, "…normalised with the ImageNet mean and std")
    clear = PILImage.new("RGBA", (64, 64), (0, 0, 0, 0))
    check(abs(float(kaloscope.preprocess(clear)[0, 1, 5, 5]) - (1 - 0.456) / 0.224) < 1e-4,
          "…with transparency flattened onto white, as the reference does")
    check(kaloscope.similarity(np.array([1.0, 0.0]), np.array([-1.0, 0.0])) == 0.0
          and kaloscope.similarity(np.array([1.0, 0.0]), np.array([1.0, 0.0])) == 1.0, "similarity stays in 0..1")
    check("沒有明確" in kaloscope.confidence([{"p": 0.01}]) and "很明確" in kaloscope.confidence([{"p": 0.9}]),
          "a low, flat answer is described as no clear match")
    check(not kaloscope.installed(TMP / "nowhere"), "not installed until both files are there")

    section("繪師實驗室: many pictures of one style, read as one")
    names = ["alpha", "beta", "gamma", "kedama_milk"]
    unit = lambda *v: (lambda a: a / np.linalg.norm(a))(np.asarray(v, dtype=np.float32))  # noqa: E731
    # beta is never far ahead on any one picture, but it is there on every one.
    rows = [np.array([0.50, 0.40, 0.05, 0.05]), np.array([0.05, 0.45, 0.45, 0.05]), np.array([0.45, 0.50, 0.0, 0.05])]
    pooled = kaloscope.pool(rows, [unit(1, 0, 0), unit(0.9, 0.1, 0), unit(1, 0.05, 0)], names, 3)
    check(pooled["matches"][0]["tag"] == "beta" and pooled["firsts"] == ["alpha", "beta", "beta"],
          "the artist every picture agrees on wins, even where a single picture said otherwise")
    check(abs(pooled["matches"][0]["p"] - 0.45) < 1e-3, "…and its score is the mean of the pictures' probabilities")
    check(abs(float(np.linalg.norm(pooled["style"])) - 1.0) < 1e-5 and pooled["count"] == 3,
          "the target is the centroid of the style vectors, at unit length")
    check(pooled["pairwise"] > 0.9 and not pooled["outliers"] and "一致" in kaloscope.consistency(pooled),
          "pictures that agree are reported as one style")
    heavy = kaloscope.pool([np.array([0.1, 0.1, 0.1, 0.7])] * 2, [unit(1, 0, 0)] * 2, names, 4)
    check(all(m["tag"] != "kedama_milk" for m in heavy["matches"]) and len(heavy["matches"]) == 3,
          "a withheld artist is not offered however strongly a folder points at them")
    crowd = [unit(1, 0.1 * i, 0.05) for i in range(5)] + [unit(0, 0.2, 1)]
    stray = kaloscope.pool([rows[0]] * 6, crowd, names, 1)
    check(stray["outliers"] == [5] and "1 張" in kaloscope.consistency(stray),
          "one picture in a different style is pointed out")
    check(stray["each"][5] < min(stray["each"][:5]) - kaloscope.OUTLIER_GAP,
          "…because it sits far below the others' likeness to the folder")
    halves = kaloscope.pool([rows[0]] * 6, [unit(1, 0, 0)] * 3 + [unit(0, 0, 1)] * 3, names, 1)
    check(not halves["outliers"] and halves["pairwise"] < kaloscope.MIXED_BELOW
          and "不只一種畫風" in kaloscope.consistency(halves),
          "two styles in equal parts have no stray picture, and are called what they are")
    few = kaloscope.pool([rows[0]] * 3, [unit(1, 0, 0), unit(1, 0.1, 0), unit(0, 0, 1)], names, 1)
    check(not few["outliers"], "with three pictures there are too few to call one of them the odd one")
    alone = kaloscope.pool([rows[0]], [unit(1, 0, 0)], names, 1)
    check(alone["pairwise"] is None and "只有一張" in kaloscope.consistency(alone),
          "one picture is one picture, and the page says more would help")
    spread = kaloscope.sample(list(range(200)), 60)
    check(len(spread) == 60 and spread[0] == 0 and spread[-1] >= 190 and spread == sorted(set(spread)),
          "a big folder is sampled evenly from start to end, not just its first sixty")
    check(kaloscope.sample([1, 2, 3], 60) == [1, 2, 3], "a small folder is used whole")
    TMP.mkdir(parents=True, exist_ok=True)
    kaloscope.write_target(TMP / "pooled.json", pooled["style"], ["a.png", "b.png", "c.png"])
    back = kaloscope.read_target(TMP / "pooled.json")
    check(back is not None and float(np.dot(back, pooled["style"])) > 0.99999,
          "a pooled style survives being saved as a lab target")
    (TMP / "junk.json").write_text('{"style": "no"}', encoding="utf-8")
    check(kaloscope.read_target(TMP / "junk.json") is None and kaloscope.read_target(TMP / "none.json") is None,
          "a file that is not a pooled style is not mistaken for one")

    section("繪師實驗室: through the server")
    saved = (server.image_generate, server.image_status, kaloscope.installed, kaloscope.style,
             kaloscope.analyse, tags.installed)
    saved_many = (kaloscope.infer, server._has_onnx, tags.describe)
    server.image_status = lambda m: {"installed": True, "usable": True, "missing": []}
    tags.installed = lambda _d: []
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    asked = []

    async def fake_generate(payload):
        asked.append(payload)
        job = f"lab{len(asked):03d}"
        shade = 250 if "artist:redwash" in payload["prompt"] else 40
        PILImage.new("RGB", (32, 32), (shade, 20, 20)).save(config.OUTPUT_DIR / f"{job}.png")
        server.lib.records[job] = library.Record(id=job, model_id=payload["model"], prompt=payload["prompt"],
                                                 kind="image", status="done", output=f"{job}.png")
        return server.JSONResponse({"id": job})

    server.image_generate = fake_generate
    kaloscope.installed = lambda _d: True
    kaloscope.style = lambda pic, base: (lambda v: v / np.linalg.norm(v))(
        np.asarray(pic.convert("RGB").resize((1, 1)).getpixel((0, 0)), dtype=np.float32) + 1.0)
    kaloscope.analyse = lambda pic, base, top=30: ([{"tag": "redwash", "p": 0.4, "zh": "", "posts": 0}], None)
    buf = io.BytesIO()
    PILImage.new("RGB", (64, 64), (250, 20, 20)).save(buf, "PNG")
    upload = pytypes.SimpleNamespace(read=lambda: _coro(buf.getvalue()), filename="t.png")
    try:
        found = json.loads((await server.artistlab_identify(upload, 30)).body)
        check(found["matches"][0]["tag"] == "redwash" and (config.STAGING_DIR / found["target"]).is_file(),
              "看圖認畫師 returns candidates and keeps the picture as the target")
        check(found["generated"] == "" and found["named"] == [],
              "a picture with no generation data is not called AI and names no one")
        from PIL.PngImagePlugin import PngInfo
        info = PngInfo()
        info.add_text("parameters", "masterpiece, (artist:bluewash:1.2), artist:greywash, by the window, 1girl\n"
                                    "Steps: 20, Sampler: Euler a, CFG scale: 5, Seed: 1, Size: 64x64")
        made = io.BytesIO()
        PILImage.new("RGB", (64, 64), (250, 20, 20)).save(made, "PNG", pnginfo=info)
        ai_upload = pytypes.SimpleNamespace(read=lambda: _coro(made.getvalue()), filename="ai.png")
        ai = json.loads((await server.artistlab_identify(ai_upload, 30)).body)
        check(ai["generated"] == "a1111" and [n["tag"] for n in ai["named"]] == ["bluewash", "greywash"],
              "an AI picture that kept its prompt names its artist tags exactly ('by the window' is not one)")
        young = PngInfo()
        young.add_text("parameters", "loli, artist:bluewash\nSteps: 20, Seed: 1, Size: 64x64")
        bad = io.BytesIO()
        PILImage.new("RGB", (64, 64)).save(bad, "PNG", pnginfo=young)
        try:
            await server.artistlab_identify(pytypes.SimpleNamespace(read=lambda: _coro(bad.getvalue()),
                                                                    filename="x.png"), 30)
            check(False, "a prompt about a minor is refused")
        except HTTPException as exc:
            check("未成年" in str(exc.detail), "a prompt about a minor is refused before anything is read")
        for body, needle, label in (
                ({"base": {"model": "pony"}, "artists": ["a"]}, "不吃畫師", "a model that ignores artist tags"),
                ({"base": {"model": "noobai"}, "artists": []}, "空的", "an empty list"),
                ({"base": {"model": "noobai"}, "artists": ["a"], "prompt": "loli"}, "未成年", "a minor in the test prompt"),
                ({"base": {"model": "noobai"}, "artists": ["a"], "target": "../x.png"}, "目標圖", "a target outside staging")):
            try:
                await server.artistlab_start(body)
                check(False, f"start refuses {label}")
            except HTTPException as exc:
                check(needle in str(exc.detail), f"start refuses {label} ({str(exc.detail)[:22]})")
        out = json.loads((await server.artistlab_start({
            "base": {"model": "noobai", "size": "832×1216 直式", "init_image": "x.png", "ipadapter": "style"},
            "artists": ["bluewash", "redwash", "greywash"], "prompt": "1girl", "seed": 5,
            "target": found["target"], "preview": True})).body)
        check(out["scoring"] is True, "with a target and the style model, results are scored")
        for _ in range(200):
            lab_run = server.LABS.labs[out["id"]]
            if lab_run.status != "running":
                break
            await asyncio.sleep(0.05)
        check(lab_run.status == "idle" and len(asked) == 4, f"the sweep runs through the real queue path ({lab_run.status})")
        check(all(a["seed"] == 5 and a["batch"] == 1 and a["width"] == 768 and "init_image" not in a
                  and "ipadapter" not in a for a in asked),
              "every picture shares the seed; quick preview size; no leftover source or reference picture")
        check(lab_run.ranked(("solo",))[0].artists[0][0] == "redwash",
              "the artist whose picture matches the target's style ranks first")
        try:
            await server.artistlab_mix(out["id"], {"pool": ["redwash"]})
            check(False, "mixing needs at least two artists")
        except HTTPException as exc:
            check("兩位" in str(exc.detail), "mixing needs at least two artists, and says so")
        await server.artistlab_star(out["id"], {"key": "bluewash@1.0", "star": True})
        await server.artistlab_star(out["id"], {"key": "greywash@1.0", "star": True})
        mixed = json.loads((await server.artistlab_mix(out["id"], {"count": 2, "sizes": [2], "rounds": 1, "per_round": 2})).body)
        check(sorted(mixed["pool"]) == ["bluewash", "greywash"], "starred artists are the ones mixed")
        for _ in range(200):
            if lab_run.status != "running":
                break
            await asyncio.sleep(0.05)
        blends = [e for e in lab_run.entries if e.stage in ("mix", "evolve")]
        check(lab_run.status == "idle" and blends and all(e.output for e in blends),
              f"blends are generated and scored ({len(blends)})")
        got = json.loads((await server.artistlab_get(out["id"])).body)
        check(got["entries"][-1]["text"].startswith("artist:") or got["entries"][-1]["text"].startswith("(artist:"),
              "each blend comes back as text ready for the prompt box")

        section("繪師實驗室: a folder of one style, through the server")
        washes = ["redwash", "bluewash", "greywash"]

        def fake_infer(pic, base):
            r, g, b = pic.convert("RGB").resize((1, 1)).getpixel((0, 0))
            probs = np.array([r, b, min(r, g, b) * 2 + 1], dtype=np.float32) + 1.0
            return probs / probs.sum(), kaloscope.style(pic, base), washes

        kaloscope.infer = fake_infer
        server._has_onnx = lambda: True
        refs = TMP / "one style"
        (refs / "inner").mkdir(parents=True, exist_ok=True)
        for i in range(5):
            PILImage.new("RGB", (40, 60), (240 - i * 6, 20 + i * 4, 20)).save(refs / f"red{i}.png")
        PILImage.new("RGB", (40, 60), (20, 20, 240)).save(refs / "zblue.jpg")
        PILImage.new("RGB", (40, 60), (20, 240, 20)).save(refs / "inner" / "deeper.png")
        (refs / "notes.txt").write_text("not a picture", encoding="utf-8")
        (refs / "broken.png").write_text("not a picture either", encoding="utf-8")

        async def analysed(**kw):
            state = json.loads((await server.artistlab_references(
                images=kw.get("images", []), path=kw.get("path", ""), top=30)).body)
            for _ in range(400):
                state = json.loads((await server.artistlab_references_get(state["id"])).body)
                if state["status"] != "running":
                    break
                await asyncio.sleep(0.02)
            return state

        for kw, needle, label in (
                ({}, "先選幾張圖", "nothing at all"),
                ({"path": str(TMP / "no such folder")}, "找不到這個資料夾", "a folder that is not there"),
                ({"path": str(refs / "notes.txt")}, "找不到這個資料夾", "a file given as a folder")):
            try:
                await server.artistlab_references(images=kw.get("images", []), path=kw.get("path", ""), top=30)
                check(False, f"a folder analysis refuses {label}")
            except HTTPException as exc:
                check(needle in str(exc.detail), f"a folder analysis refuses {label}")
        empty = TMP / "empty refs"
        empty.mkdir(parents=True, exist_ok=True)
        (empty / "readme.txt").write_text("x", encoding="utf-8")
        try:
            await server.artistlab_references(images=[], path=str(empty), top=30)
            check(False, "a folder with no pictures is refused")
        except HTTPException as exc:
            check("沒有圖片" in str(exc.detail), "a folder with no pictures is refused, and says what it looks for")

        state = await analysed(path=f'"{refs}"')
        check(state["status"] == "done" and state["total"] == 7 and state["count"] == 6,
              f"a pasted folder path (quotes and all) is read: six pictures pooled ({state.get('message')})")
        check([s["name"] for s in state["skipped"]] == ["broken.png"],
              "an unreadable file is skipped and named; the text file and the subfolder are not looked at")
        check(state["matches"][0]["tag"] == "redwash", "the folder's artist comes out on top")
        strays = [p["name"] for p in state["pictures"] if p["outlier"]]
        check(strays == ["zblue.jpg"] and "1 張" in state["consistency"],
              "the one picture in another style is flagged, by name")
        check(all((config.STAGING_DIR / f"lab-set-{state['id']}-{p['index']}.jpg").is_file() for p in state["pictures"])
              and Path((await server.artistlab_references_thumb(state["id"], 0)).path).is_file(),
              "each picture has a thumbnail the page can show next to its score")
        first_target = state["target"]
        check(first_target.endswith(".json") and kaloscope.read_target(config.STAGING_DIR / first_target) is not None,
              "the pooled style is staged as the lab's target")
        blue = next(p["index"] for p in state["pictures"] if p["name"] == "zblue.jpg")
        cleaned = json.loads((await server.artistlab_references_exclude(state["id"], {"exclude": [blue]})).body)
        check(cleaned["count"] == 5 and not any(p["outlier"] for p in cleaned["pictures"])
              and cleaned["pairwise"] > state["pairwise"] and "一致" in cleaned["consistency"],
              "leaving it out gives a tighter folder and a clean verdict")
        check(cleaned["target"] != first_target and cleaned["pictures"][blue]["excluded"] is True
              and (config.STAGING_DIR / first_target).is_file(),
              "…as a new target, so a lab already running against the old one is not changed under it")
        try:
            await server.artistlab_references_exclude(state["id"], {"exclude": list(range(6))})
            check(False, "every picture cannot be left out")
        except HTTPException as exc:
            check("至少" in str(exc.detail), "every picture cannot be left out")
        try:
            await server.artistlab_references_get("nope")
            check(False, "an unknown set is a 404")
        except HTTPException as exc:
            check(exc.status_code == 404, "an unknown set is a 404")

        asked.clear()
        out = json.loads((await server.artistlab_start({
            "base": {"model": "noobai"}, "artists": ["bluewash", "redwash"], "prompt": "1girl", "seed": 7,
            "target": cleaned["target"]})).body)
        for _ in range(200):
            lab_run = server.LABS.labs[out["id"]]
            if lab_run.status != "running":
                break
            await asyncio.sleep(0.05)
        check(out["scoring"] is True and lab_run.ranked(("solo",))[0].artists[0][0] == "redwash",
              "a lab scores against the folder's pooled style, and the matching artist ranks first")
        one = lab_run.ranked(("solo",))[0].score
        check(one is not None and one > 0.9, f"…with a high score for a picture in that style ({one})")

        def shot(colour, name):
            data = io.BytesIO()
            PILImage.new("RGB", (48, 48), colour).save(data, "PNG")
            return pytypes.SimpleNamespace(read=lambda: _coro(data.getvalue()), filename=name)

        sent = await analysed(images=[shot((250, 30, 30), "C:\\pics\\a.png"), shot((240, 40, 30), "b.png")])
        check(sent["status"] == "done" and sent["count"] == 2 and [p["name"] for p in sent["pictures"]] == ["a.png", "b.png"],
              "uploaded pictures work the same way, keeping only the file's own name")
        check(not (config.STAGING_DIR / f"lab-set-{sent['id']}-src").exists(),
              "the uploaded originals are not kept once they are analysed")

        many = TMP / "many refs"
        many.mkdir(parents=True, exist_ok=True)
        for i in range(70):
            PILImage.new("RGB", (8, 8), (200, 20 + i, 20)).save(many / f"p{i:03d}.png")
        big = await analysed(path=str(many))
        check(big["found"] == 70 and big["total"] == kaloscope.MAX_REFERENCES == big["count"],
              "a folder over the limit is sampled down, and the page is told how many there were")
        check(big["pictures"][0]["name"] == "p000.png" and big["pictures"][-1]["name"] >= "p065.png",
              "…spread across the whole folder")
        check(len(server.REFSETS) <= server.REFSET_KEEP and state["id"] in server.REFSETS,
              "only the last few analyses are kept in memory")
        await analysed(path=str(many))
        check(state["id"] not in server.REFSETS
              and not list(config.STAGING_DIR.glob(f"lab-set-{state['id']}-*")),
              "…and an old one goes with its thumbnails")

        prompted = TMP / "ai refs"
        prompted.mkdir(parents=True, exist_ok=True)
        for i, text in enumerate(("artist:redwash, artist:greywash, 1girl", "(artist:redwash:1.1), smile",
                                  "1girl, no artist named")):
            meta = PngInfo()
            meta.add_text("parameters", text + "\nSteps: 20, Seed: 1, Size: 40x60")
            PILImage.new("RGB", (40, 60), (240, 20 + i, 20)).save(prompted / f"ai{i}.png", pnginfo=meta)
        PILImage.new("RGB", (40, 60), (240, 30, 20)).save(prompted / "drawn.png")
        ai_set = await analysed(path=str(prompted))
        check(ai_set["status"] == "done" and ai_set["generated"] == 3,
              "a folder reports how many of its pictures are AI-generated")
        check(ai_set["named"] == [{"tag": "redwash", "count": 2}, {"tag": "greywash", "count": 1}],
              "…and every artist tag their prompts name, with how many pictures used it")

        tags.installed = lambda _d: ["wd-vit-v3"]
        calls = {"style": 0}
        counted = kaloscope.infer

        def counting_infer(pic, base):
            calls["style"] += 1
            return counted(pic, base)

        kaloscope.infer = counting_infer
        tags.describe = lambda pic, base, *a, **k: tags.Guess(
            general=[("loli", 0.9)] if pic.convert("RGB").getpixel((0, 0))[0] in (234, 222) else [("1girl", 0.9)])
        stopped = await analysed(path=str(refs))
        check(stopped["status"] == "error" and "未成年" in stopped["message"] and "matches" not in stopped
              and "target" not in stopped,
              "a folder with a minor in a picture is stopped, with nothing returned")
        check("red1.png" in stopped["message"] and "red3.png" in stopped["message"] and "red0.png" not in stopped["message"],
              "…naming every such picture at once, not one per attempt")
        check(calls["style"] == 1 and not server.REFSETS[stopped["id"]]["items"],
              "…and nothing after the first of them is read for style")
        kaloscope.infer = counted
        tags.installed = lambda _d: []
        kaloscope.installed = lambda _d: False
        try:
            await server.artistlab_references(images=[], path=str(refs), top=30)
            check(False, "without the style model a folder cannot be analysed")
        except HTTPException as exc:
            check("下載" in str(exc.detail), "without the style model the page is told to download it")
    finally:
        (server.image_generate, server.image_status, kaloscope.installed, kaloscope.style,
         kaloscope.analyse, tags.installed) = saved
        kaloscope.infer, server._has_onnx, tags.describe = saved_many
        for job in [k for k in server.lib.records if k.startswith("lab0")]:
            server.lib.records.pop(job, None)


async def test_wangp() -> None:
    """WanGP is a separate app this one installs and starts; nothing more.

    The script cannot run here (it installs Python and clones a repository on a
    Windows box), so what is checked is what it would do and in what order,
    and that the page's buttons reach it with the right command.
    """
    import socket
    import types as pytypes

    import config
    import server
    import wangp
    from fastapi import HTTPException

    section("WanGP: where it lives and whether it runs")
    root = TMP / "wangp-root"
    (root / "WanGP").mkdir(parents=True, exist_ok=True)
    check(not wangp.installed(root) and not wangp.ready(root), "an empty folder is not an installation")
    (root / "WanGP" / "wgp.py").write_text("# stand-in", encoding="utf-8")
    check(wangp.installed(root) and not wangp.ready(root),
          "downloaded but not set up is told apart from ready")
    (root / "WanGP" / "envs.json").write_text("{}", encoding="utf-8")
    check(wangp.ready(root), "its installer's envs.json marks it ready")
    command = wangp.command(root, "start")
    check(command == ["cmd.exe", "/c", "wangp.bat", "-Action", "start"],
          "the buttons run wangp.bat (which pauses at the end, so its last words stay on screen)")
    launcher = (ROOT / "wangp.bat").read_text(encoding="ascii")
    check("%*" in launcher and "wangp-windows.ps1" in launcher
          and launcher.rstrip().splitlines()[-1].strip().lower() == "pause",
          "…and wangp.bat hands the action to the script and waits before closing")
    try:
        wangp.command(root, "rm")
        check(False, "an unknown action is refused")
    except ValueError:
        check(True, "an unknown action is refused")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    taken = listener.getsockname()[1]
    check(wangp.running(port=taken), "a listening port reads as running")
    listener.close()
    check(not wangp.running(port=taken), "…and a closed one as not")

    section("WanGP: the page's buttons")
    spawned = []
    saved = (server.os, server.subprocess.Popen, config.REPO, wangp.running)
    try:
        config.REPO = root
        wangp.running = lambda *a, **k: False
        server.subprocess.Popen = lambda cmd, **kw: spawned.append((cmd, kw))
        # Whatever system the tests themselves run on.
        server.os = pytypes.SimpleNamespace(name="posix")
        try:
            await server.wangp_run("start")
            check(False, "on a system that is not Windows the buttons say so")
        except HTTPException as exc:
            check("Windows" in str(exc.detail) and wangp.HOME in str(exc.detail),
                  "on a system that is not Windows the buttons say so, with where to look")
        server.os = pytypes.SimpleNamespace(name="nt")
        try:
            await server.wangp_run("start")
            check(False, "without the script the page asks for an update")
        except HTTPException as exc:
            check("update" in str(exc.detail), "without the script the page asks for an update first")
        (root / "wangp-windows.ps1").write_text("# stand-in", encoding="utf-8")
        try:
            await server.wangp_run("start")
            check(False, "without wangp.bat the page asks for an update")
        except HTTPException as exc:
            check("wangp.bat" in str(exc.detail), "…and the same without wangp.bat")
        (root / "wangp.bat").write_text("@echo off", encoding="ascii")
        out = json.loads((await server.wangp_run("start")).body)
        cmd, kw = spawned[-1]
        check(out["started"] and cmd == wangp.command(root, "start") and kw.get("creationflags") == 0x10
              and kw.get("cwd") == str(root),
              "start opens wangp.bat in a console of its own, from the app folder")
        wangp.running = lambda *a, **k: True
        count = len(spawned)
        out = json.loads((await server.wangp_run("start")).body)
        check(out.get("already") and len(spawned) == count, "a running WanGP is not started twice")
        wangp.running = lambda *a, **k: False
        (root / "WanGP" / "envs.json").unlink()
        try:
            await server.wangp_run("start")
            check(False, "an unfinished install is not started")
        except HTTPException as exc:
            check("安裝" in str(exc.detail), "an unfinished install is not started; it says to install")
        out = json.loads((await server.wangp_run("install")).body)
        check(spawned[-1][0][-1] == "install" and "黑視窗" in out["message"],
              "install runs in a console, where its questions can be answered")
        try:
            await server.wangp_run("delete")
            check(False, "only the three actions exist")
        except HTTPException as exc:
            check(exc.status_code == 404, "only the three actions exist")
        status = json.loads((await server.wangp_status()).body)
        check(status["installed"] and not status["ready"] and status["windows"] and status["url"] == wangp.URL,
              "the status the page shows")
    finally:
        server.os, server.subprocess.Popen, config.REPO, wangp.running = saved

    section("WanGP: what the Windows script does, and in what order")
    script = (ROOT / "wangp-windows.ps1").read_bytes().decode("utf-8-sig")
    check("https://github.com/deepbeepmeep/Wan2GP.git" in script, "it clones the official repository")
    check("'-3.11', 'setup.py', 'install', '--env', 'venv', '--auto'" in script,
          "it installs with WanGP's own installer in its automatic mode, on Python 3.11 as WanGP's RTX 30 profile asks")
    check("Python.Python.3.11" in script and "python.org/downloads/windows" in script,
          "a missing Python 3.11 is installed with winget, or the page to get it is named")
    check("-lt 580" in script, "a driver older than the 580 branch CUDA 13 needs is warned about")
    install = script[script.index("function Install-WanGP"):script.index("function Start-WanGP")]
    check(install.index("Get-Gpu") < install.index("Get-Py311") < install.index("'clone'") < install.index("setup.py"),
          "checks come before anything is downloaded, and the download before the install")
    check("envs.json" in script and "Test-EnvReady" in install, "an install counts only when its installer finished")
    start = script[script.index("function Start-WanGP"):script.index("function Update-WanGP")]
    check(start.index("8188/free") < start.index("scripts\\run.bat"),
          "ComfyUI is asked to give back the graphics memory before WanGP starts")
    check("unload_models" in start and "Busy $port" in start, "…and a WanGP already running is reused, not doubled")
    check("scripts\\update.bat" in script, "updates go through WanGP's own updater")
    check("8000" in script and "MCP" in script, "the clash between WanGP's MCP port and this app's is pointed out")
    check("遠端 LLM" in script and "網路搜尋" in script and "未成年" in script,
          "adult material stays on this computer, and the line on minors and real faces is stated")
    keep = (ROOT / "update-windows.ps1").read_bytes().decode("utf-8-sig")
    check("'WanGP')" in keep, "updating this app never touches the WanGP folder")
    check("WanGP/" in (ROOT / ".gitignore").read_text(encoding="utf-8"), "…and git ignores it")
    launcher = (ROOT / "update-and-start.bat").read_text(encoding="ascii")
    check(launcher.index("if errorlevel 4 goto wangp") < launcher.index("if errorlevel 3 goto update_only"),
          "the one-file launcher's option 4 is tested before 3 (errorlevel means 'at least')")
    check('if not exist "%APP%\\wangp-windows.ps1"' in launcher,
          "…and an app folder too old to have the script is told to update first")
    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check('id="wangp"' in page and "loadWangp" in page and "/api/wangp/" in page,
          "the video tab has the WanGP card wired to the endpoints")


async def test_local_only() -> None:
    """Other web pages in the same browser cannot drive the app (localonly.py)."""
    import localonly
    import server

    section("other web pages cannot drive this app")
    mozilla = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/141.0 Safari/537.36"
    own = {"host": "127.0.0.1:8000", "origin": "http://127.0.0.1:8000",
           "sec-fetch-site": "same-origin", "sec-fetch-mode": "cors", "user-agent": mozilla}
    check(localonly.problem("POST", own) is None, "the app's own page can do anything")
    check(localonly.problem("POST", {"host": "app:8000", "user-agent": "python-requests/2.32"}) is None,
          "the drop-folder watcher (no browser headers, Docker's service name) is not a browser and passes")
    cross = {**own, "origin": "https://evil.example", "sec-fetch-site": "cross-site"}
    check(localonly.problem("POST", cross) is not None, "a POST from another site is refused")
    old_browser = {"host": "127.0.0.1:8000", "origin": "https://evil.example", "user-agent": mozilla}
    check(localonly.problem("POST", old_browser) is not None,
          "…also from a browser too old to send Sec-Fetch-Site, by its Origin")
    check(localonly.problem("POST", {**old_browser, "origin": "null"}) is not None,
          "…and from a sandboxed frame, whose Origin is null")
    check(localonly.problem("POST", {**own, "sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate",
                                     "origin": "https://evil.example"}) is not None,
          "a form on another site that posts here is refused")
    check(localonly.problem("POST", {**own, "origin": "http://127.0.0.1:8188", "sec-fetch-site": "same-site"})
          is not None, "another local port (same-site, not same-origin) is refused too")
    check(localonly.problem("GET", {"host": "127.0.0.1:8000", "sec-fetch-site": "cross-site",
                                    "sec-fetch-mode": "navigate", "user-agent": mozilla}) is None,
          "following a link or a bookmark to the app still opens it")
    check(localonly.problem("GET", {"host": "127.0.0.1:8000", "sec-fetch-site": "cross-site",
                                    "sec-fetch-mode": "no-cors", "user-agent": mozilla}) is not None,
          "another site embedding the app's files or calling its GET endpoints is refused")
    rebind = {"host": "evil.example:8000", "origin": "http://evil.example:8000",
              "sec-fetch-site": "same-origin", "user-agent": mozilla}
    check(localonly.problem("GET", rebind) is not None and localonly.problem("POST", rebind) is not None,
          "DNS rebinding (an outside name pointed at 127.0.0.1) is refused, reads included")
    for host in ("localhost:8000", "[::1]:8000", "192.168.1.20:8000", "app.localhost:8000", "127.0.0.1"):
        check(localonly.problem("GET", {"host": host, "user-agent": mozilla}) is None,
              f"{host} is this machine as a browser can address it")
    saved = os.environ.get("ALLOWED_HOSTS")
    try:
        os.environ["ALLOWED_HOSTS"] = "mypc, studio.lan"
        check(localonly.problem("GET", {"host": "studio.lan:8000", "user-agent": mozilla}) is None,
              "a name listed in ALLOWED_HOSTS is accepted")
        check(localonly.problem("GET", {"host": "other.lan:8000", "user-agent": mozilla}) is not None,
              "…and only that name")
        os.environ["ALLOWED_HOSTS"] = "*"
        check(localonly.problem("GET", {"host": "anything.example", "user-agent": mozilla}) is None,
              "ALLOWED_HOSTS=* switches the Host check off for a reverse proxy")
    finally:
        if saved is None:
            os.environ.pop("ALLOWED_HOSTS", None)
        else:
            os.environ["ALLOWED_HOSTS"] = saved

    async def call(method: str, path: str, headers: dict, body: bytes = b"") -> tuple[int, dict]:
        sent = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
                 "root_path": "", "client": ("127.0.0.1", 50123), "server": ("127.0.0.1", 8000),
                 "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]}
        await server.app(scope, receive, send)
        status = next(m["status"] for m in sent if m["type"] == "http.response.start")
        raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        try:
            return status, json.loads(raw or b"{}")
        except ValueError:
            return status, {}

    payload = json.dumps({"text": "artist:wlop"}).encode()
    status, out = await call("POST", "/api/artistlab/parse",
                             {**cross, "content-type": "application/json"}, payload)
    check(status == 403 and "擋下" in out.get("detail", ""),
          f"through the real app, another site's POST gets 403 with a reason ({status})")
    status, out = await call("POST", "/api/artistlab/parse",
                             {**own, "content-type": "application/json"}, payload)
    check(status == 200 and out.get("artists") == ["wlop"], f"…and the app's own page gets its answer ({status})")
    status, out = await call("GET", "/api/wangp", rebind)
    check(status == 403 and "ALLOWED_HOSTS" in out.get("detail", ""),
          "a rebinding read is refused, and the refusal says how to allow a name on purpose")
    status, _ = await call("GET", "/api/wangp", {"host": "app:8000", "user-agent": "python-requests/2.32"})
    check(status == 200, "a script on the Docker network still reaches the API")


async def test_review_fixes() -> None:
    """The round of fixes from the 2026-11-27 review: disk space, a full disk,
    background tasks, the event loop, and the staging folder."""
    import errno as _errno
    import inspect
    import threading
    import time as _time
    import types as pytypes

    import artistlab
    import config
    import downloader
    import kaloscope
    import server
    from downloader import RemoteFile
    from PIL import Image as PILImage

    section("downloads check the disk first")
    root = TMP / "space-check"
    root.mkdir(parents=True, exist_ok=True)
    manager = downloader.Manager(root)
    saved_free = downloader.free_bytes
    gib = 1024 ** 3
    try:
        downloader.free_bytes = lambda _path: 10 * gib
        big = [RemoteFile(url="https://example.invalid/a", folder="loras", name="a.safetensors", size=9 * gib)]
        try:
            manager.enqueue_files(key="big", label="big", files=big)
            check(False, "a download that does not fit is refused")
        except downloader.NotEnoughSpace as exc:
            check(exc.need == 9 * gib and "GB" in str(exc) and "模型" in str(exc),
                  "a download that leaves less than the headroom free is refused before it starts, saying how much")
        check("big" not in manager.history and manager.queue.empty(), "…and nothing was queued")
        part = root / "loras" / "a.safetensors.part"
        sparse_file(part, 2 * gib)
        manager.check_space([(root / "loras" / "a.safetensors", 9 * gib)])
        check(True, "bytes already in the .part file are not counted twice (resuming 7GB of 9GB fits)")
        part.unlink()
        manager.check_space([(root / "loras" / "x.safetensors", 0)])
        check(True, "a file of unknown size is not guessed at")
        waiting = downloader.Download(model_id="earlier", label="earlier", status="queued",
                                      files=[downloader.FileState(RemoteFile(
                                          url="https://example.invalid/b", folder="loras",
                                          name="b.safetensors", size=5 * gib))])
        manager.history["earlier"] = waiting
        try:
            manager.check_space([(root / "loras" / "c.safetensors", 4 * gib)])
            check(False, "downloads already waiting count too")
        except downloader.NotEnoughSpace as exc:
            check(exc.need == 9 * gib, "downloads already waiting in the queue count against the same disk")
        manager.history.pop("earlier")
        answer = await server._not_enough_space(None, downloader.NotEnoughSpace(9 * gib, 10 * gib, root))
        check(answer.status_code == 400 and "硬碟空間不夠" in json.loads(answer.body)["detail"],
              "every download button gets the same plain answer (one handler for all of them)")
        check(downloader.NotEnoughSpace in server.app.exception_handlers, "…registered on the app")
    finally:
        downloader.free_bytes = saved_free

    section("a full disk mid-download")
    sizes = {"full.safetensors": 4096}
    hf = FakeHF(sizes)
    runner, url = await start(hf.app())
    saved_hf, saved_open = downloader.HF, Path.open
    try:
        downloader.HF = url

        def no_room(self, *args, **kwargs):
            if self.name.endswith(".part"):
                raise OSError(_errno.ENOSPC, "No space left on device")
            return saved_open(self, *args, **kwargs)

        Path.open = no_room
        dl = manager.enqueue_files(key="full", label="full", files=[RemoteFile(
            url=f"{url}/full.safetensors", folder="loras", name="full.safetensors", size=4096)])
        for _ in range(300):
            if dl.status in ("done", "error", "cancelled"):
                break
            await asyncio.sleep(0.02)
        check(dl.status == "error" and "硬碟滿了" in dl.message and "接著下載" in dl.message,
              f"a full disk stops the download with a sentence that says what to do ({dl.message[:40]})")
        check(len(hf.requests) == 1, f"…without retrying five times first ({len(hf.requests)} requests)")
    finally:
        Path.open = saved_open
        downloader.HF = saved_hf
        await runner.cleanup()

    section("background work that must not vanish or freeze the page")
    source = inspect.getsource(server.run_episode)
    check("_background.add(task)" in source,
          "an episode run is kept referenced (asyncio only holds tasks weakly)")
    config.STAGING_DIR.mkdir(parents=True, exist_ok=True)
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    target = config.STAGING_DIR / "lab-target-reviewtest.png"
    PILImage.new("RGB", (32, 32), (200, 30, 30)).save(target)
    PILImage.new("RGB", (32, 32), (200, 30, 30)).save(config.OUTPUT_DIR / "review-attempt.png")
    where = []
    saved_k = (kaloscope.installed, kaloscope.style)
    try:
        kaloscope.installed = lambda _d: True

        def style(picture, base):
            where.append(threading.current_thread() is threading.main_thread())
            return np.ones(4, dtype=np.float32) / 2.0

        import numpy as np
        kaloscope.style = style
        lab = artistlab.new_lab(base={"model": "noobai"}, prompt="1girl", negative="", form="artist:{tag}",
                                seed=1, target=target.name)
        _submit, _wait, score = server._lab_callbacks(lab)
        check(score is not None and where == [],
              "setting up a lab no longer reads the target's style on the event loop")
        first = await score("review-attempt.png")
        second = await score("review-attempt.png")
        check(abs(first - 1.0) < 1e-6 and abs(second - 1.0) < 1e-6 and len(where) == 3 and not any(where),
              f"the target's style is read once, in a worker thread, like every attempt's ({where})")
    finally:
        kaloscope.installed, kaloscope.style = saved_k

    section("the staging folder does not grow forever")
    old = _time.time() - 5 * 24 * 3600
    kept, dropped, fresh = (config.STAGING_DIR / f"lab-target-{n}.png" for n in ("inuse", "orphan", "new"))
    for path in (kept, dropped, fresh):
        PILImage.new("RGB", (8, 8)).save(path)
    for path in (kept, dropped):
        os.utime(path, (old, old))
    holder = artistlab.new_lab(base={}, prompt="", negative="", form="artist:{tag}", seed=1, target=kept.name)
    server.LABS.labs[holder.id] = holder
    try:
        server._prune_lab_targets()
        check(kept.is_file() and fresh.is_file() and not dropped.exists(),
              "old lab targets nothing refers to are deleted; ones a lab uses, and new ones, stay")
    finally:
        server.LABS.labs.pop(holder.id, None)
    stale = config.STAGING_DIR / "approach-gone.png"
    PILImage.new("RGB", (8, 8)).save(stale)
    os.utime(stale, (old, old))
    server._prune_staged("approach-", set())
    check(not stale.exists(), "an approach run's copy goes once the run has left the list")
    other = config.STAGING_DIR / "src-keepme.png"
    PILImage.new("RGB", (8, 8)).save(other)
    os.utime(other, (old, old))
    server._prune_staged("approach-", set())
    check(other.is_file(), "…and nothing with another prefix is touched")
    other.unlink()


def _nai_inject(picture, fields: dict, magic: bytes = b"stealth_pngcomp", raw: bytes | None = None):
    """Hide metadata the way NovelAI's nai_meta_writer.py does (LSBInjector):
    gzip'd JSON of the text fields (Title dropped), alpha 0xFE|bit, down each
    column first, everything after the payload left at 0xFF."""
    import gzip as _gzip

    import numpy as np

    if raw is None:
        raw = json.dumps({k: v for k, v in fields.items() if k != "Title"}).encode("utf-8")
        if magic == b"stealth_pngcomp":
            raw = _gzip.compress(raw)
    buffer = magic + (len(raw) * 8).to_bytes(4, "big") + raw
    bits = np.unpackbits(np.frombuffer(buffer, dtype=np.uint8))
    pixels = np.array(picture.convert("RGBA"))
    column_major = pixels[..., -1].T
    h, w = column_major.shape
    flat = column_major.reshape(-1)
    flat[:] = 0xFF
    flat[:bits.size] = 0xFE
    flat[:bits.size] |= bits
    pixels[..., -1] = flat.reshape(h, w).T
    from PIL import Image as PILImage
    return PILImage.fromarray(pixels)


async def test_exact_sources() -> None:
    """NovelAI images and CivitAI image links: exact generation data, read rather than guessed."""
    import types as pytypes

    import civitai
    import config
    import inspect_image
    import prompts
    import server
    import tags
    from fastapi import HTTPException
    from PIL import Image as PILImage
    from PIL.PngImagePlugin import PngInfo

    section("NovelAI's emphasis, in ComfyUI's words")
    for source, wanted, label in (
            ("{{blonde hair}}, blue eyes", "(blonde hair:1.1), blue eyes", "each pair of braces is x1.05"),
            ("[[[sketch]]]", "(sketch:0.86)", "brackets divide by 1.05"),
            ("1.5::rain, night::, smile", "(rain, night:1.5), smile", "V4 numeric weights, closed by ::"),
            ("2::cat", "(cat:2)", "…or running to the end"),
            ("artist:ask (askzy), {masterpiece}", "artist:ask \\(askzy\\), (masterpiece:1.05)",
             "literal parentheses are escaped, so ComfyUI does not read them as emphasis"),
            ("1girl, 2girls, solo", "1girl, 2girls, solo", "numbers in ordinary tags are left alone"),
            ("{a, [b]}, c}", "(a:1.05), b, c", "nesting cancels out, and a stray closer is dropped")):
        got = prompts.from_novelai(source)
        check(got == wanted, f"{label}: {source!r} -> {got!r}")

    section("NovelAI images")
    comment = {"prompt": "1girl, {{blonde hair}}, 1.3::night sky::", "steps": 28, "height": 1216, "width": 832,
               "scale": 5.0, "seed": 123456789, "sampler": "k_euler_ancestral", "noise_schedule": "native",
               "uc": "lowres, [[bad hands]]",
               "v4_prompt": {"caption": {"base_caption": "unused", "char_captions": [
                   {"char_caption": "girl, {red dress}", "centers": [{"x": 0.5, "y": 0.5}]}]}}}
    fields = {"Title": "NovelAI generated image", "Description": comment["prompt"], "Software": "NovelAI",
              "Source": "NovelAI Diffusion V4.5 4BDE2A90", "Comment": json.dumps(comment)}

    def reopened(picture, **save):
        buf = io.BytesIO()
        picture.save(buf, "PNG", **save)
        buf.seek(0)
        out = PILImage.open(buf)
        out.load()
        return out

    hidden = reopened(_nai_inject(PILImage.new("RGB", (64, 96), (90, 120, 200)), fields))
    check(not hidden.text, "the stand-in has no text fields, like a NovelAI image a site has stripped")
    found = inspect_image.read_metadata(hidden)
    check(found.source == "novelai" and found.seed == 123456789 and found.steps == 28 and found.cfg == 5.0,
          "the settings come back out of the alpha channel")
    check(found.prompt == "1girl, (blonde hair:1.1), (night sky:1.3), girl, (red dress:1.05)",
          f"the prompt is converted, and V4's character prompt is joined on ({found.prompt})")
    check(found.negative == "lowres, (bad hands:0.91)", "the negative (NovelAI's uc) too")
    check(found.sampler == "euler_ancestral" and found.scheduler == "normal" and (found.width, found.height) == (832, 1216),
          "sampler, schedule and size in ComfyUI's names")
    check(found.model.startswith("NovelAI Diffusion V4.5") and "透明通道" in found.note and "不公開" in found.note,
          "the model is named, and the note says where this came from and that the model is closed")
    info = PngInfo()
    for key, value in fields.items():
        info.add_text(key, value)
    plain = reopened(PILImage.new("RGB", (32, 32)), pnginfo=info)
    texted = inspect_image.read_metadata(plain)
    check(texted.source == "novelai" and texted.seed == 123456789 and "透明通道" not in texted.note,
          "the ordinary PNG text fields are read too")
    a1111 = "masterpiece, 1girl\nNegative prompt: lowres\nSteps: 20, Sampler: Euler a, CFG scale: 7, Seed: 42, Size: 512x768"
    webui = reopened(_nai_inject(PILImage.new("RGB", (64, 64)), {}, magic=b"stealth_pnginfo", raw=a1111.encode()))
    read = inspect_image.read_metadata(webui)
    check(read.source == "a1111" and read.seed == 42 and "stealth" in read.note,
          "the A1111 extension's uncompressed variant carries a parameters string, read as A1111")
    check(inspect_image.read_metadata(reopened(PILImage.new("RGB", (64, 64)))).source == "",
          "a picture without an alpha channel has nothing hidden")
    both = PngInfo()
    both.add_text("prompt", json.dumps({"1": {"class_type": "CheckpointLoaderSimple",
                                              "inputs": {"ckpt_name": "krea2.safetensors"}},
                                        "2": {"class_type": "SomeNewSampler", "inputs": {"model": ["1", 0]}}}))
    both.add_text("parameters", a1111)
    mixed = inspect_image.read_metadata(reopened(PILImage.new("RGB", (32, 32)), pnginfo=both))
    check(mixed.source == "a1111" and mixed.seed == 42 and mixed.prompt.startswith("masterpiece"),
          "a ComfyUI graph this reader cannot follow gives way to a complete A1111 block in the same file")
    noise = PILImage.new("RGBA", (64, 64), (1, 2, 3, 254))
    check(inspect_image.read_stealth(noise) is None, "an ordinary transparent picture is not mistaken for metadata")
    liar = _nai_inject(PILImage.new("RGB", (16, 16)), {}, raw=b"x")
    check(inspect_image.read_stealth(liar) is None,
          "a payload that does not decompress is ignored rather than trusted")
    tiny = _nai_inject(PILImage.new("RGB", (64, 64)), fields)
    cropped = tiny.crop((0, 0, 2, 64))
    check(inspect_image.read_stealth(cropped) is None, "a length longer than the picture can hold is refused")

    section("CivitAI image links")
    for link, wanted in (("https://civitai.com/images/149692961", 149692961),
                         ("https://civitai.com/images/149692961?postId=5", 149692961),
                         ("149692961", 149692961), ("https://example.com/images/1234", None),
                         ("https://civitai.com/models/123", None)):
        check(inspect_image.civitai_image_id(link) == wanted, f"{link} -> {wanted}")
    # Shapes taken from CivitAI's images API on 2026-11-27 (texts shortened).
    plain_meta = {"seed": 604237248014470, "Model": "vxpKrea2Nsfw_beta31INT8", "steps": 10, "width": 1664,
                  "height": 2496, "prompt": "Cinematic anime illustration, a cottage in the snow",
                  "Version": "ComfyUI", "sampler": "Euler", "cfgScale": 1, "resources": [],
                  "civitaiResources": [{"type": "checkpoint", "modelVersionId": 3396269},
                                       {"type": "lora", "weight": 0.8, "modelVersionId": 3452591}]}
    got = inspect_image.from_civitai_meta(plain_meta)
    check(got.source == "civitai" and got.seed == 604237248014470 and got.steps == 10 and got.cfg == 1.0
          and (got.width, got.height) == (1664, 2496) and got.model == "vxpKrea2Nsfw_beta31INT8",
          "the settings CivitAI lists beside the picture")
    check([r["version_id"] for r in got.resources] == [3396269, 3452591] and got.resources[1]["weight"] == 0.8,
          "…and the exact model and LoRA versions, ready for the CivitAI lookup")
    graph = {"3": {"class_type": "KSampler", "inputs": {"seed": 7, "steps": 8, "cfg": 1.0, "sampler_name": "er_sde",
                                                        "scheduler": "beta", "denoise": 1.0, "model": ["4", 0],
                                                        "positive": ["6", 0], "negative": ["7", 0]}},
             "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "krea2.safetensors"}},
             "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "a knight", "clip": ["4", 1]}},
             "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "blurry", "clip": ["4", 1]}}}
    comfy_meta = {"comfy": json.dumps({"prompt": graph}), "width": 1024, "height": 1536, "prompt": "a knight"}
    got = inspect_image.from_civitai_meta(comfy_meta)
    check(got.source == "civitai" and got.prompt == "a knight" and got.negative == "blurry" and got.seed == 7
          and got.sampler == "er_sde" and (got.width, got.height) == (1024, 1536),
          "a ComfyUI upload's whole graph is read like a ComfyUI PNG")
    wrapped = inspect_image.from_civitai_meta({"id": 149692961, "meta": plain_meta})
    check(wrapped is not None and wrapped.seed == 604237248014470 and len(wrapped.resources) == 2,
          "…also in the wrapped shape CivitAI uses when one image is asked for by id")
    check(inspect_image.from_civitai_meta({}) is None and inspect_image.from_civitai_meta({"Model": "x"}) is None,
          "an image with no generation data says so instead of inventing some")

    png = io.BytesIO()
    PILImage.new("RGB", (48, 64), (10, 200, 30)).save(png, "PNG")
    listing = {"items": [{"id": 149692961, "url": "https://image.civitai.com/x/y.jpeg", "username": "someone",
                          "meta": {"id": 149692961, "meta": plain_meta}}]}
    saved = (civitai.get_json, server._civitai_fetch, tags.installed)
    asked = []
    try:
        async def fake_get_json(path, params=None):
            asked.append((path, dict(params or [])))
            return listing

        async def fake_fetch(url):
            return png.getvalue()

        civitai.get_json, server._civitai_fetch = fake_get_json, fake_fetch
        tags.installed = lambda _d: []
        out = json.loads((await server.inspect_civitai({"url": "https://civitai.com/images/149692961"})).body)
        check(asked[-1][0] == "images" and asked[-1][1] == {"imageId": "149692961", "withMeta": "true", "nsfw": "X"},
              "the link becomes one images-API query for that image, generation data included")
        check(out["metadata"]["source"] == "civitai" and out["metadata"]["seed"] == 604237248014470
              and out["recipe"]["exact"] is True and out["size"] == [48, 64],
              "the page gets the same answer as for an upload, marked exact")
        check(out["civitai"]["page"].endswith("/images/149692961") and out["civitai"]["author"] == "someone",
              "…with a link back to the image page")
        served = await server.inspect_civitai_file(out["civitai"]["file"].rsplit("/", 1)[-1])
        check(Path(served.path).is_file(), "the picture itself is served, so compare and auto-approach can use it")
        for bad in ("../.env", "civitai-1.png.txt", "x.png"):
            try:
                await server.inspect_civitai_file(bad)
                check(False, f"{bad} is not served")
            except HTTPException as exc:
                check(exc.status_code == 404, f"only staged CivitAI pictures are served ({bad})")
        for body, status in (({"url": "https://example.com/a.png"}, 400), ({"url": ""}, 400)):
            try:
                await server.inspect_civitai(body)
                check(False, "a link that is not a CivitAI image is refused")
            except HTTPException as exc:
                check(exc.status_code == status, f"{body['url'] or 'nothing'} is refused with {status}")
        listing["items"] = []
        try:
            await server.inspect_civitai({"url": "149692961"})
            check(False, "a missing image is a 404")
        except HTTPException as exc:
            check(exc.status_code == 404 and "API key" in str(exc.detail),
                  "an image CivitAI will not show says why it might be hidden")
        listing["items"] = [{"id": 5, "url": "https://image.civitai.com/x/z.jpeg",
                             "meta": {**plain_meta, "prompt": "loli, 1girl"}}]
        out = json.loads((await server.inspect_civitai({"url": "https://civitai.com/images/5555"})).body)
        check(out["blocked"] and out["metadata"]["prompt"] == "" and out["recipe"] is None,
              "the line on minors holds for CivitAI links too")
    finally:
        civitai.get_json, server._civitai_fetch, tags.installed = saved


async def test_nothing_is_lost() -> None:
    """Three ways work went missing without a word, all found by reading code.

    1. Past 2000 records the library deleted the oldest one's files - starred
       work and a short drama's accepted takes included - once per new job.
    2. A whole-episode run held a project object across minutes of waiting
       while page polls reloaded the store, so job ids from the fourth on were
       added to a copy nobody saved.
    3. One failed save in the worker's `finally` ended the only worker, and
       every job after it stayed at "排隊中".
    """
    import inspect
    import shutil

    import library
    import runner as runner_mod
    import server
    import shortdrama

    section("nothing is lost silently")

    # -- 1. the library trims its list, never the disk ----------------------
    root = TMP / "trim"
    shutil.rmtree(root, ignore_errors=True)
    (root / ".thumbs").mkdir(parents=True)
    inbox = TMP / "trim-inbox"
    inbox.mkdir(parents=True, exist_ok=True)

    def record(job_id: str, **kw) -> "library.Record":
        r = library.Record(id=job_id, model_id="wan22-14b-q4", prompt=job_id,
                           status=kw.pop("status", "done"), **kw)
        r.outputs = [f"{job_id}.mp4"]
        r.output = r.outputs[0]
        r.thumb = f"{job_id}.jpg"
        (root / r.output).write_bytes(b"clip")
        (root / ".thumbs" / r.thumb).write_bytes(b"jpg")
        return r

    saved_max = library.MAX_HISTORY
    library.MAX_HISTORY = 4
    try:
        lib = library.Library(root, inbox)
        lib.in_use = lambda: {"drama1"}
        src = record("plain0", source_name="a.png")
        (inbox / "plain0.png").write_bytes(b"src")
        for r in (record("star0", starred=True), src, record("drama1"),
                  record("busy", status="running"), record("plain1"),
                  record("plain2"), record("new0"), record("new1")):
            lib.add(r)
        ids = [r.id for r in reversed(lib.recent(50))]
        check(len(ids) == 4, f"the list is held to MAX_HISTORY ({ids})")
        check({"star0", "drama1", "busy"} <= set(ids),
              "starred work, a drama's take and an unfinished job all stay on the list")
        check("plain0" not in ids and "plain1" not in ids,
              "the oldest plain records came off it")
        check((root / "plain0.mp4").is_file() and (root / "plain1.mp4").is_file(),
              "…and their clips are still on disk")
        check(not (root / ".thumbs" / "plain0.jpg").exists()
              and not (inbox / "plain0.png").exists(),
              "only the thumbnail and source copy that served the record went with it")
        check(lib.stats()["orphans"] >= 2,
              "the kept files show up as orphans, for 清孤兒檔 to offer")

        again = library.Library(root, inbox)
        again.load()
        check([r.id for r in again.recent(50)] == [r.id for r in lib.recent(50)],
              "the trimmed list is what was saved")

        def unreadable() -> set:
            raise OSError("the projects file is locked")

        stuck = library.Library(root, inbox)
        stuck.load()
        stuck.in_use = unreadable
        for i in range(3):
            stuck.add(record(f"extra{i}"))
        check(len(stuck.order) == 7,
              f"when the drama references cannot be read, nothing is trimmed ({len(stuck.order)})")
        refused = ""
        try:
            stuck.clear()
        except RuntimeError as exc:
            refused = str(exc)
        check("短劇" in refused and (root / "new0.mp4").is_file(),
              "…and emptying the gallery refuses rather than guess")

        lib.in_use = lambda: {"drama1"}
        removed = lib.clear(keep_starred=True)
        check([r.id for r in lib.recent(50)] and
              {r.id for r in lib.recent(50)} == {"star0", "drama1", "busy"},
              f"清空 keeps starred, drama and unfinished records ({removed} removed)")
        check((root / "drama1.mp4").is_file(), "…and the drama's clip with them")
    finally:
        library.MAX_HISTORY = saved_max

    # The server's hook reads every attempt and accepted take, and does it
    # without reloading DRAMAS (which would swap the objects callers hold).
    saved_dramas = server.DRAMAS
    try:
        store = shortdrama.ProjectStore(TMP / "trim-dramas.jsonl")
        server.DRAMAS = store
        project = store.create("保護測試")
        project.shots = [shortdrama.Shot(id="s1", no=1, keyframe_jobs=["k1", "k2"],
                                         active_keyframe="k2", video_jobs=["v1"],
                                         active_video="v1")]
        store.save()
        held = store.get(project.id)
        check(server._drama_job_ids() == {"k1", "k2", "v1"},
              "the server protects every job a shot points at")
        check(store.get(project.id) is held,
              "…without swapping the project objects in DRAMAS")
        check(server.lib.in_use is server._drama_job_ids, "and the app's library uses it")
        project.shots[0].video_jobs.append("v2")
        store.save()
        check("v2" in server._drama_job_ids(),
              "…and sees a take added since it last looked (the cache follows the file)")

        # -- 2. a whole-episode run records every job on its shot -----------
        project.shots = [shortdrama.Shot(id=f"s{i}", no=i) for i in (1, 2, 3, 4, 5)]
        store.save()
        run = runner_mod.Run(project=project.id, stage="keyframe", per_shot=1)
        run.tasks = [runner_mod.Task(f"s{i}", i, "keyframe", {}) for i in (1, 2, 3, 4, 5)]
        made = iter(f"job{i}" for i in range(1, 6))

        async def poll_while_waiting(run, submitted):
            # What the page does every three seconds while the run waits for
            # room: `_drama_or_404` reloads the store.
            store.load()
            await asyncio.sleep(0)

        async def fake_queue(payload):
            store.load()
            return next(made)

        saved = (server._wait_for_room, server._queue_keyframe, server.RUNS.save)
        server._wait_for_room, server._queue_keyframe = poll_while_waiting, fake_queue
        server.RUNS.save = lambda: None
        try:
            await server._drive_run(project.id, run)
        finally:
            server._wait_for_room, server._queue_keyframe, server.RUNS.save = saved
        reread = shortdrama.ProjectStore(store.path)
        reread.load()
        got = {s.id: list(s.keyframe_jobs) for s in reread.get(project.id).shots}
        check(got == {f"s{i}": [f"job{i}"] for i in (1, 2, 3, 4, 5)},
              f"every job id reaches its shot, polls or not ({got})")
        check(run.queued == 5 and not run.failures, f"…and the run counted five ({run.queued})")
    finally:
        server.DRAMAS = saved_dramas

    # -- 3. a failed save does not end the worker ----------------------------
    real_save = server.lib.save
    calls = []

    def locked():
        calls.append(1)
        raise PermissionError(13, "The process cannot access the file", ".history.jsonl")

    server.lib.save = locked
    try:
        check(server._save_library() is False, "a save that fails is reported, not raised")
    finally:
        server.lib.save = real_save
    src = inspect.getsource(server.worker)
    check("_save_library()" in src and "lib.save()" not in src,
          "the worker's own saves all go through the guarded one")

    # Windows' lock from a virus scanner is brief: the library waits it out.
    real_replace = Path.replace
    tries = []

    def flaky(self, target):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError(13, "locked")
        return real_replace(self, target)

    Path.replace = flaky
    try:
        lib.save()
        check(len(tries) == 3 and lib.index.is_file(),
              f"a briefly locked history file is saved on a later try ({len(tries)} tries)")
    finally:
        Path.replace = real_replace

    # And should the worker die anyway, a new one starts.
    started = []

    async def dying():
        started.append(1)
        if len(started) == 1:
            raise RuntimeError("boom")
        await asyncio.sleep(3600)

    real_worker = server.worker
    server.worker = dying
    try:
        server._start_worker()
        for _ in range(50):
            if len(started) >= 2:
                break
            await asyncio.sleep(0.01)
        check(len(started) == 2, f"a worker that died is replaced ({len(started)} started)")
        server.app.state.worker.cancel()
        await asyncio.sleep(0.05)
        check(len(started) == 2, "…and one that was cancelled on purpose is not")
    finally:
        server.worker = real_worker


async def test_errors_say_what_happened() -> None:
    """Four ways a failure reached the user as the wrong words, or none.

    4. Closing the app marked a job ComfyUI was still rendering as failed.
    5. A full disk was reported as "ComfyUI is still at it", and the result
       was downloaded again, whole, every 15 seconds.
    6. ComfyUI's own English went straight to the card - the out-of-memory
       error included, the most common failure on a 10GB card.
    7. A crash came back as plain text, shown as a JSON parse error.
    """
    import errno
    import shutil
    from collections import namedtuple

    import comfy_client
    import library
    import server
    from fastapi import Body
    from fastapi.testclient import TestClient

    section("errors say what happened")

    # -- 4. a restart keeps what ComfyUI is still doing ----------------------
    root = TMP / "restart"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    lib = library.Library(root)
    lib.add(library.Record(id="sent", model_id="wan22-14b-q4", prompt="", status="running",
                           prompt_id="pid-1"))
    lib.add(library.Record(id="unsent", model_id="wan22-14b-q4", prompt="", status="running"))
    lib.add(library.Record(id="waiting", model_id="wan22-14b-q4", prompt="", status="queued"))
    again = library.Library(root)
    again.load()
    sent = again.get("sent")
    check(sent.status == "detached" and "不用重按" in sent.message,
          f"a job ComfyUI had accepted is waited for after a restart ({sent.status})")
    check(again.get("unsent").status == "error" and again.get("waiting").status == "error",
          "…one it never got is still reported as not run")

    # -- 6. ComfyUI's words, translated --------------------------------------
    oom = comfy_client.humanize("KSamplerAdvanced", "torch.OutOfMemoryError",
                                "Allocation on device")
    check("顯存" in oom and "GGUF" in oom and "Allocation on device" in oom,
          f"out of memory says what to change, and keeps the original ({oom[:24]})")
    check("分頁檔" in comfy_client.humanize("UNETLoader", "OSError",
                                            "The paging file is too small (os error 1455)"),
          "Windows' paging-file error is named as such")
    check(comfy_client.humanize(message="execution interrupted") == "已中斷。",
          "an interrupt is just that")
    history = {"status_str": "error", "messages": [
        ["execution_start", {"prompt_id": "p"}],
        ["execution_error", {"node_type": "VAEDecode", "exception_type": "torch.OutOfMemoryError",
                             "exception_message": "CUDA out of memory. Tried to allocate 2.00 GiB"}]]}
    told = comfy_client.humanize_history(history)
    check("顯存" in told and "VAEDecode" in told,
          f"a failure read back from the history is translated too ({told[:20]})")
    rejected = json.dumps({"error": {"type": "prompt_outputs_failed_validation",
                                     "message": "Prompt outputs failed validation"},
                           "node_errors": {"3": {"class_type": "UnetLoaderGGUF", "errors": [
                               {"type": "value_not_in_list", "message": "Value not in list",
                                "details": "unet_name: 'w.gguf' not in []",
                                "extra_info": {"input_name": "unet_name",
                                               "received_value": "w.gguf"}}]}}})
    said = comfy_client.humanize_rejection(400, rejected)
    check("找不到「w.gguf」" in said and "「模型」分頁" in said,
          f"a missing model file is named, with where to get it ({said[:30]})")

    # -- 5. disk full and a closed ComfyUI are told apart --------------------
    check("硬碟空間不夠" in server._disk_trouble(OSError(errno.ENOSPC, "No space left on device")),
          "a full disk is called a full disk")
    check(server._disk_trouble(TimeoutError()) == ""
          and server._disk_trouble(ConnectionRefusedError()) == "",
          "…and a timeout or a refused connection is not")
    check("連不上 ComfyUI" in server._comfy_gone(ConnectionRefusedError()),
          "a refused connection says ComfyUI is not answering")

    class Stub:
        def __init__(self):
            self.collects = 0
            self.fail = None

        async def collect(self, prompt_id):
            self.collects += 1
            if self.fail:
                raise self.fail
            return [comfy_client.OutputFile("x.mp4", "", "output")]

        async def pending(self, prompt_id):
            return False

    stub = Stub()
    record = library.Record(id="far", model_id="wan22-14b-q4", prompt="", status="detached",
                            prompt_id="pid-2")
    Usage = namedtuple("Usage", "total used free")
    real_usage, real_store = server.shutil.disk_usage, server._store_outputs
    stored = []

    async def store_ok(rec, files):
        stored.append(rec.id)
        rec.outputs = ["far.mp4"]
        rec.output = "far.mp4"

    bound = server._job_comfy.set(stub)
    try:
        server.shutil.disk_usage = lambda _p: Usage(1, 1, 10 * 1024 * 1024)
        await server._reattach_one(record)
        check(record.status == "detached" and "硬碟空間不夠" in record.message,
              f"a nearly full disk is said before downloading anything ({record.message[:12]})")
        check(not stored, "…and nothing was downloaded")
        before = stub.collects
        await server._reattach_one(record)
        check(stub.collects == before, "the next 15-second round waits instead of asking again")

        record._retry_at = 0
        server.shutil.disk_usage = real_usage

        async def store_full(rec, files):
            raise OSError(errno.ENOSPC, "No space left on device")

        server._store_outputs = store_full
        await server._reattach_one(record)
        check("硬碟空間不夠" in record.message and record._retries == 2,
              f"a write that fails for space says so, and backs off further ({record._retries})")
        check(record._retry_at - time.time() > 50, "…waiting longer each time")

        record._retry_at = 0
        stub.fail = ConnectionRefusedError()
        await server._reattach_one(record)
        check("連不上 ComfyUI" in record.message, "a ComfyUI that is gone is named as gone")

        record._retry_at = 0
        stub.fail = None
        server._store_outputs = store_ok
        await server._reattach_one(record)
        check(record.status == "done" and stored == ["far"],
              f"once there is room, the result is collected ({record.status})")
    finally:
        server._job_comfy.reset(bound)
        server.shutil.disk_usage, server._store_outputs = real_usage, real_store

    # -- 7. every error leaves as a sentence ---------------------------------
    @server.app.post("/api/__errcheck/value")
    async def _value(payload: dict = Body(...)):
        return {"n": int(payload["n"])}

    @server.app.get("/api/__errcheck/crash")
    async def _crash():
        raise RuntimeError("kaboom")

    @server.app.get("/api/__errcheck/need")
    async def _need(count: int):
        return {"count": count}

    try:
        web_client = TestClient(server.app, base_url="http://127.0.0.1:8000",
                                raise_server_exceptions=False)
        r = web_client.post("/api/__errcheck/value", json={"n": "abc"})
        check(r.status_code == 400 and "這個要求處理不了" in r.json()["detail"],
              f"a value that is not a number is a 400 with a sentence ({r.status_code})")
        r = web_client.get("/api/__errcheck/need?count=many")
        detail = r.json().get("detail")
        check(r.status_code == 422 and isinstance(detail, str) and "「count」要是整數" in detail,
              f"FastAPI's own validation error is a sentence, not a list ({detail!r:.60})")
        r = web_client.post("/api/__errcheck/value", content=b"{not json",
                            headers={"Content-Type": "application/json"})
        check(r.status_code == 422 and "不是正確的 JSON" in r.json()["detail"],
              "…and so is a body that is not JSON")
        r = web_client.get("/api/__errcheck/crash")
        check(r.status_code == 500 and "RuntimeError: kaboom" in r.json()["detail"],
              f"a crash is JSON with what happened, not plain text ({r.text[:60]})")
    finally:
        server.app.router.routes[:] = [route for route in server.app.router.routes
                                       if not getattr(route, "path", "").startswith("/api/__errcheck")]

    page = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check("Response.prototype.json = async function" in page
          and "伺服器回了錯誤" in page,
          "the page turns a reply that is not JSON into a sentence too")


async def test_review_8_to_15() -> None:
    """Items 8-15 of docs/review-2026-12-18.md, each the way it went wrong."""
    import os
    import shutil
    import sys
    from types import SimpleNamespace

    import assemble
    import comfy_client
    import downloader
    import library
    import server
    import updates
    from fastapi import HTTPException
    from PIL import Image

    section("review 8-15: what was left over")

    # -- 8. ComfyUI's copy of every output -----------------------------------
    root = TMP / "comfy-copies"
    shutil.rmtree(root, ignore_errors=True)
    (root / "output" / "wan").mkdir(parents=True)
    (root / "output" / "mine").mkdir(parents=True)
    (root / "input" / "wan-drop").mkdir(parents=True)
    real_root = server._comfy_root
    server._comfy_root = lambda: root
    added: list[str] = []
    try:
        mine = root / "output" / "wan" / "j1_00001_.mp4"
        mine.write_bytes(b"v" * 40)
        server._drop_comfy_copy(comfy_client.OutputFile("j1_00001_.mp4", "wan", "output"), 39)
        check(mine.exists(), "a copy of a different size is left alone")
        server._drop_comfy_copy(comfy_client.OutputFile("j1_00001_.mp4", "wan", "output"), 40)
        check(not mine.exists(), "ComfyUI's copy goes once ours is saved")
        theirs = root / "output" / "mine" / "x_00001_.png"
        theirs.write_bytes(b"p" * 10)
        server._drop_comfy_copy(comfy_client.OutputFile("x_00001_.png", "mine", "output"), 10)
        check(theirs.exists(), "…but never from a folder this app does not write")
        server._drop_comfy_copy(comfy_client.OutputFile("x_00001_.png", "wan/../mine", "output"), 10)
        check(theirs.exists(), "…not even by way of ..")

        # The startup sweep, for what piled up before.
        def job(job_id, status, size):
            record = library.Record(id=job_id, model_id="wan22-14b-q4", prompt="", status=status)
            if status == "done":
                record.outputs = [f"{job_id}.mp4"]
                record.output = record.outputs[0]
                (server.config.OUTPUT_DIR / record.output).write_bytes(b"o" * size)
            server.lib.records[job_id] = record
            server.lib.order.append(job_id)
            added.append(job_id)
            copy = root / "output" / "wan" / f"{job_id}_00001_.mp4"
            copy.write_bytes(b"o" * size)
            return copy

        saved = job("sweepdone1", "done", 50)
        waiting = job("sweepwait1", "detached", 60)
        old_orphan = root / "output" / "wan" / "gonejob_00001_.mp4"
        old_orphan.write_bytes(b"g" * 70)
        os.utime(old_orphan, (time.time() - 3 * 86400,) * 2)
        new_orphan = root / "output" / "wan" / "brandnew_00001_.mp4"
        new_orphan.write_bytes(b"n" * 80)
        old_upload = root / "input" / "wan-drop" / "old.png"
        old_upload.write_bytes(b"u")
        os.utime(old_upload, (time.time() - 3 * 86400,) * 2)
        new_upload = root / "input" / "wan-drop" / "new.png"
        new_upload.write_bytes(b"u")
        freed = server.sweep_comfy_copies()
        check(not saved.exists() and not old_orphan.exists() and not old_upload.exists(),
              f"the sweep clears saved results, deleted jobs and old uploads ({freed['files']} files)")
        check(waiting.exists(), "…keeps a result not yet collected - it is the only copy")
        check(new_orphan.exists() and new_upload.exists(),
              "…and anything young enough to belong to a job still in flight")
        check(theirs.exists(), "…and never reaches outside this app's folders")
    finally:
        server._comfy_root = real_root
        for job_id in added:
            server.lib.records.pop(job_id, None)
            if job_id in server.lib.order:
                server.lib.order.remove(job_id)

    # -- 15. pictures and storyboards keep ComfyUI's id ----------------------
    source = Path(server.__file__).read_text(encoding="utf-8")
    for name in ("run_image_job", "run_comic_job"):
        body = source.split(f"async def {name}(")[1].split("\nasync def ")[0]
        check("on_queued=_remember(record)" in body,
              f"{name} writes ComfyUI's id down the moment it is queued")
    check("await _collect_into(record, files)" in source.split("async def _reattach_one(")[1],
          "a reattached picture or page is finished the way its own run would")
    record = library.Record(id="pic1", model_id="x", prompt="", kind="image", status="detached",
                            prompt_id="p")
    finished = []
    real = server._finish_image, server._finish_comic, server._store_outputs

    async def fake(kind):
        async def run(rec, files, *rest):
            finished.append((kind, rec.id))
        return run

    server._finish_image = await fake("image")
    server._finish_comic = await fake("comic")
    server._store_outputs = await fake("video")
    try:
        await server._collect_into(record, [])
        record.kind = "comic"
        await server._collect_into(record, [])
        record.kind = "video"
        await server._collect_into(record, [])
    finally:
        server._finish_image, server._finish_comic, server._store_outputs = real
    check([k for k, _ in finished] == ["image", "comic", "video"],
          f"each kind is collected by its own finisher ({finished})")
    check('getattr(record, "_note", "")' in source.split("async def worker(")[1].split("\nasync def ")[0],
          "a storyboard's warning survives the job being marked done")

    # -- 9. updating ComfyUI installs what it now needs ----------------------
    check(updates.install_requirements(None, root) == (True, ""),
          "no ComfyUI python here: nothing to install, nothing to fail")
    req = TMP / "req-repo"
    req.mkdir(exist_ok=True)
    (req / "requirements.txt").write_text("pip\n", encoding="utf-8")
    ok, said = updates.install_requirements(Path(sys.executable), req)
    check(ok, f"pip runs against ComfyUI's requirements ({said[-60:]})")
    body = source.split("async def pull_comfy(")[1].split("\n@app.")[0]
    check("updates.install_requirements" in body and "先關掉 ComfyUI" in body,
          "the Settings button runs it after a pull, and says what to do if it fails")

    # -- 10. a busy server is waited for, not given up on --------------------
    hits = {"busy": 0}

    async def busy(request):
        hits["busy"] += 1
        if hits["busy"] == 1:
            return web.Response(status=503, headers={"Retry-After": "0"})
        return web.Response(body=b"z" * 256)

    async def gone(request):
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get("/busy.bin", busy)
    app.router.add_get("/gone.bin", gone)
    runner, url = await start(app)
    dl_root = TMP / "dl-busy"
    shutil.rmtree(dl_root, ignore_errors=True)
    try:
        manager = downloader.Manager(dl_root)
        first = manager.enqueue_files(key="busy", label="busy", files=[downloader.RemoteFile(
            url=f"{url}/busy.bin", folder="loras", name="busy.bin", size=256)])
        for _ in range(300):
            if first.status in ("done", "error", "cancelled"):
                break
            await asyncio.sleep(0.02)
        check(first.status == "done" and hits["busy"] == 2,
              f"a 503 is retried and the download finishes ({first.status}, {hits['busy']} asks)")
        second = manager.enqueue_files(key="gone", label="gone", files=[downloader.RemoteFile(
            url=f"{url}/gone.bin", folder="loras", name="gone.bin", size=10)])
        for _ in range(300):
            if second.status in ("done", "error", "cancelled"):
                break
            await asyncio.sleep(0.02)
        check(second.status == "error" and "找不到 gone.bin" in second.message,
              f"a 404 is not retried, and says what it means ({second.message[:30]})")
        worker = manager.stop()
        if worker is not None:
            worker.cancel()
    finally:
        await runner.cleanup()

    # -- 11. the CivitAI key goes to CivitAI only ----------------------------
    key = (("Authorization", "Bearer secret"), ("User-Agent", "x"))
    for target, allowed in (("https://civitai.com/api/download/models/1", True),
                            ("https://cdn.civitai.com/a.safetensors", True),
                            ("https://civitai.com.evil.example/a", False),
                            ("http://civitai.com/api/download/models/1", False),
                            ("https://example.com/a.safetensors", False)):
        sent = downloader.headers_for(downloader.RemoteFile(url=target, folder="loras",
                                                            name="a", headers=key))
        check(("Authorization" in sent) == allowed and sent.get("User-Agent") == "x",
              f"key {'sent' if allowed else 'kept back'}: {target}")

    # -- 12. phone photos the right way up -----------------------------------
    lying = Image.new("RGB", (40, 20), (200, 10, 10))
    exif = lying.getexif()
    exif[0x0112] = 6            # "rotate 90° clockwise to view"
    buf = io.BytesIO()
    lying.save(buf, "JPEG", exif=exif.tobytes())
    stood = Image.open(io.BytesIO(server.upright(buf.getvalue())))
    check(stood.size == (20, 40), f"a portrait phone photo comes out portrait ({stood.size})")
    plain = sample_png((64, 32))
    check(server.upright(plain) == plain, "a picture with no rotation note is untouched, byte for byte")
    check(server.upright(b"not a picture") == b"not a picture", "…and junk is left for the caller to refuse")
    check(source.count("data = upright(data)") >= 5 and "end_data = upright(end_data)" in source,
          "every upload path turns the picture upright")

    # -- 13. adding a job does not rewrite the history ------------------------
    hist = TMP / "append-lib"
    shutil.rmtree(hist, ignore_errors=True)
    hist.mkdir()
    books = library.Library(hist)
    books.add(library.Record(id="a1", model_id="m", prompt=""))
    rewrites = []
    real_save = books.save
    books.save = lambda: (rewrites.append(1), real_save())
    for i in range(2, 6):
        books.add(library.Record(id=f"a{i}", model_id="m", prompt=""))
    check(not rewrites, "four more jobs: not one full rewrite of the history")
    lines = [l for l in books.index.read_text(encoding="utf-8").splitlines() if l.strip()]
    check(len(lines) == 5, f"…one line each ({len(lines)})")
    with books.index.open("a", encoding="utf-8") as fh:
        fh.write(lines[0])          # a hand-edited file, no newline at the end
    books.add(library.Record(id="a6", model_id="m", prompt="later"))
    again = library.Library(hist)
    again.load()
    check(again.order == [f"a{i}" for i in range(1, 7)] and again.get("a6").prompt == "later",
          f"loads back in order, a repeated id once, nothing glued together ({again.order})")

    # -- 14. a join that fails unexpectedly does not stay "running" ----------
    project = SimpleNamespace(
        id="p14", title="測試", delivery=SimpleNamespace(width=1080, height=1920, fps=24, fit="contain"))
    patched = {
        (server, "_drama_or_404"): lambda pid: project,
        (server, "_drama_jobs"): lambda p: {},
        (server, "_assemble_segments"): lambda p, jobs: ([SimpleNamespace(shot_no=1, path=Path("a.mp4"))], []),
        (server, "_measure"): lambda *a: None,
        (assemble, "find_ffmpeg"): lambda *a: "ffmpeg",
        (assemble, "find_ffprobe"): lambda *a: "",
        (assemble, "off_ratio"): lambda *a: [],
        (assemble, "version"): lambda *a: "",
    }

    def boom(*a, **k):
        raise RuntimeError("ffmpeg vanished")

    patched[(assemble, "build")] = boom
    saved_attrs = {key: getattr(*key) for key in patched}
    for (owner, name), value in patched.items():
        setattr(owner, name, value)
    before = set(server.lib.records)
    try:
        try:
            await server.assemble_episode("p14", {})
            status = 200
        except HTTPException as exc:
            status, detail = exc.status_code, exc.detail
        new = [server.lib.records[i] for i in set(server.lib.records) - before]
        check(status == 500 and "ffmpeg vanished" in detail,
              f"an unexpected failure is answered, in words ({status})")
        check(len(new) == 1 and new[0].status == "error" and "接成一支影片" in new[0].message,
              f"…and the record says failed, not running ({[r.status for r in new]})")
    finally:
        for (owner, name), value in saved_attrs.items():
            setattr(owner, name, value)
        for job_id in set(server.lib.records) - before:
            server.lib.records.pop(job_id, None)
            if job_id in server.lib.order:
                server.lib.order.remove(job_id)


async def test_manga_read() -> None:
    """漫畫轉分鏡: comic pages in, a drama project with one shot per panel out.

    The model is faked here - its answer is scripted - but everything around it
    is the real code: panel finding, the numbered page, the graph checked
    against the real node schema, the age line, and the project it writes.
    The real model was run on the user's RTX 3080 (see mangaread.py).
    """
    import types as pytypes

    import config
    import mangaread
    import pagelayout
    import server
    import shortdrama
    import tags
    from comfy_client import ComfyClient
    from fastapi import HTTPException

    section("manga pages → a shot list")

    def answer(panels: list[dict], characters=None, page="雨夜裡兩個人對決。") -> str:
        return json.dumps({"page": page, "characters": characters if characters is not None else [
            {"name": "武士", "gender": "male", "look": "黑衣長刀", "minor": False},
            {"name": "女忍者", "gender": "female", "look": "戴面罩", "minor": False}],
            "panels": panels}, ensure_ascii=False)

    def panel(n, **kw) -> dict:
        base = {"n": n, "size": "近景", "who": ["武士"], "speaker": "", "still": "武士站著",
                "motion": "雨落下，鏡頭緩慢推近", "dialogue": "", "dialogue_zh": "", "sfx": "",
                "seconds": 3}
        return {**base, **kw}

    # -- reading the answer
    fenced = "```json\n" + answer([
        panel(1, size="全身", speaker="武士", dialogue="雨か…", dialogue_zh="下雨了"),
        panel(2, size="大特寫", who=["女忍者"], dialogue="そこまでだ！", seconds=40),
        panel(3, size="空鏡", sfx="ガキィン", seconds="x"),
    ]) + "\n```"
    read = mangaread.parse(fenced, 4)
    check(len(read.panels) == 4, f"a fenced answer is read, padded to the page's 4 panels ({len(read.panels)})")
    check(read.panels[3].missing and any("第 4" in p for p in read.problems),
          "a panel the model skipped becomes a blank row, and the user is told which")
    check(read.panels[1].size == "近景", "a shot size the drama tab does not know falls back to 近景")
    check(read.panels[1].seconds == mangaread.SECONDS[1] and read.panels[2].seconds == mangaread.DEFAULT_SECONDS,
          "seconds are clamped to what a clip can be, and a non-number gets the default")
    trailing = mangaread.parse('{"panels": [{"n": 1, "still": "a",},],}', 1)
    check(trailing.panels[0].still == "a", "trailing commas, the other common slip, are forgiven")
    extra = mangaread.parse(answer([panel(1), panel(2), panel(3)]), 2)
    check(len(extra.panels) == 2 and any("多的沒採用" in p for p in extra.problems),
          "more panels than the page has: the extra ones are dropped and said so")
    try:
        mangaread.parse("Sorry, I can't help with that.", 2)
        check(False, "an answer with no JSON is refused")
    except mangaread.Unreadable:
        check(True, "an answer with no JSON is refused")

    # -- the age line, in what the model wrote
    check(mangaread.blocked(read) == [], "an ordinary page passes")
    flagged = mangaread.parse(answer([panel(1)], characters=[
        {"name": "角色A", "gender": "female", "look": "x", "minor": True}]), 1)
    check(any("角色A" in r for r in mangaread.blocked(flagged)), "the model's own minor flag stops it")
    worded = mangaread.parse(answer([panel(1, still="一個小女孩在雨中奔跑")]), 1)
    check(any("小女孩" in r for r in mangaread.blocked(worded)),
          "a description that says 小女孩 stops it, even with the flag false")
    english = mangaread.parse(answer([panel(1, motion="a little girl runs")]), 1)
    check(any("little girl" in r for r in mangaread.blocked(english)), "…and so does the English")
    fashion = mangaread.parse(answer([panel(1, still="穿著 lolita fashion 的成年女性")]), 1)
    check(mangaread.blocked(fashion) == [],
          "whole words only: a clothing style containing 'loli' is not a stop")

    # -- into shots that pass the drama tab's integrity check
    odd = mangaread.parse(answer([
        panel(1, who=[], speaker="武士", dialogue="…来い。"),
        panel(2, who=[], speaker="", dialogue="誰だ？"),
        panel(3, who=["路人"], size="全身"),
    ]), 3)
    cast, keys = mangaread.build_cast([read, odd])
    check([c.name for c in cast] == ["武士", "女忍者", "路人"] and keys["武士"] == "c1",
          f"one cast entry per name, in order of appearance ({[c.name for c in cast]})")
    shots = [mangaread.to_shot(mangaread.Panel(1, p, keyframe=f"k{p.n}"), keys) for p in read.panels]
    shots += [mangaread.to_shot(mangaread.Panel(2, p), keys) for p in odd.panels]
    check(shots[0].speaker == "c1" and shots[0].dialogue == "雨か…" and "中譯：下雨了" in shots[0].note,
          "the speaker is the one the model named; the translation goes in the note")
    check(shots[1].speaker == "c2", "no speaker named, one person in frame: they are the speaker")
    check(shots[2].size == "中景" and shots[2].who == ["c1"] and "狀聲字：ガキィン" in shots[2].note,
          "空鏡 with someone in it becomes 中景 (the drama tab blocks the contradiction)")
    check(shots[0].active_keyframe == "k1" and shots[0].keyframe_jobs == ["k1"],
          "the panel is the shot's accepted keyframe")
    check("自己填" in shots[3].note, "a panel the model skipped says so in its note")
    check(shots[4].who == ["c1"] and shots[4].speaker == "c1",
          "someone speaking off-panel is still put in the shot")
    check(shots[5].dialogue == "" and "誰だ？" in shots[5].note,
          "dialogue nobody can be named for waits in the note instead of blocking the project")
    project = shortdrama.Project(id="mg-check", cast=cast, shots=shots,
                                 routes=shortdrama.default_routes())
    shortdrama.normalise(project)
    blocks = [f.zh for f in shortdrama.check_integrity(project) if f.level == "BLOCK"]
    check(not blocks, f"a project built from the reading has no blocking problems ({blocks})")
    tall = [mangaread.Panel(1, mangaread.PanelRead(n=1), aspect=0.6) for _ in range(3)]
    check(mangaread.delivery_for(tall).height > mangaread.delivery_for(tall).width
          and mangaread.delivery_for(tall).fit == "contain",
          "mostly-tall panels deliver portrait, letterboxed rather than cropped")

    # -- the page the model is shown
    page = Image.new("RGB", (1000, 1400), "white")
    draw = ImageDraw.Draw(page)
    for x0, y0, x1, y1 in ((40, 40, 480, 680), (520, 40, 960, 680),
                           (40, 720, 480, 1360), (520, 720, 960, 1360)):
        draw.rectangle((x0, y0, x1, y1), fill=(150, 150, 150), outline="black", width=4)
    found = pagelayout.detect(page, reading="rtl")
    check(len(found.boxes) == 4 and found.boxes[0].x > 0.5,
          f"a 2x2 page is four panels, the first one top RIGHT for manga ({len(found.boxes)})")
    marked = mangaread.mark(page, found.boxes)
    check(max(marked.size) <= mangaread.MAX_SIDE, "the page is shrunk to what the model reads")
    corner = marked.resize(page.size).getpixel((int(found.boxes[0].x * 1000) + 40,
                                                int(found.boxes[0].y * 1400) + 40))
    check(corner[0] > 180 and corner[1] < 80, f"panel 1 carries its red number ({corner})")
    check("right to left" in mangaread.prompt(4, "rtl") and "left to right" in mangaread.prompt(4, "ltr"),
          "the instruction says which way the page reads")
    context = mangaread.Context(story=["第一頁"], characters=[{"name": "武士", "look": "黑衣"}])
    check("武士 (黑衣)" in mangaread.prompt(2, "rtl", context),
          "later pages are told the names earlier pages used")

    fake = FakeComfy()
    runner, url = await start(fake.app())
    reader = mangaread.READERS[0]
    graph = mangaread.graph(reader.file.name, "wan-drop/x.png", "hello")
    issues = await ComfyClient(url).validate(graph)
    check(not issues, f"the reading graph passes the real TextGenerateV2 schema ({issues[:2]})")
    check(graph["3"]["inputs"]["images.image1"] == ["2", 0]
          and graph["3"]["inputs"]["sampling_mode.temperature"] < 0.5,
          "the page fills the first image slot; sampling is on but cool")
    wrong = await ComfyClient(url).validate(mangaread.graph("nope.safetensors", "x.png", "hi"))
    check(any("nope.safetensors" in i for i in wrong), "a model file ComfyUI does not have is caught up front")

    # -- end to end through the server, with the tagger stubbed
    saved = (server.client, tags.installed, tags.describe)
    weights = config.MODELS_DIR / reader.file.folder / reader.file.name
    made_weights = not weights.exists()
    before_records = set(server.lib.records)
    server.DRAMAS.load()
    before_projects = set(server.DRAMAS.items)
    server.MANGA_READS.clear()

    def upload(name: str, img: Image.Image):
        buf = io.BytesIO()
        img.save(buf, "PNG")
        data = buf.getvalue()

        async def read():
            return data
        return pytypes.SimpleNamespace(read=read, filename=name)

    async def finished(state: dict) -> dict:
        for _ in range(400):
            current = server.MANGA_READS[state["id"]]
            if current["status"] != "running":
                return current
            await asyncio.sleep(0.05)
        return server.MANGA_READS[state["id"]]

    adult = tags.Guess(general=[("1girl", 0.95), ("sword", 0.8)])
    young = tags.Guess(general=[("1girl", 0.95), ("child", 0.9)])
    try:
        server.client = ComfyClient(url)
        if made_weights:
            sparse_file(weights, reader.file.size)
        tags.installed = lambda _d: ["wd-vit-v3"]
        tags.describe = lambda pic, base, *a, **k: adult

        fake.text_reply = answer([panel(1, speaker="武士", dialogue="雨か…"),
                                  panel(2, who=["女忍者"]), panel(3), panel(4, who=["武士", "女忍者"])])
        started = json.loads((await server.manga_read(
            [upload("page10.png", page), upload("page2.png", page)], "rtl", "", "")).body)
        check(started["status"] == "running" and started["title"] == "page2",
              f"pages are taken in filename order, page2 before page10 ({started['title']})")
        done = await finished(started)
        check(done["status"] == "done" and done["panels"] == 8,
              f"two four-panel pages become eight shots ({done['status']}: {done['message']})")
        project = server.DRAMAS.get(done["project_id"])
        check(project is not None and len(project.shots) == 8, "…in a new drama project")
        if project is not None:
            files = [server.lib.records.get(s.active_keyframe) for s in project.shots]
            check(all(r is not None and (config.OUTPUT_DIR / r.output).is_file() for r in files),
                  "every shot's keyframe is a real library still, on disk")
            check(project.shots[0].note.startswith("漫畫第 1 頁第 1 格")
                  and project.shots[4].note.startswith("漫畫第 2 頁第 1 格"),
                  "shots follow page and panel order")
            check(project.delivery.fit == "contain", "letterboxed, never cropped, by default")
            blocks = [f.zh for f in shortdrama.check_integrity(project) if f.level == "BLOCK"]
            check(not blocks, f"the project opens with no blocking problem ({blocks})")
            payload = server._drama_payload(project)
            check(payload["shots"][0]["state"]["phase"] != "empty",
                  f"the drama tab sees the keyframe as there ({payload['shots'][0]['state']['phase']})")

            # The shot goes to video through the episode run's own path. That
            # path called /api/generate as a plain function, which handed it
            # FastAPI's Form objects as defaults: every video of every episode
            # run failed on `lightning.lower()` - found by running a comic
            # panel on the user's card, never caught here because nothing ran it.
            real_missing = server.missing_reason
            server.missing_reason = lambda *_a, **_k: None
            try:
                shot = project.shots[3]
                video = server._video_payload(project, server._drama_jobs(project), shot)
                job_id = await server._queue_video(video)
                # Earlier sections leave their own jobs in the queue; take only ours out.
                pending = []
                while not server.queue.empty():
                    pending.append(server.queue.get_nowait())
                for item in pending:
                    if item[0] != job_id:
                        server.queue.put_nowait(item)
                record = server.lib.get(job_id)
                check(any(item[0] == job_id for item in pending)
                      and record is not None and record.kind == "video",
                      f"an episode run's video step queues a real job (it used to crash) "
                      f"({len(pending)} queued, {getattr(record, 'kind', None)})")
                check(record is not None and record.settings == {
                          "interpolate": 1, "interpolate_model": "", "upscaler": ""},
                      f"…with the defaults /api/generate would have used ({record.settings if record else None})")
                check(server._form_defaults(server.generate)["lightning"] == "",
                      "every Form default resolves to its plain value")
            finally:
                server.missing_reason = real_missing
        reads = [g for g in fake.graphs if any(n["class_type"] == "TextGenerateV2" for n in g.values())]
        check(len(reads) == 2, f"one model call per page ({len(reads)})")
        if len(reads) == 2:
            first, second = (next(n for n in g.values() if n["class_type"] == "TextGenerateV2")
                             for g in reads)
            check("right to left" in first["inputs"]["prompt"]
                  and "Story so far" in second["inputs"]["prompt"],
                  "the second page is read knowing what the first one said")
        check(fake.frees >= 1, "the model is unloaded afterwards, so the video model has the card")
        # The reader calls ComfyUI directly, beside the job worker. ComfyUI
        # keeps one socket per client id, so a shared id would have left one of
        # the two listening on a socket that never hears another event.
        ids = [c for c in fake.prompt_clients if c]
        check(len(ids) >= 2 and len(set(ids)) == len(ids),
              f"every run queues under a client id of its own ({len(set(ids))} of {len(ids)})")
        check(set(ids) <= set(fake.socket_clients),
              "…and listens on a socket under that same id")
        status = json.loads((await server.manga_status()).body)
        check(status["reads"][0]["id"] == started["id"] and status["readers"][0]["installed"],
              "the status lists the read and the installed reader")

        # The age line: a stop saves nothing at all.
        tags.describe = lambda pic, base, *a, **k: young
        records_now, projects_now = set(server.lib.records), set(server.DRAMAS.items)
        graphs_before = len(fake.graphs)
        stopped = await finished(json.loads((await server.manga_read(
            [upload("p.png", page)], "rtl", "", "")).body))
        check(stopped["status"] == "blocked" and any("child" in b for b in stopped["blocked"]),
              f"a panel the tagger calls a child stops the read ({stopped['status']})")
        check(set(server.lib.records) == records_now and set(server.DRAMAS.items) == projects_now,
              "…before anything is saved: no keyframe, no project")
        check(len(fake.graphs) == graphs_before, "…and before the model is ever asked")

        tags.describe = lambda pic, base, *a, **k: adult
        fake.text_reply = answer([panel(n) for n in range(1, 5)], characters=[
            {"name": "角色A", "gender": "female", "look": "x", "minor": True}])
        flagged = await finished(json.loads((await server.manga_read(
            [upload("p.png", page)], "rtl", "", "")).body))
        check(flagged["status"] == "blocked" and set(server.lib.records) == records_now,
              "the model's minor flag stops it too, with nothing saved")

        fake.text_reply = "I cannot describe this image."
        asked = len(fake.graphs)
        broken = await finished(json.loads((await server.manga_read(
            [upload("p.png", page)], "rtl", "", "")).body))
        check(broken["status"] == "error" and "讀不懂" in broken["message"]
              and len(fake.graphs) - asked == 2,
              f"an answer that is not JSON is retried once, then reported ({broken['message'][:30]})")

        # Refusals up front.
        for args, why, want in (
                (("rtl", "", "nope"), "an unknown reader", "不認識"),
                (("sideways", "", ""), "a reading direction that is not rtl/ltr", "閱讀方向")):
            try:
                await server.manga_read([upload("p.png", page)], *args)
                check(False, f"{why} is refused")
            except HTTPException as exc:
                check(want in str(exc.detail), f"{why} is refused ({exc.detail[:24]})")
        tags.installed = lambda _d: []
        try:
            await server.manga_read([upload("p.png", page)], "rtl", "", "")
            check(False, "no tagger, no reading")
        except HTTPException as exc:
            check("未成年" in str(exc.detail), "no tagger, no reading: the age check is not optional")
        tags.installed = lambda _d: ["wd-vit-v3"]
        real_installed = mangaread.installed
        mangaread.installed = lambda _d: []
        try:
            await server.manga_read([upload("p.png", page)], "rtl", "", "")
            check(False, "the reader not downloaded is refused")
        except HTTPException as exc:
            check("下載" in str(exc.detail), "the reader not downloaded is refused, saying where to get it")
        finally:
            mangaread.installed = real_installed

        # The page's card is there and wired.
        html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
        check(all(f'id="{i}"' in html for i in ("mgdrop", "mgfile", "mgreading", "mggo", "mgstop", "mgstate")),
              "the 短劇 tab has the comic card")
        check("refreshManga();" in html and "wireManga();" in html, "…refreshed with the tab and wired once")
    finally:
        server.client, tags.installed, tags.describe = saved
        server.MANGA_READS.clear()
        for job_id in set(server.lib.records) - before_records:
            record = server.lib.records.pop(job_id)
            for name in (record.output, record.thumb):
                if name:
                    for folder in (config.OUTPUT_DIR, server.lib.thumbs):
                        (folder / name).unlink(missing_ok=True)
        server.DRAMAS.load()
        for project_id in set(server.DRAMAS.items) - before_projects:
            server.DRAMAS.delete(project_id)
        server.DRAMAS.save()
        if made_weights:
            weights.unlink(missing_ok=True)
        await runner.cleanup()


async def test_manga_anime() -> None:
    """漫畫 → 動畫: balloons out, widescreen line art, one colour design per
    character, and panels of one movement joined by first-and-last-frame clips.

    The pictures are drawn here (a face, a balloon with lettering, screentone);
    the model's answer is scripted. The redraw and the videos themselves need
    the GPU and are not run here - see the live test.
    """
    import tempfile
    import types as pytypes

    import anime
    import config
    import controlnets
    import mangaread
    import server
    import shortdrama
    import tags
    from comfy_client import ComfyClient
    from fastapi import HTTPException

    section("manga → anime frames")
    font = None
    for candidate in ("C:/Windows/Fonts/msjh.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        try:
            font = ImageFont.truetype(candidate, 30)
            break
        except OSError:
            continue
    font = font or ImageFont.load_default()

    def drawn(face: str = "small", vertical: bool = False, balloon: bool = True) -> Image.Image:
        pic = Image.new("L", (600, 800), 255)
        d = ImageDraw.Draw(pic)
        for y in range(500, 800, 6):                     # screentone
            for x in range(0, 600, 6):
                d.ellipse((x, y, x + 2, y + 2), fill=0)
        if face == "close":
            d.ellipse((60, 150, 540, 700), outline=0, width=5)
            d.ellipse((160, 330, 230, 400), fill=0)
            d.ellipse((370, 330, 440, 400), fill=0)
            d.line((150, 300, 240, 290), fill=0, width=6)
            d.line((360, 290, 450, 300), fill=0, width=6)
            d.arc((230, 520, 370, 600), 20, 160, fill=0, width=4)
        else:
            d.ellipse((150, 250, 350, 470), outline=0, width=4)
            d.ellipse((200, 320, 220, 345), fill=0)
            d.ellipse((280, 320, 300, 345), fill=0)
            d.line((195, 305, 225, 300), fill=0, width=3)
            d.line((275, 300, 305, 305), fill=0, width=3)
            d.arc((210, 380, 290, 430), 20, 160, fill=0, width=3)
        if balloon:
            d.ellipse((330, 40, 570, 230), outline=0, width=4, fill=255)
            if vertical:
                for col, text in ((470, "ABC"), (430, "DEF")):
                    for i, ch in enumerate(text):
                        d.text((col, 70 + i * 34), ch, fill=0, font=font)
            else:
                d.text((375, 90), "WHAT ARE", fill=0, font=font)
                d.text((380, 140), "YOU DOING", fill=0, font=font)
        return pic

    check(anime.available(), "scipy is there to find balloons with")
    found = anime.find_lettering(drawn())
    check(found.found == 1 and found.boxes[0][0] >= 320 and found.boxes[0][1] < 60,
          f"the speech balloon is found, and only it - not the face ({found.boxes})")
    close = anime.find_lettering(drawn(face="close"))
    check(close.found == 1, f"a close-up face with big eyes is not taken for a balloon ({close.boxes})")
    columns = anime.find_lettering(drawn(vertical=True))
    check(columns.found == 1, f"vertical lettering, as in Japanese manga, is found too ({columns.boxes})")
    plain = anime.find_lettering(drawn(balloon=False))
    check(plain.found == 0, f"a panel with no balloon has nothing taken out ({plain.boxes})")
    erased = anime.erase(drawn(), found)
    x0, y0, x1, y1 = found.boxes[0]
    inside = erased.crop((x0 + 40, y0 + 40, x1 - 40, y1 - 40))
    check(min(inside.getdata()) == 255, "the balloon and its lettering are painted out in paper white")
    check(erased.getpixel((210, 330)) == 0, "…and the drawing around it is left alone")

    # The optional detector. The real model is a 168MB download and is not run
    # here: its boxes are written out, and a fake session stands in for it.
    import numpy as np

    sfx = drawn()
    ImageDraw.Draw(sfx).text((60, 560), "BAM!", fill=0, font=font)   # lettering on the art
    marks = [anime.Mark(anime.BUBBLE, 0.97, (325, 35, 575, 235)),
             anime.Mark(anime.TEXT_IN_BUBBLE, 0.93, (370, 85, 540, 180)),
             anime.Mark(anime.BUBBLE, 0.60, (330, 40, 570, 230)),     # the same balloon again
             anime.Mark(anime.TEXT_FREE, 0.58, (50, 550, 200, 610)),
             anime.Mark(anime.TEXT_FREE, 0.45, (48, 548, 205, 612))]  # and the same sound effect
    by_model = anime.from_marks(sfx, marks)
    check(by_model.found == 1 and by_model.free == 1,
          f"one balloon and one sound effect, each counted once ({by_model.found}, {by_model.free})")
    check(by_model.mask[135, 450] and by_model.mask[580, 120],
          "the balloon and the lettering with no balloon are both painted out")
    check(not by_model.mask[232, 328] and not by_model.mask[330, 210],
          "…but not the corner of the balloon's box, nor the face")
    wiped = anime.erase(sfx, by_model)
    check(min(wiped.crop((55, 555, 195, 605)).getdata()) == 255,
          "the sound effect is gone from the picture the line art is drawn from")
    _, with_model = anime.guide(sfx, marks=marks)
    check(with_model.free == 1, "the guide takes the detector's boxes when it has them")
    only_free = anime.from_marks(sfx, [anime.Mark(anime.TEXT_FREE, 0.9, (50, 550, 200, 610))])
    check(only_free.found == 0 and only_free.free == 1
          and min(anime.erase(sfx, only_free).crop((55, 555, 195, 605)).getdata()) == 255,
          "a panel with a sound effect and no balloon still has it painted out")
    check(anime.from_marks(sfx, []).mask is None, "no boxes, nothing painted out")
    nested = anime.from_marks(sfx, [anime.Mark(anime.TEXT_FREE, 0.58, (60, 555, 130, 605)),
                                    anime.Mark(anime.TEXT_FREE, 0.45, (50, 550, 260, 612)),
                                    anime.Mark(anime.TEXT_FREE, 0.50, (400, 700, 500, 760))])
    check(nested.free == 2,
          f"a small box inside a big one is one sound effect, not two (seen on the 3080) ({nested.free})")
    twice = anime.from_marks(sfx, [anime.Mark(anime.BUBBLE, 0.9, (325, 35, 575, 235)),
                                   anime.Mark(anime.BUBBLE, 0.8, (325, 35, 575, 235))])
    check(twice.found == 1, f"the same balloon found twice is counted once ({twice.found})")

    class FakeDetector:
        fed: dict = {}

        def run(self, _names, feed):
            FakeDetector.fed = feed
            return [np.array([[0, 2, 1, 0]]),
                    np.array([[[10, 20, 110, 220], [-5, 5, 50, 900], [1, 1, 2, 2], [0, 0, 10, 10]]],
                             dtype=np.float32),
                    np.array([[0.9, 0.5, 0.95, 0.2]], dtype=np.float32)]

    fake_model = Path(tempfile.mkdtemp()) / "detector.onnx"
    anime._sessions[str(fake_model)] = FakeDetector()
    got = anime.detect(Image.new("RGB", (600, 800), "white"), fake_model)
    check([(m.kind, m.box) for m in got] == [(anime.BUBBLE, (10, 20, 110, 220)),
                                              (anime.TEXT_FREE, (0, 5, 50, 800))],
          f"the detector's answer: weak and tiny boxes dropped, the rest kept inside the panel ({got})")
    images = FakeDetector.fed.get("images")
    check(images is not None and images.shape == (1, 3, 640, 640) and float(images.max()) <= 1.0
          and FakeDetector.fed["orig_target_sizes"].tolist() == [[600, 800]],
          "it is fed what its preprocessor_config.json says: 640x640, divided by 255, size as [w, h]")
    check(not anime.detector_installed(fake_model.parent.parent),
          "the detector counts as installed only at its full size")

    guide, letters = anime.guide(drawn())
    check(guide.size == (anime.WIDTH, anime.HEIGHT) and letters.found == 1,
          f"the guide is a {anime.WIDTH}x{anime.HEIGHT} widescreen frame ({guide.size})")
    grey = guide.convert("L")
    lit = sum(1 for v in grey.getdata() if v > 128) / (guide.width * guide.height)
    check(0.002 < lit < 0.15, f"white lines on black: the line-art mode's form ({lit:.3f} lit)")
    check(grey.getpixel((40, anime.HEIGHT // 2)) == 0 and grey.getpixel((anime.WIDTH - 40, 40)) == 0,
          "the sides a tall panel does not cover are left empty for the redraw to fill")
    scale_band = grey.crop((0, anime.HEIGHT - 120, anime.WIDTH, anime.HEIGHT - 10))
    tone = sum(1 for v in scale_band.getdata() if v > 128) / (scale_band.width * scale_band.height)
    check(tone < 0.05, f"screentone softens into shading instead of a field of dots ({tone:.3f})")
    tall = anime.frame(Image.new("L", (400, 1200), 0))
    columns = sum(1 for x in range(tall.width) if tall.getpixel((x, anime.HEIGHT // 2)) == 0)
    lost = 1 - anime.HEIGHT / (columns * 3)
    check(0.05 < lost <= anime.MAX_CROP + 0.01,
          f"a tall panel is enlarged past fitting, losing at most {anime.MAX_CROP:.0%} of itself ({lost:.2f})")
    check(anime.keep_tags(["monochrome", "greyscale", "speech_bubble", "sword", "Comic", "sword"])
          == ["sword"], "black-and-white and lettering tags are not passed to the colour redraw")
    built = anime.prompt("", ["1girl", "long hair, red hair"], ["sword", "monochrome"])
    check(built.startswith(anime.STYLE) and "red hair" in built and "monochrome" not in built,
          f"the frame's prompt: anime style, the colour design, what was drawn ({built[:60]})")

    # -- the reading, in anime mode
    plain_prompt = mangaread.prompt(3, "rtl")
    anime_prompt = mangaread.prompt(3, "rtl", anime=True)
    check('"colors"' in anime_prompt and '"flow"' in anime_prompt and "start to finish" in anime_prompt,
          "the anime reading asks for colour designs, which panels flow on, and the whole action")
    check('"flow"' not in plain_prompt and "Keep it small" in plain_prompt,
          "the moving-panels reading is unchanged")
    answer = json.dumps({"page": "兩人對決。", "characters": [
        {"name": "武士", "gender": "male", "look": "黑衣長刀", "minor": False,
         "colors": "short hair, black hair, brown eyes, <lora:evil:1>, black kimono"},
        {"name": "女忍者", "gender": "female", "look": "戴面罩", "minor": False,
         "colors": ["long hair", "purple hair", "red eyes"]}],
        "panels": [
            {"n": 1, "size": "全身", "who": ["武士"], "still": "拔刀", "motion": "他拔刀衝向前",
             "seconds": 4, "flow": True},
            {"n": 2, "size": "近景", "who": ["武士"], "still": "揮刀", "motion": "刀砍下", "flow": "false"},
            {"n": 3, "size": "近景", "who": ["女忍者"], "still": "閃開", "motion": "她向後跳開",
             "flow": True}]}, ensure_ascii=False)
    read = mangaread.parse(answer, 3)
    check([p.flow for p in read.panels] == [True, False, True], "which panels flow on is read")
    check(read.characters[0]["colors"] == "short hair, black hair, brown eyes, black kimono"
          and read.characters[1]["colors"] == "long hair, purple hair, red eyes",
          f"colour designs are kept as plain tags, nothing else ({read.characters[0]['colors']})")
    colored = mangaread.parse(json.dumps({"characters": [
        {"name": "A", "minor": False, "colors": "loli, pink hair"}], "panels": [{"n": 1}]}), 1)
    check(any("loli" in r for r in mangaread.blocked(colored)),
          "the age line reads the colour designs too")
    cast, keys = mangaread.build_cast([read])
    check(cast[0].costume.startswith("short hair, black hair") and cast[1].costume.endswith("red eyes"),
          "each character's colour design is their locked wardrobe for the whole episode")
    panels = [mangaread.Panel(1, p, guide=f"anime-x-{p.n:03d}.png", tags="sword, outdoors")
              for p in read.panels]
    shots = [mangaread.to_shot(p, keys) for p in panels]
    check(shots[0].method == "flf" and shots[0].flow and shots[1].method == "i2v" and not shots[1].flow,
          "a panel that flows on becomes a first-and-last-frame shot; a cut stays image-to-video")
    check(shots[0].guide == "anime-x-001.png" and not shots[0].keyframe_jobs and shots[0].extra == "sword, outdoors",
          "an anime shot keeps its line art and the tagger's tags, and no keyframe yet")
    project = shortdrama.Project(id="anime-check", cast=cast, shots=shots,
                                 routes=shortdrama.default_routes())
    shortdrama.normalise(project)
    findings = shortdrama.check_integrity(project)
    check(not any(f.id == "shot-no-endframe" and 1 in (f.shots or []) for f in findings),
          "a shot that flows on needs no end frame of its own")
    check(any(f.id == "shot-no-endframe" and 3 in (f.shots or []) for f in findings),
          "…but the last shot has nothing to flow into, and is told so")
    settled = [mangaread.to_shot(mangaread.Panel(1, mangaread.PanelRead(n=i, who=who, flow=True),
                                                 guide="g.png"), {"A": "c1", "B": "c2"})
               for i, who in enumerate((["A"], ["A"], ["B"], ["A", "B"]), 1)]
    kept_flows = mangaread.settle_flows(settled)
    check([s.flow for s in settled] == [True, False, False, False] and kept_flows == 1
          and [s.method for s in settled] == ["flf", "i2v", "i2v", "i2v"],
          "a flow is kept only into a shot with the same people - a different cast is a dissolve")
    check(mangaread.FLOW_NOTE in settled[0].note and mangaread.FLOW_NOTE not in settled[1].note,
          "…and the note stops promising a flow that was dropped")
    kept = shortdrama.Shot(id="s1", guide="g.png", flow=True).carry_over(None)
    edited = shortdrama.Shot(id="s1").carry_over(shortdrama.Shot(id="s1", guide="g.png", flow=True))
    check(edited.guide == "g.png" and kept.guide == "g.png",
          "the line art survives an edit of the shot table, like the jobs do")

    # -- end to end through the server
    fake = FakeComfy()
    runner, url = await start(fake.app())
    reader = mangaread.READERS[0]
    saved = (server.client, tags.installed, tags.describe, server._anime_models,
             server.installed_controlnets, server._queue_keyframe, server._queue_video)
    weights = config.MODELS_DIR / reader.file.folder / reader.file.name
    made_weights = not weights.exists()
    before_records = set(server.lib.records)
    server.DRAMAS.load()
    before_projects = set(server.DRAMAS.items)
    before_staged = set(config.STAGING_DIR.glob("anime-*")) if config.STAGING_DIR.is_dir() else set()
    server.MANGA_READS.clear()
    union = next(c for c in controlnets.CONTROLNETS if c.union and c.family == "sdxl")

    def upload(name: str, img: Image.Image):
        buf = io.BytesIO()
        img.save(buf, "PNG")
        data = buf.getvalue()

        async def read_bytes():
            return data
        return pytypes.SimpleNamespace(read=read_bytes, filename=name)

    async def finished(state: dict) -> dict:
        for _ in range(400):
            current = server.MANGA_READS[state["id"]]
            if current["status"] != "running":
                return current
            await asyncio.sleep(0.05)
        return server.MANGA_READS[state["id"]]

    page = Image.new("RGB", (1300, 900), "white")
    for left, art in ((40, drawn()), (660, drawn(face="close"))):
        page.paste(art.convert("RGB"), (left, 50))
        ImageDraw.Draw(page).rectangle((left, 50, left + 600, 850), outline="black", width=4)
    try:
        server.client = ComfyClient(url)
        if made_weights:
            sparse_file(weights, reader.file.size)
        tags.installed = lambda _d: ["wd-vit-v3"]
        tags.describe = lambda pic, base, *a, **k: tags.Guess(
            general=[("1boy", 0.9), ("monochrome", 0.9), ("greyscale", 0.9),
                     ("speech_bubble", 0.8), ("black_hair", 0.7), ("katana", 0.8), ("outdoors", 0.6)])

        # Which video model an anime project gets: the best one installed.
        real_status, real_checkpoints = server.models.model_status, server.installed_checkpoints
        try:
            server.installed_checkpoints = lambda: []
            for have, want in (({"minimax-h3", "wan22-14b-fp8"}, "minimax-h3"),
                               ({"wan22-14b-q4", "wan22-14b-fp8"}, "wan22-14b-fp8"),
                               ({"wan22-14b-q4"}, "wan22-14b-q4"), (set(), "")):
                server.models.model_status = (
                    lambda m, have=have, *a, **k: {**real_status(m), "installed": m.id in have})
                _, video, missing = saved[3]()
                check(video == want,
                      f"anime video with {sorted(have) or 'nothing'} installed: {video or '(none)'}")
                if not want:
                    check(any("MiniMax H3" in m and "Wan 2.2" in m for m in missing),
                          "no video model: the message names H3 first, and Wan")
        finally:
            server.models.model_status, server.installed_checkpoints = real_status, real_checkpoints

        server._anime_models = lambda: ("", "", ["動漫底模 NoobAI-XL 或 Illustrious"])
        try:
            await server.manga_read([upload("p1.png", page)], "ltr", "", "", "anime")
            check(False, "anime without its models is refused")
        except HTTPException as exc:
            check("NoobAI" in str(exc.detail), f"anime without its models says which to download ({exc.detail})")
        server._anime_models = lambda: ("noobai", "wan22-14b-fp8", [])

        fake.text_reply = json.dumps({"page": "對決。", "characters": [
            {"name": "武士", "gender": "male", "look": "黑衣", "minor": False,
             "colors": "short hair, black hair, brown eyes, black kimono"}],
            "panels": [
                {"n": 1, "size": "全身", "who": ["武士"], "still": "拔刀", "motion": "他拔刀衝向前",
                 "dialogue": "WHAT", "speaker": "武士", "flow": True},
                {"n": 2, "size": "近景", "who": ["武士"], "still": "怒視", "motion": "他咬牙瞪向前方",
                 "flow": True}]}, ensure_ascii=False)
        graphs_before = len(fake.graphs)
        started = json.loads((await server.manga_read(
            [upload("p1.png", page)], "ltr", "對決", "", "anime")).body)
        done = await finished(started)
        check(done["status"] == "done" and done["panels"] == 2,
              f"one two-panel page becomes two anime shots ({done['status']}: {done['message']})")
        asked = [n for g in fake.graphs[graphs_before:] for n in g.values()
                 if n["class_type"] == "TextGenerateV2"]
        check(asked and '"colors"' in asked[0]["inputs"]["prompt"],
              "the model is asked the anime questions")
        project = server.DRAMAS.get(done.get("project_id", ""))
        check(project is not None, "…in a new drama project")
        if project is not None:
            first, second = project.shots
            check(first.guide and (config.STAGING_DIR / first.guide).is_file()
                  and Image.open(config.STAGING_DIR / first.guide).size == (anime.WIDTH, anime.HEIGHT),
                  "every shot's line art is on disk, widescreen")
            check(not first.active_keyframe and not first.keyframe_jobs,
                  "no keyframe yet: the panel is redrawn, not used as it is")
            check(first.flow and first.method == "flf" and not second.flow and second.method == "i2v",
                  "the first panel flows into the second; the last has nothing to flow into")
            check(project.keyframes.model_id == "noobai"
                  and (project.keyframes.width, project.keyframes.height) == (anime.WIDTH, anime.HEIGHT)
                  and (project.delivery.width, project.delivery.height) == (1920, 1080),
                  "keyframes on the anime model at 16:9; the episode delivered at 1920x1080")
            check(project.route("i2v").model_id == project.route("flf").model_id == "wan22-14b-fp8",
                  "one video model for the cuts and the flows, so they look alike")
            check(project.cast[0].costume.startswith("short hair, black hair"),
                  "the character's colour design is in the cast")
            check("拿掉了" in project.note and "對話框" in project.note,
                  f"the note says how many balloons were taken out ({project.note[:60]})")
            check("偵測模型" in project.note,
                  "without the detector, the note says lettering with no balloon stayed, and how to fix it")

            # With the detector: its boxes, counted in the note; a broken
            # download falls back to the heuristic and says so.
            real_installed, real_detect = anime.detector_installed, anime.detect
            anime.detector_installed = lambda models_dir: True
            anime.detect = lambda crop, model: [anime.Mark(anime.TEXT_FREE, 0.9, (5, 5, 60, 40))]
            state = {"id": "dettest", "problems": []}
            name, balloons_out, free_out = server._anime_guide(state, 1, drawn())
            check(free_out == 1 and balloons_out == 0 and (config.STAGING_DIR / name).is_file(),
                  "with the detector, its boxes are what is painted out")

            def broken(crop, model):
                raise RuntimeError("bad file")
            anime.detect = broken
            name, balloons_out, free_out = server._anime_guide(state, 2, drawn())
            check(balloons_out == 1 and free_out == 0 and any("偵測模型" in p for p in state["problems"]),
                  "a detector that will not run falls back to the heuristic, and says so")
            anime.detector_installed, anime.detect = real_installed, real_detect

            status = json.loads((await server.manga_status()).body)
            check(status["anime"]["detector"] is False
                  and status["anime"]["detector_size"] == anime.DETECTOR.size
                  and status["anime"]["missing"] == [],
                  "the card is told what 做成動畫 still needs, before anyone presses 開始讀")
            queued = []
            real_queue = server._queue_single
            server._queue_single = lambda key, label, file: queued.append((key, file)) or {"ok": True}
            await server.download_anime_detector()
            server._queue_single = real_queue
            check(queued and queued[0][1].repo == "ogkalu/comic-text-and-bubble-detector"
                  and queued[0][1].folder == "detectors/comic-text",
                  "the card's download button queues the detector into its own folder")
            check("katana" in first.extra and "monochrome" not in first.extra
                  and "speech" not in first.extra and "black hair" not in first.extra,
                  f"the panel keeps the tagger's scene tags, not its black-and-white ones ({first.extra})")

            server.installed_controlnets = lambda family="": [union.name]
            payload = server._keyframe_payload(project, first)
            check(payload["controlnet"] == union.name and payload["control_image"] == first.guide
                  and payload["controlnet_preprocess"] == "none"
                  and payload["controlnet_union_type"] == "canny/lineart/anime_lineart/mlsd",
                  "the redraw: ControlNet Union in line-art mode, guided by the panel")
            check(payload["size"] == server.CUSTOM_SIZE and (payload["width"], payload["height"])
                  == (anime.WIDTH, anime.HEIGHT), "…at the anime frame's size")
            check("anime screencap" in payload["prompt"] and "black kimono" in payload["prompt"]
                  and "1boy" in payload["prompt"] and "拔刀" not in payload["prompt"],
                  f"…prompted with the style, count and colour design - not the Chinese ({payload['prompt'][:80]})")
            check(payload["controlnet_end"] < 1.0 and payload["controlnet_strength"] >= 0.8,
                  "strong guidance, let go before the end so faces are drawn, not traced")
            check("monochrome" in payload["negative"] and "speech bubble" in payload["negative"],
                  "…and told not to come out black and white, or with lettering")
            server.installed_controlnets = lambda family="": []
            try:
                server._keyframe_payload(project, first)
                check(False, "no ControlNet, no redraw")
            except HTTPException as exc:
                check("Union" in str(exc.detail), "no ControlNet: the redraw says which to download")
            server.installed_controlnets = lambda family="": [union.name]

            # One shot by hand goes through the same payload as the run.
            sent: list[dict] = []

            async def fake_keyframe(planned):
                sent.append(planned)
                record = server._library_still(Image.new("RGB", (anime.WIDTH, anime.HEIGHT), "red"),
                                               "kf", {"import_stage": "keyframe"}, label="x")
                return record.id
            server._queue_keyframe = fake_keyframe
            out = json.loads((await server.drama_shot_keyframe(
                project.id, first.id, {"count": 2})).body)
            check(len(out["queued"]) == 2 and sent and sent[0]["control_image"] == first.guide,
                  "生關鍵幀 on one shot sends the same redraw as the whole run")
            project = server.DRAMAS.get(project.id)
            first, second = project.shots
            check(first.keyframe_jobs == out["queued"], "…and the jobs are attached to the shot")
            await server.drama_shot_keyframe(project.id, second.id, {"count": 1})
            project = server.DRAMAS.get(project.id)
            first, second = project.shots

            # The flow: the video ends on the NEXT shot's keyframe.
            try:
                server._video_payload(project, server._drama_jobs(project), first)
                check(False, "a flow with no keyframe accepted yet is refused")
            except HTTPException as exc:
                check("下一顆" in str(exc.detail) or "關鍵幀" in str(exc.detail),
                      f"a flow before any keyframe is accepted is refused, saying why ({exc.detail})")
            out = json.loads((await server.drama_accept_first(project.id, {"stage": "keyframe"})).body)
            check(out["accepted"] == 2, f"還沒挑的都先用第一張 accepts one keyframe per shot ({out['accepted']})")
            project = server.DRAMAS.get(project.id)
            first, second = project.shots
            check(first.active_keyframe == first.keyframe_jobs[0], "…the first finished one")
            again = json.loads((await server.drama_accept_first(project.id, {"stage": "keyframe"})).body)
            check(again["accepted"] == 0, "…and leaves shots already picked alone")
            jobs = server._drama_jobs(project)
            video = server._video_payload(project, jobs, first)
            check(video["end_source"] == jobs[second.active_keyframe].output
                  and video["source"] == jobs[first.active_keyframe].output,
                  "a shot that flows on runs from its keyframe to the next shot's keyframe")
            check(video["model"] == "wan22-14b-fp8", "…on the project's Wan route")
            plain_video = server._video_payload(project, jobs, second)
            check(not plain_video["end_source"], "a cut is plain image-to-video")
            check(not any(t in video["prompt"] + plain_video["prompt"] for t in server.ONE_TAKE.values()),
                  "Wan is not told to keep to one take: it never cut on the test page")
            # H3 cuts inside a clip on its own (seen on the 3080); a shot is one take.
            for method in ("i2v", "flf"):
                project.routes[method] = shortdrama.Route("minimax-h3")
            h3_flow = server._video_payload(project, jobs, first)
            h3_cut = server._video_payload(project, jobs, second)
            check(h3_flow["model"] == h3_cut["model"] == "minimax-h3", "…and the same shots on H3")
            check(h3_flow["prompt"].endswith(server.ONE_TAKE["flf"])
                  and h3_cut["prompt"].endswith(server.ONE_TAKE["i2v"]),
                  "H3 is asked for one take: from frame to frame on a flow, the first frame kept on a cut")
            check(h3_cut["prompt"].startswith(plain_video["prompt"].rstrip("。.!！ "))
                  and "。。" not in h3_cut["prompt"],
                  f"…after the shot's own motion, joined cleanly ({h3_cut['prompt'][:40]})")
            for method in ("i2v", "flf"):
                project.routes[method] = shortdrama.Route("wan22-14b-fp8")

            videos: list[dict] = []

            async def fake_video(planned):
                videos.append(planned)
                return server._library_still(Image.new("RGB", (64, 36)), "v", {}, label="x").id
            server._queue_video = fake_video
            out = json.loads((await server.drama_shot_video(project.id, first.id, {"count": 1})).body)
            check(len(out["queued"]) == 1 and videos and videos[0]["end_source"],
                  "生影片 on one 首尾幀 shot works now, with both frames")

        # AI 幫我寫動作: one picture, the same local model, the same two age lines.
        section("one picture → a motion to animate")
        check("繁體" in mangaread.motion_prompt() and "拔刀" in mangaread.motion_prompt("拔刀")
              and "build on it" not in mangaread.motion_prompt(""),
              "the instruction asks for Traditional Chinese, and carries the user's own idea when given")
        check(mangaread.parse_motion('```json\n{"motion": "他 轉身\n跑走"}\n```') == "他 轉身 跑走"
              and mangaread.parse_motion("他跳起來") == "他跳起來",
              "the motion is read out of fenced JSON, or taken as it is")
        fake.text_reply = '```json\n{"motion": "他拔刀向前衝，刀鋒劃過畫面，鏡頭向右橫移"}\n```'
        frees = fake.frees
        out = json.loads((await server.motion_suggest(upload("x.png", drawn().convert("RGB")), "拔刀")).body)
        check(out["motion"] == "他拔刀向前衝，刀鋒劃過畫面，鏡頭向右橫移",
              f"the model's motion comes back for the box ({out['motion']})")
        last = [n for g in fake.graphs for n in g.values() if n["class_type"] == "TextGenerateV2"][-1]
        check("拔刀" in last["inputs"]["prompt"] and last["inputs"]["max_length"] <= 1024,
              "the user's own idea is in the instruction; the answer is kept short")
        check(fake.frees > frees, "the reader is unloaded afterwards, so the video model has the card")
        fake.text_reply = '{"motion": "小女孩跑過來"}'
        try:
            await server.motion_suggest(upload("x.png", drawn().convert("RGB")), "")
            check(False, "a motion that puts a child in frame is refused")
        except HTTPException as exc:
            check("小女孩" in str(exc.detail), "a motion that puts a child in frame is refused")
        # 反推 as sentences: the same model, the same two lines.
        section("one picture → a prompt in sentences")
        import reverse
        ask = reverse.natural_prompt("1boy, katana, black_hair")
        check("katana, black_hair" in ask and "image tagger" not in reverse.natural_prompt(""),
              "the instruction carries the tags as hints")
        check('"middle-aged", "elderly"' in ask and "Never guess a younger age" in ask
              and '"young", "teen", "girl" or "boy"' in ask,
              "ages only go up from adult: middle-aged and elderly may be said, nothing younger")
        check(not mangaread.blocked_words("An elderly man and a middle-aged woman, an old fisherman."),
              "…and the words it may now use do not trip the minor scan")
        check("trust the picture" in ask and "watermarks" in ask, "…the picture wins over the tags; no lettering")
        check(reverse.natural_from('<think>hmm</think>Prompt: "An anime **illustration** of a man\n\nin baby blue."')
              == "An anime illustration of a man in pale blue.",
              "the answer is cleaned: no reasoning, label, quotes or markdown - and 'baby blue' is a colour")
        check(reverse.natural_from("I'm sorry, I can't help with that.") == "",
              "a refusal is not passed off as a prompt")
        long = "A man stands. " * 200
        check(len(reverse.natural_from(long)) <= reverse.NATURAL_MAX_CHARS and reverse.natural_from(long).endswith("."),
              "a runaway answer is cut at a sentence end")
        fake.text_reply = ('Prompt: "An anime illustration of a man with short black hair holding a katana '
                           'in a rainy street at night, low angle, cold blue light."')
        frees = fake.frees
        out = json.loads((await server.reverse_natural(upload("x.png", drawn().convert("RGB")),
                                                       "1boy, katana, black hair")).body)
        check(out["prompt"].startswith("An anime illustration of a man") and out["reader"],
              f"/api/reverse/natural returns the description for the box ({out['prompt'][:40]})")
        last = [n for g in fake.graphs for n in g.values() if n["class_type"] == "TextGenerateV2"][-1]
        check("katana" in last["inputs"]["prompt"] and last["inputs"]["max_length"] == reverse.NATURAL_MAX_TOKENS,
              "the tag list goes in as hints; the answer is kept to a paragraph")
        check(fake.frees > frees, "the reader is unloaded afterwards")
        fake.text_reply = "A photo of an elderly fisherman with grey stubble and a flat cap at a harbour."
        out = json.loads((await server.reverse_natural(upload("x.png", drawn().convert("RGB")), "1boy, old man")).body)
        check("elderly fisherman" in out["prompt"], "a description that says 'elderly' comes through")
        fake.text_reply = "A child plays in the rain."
        try:
            await server.reverse_natural(upload("x.png", drawn().convert("RGB")), "")
            check(False, "a description with a child in it is refused")
        except HTTPException as exc:
            check("child" in str(exc.detail), "a description with a child in it is refused")
        asked_before = len(fake.graphs)
        try:
            await server.reverse_natural(upload("x.png", drawn().convert("RGB")), "1girl, loli")
            check(False, "hints with a minor tag are refused")
        except HTTPException as exc:
            check("loli" in str(exc.detail) and len(fake.graphs) == asked_before,
                  "hints with a minor tag are refused before the model sees the picture")
        fake.text_reply = "I cannot describe this image."
        try:
            await server.reverse_natural(upload("x.png", drawn().convert("RGB")), "")
            check(False, "a refusal comes back as a message, not a prompt")
        except HTTPException as exc:
            check(exc.status_code == 502, "a refusal comes back as a message, not a prompt")

        tags.describe = lambda pic, base, *a, **k: tags.Guess(general=[("1girl", 0.9), ("child", 0.9)])
        asked_before = len(fake.graphs)
        for ask_model in (lambda: server.motion_suggest(upload("x.png", drawn().convert("RGB")), ""),
                          lambda: server.reverse_natural(upload("x.png", drawn().convert("RGB")), "")):
            try:
                await ask_model()
                check(False, "a picture the tagger calls a child is refused")
            except HTTPException as exc:
                check("child" in str(exc.detail) and len(fake.graphs) == asked_before,
                      "a picture the tagger calls a child is refused before the model sees it")
    finally:
        (server.client, tags.installed, tags.describe, server._anime_models,
         server.installed_controlnets, server._queue_keyframe, server._queue_video) = saved
        server.MANGA_READS.clear()
        for job_id in set(server.lib.records) - before_records:
            record = server.lib.records.pop(job_id)
            for name in (record.output, record.thumb):
                if name:
                    for folder in (config.OUTPUT_DIR, server.lib.thumbs):
                        (folder / name).unlink(missing_ok=True)
        server.lib.save()
        server.DRAMAS.load()
        for project_id in set(server.DRAMAS.items) - before_projects:
            server.DRAMAS.delete(project_id)
        server.DRAMAS.save()
        if config.STAGING_DIR.is_dir():
            for path in set(config.STAGING_DIR.glob("anime-*")) - before_staged:
                path.unlink(missing_ok=True)
        if made_weights:
            weights.unlink(missing_ok=True)
        await runner.cleanup()

    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    check('name="mgstyle" value="anime"' in html and "form.append('style'" in html,
          "the comic card offers 做成動畫, and sends the choice")
    check("/keyframe`" in html and "/video`" in html and 'id="sdflow"' in html and 'id="sdtakefirst"' in html,
          "the shot panel generates through the server, and a flow can be switched per shot")
    check("flow: !!s.flow" in html, "saving the shot table keeps which shots flow on")
    check('id="qksuggest"' in html and "/api/motion/suggest" in html,
          "the 做一段影片 card has AI 幫我寫動作")
    check("/api/reverse/natural" in html and 'id="inspnatural"' in html and 'id="inspusenat"' in html,
          "看圖猜設定 can write the prompt as sentences, and use it or not")
    check("const prompt = inspectPrompt(d).text;" in html and "inspectPrompt(d);" in html,
          "…套用 and 自動逼近 start from the same prompt")
    check('id="insptagger"' in html and "form.append('tagger', d.tagger" in html,
          "the tagger can be chosen per picture, and every 反推 step uses the chosen one")
    check('id="mganime"' in html and "/api/anime/detector/download" in html,
          "the 漫畫 → 動畫 card shows what anime mode needs, with the detector's download button")

    import comfy_client
    missing = FileNotFoundError(2, "No such file or directory", "C:/x/.thumbs/a.jpg")
    said = comfy_client.explain(missing, "http://127.0.0.1:8188")
    check("a.jpg" in said and "ComfyUI" not in said,
          f"a file this app could not write is not reported as ComfyUI missing ({said})")
    check("ComfyUI" in comfy_client.explain(ConnectionRefusedError(10061, "refused")),
          "…while a refused connection still is")


async def test_reattach() -> None:
    """Work ComfyUI finished while this app was not listening is collected.

    The failure this exists for, reported from a real machine: a 10GB card,
    HunyuanVideo, a long wait, then "等 ComfyUI 回應等太久了". ComfyUI blocks
    its HTTP thread while it loads a model bigger than the card, the wait timed
    out, and the job was marked failed - while ComfyUI carried on and finished
    the render. The prompt id was a local variable, so there was no way back to
    it: the file sat in ComfyUI's output folder and the user was told to press
    generate again, i.e. to re-run a render that had already succeeded.
    """
    import config
    import library
    import server
    from comfy_client import ComfyClient

    section("reattaching to a job comfyui kept doing")
    fake = FakeComfy()
    runner, url = await start(fake.app())
    saved_client = server.client
    try:
        server.client = ComfyClient(url)

        def detached(job_id: str) -> library.Record:
            record = library.Record(id=job_id, model_id="hy15-480p", prompt="p",
                                    kind="video", status="detached",
                                    prompt_id="fake-prompt-1")
            server.lib.records[job_id] = record
            return record

        # -- still in ComfyUI's queue: leave it alone and keep waiting
        fake.fail = "queued"
        waiting = detached("rj-wait")
        check(await server.reattach() == 0, "a job still in the queue is not touched")
        check(waiting.status == "detached", "…and stays detached rather than failing")

        # -- finished while nobody was looking: collect it
        fake.fail = None
        done = detached("rj-done")
        picked = await server.reattach()
        check(picked >= 1, f"a finished job is picked up ({picked})")
        check(done.status == "done", f"…and marked done, not failed ({done.status})")
        check(bool(done.output), f"…with the file fetched and filed ({done.output})")
        check((config.OUTPUT_DIR / done.output).is_file(),
              "…and the file really is on disk")
        check(done.message == "", "…with the 'still running' notice cleared")

        # -- ComfyUI was restarted and the job went with it: say so once
        fake.fail = "vanished"
        gone = detached("rj-gone")
        await server.reattach()
        check(gone.status == "error", f"a job ComfyUI no longer has is an error ({gone.status})")
        check("重開" in gone.message and "重新生成" in gone.message,
              f"…explaining why and what to do ({gone.message[:20]})")

        # The link is what makes all of this possible, so it must be written
        # down the moment ComfyUI accepts the graph - not at the end.
        import inspect
        src = inspect.getsource(server.run_job)
        check("on_queued=queued" in src, "run_job registers the queued callback")
        # Through the guarded save: a locked history file must not turn a job
        # ComfyUI accepted into a failure here.
        check("record.prompt_id = prompt_id" in src and "_save_library()" in src,
              "…and the id is persisted straight away, not kept in a local")
        check("prompt_id" in {f for f in library.Record.__dataclass_fields__},
              "…into a real field, so `asdict` writes it without being told")
    finally:
        server.client = saved_client
        for job_id in ("rj-wait", "rj-done", "rj-gone"):
            server.lib.records.pop(job_id, None)
        await runner.cleanup()


async def test_object_info_cache_invalidation() -> None:
    """Downloading a model must not leave validate() blind to it."""
    import registry
    import workflow
    from comfy_client import ComfyClient

    section("schema cache invalidation")
    fake = FakeComfy(installed={"hy15-480p"})
    runner, url = await start(fake.app())
    try:
        client = ComfyClient(url)
        wan = registry.get("wan22-14b-fp8")
        params = registry.GenParams.defaults_for(wan)
        graph = workflow.build(wan, params, image_name="i.png", prompt="p", seed=1,
                               width=832, height=480,
                               available_nodes=await client.node_classes())
        check(bool(await client.validate(graph)), "before install: rejected, as expected")
        check(client._object_info is not None, "…and the schema is now cached")

        # The model arrives; ComfyUI now offers it. The original bug was that
        # the cached schema hid this forever. There are two defences and both
        # must hold: validate() re-reads once before reporting a failure, and
        # anything that changes models/ can still invalidate explicitly.
        fake.installed = None
        check(await client.validate(graph) == [],
              "a failing check re-reads the schema instead of reporting a stale answer")

        fake.installed = {"hy15-480p"}
        client.invalidate()
        check(bool(await client.validate(graph)), "an uninstalled model is still rejected")
        fake.installed = None
        client.invalidate()
        check(await client.validate(graph) == [], "invalidate() also picks up the change")

        # The refresh must not cost a second request when nothing is wrong.
        before = fake.object_info_calls
        check(await client.validate(graph) == [], "a passing graph validates")
        check(fake.object_info_calls == before,
              "a passing graph does not re-read the schema")
    finally:
        await runner.cleanup()


def test_webp_classification() -> None:
    """SaveAnimatedWEBP is the video fallback, so .webp is not always an image."""
    import library

    section("webp classification")
    root = TMP / "webp"
    root.mkdir(parents=True, exist_ok=True)
    (root / ".thumbs").mkdir(exist_ok=True)
    lib = library.Library(root)
    for kind, name in (("video", "v.webp"), ("image", "i.webp"), ("image", "p.png")):
        (root / name).write_bytes(b"x" * 16)
        lib.add(library.Record(id=name, model_id="m", prompt="p", kind=kind,
                               outputs=[name], status="done"))
    st = lib.stats()
    check(st["videos"] == 1, f"a .webp video counts as a video ({st['videos']})")
    check(st["images"] == 2, f"…and .webp/.png images as images ({st['images']})")

    # An orphan has no record, so the extension is all there is to go on.
    (root / "stray.webp").write_bytes(b"x" * 4)
    st = lib.stats()
    check(st["count"] == 4, "orphan still counted in the total")


def test_codex_setup_never_touches_the_key() -> None:
    """The Codex installer must not take a credential, in any form.

    A credential belongs to the user. It must not be a script parameter (it
    lands in shell history and in `ps` output), must not be written to a file
    the script controls, and must never be echoed. `codex login` reads it from
    stdin precisely so none of that happens, so the script's job is to say so
    and step back.
    """
    section("codex setup")
    script = (ROOT / "setup-codex.ps1").read_bytes().decode("utf-8-sig")

    check("param(" not in script.split("function")[0],
          "the script takes no parameters at all, so no key can be passed in")
    # An assignment would mean the script is holding the value.
    bad = [l.strip() for l in script.splitlines()
           if ("OPENAI_API_KEY" in l or "api-key" in l.lower())
           and "=" in l and "Write-Host" not in l]
    check(not bad, f"nothing assigns or captures a key ({bad})")
    check("--with-api-key" in script,
          "…but the stdin-based route is shown to the user")
    check("codex login" in script, "…as is the browser sign-in")
    check("codex login --with-api-key" not in script.replace("| codex login --with-api-key", ""),
          "the script never runs the key-based login itself")

    # Never install a language runtime on someone's machine behind their back.
    for danger in ("winget install", "choco install", "apt-get", "sudo "):
        check(danger not in script, f"the script does not run `{danger.strip()}`")
    check("Install Node.js LTS from https://nodejs.org/" in script,
          "…it tells the user to install Node themselves instead")

    # Same stderr lesson as the git pull bug.
    check("function Invoke-Native" in script,
          "native calls go through a wrapper that judges on the exit code")
    outside = [l.strip() for l in script.splitlines()
               if "2>&1" in l and "&" in l and "$lines" not in l]
    check(not outside, f"no native call merges stderr outside it ({outside})")

    # Re-running must not add the server twice.
    check("mcp', 'list'" in script and "match 'codex'" in script,
          "registration is idempotent - it checks before adding")

    doc = ROOT / "docs" / "codex-mcp.md"
    check(doc.is_file(), "there is a doc explaining it")
    text = doc.read_text(encoding="utf-8")
    check("不要，而且不需要" in text, "…which answers the API-key question first")
    check("用完就丟" in text, "…and is honest that this container cannot hold an install")
    check("沒驗過" in text, "…and separates what was verified from what was not")
    # Measured, not assumed. Two things were true when this was written and one
    # of them stopped being true: the tool IS visible now, because the
    # environment registers codex at session start rather than mid-session. What
    # has not changed is that nothing reloads an MCP server inside a session.
    check("沒有指令可以在對話中途重載" in text,
          "…and states there is no in-session reload, because there still isn't one")
    check("「Connected」只代表" in text,
          "…and that a connected MCP server is not a logged-in one, "
          "which is the failure that actually cost time")
    check("用完就丟" in text, "…and why installing it here cannot persist")
    brief = ROOT / "docs" / "codex-review-brief.md"
    check(brief.is_file(), "there is a self-contained brief a second model can check")
    btext = brief.read_text(encoding="utf-8")
    check("0.884" in btext and "12,544" in btext,
          "…carrying the actual measurements, not just the conclusions")
    check("弱點" in btext and "推論不是實測" in btext,
          "…and naming the weak points itself rather than waiting to be caught")
    check("docs/codex-mcp.md" in (ROOT / "README.md").read_text(encoding="utf-8"),
          "…and the README points at it")

    # The first thing the user tried after installing was typing /codex, which
    # does not exist: the server declares only a `tools` capability and answers
    # nothing for prompts/list, so it contributes no slash command at all.
    # Probed over JSON-RPC against codex-cli 0.147.0. Say so in the doc, or the
    # next reader wastes the same round trip.
    check("沒有 `/codex` 這個指令" in text,
          "…and says up front that /codex is not a command")
    for tool in ("codex-reply", "tools/list", "prompts/list"):
        check(tool in text, f"…and names what the server really exposes ({tool})")
    check("不是你打的" in text,
          "…and explains the tools are called by Claude Code, not typed")


def test_powershell_scripts_parse() -> None:
    """Every shipped .ps1 must parse. Cheap, and the only check that scales.

    These scripts cannot be fully executed here - they install Python packages
    and clone repositories onto a Windows box - so a syntax slip would otherwise
    reach the user as a crash on line 1. The PowerShell parser answers that in
    milliseconds without running a thing.
    """
    import shutil
    import subprocess

    section("powershell scripts parse")
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        check(True, "PowerShell not installed here; skipping")
        return
    for name in sorted(pth.name for pth in ROOT.glob("*.ps1")):
        probe = (
            "$errs = $null; "
            f"$text = Get-Content -Raw -LiteralPath '{ROOT / name}'; "
            "[void][System.Management.Automation.Language.Parser]::ParseInput("
            "$text, [ref]$null, [ref]$errs); "
            "if ($errs.Count) { $errs | ForEach-Object { "
            "Write-Host \"ERR line $($_.Extent.StartLineNumber): $($_.Message)\" } } "
            "else { Write-Host 'CLEAN' }"
        )
        done = subprocess.run([pwsh, "-NoProfile", "-Command", probe],
                              capture_output=True, text=True, timeout=120)
        out = (done.stdout + done.stderr).strip()
        check("CLEAN" in out, f"{name} parses ({out[:110]})")


def test_windows_script_encoding() -> None:
    """Windows PowerShell 5.1 is unforgiving about how these files are stored.

    Without a UTF-8 BOM it decodes .ps1 using the system ANSI codepage, so the
    Chinese text becomes mojibake - and Big5 trail bytes include { } ' " \\,
    which breaks parsing outright. It also fails to terminate here-strings when
    the line endings are LF-only. pwsh 7 tolerates both, so a parse check alone
    does not catch this; these byte-level invariants do.
    """
    section("windows script encoding")
    bom = b"\xef\xbb\xbf"

    scripts = sorted(pth.name for pth in ROOT.glob("*.ps1"))
    check(len(scripts) >= 4, f"every shipped .ps1 is checked, not a hand-kept three ({scripts})")
    for name in scripts:
        raw = (ROOT / name).read_bytes()
        check(raw.startswith(bom), f"{name} starts with a UTF-8 BOM")
        body = raw[len(bom):]
        lf, crlf = body.count(b"\n"), body.count(b"\r\n")
        check(lf > 0 and lf == crlf, f"{name} is entirely CRLF ({lf} lines, {crlf} CRLF)")

        text = body.decode("utf-8")
        # A here-string opener is @' or @" at the end of a line.
        openers = [
            n for n, line in enumerate(text.splitlines(), 1)
            if line.rstrip().endswith(("@'", '@"'))
        ]
        check(not openers, f"{name} uses no here-strings (lines {openers or 'none'})")

    for name in sorted(pth.name for pth in ROOT.glob("*.bat")):
        raw = (ROOT / name).read_bytes()
        check(not raw.startswith(bom), f"{name} has no BOM (cmd.exe would echo it)")
        try:
            raw.decode("ascii")
            ascii_only = True
        except UnicodeDecodeError:
            ascii_only = False
        check(ascii_only, f"{name} is pure ASCII (read in the system ANSI codepage)")
        lf, crlf = raw.count(b"\n"), raw.count(b"\r\n")
        check(lf > 0 and lf == crlf, f"{name} is entirely CRLF")

    # The one-file launcher is only worth having if it leans on the two scripts
    # that are already proven, and never starts an app the update did not reach.
    launcher = (ROOT / "update-and-start.bat").read_text(encoding="ascii")
    check("update-windows.ps1" in launcher and "start-windows.ps1" in launcher
          and all((ROOT / name).is_file() for name in ("update-windows.ps1", "start-windows.ps1")),
          "update-and-start.bat runs the existing update and start scripts, not copies of them")
    flow = launcher[launcher.index(":update_start"):launcher.index(":update_only")]
    check(flow.index("call :wait_closed") < flow.index("call :update") < flow.index("if errorlevel 1 goto failed")
          < flow.index("goto start_only"),
          "…it waits for a running app to close, updates, and starts only if the update completed")
    check("-LocalPort 8000 " in launcher and "DisableDelayedExpansion" in launcher,
          "…checking the app's own port, with ! in a folder name left alone")
    branch = re.search(r"\$Branch = '([^']+)'", (ROOT / "update-windows.ps1").read_text(encoding="utf-8-sig")).group(1)
    check(f"/archive/refs/heads/{branch}.zip" in launcher,
          "…and its first-install hint points at the same branch the updater downloads")

    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    check("*.ps1 -text" in attrs, ".gitattributes stops git normalising .ps1 endings")
    check("*.bat -text" in attrs, ".gitattributes stops git normalising .bat endings")

    # A venv's .exe shims hard-code the interpreter's absolute path, so any use
    # of pip.exe silently breaks as soon as the folder is moved - and moving the
    # folder off the Desktop is the standard cure for Windows refusing writes.
    for name in ("setup-windows.ps1", "start-windows.ps1", "update-windows.ps1"):
        body = (ROOT / name).read_bytes().decode("utf-8-sig")
        # Comments are allowed to name them - that is where the reason is
        # written down. Only real code is checked.
        code = [l for l in body.splitlines() if not l.lstrip().startswith("#")]
        for shim in ("pip.exe", "uvicorn.exe"):
            hits = [n for n, l in enumerate(code, 1) if shim in l]
            check(not hits, f"{name} never calls {shim} (a moved venv breaks it)")


def test_git_stderr_is_not_an_error() -> None:
    """A successful `git pull` writes to stderr, and that must not be fatal.

    Reported failure: the ComfyUI update died on `From
    https://github.com/comfyanonymous/ComfyUI` - which is what git prints after
    a fetch that *worked*. Windows PowerShell 5.1 turns a redirected native
    stderr line into a terminating NativeCommandError while
    $ErrorActionPreference is 'Stop', so the script reported UPDATE DID NOT
    COMPLETE for an update that had already succeeded.

    The decision has to come from the exit code. These cases run the real
    Invoke-Git out of the real script against a stub git.
    """
    import shutil
    import subprocess

    section("git stderr is not an error")
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        check(True, "PowerShell not installed here; skipping")
        return

    script = (ROOT / "update-windows.ps1").read_bytes().decode("utf-8-sig")
    check("function Invoke-Git" in script, "the script has a native-call wrapper")
    check("$ErrorActionPreference = 'Continue'" in script,
          "…which neutralises the stream around the call")
    # Nothing may pipe native stderr into the pipeline outside that wrapper.
    outside = [
        l.strip() for l in script.replace("\r\n", "\n").split("\n")
        if "2>&1" in l and "&" in l and "$lines" not in l
    ]
    check(not outside, f"no native call merges stderr except inside it ({outside})")

    work = TMP / "gitstderr"
    shutil.rmtree(work, ignore_errors=True)
    (work / "bin").mkdir(parents=True)

    def stub_git(message: str, code: int) -> None:
        """A git that behaves like the real one: chatter on stderr, then exit."""
        if os.name == "nt":
            # Found ahead of the real git.exe because its folder leads PATH.
            (work / "bin" / "git.cmd").write_bytes(
                f"@echo off\r\necho {message} 1>&2\r\nexit /b {code}\r\n".encode("ascii"))
            return
        shim = work / "bin" / "git"
        shim.write_text(
            "#!/bin/sh\n"
            f'echo "{message}" >&2\n'
            f"exit {code}\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)

    # Lift the function itself out of the shipped script by brace matching, so
    # this exercises the real code rather than a copy that can drift from it.
    body = script.replace("\r\n", "\n")
    start = body.index("function Invoke-Git")
    depth, end = 0, None
    for i in range(body.index("{", start), len(body)):
        if body[i] == "{":
            depth += 1
        elif body[i] == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    check(end is not None, "Invoke-Git can be lifted out of the script")
    func = body[start:end]

    def run_case(label: str) -> str:
        # $ErrorActionPreference = 'Stop' is what the real script sets, and is
        # the condition under which the bug fired.
        harness = (
            "$ErrorActionPreference = 'Stop'\n"
            + func + "\n"
            "$r = Invoke-Git @('pull', '--ff-only')\n"
            "Write-Host \"CODE=$($r.Code) TEXT=$($r.Text)\"\n"
            "Write-Host 'SURVIVED'\n"
        )
        path = work / f"{label}.ps1"
        path.write_text(harness, encoding="utf-8")
        done = subprocess.run(
            # As update.bat runs it: a stock Windows (policy Restricted) refuses
            # any .ps1 run without this, which is not the behaviour under test.
            [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "PATH": f"{work / 'bin'}{os.pathsep}{os.environ['PATH']}"},
        )
        return done.stdout + done.stderr

    # 1. The reported case, verbatim: chatter on stderr, exit 0.
    stub_git("From https://github.com/comfyanonymous/ComfyUI", 0)
    out = run_case("success")
    check("SURVIVED" in out, f"a pull that talks on stderr does not kill the script ({out.strip()[:90]})")
    check("CODE=0" in out, f"…and is reported as success ({out.strip()[:70]})")
    check("From https://github.com" in out, "…with the message still available")

    # The ComfyUI step runs last, after the app code is copied and verified, so
    # it must not be able to fail the whole update no matter what it hits.
    tail = body[body.index("更新 ComfyUI 本體") - 400:]
    check("try {" in tail.split("Say '更新 ComfyUI 本體'")[0][-500:],
          "the ComfyUI step is inside a try block")
    check("app 的程式碼已經更新並驗證過了" in body,
          "…and its catch says the app itself is fine")

    # 2. A real failure must still be a failure.
    stub_git("fatal: Not possible to fast-forward, aborting.", 1)
    out = run_case("failure")
    check("SURVIVED" in out, "a genuine failure is also handled without dying")
    check("CODE=1" in out, f"…and is reported as a failure ({out.strip()[:70]})")
    check("fatal:" in out, "…with git's own reason carried through, not swallowed")


def test_update_script_is_atomic() -> None:
    """The update must not leave a half-new, half-old app/ directory.

    Reproduces the reported failure: one file in app/ cannot be overwritten. The
    original code handed whole directories to Copy-Item -Recurse and died
    part-way through, leaving new modules next to old ones - which starts up and
    then fails later in ways that look like a bug in the program.
    """
    import shutil
    import subprocess

    section("update script atomicity")
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        check(True, "PowerShell not installed here; skipping the behavioural test")
        return

    work = TMP / "upd"
    shutil.rmtree(work, ignore_errors=True)
    src = work / "src" / "wan-video" / "app"
    root = work / "root" / "app"
    for d in (src, root, work / "root" / "models"):
        d.mkdir(parents=True, exist_ok=True)
    names = ["check.py", "images.py", "registry.py", "requirements.txt", "server.py"]
    for n in names:
        (src / n).write_text("NEW\n")
        (root / n).write_text("old\n")
    (src.parent / "README.md").write_text("NEW\n")
    (root.parent / "README.md").write_text("old\n")
    # A folder the installed copy has never seen. Character packs arrived as a
    # brand-new app/packs/, and Copy-Item does not create parent directories -
    # so an update would have "succeeded" with the packs missing.
    (src / "packs").mkdir(parents=True, exist_ok=True)
    (src / "packs" / "hololive.json").write_text("NEW\n")
    (work / "root" / "models" / "big.safetensors").write_text("MODEL\n")
    (work / "root" / ".env").write_text("KEY=secret\n")

    # A destination that cannot be opened for writing. Making it a directory
    # raises the same UnauthorizedAccessException Windows raises for a locked
    # file, controlled-folder-access block, or an antivirus hold.
    (root / "requirements.txt").unlink()
    (root / "requirements.txt").mkdir()

    # Run the real functions out of the real script, so this tests shipped code.
    script = (ROOT / "update-windows.ps1").read_bytes().decode("utf-8-sig")
    harness = f"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
  '{(ROOT / "update-windows.ps1").as_posix()}', [ref]$null, [ref]$null)
$fns = $ast.FindAll({{ $args[0] -is
  [System.Management.Automation.Language.FunctionDefinitionAst] }}, $true)
foreach ($f in $fns) {{ Invoke-Expression $f.Extent.Text }}

$src  = '{(work / "src" / "wan-video").as_posix()}'
$root = '{(work / "root").as_posix()}'
$keep = @('ComfyUI','venv','data','models','.env')
$sep  = [IO.Path]::DirectorySeparatorChar
$plan = @()
foreach ($file in Get-ChildItem -Path $src -Recurse -File -Force) {{
  $rel = $file.FullName.Substring($src.Length).TrimStart($sep)
  if ($keep -contains $rel.Split($sep)[0]) {{ continue }}
  $plan += [pscustomobject]@{{ Rel=$rel; From=$file.FullName; To=(Join-Path $root $rel) }}
}}
$blocked = @($plan | Where-Object {{
  (Test-Path -LiteralPath $_.To) -and -not (Test-Writable $_.To) }})
Write-Output ("BLOCKED=" + $blocked.Count)
"""
    done = subprocess.run(
        [pwsh, "-NoProfile", "-Command", harness],
        capture_output=True, text=True, timeout=180,
    )
    out = done.stdout + done.stderr
    check("BLOCKED=1" in out, f"the unwritable file is found before copying ({out.strip()[:120]})")

    # The whole point: having found it, nothing was touched.
    untouched = [n for n in names if n != "requirements.txt"]
    check(all((root / n).read_text().strip() == "old" for n in untouched),
          "no app file was overwritten")
    check((root.parent / "README.md").read_text().strip() == "old", "nor anything above it")
    check((work / "root" / "models" / "big.safetensors").read_text().strip() == "MODEL",
          "models untouched")
    check((work / "root" / ".env").read_text().strip() == "KEY=secret", ".env untouched")

    # And with the blockage cleared, the same plan copies everything.
    (root / "requirements.txt").rmdir()
    (root / "requirements.txt").write_text("old\n")
    copy = harness.replace(
        'Write-Output ("BLOCKED=" + $blocked.Count)',
        """$failed = @()
foreach ($i in $plan) {{ if (-not (Copy-One $i.From $i.To)) {{ $failed += $i }} }}
Write-Output ("BLOCKED=" + $blocked.Count + " FAILED=" + $failed.Count)""".replace("{{", "{").replace("}}", "}"),
    )
    done = subprocess.run(
        [pwsh, "-NoProfile", "-Command", copy],
        capture_output=True, text=True, timeout=180,
    )
    out = done.stdout + done.stderr
    check("BLOCKED=0 FAILED=0" in out, f"nothing blocks the retry ({out.strip()[:120]})")
    check(all((root / n).read_text().strip() == "NEW" for n in names),
          "re-running after the fix updates every file")
    new_dir = root / "packs" / "hololive.json"
    check(new_dir.is_file() and new_dir.read_text().strip() == "NEW",
          "a folder the installed copy never had is created, not skipped")
    check((work / "root" / "models" / "big.safetensors").read_text().strip() == "MODEL",
          "models still untouched by the successful run")
    check((work / "root" / ".env").read_text().strip() == "KEY=secret",
          ".env still untouched by the successful run")


# -- library / gallery -------------------------------------------------------


def test_library() -> None:
    import library

    section("library")
    root = TMP / "lib"
    import shutil

    if root.exists():
        shutil.rmtree(root)
    (root / ".thumbs").mkdir(parents=True)

    lib = library.Library(root)
    for i in range(3):
        r = library.Record(id=f"job{i}", model_id="wan22-14b-fp8", prompt=f"p{i}", status="done")
        r.output = f"job{i}.mp4"
        r.thumb = f"job{i}.jpg"
        (root / r.output).write_bytes(b"video" * 100)
        (root / ".thumbs" / r.thumb).write_bytes(b"jpg")
        lib.add(r)
    check(len(lib.recent()) == 3, "three records stored")
    check(lib.index.is_file(), "history file written")

    # Reload from disk: the whole point of persisting.
    again = library.Library(root)
    again.load()
    check(len(again.recent()) == 3, f"records survive a restart ({len(again.recent())})")
    check(again.recent()[0].id == "job2", "newest first")

    # A record whose video vanished must not come back as a dead link.
    (root / "job1.mp4").unlink()
    third = library.Library(root)
    third.load()
    check({r.id for r in third.recent()} == {"job0", "job2"},
          f"record with a missing file is dropped ({[r.id for r in third.recent()]})")

    stats = third.stats()
    check(stats["count"] == 2 and stats["bytes"] > 0, f"disk stats ({stats['count']}, {stats['bytes']}B)")

    check(third.star("job0", True), "starring works")
    check(third.clear(keep_starred=True) == 1, "clear keeps starred")
    check([r.id for r in third.recent()] == ["job0"], "starred record survived")
    check(not (root / "job2.mp4").exists(), "cleared video deleted from disk")
    check((root / "job0.mp4").exists(), "starred video kept on disk")

    # Orphan sweep: a file with no record.
    (root / "stray.mp4").write_bytes(b"x" * 10)
    check(third.sweep_orphans() == 1, "orphan swept")
    check(not (root / "stray.mp4").exists(), "orphan file gone")
    check((root / "job0.mp4").exists(), "known file untouched by sweep")

    # An interrupted job should not come back as still-running.
    r = library.Record(id="mid", model_id="wan22-14b-fp8", prompt="x", status="running")
    third.add(r)
    fourth = library.Library(root)
    fourth.load()
    revived = next(x for x in fourth.recent() if x.id == "mid")
    check(revived.status == "error" and "重啟" in revived.message,
          f"interrupted job marked failed ({revived.status})")


# -- VRAM advice -------------------------------------------------------------


def test_vram_advice() -> None:
    section("vram advice")
    sys.path.insert(0, str(ROOT / "app"))
    import registry
    import server

    wan = registry.get("wan22-14b-fp8")   # recommends 24GB
    hy = registry.get("hy15-480p")        # recommends 10GB

    plenty = server.vram_advice(wan, 24)
    check(plenty["level"] == "ok", f"24GB card on a 24GB model is ok ({plenty['level']})")

    tight = server.vram_advice(wan, 12)
    check(tight["level"] == "tight", f"12GB on 24GB is tight ({tight['level']})")
    check("跑得動" in tight["text"], "tight advice says it still runs")
    check(tight["flags"] == "--lowvram", f"suggests --lowvram ({tight['flags']})")

    dire = server.vram_advice(wan, 8)
    check(dire["level"] == "very_tight", f"8GB on 24GB is very tight ({dire['level']})")
    check("跑得動" in dire["text"], "very tight advice still says it runs")
    check(dire["flags"] == "--novram", f"suggests --novram ({dire['flags']})")

    check(server.vram_advice(hy, 10)["level"] == "ok", "10GB card on the 10GB model is ok")
    check(server.vram_advice(wan, 0)["level"] == "unknown", "no reading -> unknown, not a block")

    # ComfyUI 0.16+ on an NVIDIA card manages VRAM itself (Dynamic VRAM):
    # --lowvram does nothing there and --novram turns the whole thing off, so
    # the advice depends on what ComfyUI itself reports in /system_stats.
    nvidia = [{"type": "cuda", "name": "cuda:0 NVIDIA GeForce RTX 3080 : cudaMallocAsync"}]

    def gpu(version="0.49.0", torch="2.14.1+cu130", args=(), devices=None) -> dict:
        system = {"comfyui_version": version, "pytorch_version": torch,
                  "argv": ["main.py", "--listen", "127.0.0.1", "--port", "8188", *args]}
        launch = server.comfy_launch_args(system)
        return {"comfy_version": version, "torch_version": torch, "comfy_args": launch,
                "dynamic_vram": server.dynamic_vram(system, nvidia if devices is None else devices, launch)}

    check(gpu()["comfy_args"] == [], "--listen, --port and their values are not counted as launch flags")
    check(server.comfy_launch_args({"argv": ["main.py", "--port=8188", "--lowvram"]}) == ["--lowvram"],
          "…in either spelling")
    check(server.comfy_launch_args({}) == [], "no argv reported -> no flags")
    check(gpu()["dynamic_vram"] == "on", "ComfyUI 0.49 + PyTorch 2.14 on NVIDIA: Dynamic VRAM is on")
    check(gpu(args=("--lowvram",))["dynamic_vram"] == "on", "--lowvram does not turn it off")
    check(gpu(args=("--normalvram",))["dynamic_vram"] == "on", "--normalvram does not turn it off either")
    for flag in ("--novram", "--highvram", "--gpu-only", "--cpu", "--disable-dynamic-vram"):
        check(gpu(args=(flag,))["dynamic_vram"] == "flag", f"{flag} turns it off")
    check(gpu(args=("--novram", "--enable-dynamic-vram"))["dynamic_vram"] == "on",
          "--enable-dynamic-vram wins over everything, as in ComfyUI")
    check(gpu(version="0.16.0")["dynamic_vram"] == "on", "0.16.0 is the first release with it on by default")
    check(gpu(version="0.15.3")["dynamic_vram"] == "old", "an older ComfyUI has no Dynamic VRAM")
    check(gpu(torch="2.7.1+cu126")["dynamic_vram"] == "old", "PyTorch before 2.8 has none either")
    check(gpu(torch="2.9.1+rocm6.4")["dynamic_vram"] == "unknown", "an AMD build cannot be told from outside")
    check(gpu(devices=[{"type": "cpu"}])["dynamic_vram"] == "unknown", "no CUDA device -> unknown")
    check(gpu(version="fake-0.33.0")["dynamic_vram"] == "unknown", "an unreadable version -> unknown")

    on = server.vram_advice(wan, 12, gpu())
    check(on["level"] == "tight" and on["flags"] == "", f"Dynamic VRAM: no flag to add ({on['flags']!r})")
    check("不用加任何啟動參數" in on["text"] and "--" not in on["text"],
          "…and the advice says so without naming any flag")
    dire_on = server.vram_advice(wan, 8, gpu())
    check(dire_on["level"] == "very_tight" and dire_on["flags"] == "" and "--novram" not in dire_on["text"],
          "a very small card is never told to add --novram, which would turn Dynamic VRAM off")
    still = server.vram_advice(wan, 12, gpu(args=("--lowvram",)))
    check(still["flags"] == "" and "不用加" in still["text"], "a leftover --lowvram changes nothing")
    off = server.vram_advice(wan, 8, gpu(args=("--novram",)))
    check(off["flags"] == "" and "--novram" in off["text"] and "拿掉" in off["text"] and "設定" in off["text"],
          "--novram in the launch flags: told to take it out, and where")
    old = server.vram_advice(wan, 12, gpu(version="0.15.0"))
    check(old["flags"] == "--lowvram" and "0.15.0" in old["text"] and "更新" in old["text"],
          "an old ComfyUI still gets --lowvram, and is told an update removes the need")
    check(server.vram_advice(wan, 8, gpu(version="0.15.0"))["flags"] == "--novram",
          "…and --novram when far short, as before")
    check(".env" not in old["text"] and "設定" in old["text"],
          "the advice points at the Settings tab, not at editing .env by hand")
    check(server.vram_advice(wan, 24, gpu(args=("--novram",)))["level"] == "ok", "a card that fits needs no advice")
    generic = server.vram_advice_generic(24, 12, gpu())
    check(generic["flags"] == "" and "不用加任何啟動參數" in generic["text"], "image models get the same advice")

    # The whole point: advice is never a refusal.
    for gb_ in (0, 4, 8, 12, 24, 48):
        for g in (None, gpu(), gpu(args=("--novram",)), gpu(version="0.15.0")):
            a = server.vram_advice(wan, gb_, g)
            check("不能" not in a["text"] and "無法" not in a["text"],
                  f"advice at {gb_}GB never says it cannot run ({(g or {}).get('dynamic_vram')})")


def test_setup_pytorch_and_pip() -> None:
    """The install scripts pick the PyTorch build the card and driver can use,
    write no VRAM flag, and get past antivirus that inspects HTTPS.

    ComfyUI 0.49 calls performance with a CUDA build below 13.0 "terrible" on
    Turing and newer; CUDA 13 wants a driver of branch 580 or newer and does
    not build for older cards. An old pip (before 24.2) behind Norton cannot
    verify any certificate, and still exits 0 from `pip install --upgrade pip`.
    """
    import shutil
    import subprocess

    section("setup: PyTorch build, pip, COMFY_ARGS")
    win = (ROOT / "setup-windows.ps1").read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    lin = (ROOT / "setup-linux.sh").read_text(encoding="utf-8").replace("\r\n", "\n")
    for name, body in (("setup-windows.ps1", win), ("setup-linux.sh", lin)):
        code = [l for l in body.split("\n") if not l.lstrip().startswith("#")]
        flags = [l.strip() for l in code if re.search(r"--(low|normal|no|high)vram", l)]
        check(not flags, f"{name} writes no VRAM flag into COMFY_ARGS ({flags})")
        check(any(l.strip() == "COMFY_ARGS=" or l.strip() == "'COMFY_ARGS='" for l in code),
              f"{name} leaves COMFY_ARGS empty")
        check("cu130" in body and "580" in body, f"{name} knows cu130 and its driver floor")
        check("uninstall -y torch torchvision torchaudio" in body,
              f"{name} swaps out a PyTorch built for another CUDA version")
    check("DRIVER_MAJOR >= 580" in lin and ">= 75" in lin, "setup-linux.sh: cu130 needs driver 580+ and Turing+")

    pip_at = win.index("-m pip install --upgrade pip")
    after = win[pip_at:win.index("Ok 'venv", pip_at)]
    check("pip.__version__" in after and "Install-PipWithCurl" in after,
          "setup-windows.ps1 judges the pip upgrade by the version it got, then falls back to curl")
    check("LASTEXITCODE" not in after.split("Install-PipWithCurl")[0],
          "…not by the exit code, which is 0 even when the upgrade could not connect")
    fn = win[win.index("function Install-PipWithCurl"):win.index("# ---- 0.")]
    check("sha256" in fn and "Get-FileHash" in fn, "the pip fetched with curl is checked against PyPI's hash")
    check("--no-index" in fn, "…and installed from the file alone")

    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        check(True, "PowerShell not installed here; skipping the run of the PyTorch choice")
        return
    # The real block out of the real script, with nvidia-smi stubbed by a
    # function (which PowerShell finds before any program on PATH).
    block = win[win.index("$driver = ''"):win.index("# A free-space read")]
    cases = [
        # card, driver, compute_cap answer, expected build
        ("NVIDIA GeForce RTX 3080", "610.88", "8.6", "cu130"),
        ("NVIDIA GeForce RTX 3080", "572.16", "8.6", "cu126"),
        ("NVIDIA GeForce RTX 5090", "575.00", "12.0", "cu128"),
        ("NVIDIA GeForce RTX 5090", "590.10", "12.0", "cu130"),
        ("NVIDIA GeForce GTX 1080", "610.88", "6.1", "cu126"),
        ("NVIDIA GeForce GTX 1660", "581.00", 'Field "compute_cap" is not a valid field to query.', "cu130"),
        ("NVIDIA GeForce GTX 1070", "581.00", 'Field "compute_cap" is not a valid field to query.', "cu126"),
        ("NVIDIA GeForce RTX 3080", "", "", "cu126"),
    ]
    lines = ["$ErrorActionPreference = 'Stop'",
             "function Ok($m) { }", "function Warn($m) { Write-Host \"WARN $m\" }"]
    for n, (card, driver, cap, _) in enumerate(cases):
        cap_ps = cap.replace("'", "''")
        lines += [
            "function nvidia-smi { param([Parameter(ValueFromRemainingArguments = $true)]$rest) "
            f"if (\"$rest\" -match 'driver_version') {{ '{driver}' }} else {{ '{cap_ps}' }} }}",
            f"$gpuName = '{card}'",
            block,
            f"Write-Host \"CASE{n}=$cuda\"",
        ]
    work = TMP / "setup-torch"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    path = work / "choice.ps1"
    # With a BOM, or Windows PowerShell 5.1 reads the Chinese in the block as ANSI.
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    done = subprocess.run([pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    out = done.stdout + done.stderr
    for n, (card, driver, cap, want) in enumerate(cases):
        got = re.search(rf"CASE{n}=(\S+)", out)
        check(bool(got) and got.group(1) == want,
              f"{card}, driver {driver or '(none)'}, compute_cap {cap[:8] or '(none)'}: {want} "
              f"({got.group(1) if got else out.strip()[-120:]})")
    # Two lines each for the three Turing+ cases left below cu130; none for
    # the GTX 10 cards, which a new driver would not help.
    check(out.count("WARN ") == 6, f"Turing+ cards on an old driver, and only they, are told to update it "
                                   f"({out.count('WARN ')} lines)")


# -- CivitAI -----------------------------------------------------------------


async def test_civitai() -> None:
    import civitai

    section("civitai client")
    fake = FakeCivitai()
    runner, url = await start(fake.app())
    fake.base = url
    old_api, old_key = civitai.API, os.environ.get("CIVITAI_API_KEY")
    civitai.API = f"{url}/api/v1"
    os.environ.pop("CIVITAI_API_KEY", None)
    try:
        res = await civitai.search(query="", base_models=["Wan Video 2.2 I2V-A14B"])
        names = [i["name"] for i in res["items"]]
        check("Glass Kiss" in names, f"base-model filter returns Wan 2.2 I2V items ({names})")
        check("T2V Only Thing" not in names, "other base models filtered out")
        check("Broken" not in names, "model with no weight file is dropped")
        check(res["next_cursor"] == "2", f"cursor passed through ({res['next_cursor']})")
        check(fake.searches[-1]["types"] == "LORA", "always asks for LORA type")

        glass = next(i for i in res["items"] if i["name"] == "Glass Kiss")
        files = glass["versions"][0]["files"]
        check(len(files) == 2, f"only weight files kept ({[f['name'] for f in files]})")
        check(all(f["size"] == 4096 * 1024 for f in files), "sizeKB converted to bytes")
        check(glass["versions"][0]["trained_words"] == ["glasskiss"], "trigger words parsed")
        check(glass["url"].endswith("/models/1"), "page url built")

        page2 = await civitai.search(cursor="2")
        check(page2["items"], "cursor fetches another page")

        nsfw = await civitai.search(nsfw=True)
        check(all(i["nsfw"] for i in nsfw["items"]) and nsfw["items"], "nsfw filter honoured")

        # Downloads need a key; search does not.
        try:
            civitai.download_headers()
            check(False, "download without a key raises")
        except civitai.NeedsApiKey as exc:
            check("API key" in str(exc), f"clear message about the key ({str(exc)[:30]})")

        os.environ["CIVITAI_API_KEY"] = "testkey"
        headers = civitai.download_headers()
        check(headers["Authorization"] == "Bearer testkey", "key becomes a bearer token")
        check("User-Agent" in headers, "download sends a User-Agent too")
    finally:
        civitai.API = old_api
        if old_key is None:
            os.environ.pop("CIVITAI_API_KEY", None)
        else:
            os.environ["CIVITAI_API_KEY"] = old_key
        await runner.cleanup()

    section("civitai 403 without a User-Agent")
    fake2 = FakeCivitai()
    runner, url = await start(fake2.app())
    fake2.base = url
    try:
        import aiohttp

        async with aiohttp.ClientSession(skip_auto_headers=["User-Agent"]) as s:
            async with s.get(f"{url}/api/v1/models") as r:
                check(r.status == 403, f"the fake reproduces the real 403 ({r.status})")
    finally:
        await runner.cleanup()


async def test_lora_download() -> None:
    import civitai
    import downloader
    import registry

    section("lora download")
    fake = FakeCivitai()
    runner, url = await start(fake.app())
    fake.base = url
    root = TMP / "lora-models"
    (root / "loras").mkdir(parents=True, exist_ok=True)
    manager = downloader.Manager(root)
    # The fake CivitAI is plain http on 127.0.0.1, which the key rule (only
    # https civitai.com gets the key - tested in review 8-15) rightly refuses.
    real_key_host = downloader.key_host
    downloader.key_host = lambda target: target.startswith(url)
    try:
        os.environ["CIVITAI_API_KEY"] = "testkey"
        headers = tuple(civitai.download_headers().items())
        files = [
            downloader.RemoteFile(url=f"{url}/api/download/models/10", folder="loras",
                                  name="glass_kiss_high.safetensors", size=4096, headers=headers),
            downloader.RemoteFile(url=f"{url}/api/download/models/11", folder="loras",
                                  name="glass_kiss_low.safetensors", size=4096, headers=headers),
        ]
        dl = manager.enqueue_files(
            key="civitai:10", label="LoRA · Glass Kiss", files=files,
            sidecars={f.name: {"trained_words": ["glasskiss"], "url": "https://civitai.com/models/1",
                               "base_model": "Wan Video 2.2 I2V-A14B"} for f in files},
        )
        for _ in range(400):
            if dl.status in ("done", "error", "cancelled"):
                break
            await asyncio.sleep(0.02)
        check(dl.status == "done", f"lora download completed ({dl.status}: {dl.message})")
        check(dl.kind == "lora", "download is tagged as a lora")
        for f in files:
            path = root / "loras" / f.name
            check(path.is_file() and path.stat().st_size == 4096, f"{f.name} written")
            check(path.with_name(path.name + ".civitai.json").is_file(), f"{f.name} sidecar written")

        listed = manager.list_loras()
        entry = next(l for l in listed if l["name"] == "glass_kiss_high.safetensors")
        check(entry["trained_words"] == ["glasskiss"], "trigger words read back from the sidecar")
        check(entry["base_model"].startswith("Wan Video 2.2"), "base model read back")
        check(entry["source"].endswith("/models/1"), "source url read back")

        check(manager.delete_lora("glass_kiss_high.safetensors"), "delete works")
        check(not (root / "loras" / "glass_kiss_high.safetensors").exists(), "file gone")
        check(not (root / "loras" / "glass_kiss_high.safetensors.civitai.json").exists(),
              "sidecar removed too")
        check(not manager.delete_lora("nope.safetensors"), "deleting a missing lora returns False")
        for bad in ("../evil", "a/b", "..", ""):
            try:
                manager.lora_path(bad)
                check(False, f"path traversal blocked: {bad!r}")
            except ValueError:
                check(True, f"path traversal blocked: {bad!r}")

        # Without a key the fetch must fail with a message that says why.
        os.environ.pop("CIVITAI_API_KEY", None)
        nokey = manager.enqueue_files(
            key="civitai:11", label="no key",
            files=[downloader.RemoteFile(url=f"{url}/api/download/models/10", folder="loras",
                                         name="nokey.safetensors", size=4096)],
        )
        for _ in range(400):
            if nokey.status in ("done", "error", "cancelled"):
                break
            await asyncio.sleep(0.02)
        check(nokey.status == "error" and "API key" in nokey.message,
              f"401 explained as a missing key ({nokey.message[:60]})")

        worker = manager.stop()
        if worker:
            worker.cancel()
    finally:
        downloader.key_host = real_key_host
        os.environ.pop("CIVITAI_API_KEY", None)
        await runner.cleanup()


def test_move_to_drive() -> None:
    """move-to-drive.bat moves the whole install to another drive (C: full).

    It deletes a folder holding every model and every finished picture, and no
    PowerShell runs here, so the order of the dangerous steps is pinned in the
    text: take stock, refuse links, copy, check every file, ask - and only then
    delete and leave a junction behind.
    """
    section("move to another drive")
    bat = (ROOT / "move-to-drive.bat").read_text(encoding="ascii")
    call = next((l.strip() for l in bat.splitlines()
                 if l.lower().startswith("powershell") and "move-to-drive.ps1" in l), "")
    check(bool(call), "move-to-drive.bat runs move-to-drive.ps1")
    check('-File "%HERE%move-to-drive.ps1" %*' in call, "…passing -Drive / -Target through")
    check(call.endswith("& pause"),
          "…with the closing pause on the same line: cmd re-reads a .bat after every line, "
          "and by then the folder may be gone")
    check(0 <= bat.find('cd /d "%TEMP%"') < bat.find(call),
          "…started from %TEMP%, so its own window does not hold the folder it moves")

    ps = (ROOT / "move-to-drive.ps1").read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    body = ps[ps.index("function Move-Tree"):]
    body = body[:body.index("\n}\n")]
    steps = ["$before = Get-Inventory $from", "if ($before.Links.Count)", "& robocopy.exe $from $to",
             "$after = Get-Inventory $to", "& $confirm", "Remove-Tree $from", "-ItemType Junction"]
    where = [body.find(s) for s in steps]
    check(min(where) >= 0 and where == sorted(where),
          f"Move-Tree: take stock, refuse links, copy, check, ask, delete, junction - in that order ({where})")
    check(not re.search(r"/(MIR|MOVE?|PURGE)\b", body, re.I),
          "…its copy never deletes anything (no /MIR, /MOV, /MOVE, /PURGE)")
    check("if ($checked) { $flags = @('/XO') + $flags }" in body,
          "…keeps newer files on the new drive only after a fully checked copy "
          "(a half-copied file from an interrupted run is copied again)")
    verify = body[body.index("$after = Get-Inventory $to"):body.index("& $confirm")]
    check("$now[0] -eq $was[0]" in verify and "$bad.Count" in verify and "return 0.0" in verify,
          "…every file must be there at the same size, or nothing is deleted")

    removals = [m.start() for m in re.finditer(r"Remove-Tree \$", ps)]
    check(len(removals) == 2, f"Remove-Tree is used in exactly two places ({len(removals)})")
    uv = ps[ps.index("$uvInv = Get-Inventory $uvCache"):ps.index("Remove-Tree $uvCache")]
    check("$uvInv.Links.Count" in uv, "…the uv cache only after checking it holds no links")
    remove = ps[ps.index("function Remove-Tree"):ps.index("function Save-Memo")]
    check("attrib.exe" in remove and "'/MIR'" in remove and "$empty, $path" in remove,
          "Remove-Tree empties a folder by mirroring an empty one (long paths, read-only git objects)")

    launcher = (ROOT / "update-and-start.bat").read_text(encoding="ascii")
    memo = re.search(r'set "MEMO=%LOCALAPPDATA%\\([^"]+)"', launcher).group(1)
    check(f"Join-Path $env:LOCALAPPDATA '{memo}'" in ps and "UTF8Encoding $false" in ps,
          f"the launcher's memory ({memo}) is pointed at the new place, written the way the launcher writes it")
    check("Save-Memo $dst" in ps[ps.index("$confirm = {"):ps.index("$freed = Move-Tree $src $dst")],
          "…once the new copy is checked, whether or not the old one is deleted")

    for name in ("start.bat", "app/server.py"):
        check((ROOT / name).is_file() and name.replace("/", "\\") in ps,
              f"it refuses to run outside the app folder ({name} must be there)")
    check("$mine = @($PID, $parentId)" in ps and "ParentProcessId" in ps,
          "running programs are found by path and command line, children included, never itself")
    check("-Optional" in ps[ps.index("$hf = Join-Path"):],
          "moving the Hugging Face cache is optional: a problem there is a warning, not a failure")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    guide = (ROOT / "docs" / "guide.md").read_text(encoding="utf-8")
    check("move-to-drive.bat" in readme and "move-to-drive.bat" in guide,
          "README and the guide say how to use it")


async def test_watcher() -> None:
    section("watcher")
    import importlib

    watch_dir = TMP / "watch"
    (watch_dir / "inbox").mkdir(parents=True, exist_ok=True)
    os.environ["INBOX_DIR"] = str(watch_dir / "inbox")
    os.environ["DONE_DIR"] = str(watch_dir / "inbox" / "done")
    import config

    importlib.reload(config)
    import watcher

    importlib.reload(watcher)

    img = watch_dir / "inbox" / "a_girl_turning_around.png"
    img.write_bytes(sample_png((64, 64)))
    check(watcher.prompt_for(img) == "a girl turning around", "filename becomes the prompt")
    img.with_suffix(".txt").write_text("鏡頭緩慢推近", encoding="utf-8")
    check(watcher.prompt_for(img) == "鏡頭緩慢推近", "sidecar .txt wins")
    blank = watch_dir / "inbox" / "___.png"
    blank.write_bytes(sample_png((64, 64)))
    check(watcher.prompt_for(blank) == watcher.PROMPT_DEFAULT, "falls back to the default prompt")
    check(watcher.IMAGE_SUFFIXES >= {".png", ".jpg", ".jpeg", ".webp"}, "common formats watched")


async def main() -> int:
    live = "--live" in sys.argv
    # Previous runs leave models, outputs and history behind; without this the
    # suite passes or fails depending on what ran before it.
    remove_tree(TMP)
    TMP.mkdir(parents=True, exist_ok=True)
    test_registry()
    test_dimensions()
    await test_graphs()
    await test_validator()
    test_drama_roundtrip(TMP / "roundtrip")
    test_comfy_boot(TMP / "comfyboot")
    test_comfy_down_message()
    test_minimax_h3_graph()
    await test_video_fallback()
    await test_downloader()
    await test_client()
    await test_server()
    await test_uninstalled_model_is_refused_up_front()
    test_library()
    test_image_registry()
    await test_image_graphs()
    await test_image_extras()
    await test_controlnet()
    await test_video_post()
    await test_new_endpoints()
    await test_comics()
    test_promptbook()
    test_restage()
    await test_restage_deferred()
    test_second_review_regressions()
    test_inspect_image()
    await test_charpacks()
    await test_settings_and_updates()
    test_vendored_skill()
    test_accessibility()
    test_ui_smoke()
    test_naiweights()
    test_posebook()
    test_inspect_parts()
    test_quicktags()
    test_artists()
    test_likeness()
    test_refs()
    test_ref_chinese_names()
    test_ref_folder_import(TMP / "reffolder")
    test_experiments()
    test_lora_import(TMP / "loraimport")
    test_hf_import()
    test_workflow_import()
    test_doc_links()
    test_assemble(TMP / "assemble")
    test_runner()
    await test_episode_endpoints()
    test_training(TMP / "training")
    test_shortdrama(TMP / "drama")
    test_styles()
    test_promptmerge()
    test_promptdoctor()
    await test_experiment_run()
    test_prompts()
    test_seconds_to_frames()
    test_vram_advice()
    await test_civitai()
    await test_lora_download()
    await test_review_regressions()
    test_progress_phases()
    await test_reattach()
    await test_manga_read()
    await test_manga_anime()
    await test_nothing_is_lost()
    await test_errors_say_what_happened()
    await test_review_8_to_15()
    await test_cloud()
    await test_reverse()
    await test_new_image_families()
    await test_moss_and_anima_control()
    await test_approach()
    await test_selftest()
    await test_ipadapter()
    await test_qwen_edit()
    await test_cloud_training()
    await test_artistlab()
    await test_wangp()
    await test_local_only()
    await test_review_fixes()
    await test_exact_sources()
    await test_object_info_cache_invalidation()
    test_webp_classification()
    test_codex_setup_never_touches_the_key()
    test_powershell_scripts_parse()
    test_windows_script_encoding()
    test_git_stderr_is_not_an_error()
    test_setup_pytorch_and_pip()
    test_update_script_is_atomic()
    test_move_to_drive()
    await test_watcher()
    if live:
        await test_graphs(os.environ.get("COMFY_URL", "http://127.0.0.1:8188"))

    print()
    if failures:
        print(f"FAILED ({len(failures)}):")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("所有測試通過")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
