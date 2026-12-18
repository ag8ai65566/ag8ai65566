"""Refresh tests/schema_core.json from a running ComfyUI.

    python3 tests/dump_schema.py http://127.0.0.1:8188

Run this after a ComfyUI upgrade so the test fixture keeps matching what the
real server accepts. Only the node types this app builds with are captured.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

NEEDED = [
    "UNETLoader", "UnetLoaderGGUF", "CLIPLoader", "DualCLIPLoader", "VAELoader",
    "LoraLoaderModelOnly", "ModelSamplingSD3", "CLIPTextEncode", "LoadImage",
    "WanImageToVideo", "WanFirstLastFrameToVideo", "Wan22ImageToVideoLatent",
    "HunyuanVideo15ImageToVideo",
    "MiniMaxH3ImageToVideo", "VAEDecodeAudio",
    "CLIPVisionLoader", "CLIPVisionEncode", "KSampler", "KSamplerAdvanced",
    "VAEDecode", "CreateVideo", "SaveVideo", "SaveAnimatedWEBP",
    # text-to-image
    "CheckpointLoaderSimple", "EmptyLatentImage", "LoraLoader", "CLIPSetLastLayer",
    "LatentUpscale", "SaveImage",
    # the newer image families (Z-Image, Anima, MOSS-Image, Qwen-Image Edit)
    "EmptySD3LatentImage", "EmptyFlux2LatentImage", "ModelSamplingAuraFlow",
    "ConditioningZeroOut", "TextEncodeQwenImage21", "QwenImage21Cache",
    "BasicGuider", "BasicScheduler", "KSamplerSelect", "RandomNoise", "SamplerCustomAdvanced",
    # image-to-image, upscaling, quality patches
    "VAEEncode", "ImageScale", "RepeatLatentBatch", "ImageBatch",
    "UpscaleModelLoader", "ImageUpscaleWithModel", "VAEDecodeTiled",
    "FreeU_V2", "PerturbedAttentionGuidance", "RescaleCFG",
    # composition control: SDXL ControlNets, Anima's ControlNet-LLLite
    "ControlNetLoader", "ControlNetApplyAdvanced", "SetUnionControlNetType", "Canny",
    "ModelPatchLoader", "AnimaLLLiteApply", "ImageInvert",
    # style reference (ComfyUI_IPAdapter_plus, a custom node package)
    "IPAdapterModelLoader", "IPAdapterAdvanced",
    # video post-processing
    "FrameInterpolationModelLoader", "FrameInterpolate",
    # reading comic pages with a vision-language model (mangaread.py)
    "TextGenerateV2", "PreviewAny",
]

# Nodes that come from custom node packages rather than core ComfyUI, so a
# plain install never reports them. Hand-written from each package's own source
# and merged back in, otherwise re-running this dumper silently deletes them and
# every GGUF graph starts failing validation against the fixture.
STUBS = {
    "UnetLoaderGGUF": {
        "input": {
            "required": {
                "unet_name": [
                    [
                        "Wan2.2-I2V-A14B-HighNoise-Q4_K_M.gguf",
                        "Wan2.2-I2V-A14B-LowNoise-Q4_K_M.gguf",
                    ]
                ]
            }
        },
        "output": ["MODEL"],
    },
}


def main() -> int:
    base = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8188").rstrip("/")
    with urllib.request.urlopen(f"{base}/object_info", timeout=120) as r:
        info = json.load(r)

    target = Path(__file__).parent / "schema_core.json"
    # Custom-node schemas a plain ComfyUI does not report (IPAdapter) are kept
    # from the fixture being replaced, so a refresh never silently drops them.
    previous = json.loads(target.read_text()) if target.is_file() else {}

    out, missing, stubbed = {}, [], []
    for name in NEEDED:
        if name in info:
            out[name] = {"input": info[name]["input"], "output": info[name].get("output", [])}
        elif name in STUBS or name in previous:
            out[name] = STUBS.get(name) or previous[name]
            stubbed.append(name)
        else:
            missing.append(name)

    target.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    print(f"wrote {len(out)} schemas to {target}")
    if stubbed:
        print("kept stubs / previous schemas for custom nodes:", ", ".join(stubbed))
    if missing:
        print("NOT captured and no stub available:", ", ".join(missing))
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
