"""PixAI Tagger v1.0, run by this app's own code instead of the repo's.

What it is
----------
pixai-labs/pixai-tagger-v1.0 (Apache 2.0, released 2026-09, labels cut off
May 2026): 30,877 danbooru tags in six groups - general, character,
copyright, style (artists), meta, rating - read off a 1008x1008 picture. Its
model card compares it with seven other anime taggers on 50,416 images and
puts it first on general tags (micro F1 0.666; the AnimeTIMM models 0.636-
0.644, Camie v2 0.578) and second on characters. SmilingWolf's WD v3 taggers,
which this app uses for everything else, are not in that comparison - which is
why the app does not call it "better" until it has been measured here.

Why it is re-implemented
------------------------
The official way to run it is transformers' `pipeline(..., trust_remote_code=
True)`, which executes `tagger_pipeline.py` from the repo. That file was read
in full on 2026-12-19 (revision 9fe10add): model code and image
preprocessing, no network or file access. It still needs `timm`, which this
app's environment does not have, and running a download's code is exactly
what the project rules say not to do. So the network is written out again
below from that file - a ViTDet backbone (SAM 3's: window attention with four
global blocks, 2-D RoPE, tiled absolute positions), an attention-pooling head
and one linear layer - and only the weights are taken from the download.
`model.safetensors` is plain tensors (it cannot carry code), loaded with
strict=True so that a mismatch with this file fails loudly instead of
quietly giving wrong tags. The labels, their groups and the calibrated
thresholds come from the repo's `config.json`.

Where it runs
-------------
On the graphics card when there is one (bf16, under a second a picture on a
3080), otherwise on the CPU (about 20 seconds). The first picture also reads
the 1.95GB file, which on a hard disk took about a minute here. The weights
then stay in system memory (1GB as bf16) and visit the card only while a
picture is being read, so a picture tagged in the middle of an image job does
not hold ComfyUI's memory hostage; after FORGET_SECONDS without a picture
they are dropped from memory too.

What it will not do
-------------------
It is never the age check. Only 6 of the 18 tags in posebook.BLOCKED_TAGS are
in its vocabulary, so tags.installed only counts it when a WD tagger is also
installed, and the server always runs the WD tagger for the check. The
artists this app never offers (kaloscope.WITHHELD) are in its style list; tags
drops them before anything else sees them.
"""

from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path

REPO = "pixai-labs/pixai-tagger-v1.0"
# Sizes from the Hugging Face API, 2026-12-19 (commit 9fe10add).
WEIGHTS_SIZE = 1_945_425_796
CONFIG_SIZE = 693_918
WEIGHTS = "model.safetensors"
CONFIG = "config.json"

# Danbooru's own category numbers, so the rest of the app can treat these tags
# like the WD taggers' selected_tags.csv (general 0, character 4, rating 9).
CATEGORY = {"general": 0, "style": 1, "copyright": 3, "character": 4, "meta": 5, "rating": 9}
# The WD taggers name ratings in words; PixAI writes `rating:g` and so on.
RATING_NAMES = {"rating:g": "general", "rating:s": "sensitive",
                "rating:q": "questionable", "rating:e": "explicit"}

IDLE_SECONDS = 20          # how long the weights stay on the card after a picture
FORGET_SECONDS = 600       # ... and in system memory


def available() -> bool:
    """Whether this Python can run it at all (PyTorch, torchvision, safetensors).

    Looked up, not imported: importing torch takes seconds, and this is asked
    every time the model tab is drawn.
    """
    from importlib.util import find_spec

    try:
        return all(find_spec(name) is not None for name in ("torch", "torchvision", "safetensors"))
    except (ImportError, ValueError):
        return False


def read_labels(base: Path) -> tuple[list[str], list[int], dict]:
    """The labels, each one's category number, and the config the network is built from."""
    with (base / CONFIG).open(encoding="utf-8") as fh:
        cfg = json.load(fh)
    names = list(cfg["tags"])
    cats: list[int] = []
    for group, count in cfg["tags_split"]:
        cats += [CATEGORY[group]] * int(count)
    if len(cats) != len(names) or len(names) != int(cfg["num_classes"]):
        raise ValueError("PixAI 的 config.json 標籤數對不上（檔案可能不完整，刪掉重新下載）")
    names = [RATING_NAMES.get(n, n) for n in names]
    return names, cats, cfg


# -- the network ------------------------------------------------------------------
# Built lazily: importing torch costs seconds and memory, and most of the app
# never needs it.

def _axial_cis(dim: int, side: int, scale: float, theta: float = 10000.0):
    """2-D rotary frequencies for a side x side grid (compute_axial_cis upstream)."""
    import torch

    freqs = 1.0 / (theta ** (torch.arange(0, dim, 4)[: dim // 4].float() / dim))
    t = torch.arange(side * side, dtype=torch.float32)
    t_x = (t % side) * scale
    t_y = torch.div(t, side, rounding_mode="floor") * scale
    fx = torch.outer(t_x, freqs)
    fy = torch.outer(t_y, freqs)
    return torch.cat([torch.polar(torch.ones_like(fx), fx), torch.polar(torch.ones_like(fy), fy)], dim=-1)


def build(cfg: dict, device=None):
    """The network for this config, weights not loaded. `device="meta"` builds no memory."""
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    dim = int(cfg["embed_dim"])
    heads = int(cfg["num_heads"])
    head_dim = dim // heads
    patch = int(cfg["patch_size"])
    side = int(cfg["img_size"]) // patch                      # 72 tokens a side at 1008
    window = int(cfg["window_size"])                          # 24
    pre_side = int(cfg["pretrain_img_size"]) // patch          # 24
    rope_pt = int(cfg.get("rope_pt_size") or window)
    global_blocks = set(int(i) for i in cfg["global_att_blocks"])
    hidden = int(dim * float(cfg["mlp_ratio"]))
    # The upstream file supports more than this checkpoint uses; refuse a
    # config this code would silently get wrong rather than guess.
    unsupported = [k for k, want in (("use_rope", True), ("use_interp_rope", True),
                                     ("use_abs_pos", True), ("tile_abs_pos", True),
                                     ("retain_cls_token", False), ("pretrain_use_cls_token", True),
                                     ("ln_pre", True), ("ln_post", False), ("bias_patch_embed", False),
                                     ("qkv_bias", True), ("act_layer", "GELU"), ("norm_layer", "LayerNorm"))
                   if cfg.get(k) != want]
    if cfg.get("rel_pos_blocks") or cfg.get("init_values"):
        unsupported.append("rel_pos_blocks/init_values")
    if side % window:
        unsupported.append("img_size not a multiple of the window")
    if unsupported:
        raise ValueError("這個 PixAI 版本的結構跟 app 認得的不一樣：" + ", ".join(unsupported))

    def rotate(q, k, cis):
        qc = torch.view_as_complex(q.float().reshape(*q.shape[:-1], -1, 2))
        kc = torch.view_as_complex(k.float().reshape(*k.shape[:-1], -1, 2))
        return (torch.view_as_real(qc * cis).flatten(3).type_as(q),
                torch.view_as_real(kc * cis).flatten(3).type_as(k))

    class Attention(nn.Module):
        def __init__(self, grid: int):
            super().__init__()
            self.qkv = nn.Linear(dim, dim * 3, bias=True)
            self.proj = nn.Linear(dim, dim)
            # use_interp_rope: positions are squeezed onto the 24-wide grid
            # the model was pretrained on (scale 1 in a window, 1/3 globally).
            self.register_buffer("cis", _axial_cis(head_dim, grid, rope_pt / grid), persistent=False)

        def forward(self, x):                                   # x: B, H, W, C
            b, h, w, _ = x.shape
            qkv = self.qkv(x).reshape(b, h * w, 3, heads, head_dim).permute(2, 0, 3, 1, 4)
            q, k, v = qkv.unbind(0)
            q, k = rotate(q, k, self.cis)
            x = F.scaled_dot_product_attention(q, k, v)
            x = x.view(b, heads, h, w, head_dim).permute(0, 2, 3, 1, 4).reshape(b, h, w, dim)
            return self.proj(x)

    class Mlp(nn.Module):                                       # timm's Mlp, minus dropout
        def __init__(self):
            super().__init__()
            self.fc1 = nn.Linear(dim, hidden)
            self.act = nn.GELU()
            self.fc2 = nn.Linear(hidden, dim)

        def forward(self, x):
            return self.fc2(self.act(self.fc1(x)))

    class Block(nn.Module):
        def __init__(self, windowed: bool):
            super().__init__()
            self.window = window if windowed else 0
            self.norm1 = nn.LayerNorm(dim, eps=1e-5)
            self.attn = Attention(window if windowed else side)
            self.norm2 = nn.LayerNorm(dim, eps=1e-5)
            self.mlp = Mlp()

        def forward(self, x):
            shortcut = x
            x = self.norm1(x)
            if self.window:
                b, h, w, c = x.shape
                n = self.window
                x = x.view(b, h // n, n, w // n, n, c).permute(0, 1, 3, 2, 4, 5).reshape(-1, n, n, c)
                x = self.attn(x)
                x = x.view(b, h // n, w // n, n, n, c).permute(0, 1, 3, 2, 4, 5).reshape(b, h, w, c)
            else:
                x = self.attn(x)
            x = shortcut + x
            return x + self.mlp(self.norm2(x))

    class Pool(nn.Module):                                      # MHAttnPool upstream
        def __init__(self):
            super().__init__()
            self.norm = nn.LayerNorm(dim)
            self.q = nn.Parameter(torch.zeros(dim))
            self.kv = nn.Linear(dim, dim * 2)
            self.pos_embed = nn.Parameter(torch.zeros(side * side, dim))
            self.proj = nn.Linear(dim, dim)

        def forward(self, x):                                   # x: B, N, C
            b, n, _ = x.shape
            x = self.norm(x) + self.pos_embed[None, ...]
            q = self.q[None, None, :].expand(b, -1, -1).view(b, 1, heads, head_dim).transpose(1, 2)
            k, v = self.kv(x).chunk(2, dim=-1)
            k = k.view(b, n, heads, head_dim).transpose(1, 2)
            v = v.view(b, n, heads, head_dim).transpose(1, 2)
            out = F.scaled_dot_product_attention(q, k, v)
            return self.proj(out.transpose(1, 2).reshape(b, 1, dim)).squeeze(1)

    class PatchEmbed(nn.Module):
        def __init__(self):
            super().__init__()
            self.proj = nn.Conv2d(3, dim, kernel_size=patch, stride=patch, bias=False)

        def forward(self, x):
            return self.proj(x).permute(0, 2, 3, 1)             # B, H, W, C

    class Tagger(nn.Module):
        def __init__(self):
            super().__init__()
            self.patch_embed = PatchEmbed()
            self.pos_embed = nn.Parameter(torch.zeros(1, pre_side * pre_side + 1, dim))
            self.ln_pre = nn.LayerNorm(dim, eps=1e-5)
            self.blocks = nn.ModuleList(Block(i not in global_blocks) for i in range(int(cfg["depth"])))
            self.head_pool = Pool()
            self.head = nn.Linear(dim, int(cfg["num_classes"]))

        def positions(self, h: int, w: int):
            # The pretrained 24x24 grid, tiled (not stretched) over the picture;
            # the class-token slot is dropped.
            grid = self.pos_embed[:, 1:].reshape(1, pre_side, pre_side, dim).permute(0, 3, 1, 2)
            reps = [1, 1, h // pre_side + 1, w // pre_side + 1]
            return grid.tile(reps)[:, :, :h, :w].permute(0, 2, 3, 1)

        def forward(self, x):                                   # x: B, 3, 1008, 1008 in [-1, 1]
            x = self.patch_embed(x)
            x = self.ln_pre(x + self.positions(x.shape[1], x.shape[2]))
            for block in self.blocks:
                x = block(x)
            # The last block is the last global one, so its output is the feature map.
            x = x.reshape(x.shape[0], -1, dim)
            return self.head(self.head_pool(x))

    last = max(global_blocks)
    if last != int(cfg["depth"]) - 1:
        raise ValueError("這個 PixAI 版本的最後一層不是全域注意力層，app 認不得")
    with torch.device(device) if device is not None else _nullcontext():
        return Tagger()


class _nullcontext:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# -- preprocessing ------------------------------------------------------------------

def preprocess(image, size: int):
    """RescalePadProcessor upstream: fit inside size x size, centre on black, map to [-1, 1].

    Transparency is flattened onto white first, as upstream does for anything
    that is not plain RGB. torchvision does the resize, as upstream does, so
    the numbers match rather than merely resemble.
    """
    import torchvision.transforms.functional as vF
    from PIL import Image

    img = image
    if img.mode != "RGB":
        img = img.convert("RGBA")
        canvas = Image.new("RGBA", img.size, (255, 255, 255))
        canvas.alpha_composite(img)
        img = canvas.convert("RGB")
    t = vF.to_tensor(img)
    h, w = t.shape[-2:]
    if h != size or w != size:
        r = min(size / h, size / w)
        new_h, new_w = int(h * r), int(w * r)
        t = vF.resize(t, [new_h, new_w], antialias=True)
        ph, pw = size - new_h, size - new_w
        t = vF.pad(t, [pw // 2, ph // 2, pw - pw // 2, ph - ph // 2], 0)
    return vF.normalize(t, [0.5, 0.5, 0.5], [0.5, 0.5, 0.5])


# -- running it -----------------------------------------------------------------------

_lock = threading.Lock()
_loaded: dict = {}           # key -> {"model", "names", "cats", "size", "device", "dtype"}
_last_used = [0.0]
_timer: list = [None]


def _load(base: Path) -> dict:
    key = str(base)
    if key in _loaded:
        return _loaded[key]
    import torch
    from safetensors.torch import load_file

    names, cats, cfg = read_labels(base)
    weights = base / WEIGHTS
    if weights.stat().st_size != WEIGHTS_SIZE:
        raise ValueError("PixAI 的權重檔大小不對（可能沒下載完），刪掉重新下載")
    model = build(cfg, device="meta")
    state = load_file(str(weights), device="cpu")
    model.load_state_dict(state, strict=True, assign=True)
    del state
    model.eval()
    # Kept in system memory as bf16 (1GB instead of 2GB); the card gets it
    # for the length of a picture. `.bfloat16()`, never `.to(torch.bfloat16)`:
    # the latter also casts the complex rotary tables and drops their
    # imaginary half, and the tags come out quietly wrong.
    model.bfloat16()
    # The rotary tables were built on "meta" with the module; remake them real.
    for module in model.modules():
        if hasattr(module, "cis") and module.cis.is_meta:
            grid = int(round(math.sqrt(module.cis.shape[0])))
            module.cis = _axial_cis(int(cfg["embed_dim"]) // int(cfg["num_heads"]), grid,
                                    int(cfg.get("rope_pt_size") or cfg["window_size"]) / grid)
    _loaded.clear()
    _loaded[key] = {"model": model, "names": names, "cats": cats, "size": int(cfg["img_size"]),
                    "device": "cpu"}
    return _loaded[key]


def _park() -> None:
    """Without a picture for a while: the card's memory back after IDLE_SECONDS,
    the system memory too after FORGET_SECONDS."""
    import gc

    import torch

    with _lock:
        idle = time.monotonic() - _last_used[0]
        if idle < IDLE_SECONDS - 0.5:
            _schedule_park(IDLE_SECONDS - idle)
            return
        for entry in _loaded.values():
            if entry["device"] != "cpu":
                entry["model"].to("cpu")
                entry["device"] = "cpu"
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        if idle < FORGET_SECONDS - 0.5:
            _schedule_park(FORGET_SECONDS - idle)
            return
        _loaded.clear()
        gc.collect()
        _timer[0] = None


def _schedule_park(delay: float = IDLE_SECONDS) -> None:
    timer = threading.Timer(max(1.0, delay), _park)
    timer.daemon = True
    _timer[0] = timer
    timer.start()


def device_note() -> str:
    try:
        import torch
        return "顯示卡" if torch.cuda.is_available() else "CPU（慢）"
    except Exception:  # noqa: BLE001
        return ""


def scores(image, base: Path):
    """One probability per label, the labels, and their category numbers."""
    import torch

    with _lock:
        entry = _load(base)
        model = entry["model"]
        pixels = preprocess(image, entry["size"])[None, ...]
        out = None
        if torch.cuda.is_available():
            try:
                if entry["device"] != "cuda":
                    model.to("cuda")
                    entry["device"] = "cuda"
                with torch.inference_mode():
                    out = model(pixels.to("cuda", torch.bfloat16)).float().sigmoid()[0].cpu()
            except torch.cuda.OutOfMemoryError:
                # ComfyUI has the card; this picture goes the slow way.
                model.to("cpu")
                entry["device"] = "cpu"
                torch.cuda.empty_cache()
                out = None
        if out is None:
            with torch.inference_mode():
                out = model.float()(pixels.float()).sigmoid()[0]
            model.bfloat16()
        _last_used[0] = time.monotonic()
        if _timer[0] is None:
            _schedule_park()
    return out.numpy(), entry["names"], entry["cats"]


def unload() -> None:
    """Forget the weights entirely (tests; or a reinstall)."""
    with _lock:
        _loaded.clear()
