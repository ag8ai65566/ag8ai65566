"""Text-to-image and image-to-image: the catalogue, the graph, and the knob help.

All four checkpoints are SDXL-architecture, so they share one graph. What
differs between them is the stuff a newcomer cannot guess and that ComfyUI
never tells you: Pony wants `score_9, score_8_up…` at the front of every
prompt or it produces mush, Illustrious wants danbooru-style tags and CLIP skip
-2, and photoreal SDXL merges want neither. Those are encoded per model here
and surfaced in the UI rather than left as folklore.

Node names and parameter ranges were read from a real ComfyUI 0.33.0
/object_info; file sizes come from the Hugging Face API.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields

import controlnets
from registry import ModelFile

SDXL_VAE = ModelFile(
    "madebyollin/sdxl-vae-fp16-fix", "sdxl.vae.safetensors", "vae", 334641162
)


@dataclass
class ImageModel:
    id: str
    label: str
    file: ModelFile
    vram_gb: int = 8
    # Sampling defaults that actually suit this checkpoint.
    steps: int = 28
    cfg: float = 6.0
    sampler: str = "dpmpp_2m"
    scheduler: str = "karras"
    clip_skip: int = -1  # SDXL default; anime merges usually want -2
    # Prompt scaffolding this checkpoint expects.
    positive_prefix: str = ""
    negative: str = ""
    prompt_style: str = ""  # one line telling the user how to write for it
    # Which vocabulary suits this checkpoint *by default*. It is a preference,
    # not an exclusive capability: Pony V6 says outright that it understands
    # natural language as well as tags, and Illustrious advertises both. What
    # this field picks is which spelling a one-click button should emit, not
    # what the model is able to read. See quicktags.FAVORITES.
    tag_style: str = "danbooru"
    # How this checkpoint wants an artist named, if at all. NoobAI's model card
    # prompts `artist:john_kafka`; Illustrious uses `by <name>`; Pony V6 removed
    # artist names from its captions altogether, so an artist tag does close to
    # nothing there whatever the spelling - an empty string says exactly that.
    artist_form: str = ""
    sizes: dict[str, tuple[int, int]] = field(default_factory=dict)
    default_size: str = "1024×1024 方形"
    nsfw_note: str = ""
    note: str = ""
    extra_files: tuple[ModelFile, ...] = ()
    # CivitAI model-version id, for the checkpoints that are only published
    # there. A version id is the stable identity: the *model* page keeps moving
    # to new base architectures - LUSTIFY v10 is Krea 2, not SDXL - so pinning
    # the model would silently change what this entry's sampling defaults are
    # even about. Downloading needs the user's CivitAI API key.
    civitai_version: int = 0
    # SHA256 of the main file as CivitAI reports it, so "is this the file I
    # think it is" has an answer that does not depend on the filename.
    sha256: str = ""
    # When the numbers above were read off the API.
    checked: str = ""
    # How the weights are loaded. "checkpoint" is one SDXL file holding the
    # model, text encoder and VAE. "unet" is the shape every newer family
    # ships in - separate diffusion model, text encoder and VAE files - and
    # is built from that family's official ComfyUI template (see build()).
    loader: str = "checkpoint"
    clip_type: str = ""              # CLIPLoader's `type` for a "unet" model
    # Model patches the official template applies, in order: (class, inputs).
    patches: tuple = ()
    latent_node: str = "EmptyLatentImage"
    # The distilled families run at cfg 1 and their templates feed the sampler
    # a zeroed copy of the prompt as the negative. A typed negative would do
    # nothing at cfg 1, so the page hides the box for them.
    zero_negative: bool = False
    licence_note: str = ""
    # Which ControlNets this model takes (controlnets.ControlNet.family).
    # Every SDXL checkpoint takes the "sdxl" ones; a newer family names its own
    # kind, and "" means none exists for it.
    controlnet_family: str = ""

    @property
    def control_family(self) -> str:
        return "sdxl" if self.loader == "checkpoint" else self.controlnet_family

    @property
    def source(self) -> str:
        return "civitai" if self.civitai_version else "huggingface"

    @property
    def downloadable(self) -> bool:
        return bool(self.file.repo or self.civitai_version)

    @property
    def all_files(self) -> list[ModelFile]:
        return [self.file, *self.extra_files]

    def extra(self, folder: str) -> str:
        """The extra file kept in this ComfyUI folder, by name ('' if none)."""
        return next((f.name for f in self.extra_files if f.folder == folder), "")

    @property
    def download_bytes(self) -> int:
        return sum(f.size for f in self.all_files)


# SDXL is trained at ~1 megapixel; these are the ratios that stay coherent.
SDXL_SIZES = {
    "1024×1024 方形": (1024, 1024),
    "832×1216 直式": (832, 1216),
    "1216×832 橫式": (1216, 832),
    "896×1152 直式(緩)": (896, 1152),
    "1152×896 橫式(緩)": (1152, 896),
    "768×1344 長直式": (768, 1344),
    "1344×768 寬橫式": (1344, 768),
}

ANIME_NEG = (
    "lowres, bad anatomy, bad hands, text, error, missing fingers, extra digit, "
    "fewer digits, cropped, worst quality, low quality, normal quality, "
    "jpeg artifacts, signature, watermark, username, blurry"
)
PHOTO_NEG = (
    "worst quality, low quality, lowres, blurry, jpeg artifacts, watermark, "
    "signature, text, deformed, bad anatomy, bad hands, extra fingers, "
    "mutated hands, cartoon, anime, 3d render"
)

# NoobAI's own model card, verbatim. It ships `nsfw` in the negative and `safe`
# in the prefix; both are removed here because this app has no content filter
# and silently negating what the user asked for is worse than a bad default.
NOOB_NEG = (
    "worst quality, old, early, low quality, lowres, signature, username, logo, "
    "bad hands, mutated hands, mammal, anthro, furry, ambiguous form, feral, semi-anthro"
)

# Shared by MOSS-Image and Kromoss (Kromoss's card: same text encoder and VAE),
# so the second one costs only its own 5.4GB. Sizes from the Hugging Face tree
# API, 2026-12-18. The w4a8 text encoder is the one the official template
# loads; ComfyUI falls back to dequantising it on cards without a fast path.
MOSS_TEXT_ENCODER = ModelFile("Comfy-Org/MOSS-Image", "text_encoders/qwen3.5_9b_w4a8_gptq.safetensors",
                              "text_encoders", 7343591088)
MOSS_VAE = ModelFile("Comfy-Org/MOSS-Image", "vae/flux2-vae_small.safetensors", "vae", 249521340)

IMAGE_MODELS: list[ImageModel] = [
    ImageModel(
        id="noobai",
        label="NoobAI-XL v1.1 — 動漫首選（認得角色，也認得畫師）",
        file=ModelFile(
            "Laxhar/noobai-XL-1.1", "NoobAI-XL-v1.1.safetensors", "checkpoints", 7105349958,
        ),
        vram_gb=8,
        # CFG 5~6, 25~30 steps, Euler a - straight off the model card.
        steps=28, cfg=5.5, sampler="euler_ancestral", scheduler="normal",
        clip_skip=-2,
        artist_form="artist:{tag}",
        positive_prefix="masterpiece, best quality, newest, absurdres, highres",
        negative=NOOB_NEG,
        prompt_style=(
            "用 danbooru 標籤，而且**照這個順序**："
            "`1girl, 角色名, 作品名, by 畫師, 特殊標籤, 一般標籤`。"
            "這是它訓練時的排法，照著寫差很多。年代標籤 `newest` 代表 2021-2024 的畫風。"
        ),
        sizes=SDXL_SIZES,
        default_size="832×1216 直式",
        nsfw_note=(
            "官方建議的負面詞裡本來有 `nsfw`，這裡拿掉了 —— 要成人內容不用再改設定。"
            "反過來想要全年齡就在提詞加 `safe`。"
        ),
        note=(
            "拿最新的 danbooru + e621 全量訓練，是 Illustrious 的再微調。"
            "**它認得 danbooru 的畫師標籤**（`by yukisame`），也認得幾乎所有 VTuber 角色 —— "
            "這兩件事 Pony 都做不到。授權：Fair AI Public License 1.0-SD，禁止商用。"
        ),
        extra_files=(SDXL_VAE,),
    ),
    ImageModel(
        id="illustrious",
        label="Illustrious XL — 動漫 / 插畫（NSFW 生態最大）",
        file=ModelFile(
            "OnomaAIResearch/Illustrious-xl-early-release-v0",
            "Illustrious-XL-v0.1.safetensors", "checkpoints", 6938040760,
        ),
        vram_gb=8,
        steps=28, cfg=6.0, sampler="euler_ancestral", scheduler="normal",
        clip_skip=-2,
        artist_form="by {tag}",
        # Base Illustrious's own card lists exactly six quality words - worst /
        # bad / average / good / best quality and masterpiece. The `amazing
        # quality, very aesthetic` string that used to be here is the WAI and
        # Animagine dialect, not this checkpoint's; it was not on any card.
        positive_prefix="masterpiece, best quality",
        # The card's own negative example, minus the four tags that would stop
        # this app doing things the user explicitly asked for: `comic`,
        # `monochrome`, `greyscale` and `multiple views` (they rule out the
        # manga and black-and-white recipes) and the censoring ones.
        negative=("worst quality, bad quality, low quality, lowres, displeasing, "
                  "very displeasing, bad anatomy, bad hands, scan artifacts, "
                  "signature, twitter username, jpeg artifacts, extra digits, "
                  "fewer digits, jaggy lines"),
        prompt_style=("用 danbooru 標籤，逗號分隔："
                      "`1girl, long hair, school uniform, sitting, from side`。"
                      "官方 card 另外提醒：`close-up`、`upside-down`、`cowboy shot` 這類構圖詞"
                      "不要濫用，會互相打架。品質詞它只認 worst / bad / average / good / "
                      "best quality 跟 masterpiece 這六個。"),
        sizes=SDXL_SIZES,
        nsfw_note="Illustrious 系的 LoRA 在 CivitAI 上最多，NSFW 題材涵蓋最廣。",
        note="CivitAI 上下載數最高的 NSFW 底模系列（WAI-illustrious 等都是它的微調）。",
        extra_files=(SDXL_VAE,),
    ),
    ImageModel(
        id="pony",
        label="Pony Diffusion V6 XL — 動漫 / 多元題材",
        file=ModelFile(
            "LyliaEngine/Pony_Diffusion_V6_XL",
            "ponyDiffusionV6XL_v6StartWithThisOne.safetensors", "checkpoints", 6938041050,
        ),
        vram_gb=8,
        steps=25, cfg=7.0, sampler="euler_ancestral", scheduler="normal",
        clip_skip=-2,
        # The full six-tag ladder, not the three-tag community shorthand. Pony's
        # own page: "you can still use score_9 but it has a much weaker effect
        # compared to full string."
        positive_prefix=("score_9, score_8_up, score_7_up, score_6_up, "
                         "score_5_up, score_4_up"),
        negative="score_6, score_5, score_4, " + ANIME_NEG,
        prompt_style="**開頭一定要有那串 `score_*`**（已自動加完整六個；官方說只用 `score_9` 效果差很多）。之後 danbooru 標籤和自然語句都吃得下。",
        sizes=SDXL_SIZES,
        nsfw_note="NSFW 生態僅次於 Illustrious，寫實向的 Pony 微調也很多。",
        note="那串 score_ 標籤是 Pony 特有的品質控制，不是裝飾。",
        extra_files=(SDXL_VAE,),
    ),
    ImageModel(
        id="juggernaut",
        label="Juggernaut XL v9 — 寫實照片風",
        file=ModelFile(
            "RunDiffusion/Juggernaut-XL-v9",
            "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors", "checkpoints", 7105348188,
        ),
        vram_gb=8,
        steps=30, cfg=5.0, sampler="dpmpp_2m", scheduler="karras",
        clip_skip=-1,
        tag_style="natural",
        positive_prefix="",
        negative=PHOTO_NEG,
        prompt_style="用自然句子描述場景與光線：`a woman standing by a window, soft morning light, 85mm portrait, shallow depth of field`。",
        sizes=SDXL_SIZES,
        nsfw_note="底模本身沒有內容過濾，但寫實 NSFW 通常要再加 LoRA。",
        note="CivitAI 上最多下載的寫實 SDXL。",
        extra_files=(SDXL_VAE,),
    ),
    # -- photoreal, adult-capable. These are the keyframe layer for a live-action
    # short drama: the anime checkpoints above cannot produce it, and Juggernaut
    # below is photoreal but not tuned for explicit anatomy. All four are
    # CivitAI-only, so downloading them needs an API key in the settings tab.
    #
    # File names, byte sizes and hashes were read from the CivitAI API on the
    # date each entry records, not typed from memory. What is NOT claimed here
    # is that any of them is "the best" - nothing in this project has generated
    # an image, and no independent benchmark for this exists.
    ImageModel(
        id="lustify",
        label="LUSTIFY! ZENITH v9 — 寫實成人（SDXL）",
        file=ModelFile("", "lustifyNSFWCheckpoint_zenithV9.safetensors",
                       "checkpoints", 6938143490),
        civitai_version=3045803,
        sha256="1A3ABF0BF48113EB",
        checked="2026-09-06",
        vram_gb=8,
        steps=30, cfg=5.0, sampler="dpmpp_2m", scheduler="karras",
        clip_skip=-1,
        tag_style="natural",
        negative=PHOTO_NEG,
        prompt_style=(
            "自然句子，先講人、再講動作、再講鏡頭與光線："
            "`a woman sitting on the edge of a bed, looking at the camera, "
            "warm lamp light, 50mm, shallow depth of field`。"
            "**不要**用 danbooru 標籤或 Pony 的 score 詞 —— 這個模型沒有那套詞彙。"
        ),
        sizes=SDXL_SIZES,
        default_size="832×1216 直式",
        nsfw_note="這個 checkpoint 本身就是為寫實成人內容微調的，不需要另外加 LoRA。",
        note=(
            "CivitAI 上下載量最高的寫實成人 SDXL 之一（查證當日 387k）。"
            "**注意版本**：這個條目鎖的是 SDXL 架構的 ZENITH v9；"
            "更新的 v10 換成 Krea 2 架構，尺寸、取樣參數和 LoRA 相容性都不一樣。"
            "授權以 CivitAI 該版本頁上的標示為準，不要套用 SDXL base 的授權。"
        ),
        extra_files=(SDXL_VAE,),
    ),
    ImageModel(
        id="biglust",
        label="Big Lust v1.6 — 寫實成人（SDXL）",
        file=ModelFile("", "bigLust_v16.safetensors", "checkpoints", 6938058338),
        civitai_version=1081768,
        sha256="4C1E096B9493DBB5",
        checked="2026-09-06",
        vram_gb=8,
        steps=30, cfg=5.0, sampler="dpmpp_2m", scheduler="karras",
        clip_skip=-1,
        tag_style="natural",
        negative=PHOTO_NEG,
        prompt_style="自然句子。跟 LUSTIFY 同一類，出來的臉和膚質走向不同，值得兩個都試。",
        sizes=SDXL_SIZES,
        default_size="832×1216 直式",
        nsfw_note="同樣是為寫實成人內容微調的底模。",
        note="另一條寫實成人 SDXL 路線。哪個比較合你的題材只能自己比，這裡不做排名。",
        extra_files=(SDXL_VAE,),
    ),
    ImageModel(
        id="cyberrealistic-pony",
        label="CyberRealistic Pony v18 — 寫實成人（Pony 底）",
        file=ModelFile("", "cyberrealisticPony_v180Coreshift.safetensors",
                       "checkpoints", 6938041288),
        civitai_version=2884631,
        sha256="1D580C1C3F3612FA",
        checked="2026-09-06",
        vram_gb=8,
        steps=30, cfg=5.5, sampler="dpmpp_2m", scheduler="karras",
        clip_skip=-2,
        # Pony-derived, so it keeps Pony's score ladder even though the output
        # is photoreal. Getting this wrong is the classic Pony mistake: without
        # the prefix the same prompt produces mush.
        positive_prefix="score_9, score_8_up, score_7_up",
        negative=PHOTO_NEG,
        prompt_style=(
            "**它是 Pony 微調，所以 score 詞要留著**（已自動加在前面），"
            "其餘用自然句子描述。Pony 底的構圖控制通常比純 SDXL 好，"
            "但它認不得畫師標籤。"
        ),
        tag_style="natural",
        sizes=SDXL_SIZES,
        default_size="832×1216 直式",
        nsfw_note="Pony 系本來就不迴避成人內容，加上這個微調是走寫實方向。",
        note=(
            "查證當日下載量 768k，是這幾個裡面最高的。"
            "Pony 底的代價是 CLIP skip -2 和 score 詞這兩個額外規矩。"
        ),
        extra_files=(SDXL_VAE,),
    ),
    ImageModel(
        id="epicrealism-xl",
        label="epiCRealism XL Pure — 寫實通用（SDXL）",
        file=ModelFile("", "epicrealismXL_pureFix.safetensors",
                       "checkpoints", 6938041144),
        civitai_version=2514955,
        sha256="DD21ADCC3A04A4A6",
        checked="2026-09-06",
        vram_gb=8,
        steps=30, cfg=4.5, sampler="dpmpp_2m", scheduler="karras",
        clip_skip=-1,
        tag_style="natural",
        negative=PHOTO_NEG,
        prompt_style="自然句子。走的是照片感而不是成人專項，適合非露骨的鋪陳鏡頭。",
        sizes=SDXL_SIZES,
        default_size="832×1216 直式",
        nsfw_note="通用寫實底模，露骨內容通常還是要靠 LoRA 或換上面那兩個。",
        note="一集裡大部分鏡頭其實是穿著衣服的，那些鏡頭用這個或 Juggernaut 就夠。",
        extra_files=(SDXL_VAE,),
    ),
    ImageModel(
        id="sdxl-base",
        label="SDXL 1.0 官方底模（乾淨基準）",
        file=ModelFile(
            "stabilityai/stable-diffusion-xl-base-1.0",
            "sd_xl_base_1.0.safetensors", "checkpoints", 6938078334,
        ),
        vram_gb=8,
        steps=30, cfg=7.0, sampler="dpmpp_2m", scheduler="karras",
        clip_skip=-1,
        tag_style="natural",
        negative=PHOTO_NEG,
        prompt_style="自然句子。這是未微調的官方底模，風格最中性，也最不擅長 NSFW。",
        sizes=SDXL_SIZES,
        note="拿來當基準或給 LoRA 當底，不是最好看的選擇。",
        extra_files=(SDXL_VAE,),
    ),
    # -- the newer families, each built from its official ComfyUI template ---
    # Graphs and defaults read off Comfy-Org/workflow_templates (templates/
    # image_z_image_turbo.json and image_anima_base_v1.json, fetched
    # 2026-11-13); file sizes from Hugging Face's own headers that day.
    ImageModel(
        id="z-image-turbo",
        label="Z-Image Turbo — 寫實／通用，8 步出圖（ComfyUI 官方範本最常用的文生圖）",
        file=ModelFile("Comfy-Org/z_image_turbo",
                       "split_files/diffusion_models/z_image_turbo_bf16.safetensors",
                       "diffusion_models", 12309866400),
        extra_files=(
            ModelFile("Comfy-Org/z_image_turbo", "split_files/text_encoders/qwen_3_4b.safetensors",
                      "text_encoders", 8044982048),
            ModelFile("Comfy-Org/z_image_turbo", "split_files/vae/ae.safetensors", "vae", 335304388),
        ),
        loader="unet", clip_type="lumina2",
        patches=(("ModelSamplingAuraFlow", {"shift": 3.0}),),
        latent_node="EmptySD3LatentImage", zero_negative=True,
        vram_gb=16,
        steps=8, cfg=1.0, sampler="res_multistep", scheduler="simple",
        tag_style="natural",
        negative="",
        prompt_style="自然句子，中文或英文都可以，越具體越好（人物、光線、鏡頭、氛圍）。不用品質標籤。",
        sizes=SDXL_SIZES,
        note=("20.7GB。蒸餾過的模型：8 步、CFG 1，所以負面提詞不起作用（官方範本也是把它歸零）。"
              "10GB 顯卡會一直搬權重，很慢 —— 建議用雲端 GPU。"),
        licence_note="Apache-2.0，可商用。",
        checked="2026-11-13",
    ),
    ImageModel(
        id="anima",
        label="Anima — 動漫，5.6GB，10GB 顯卡跑得動",
        file=ModelFile("circlestone-labs/Anima",
                       "split_files/diffusion_models/anima-base-v1.0.safetensors",
                       "diffusion_models", 4182218328),
        extra_files=(
            ModelFile("circlestone-labs/Anima", "split_files/text_encoders/qwen_3_06b_base.safetensors",
                      "text_encoders", 1192135096),
            ModelFile("circlestone-labs/Anima", "split_files/vae/qwen_image_vae.safetensors",
                      "vae", 253806246),
        ),
        loader="unet", clip_type="stable_diffusion",
        latent_node="EmptyLatentImage",
        controlnet_family="anima",
        vram_gb=8,
        steps=30, cfg=4.0, sampler="euler", scheduler="simple",
        tag_style="danbooru",
        # The model card: "Prefix artist with @ ... The effect will be very
        # weak if you don't." Spaces, not underscores (prompt_tag does both).
        artist_form="@{tag}",
        # The template's own negative, verbatim.
        negative="worst quality, low quality, score_1, score_2, score_3, blurry, jpeg artifacts, sepia",
        prompt_style=("標籤或自然句子都可以。標籤用小寫、空格代替底線；畫師前面一定要加 @（例如 `@wanke`），"
                      "不加效果很弱。權重要比 SDXL 開得重，例如 `(chibi:2)`。"),
        sizes=SDXL_SIZES,
        nsfw_note=("原生支援：訓練時有分級標籤 `safe`、`sensitive`、`nsfw`、`explicit`，"
                   "寫在提詞最前面就能指定。官方建議的開頭有 `safe`，這裡沒有自動加。"),
        note=("官方另有一支 turbo LoRA（anima-turbo-lora-v0.2，8 步、CFG 1），"
              "可以在 LoRA 分頁下載後勾起來用。構圖參考圖用 Anima 專用的 ControlNet-LLLite"
              "（線稿、萬用、深度、姿勢、塗鴉），在「模型」分頁下載。"),
        licence_note="circlestone-labs 非商用授權：只能個人／非商業使用。",
        checked="2026-11-13",
    ),
    # MOSS-Image (OpenMOSS, Apache-2.0) and Kromoss, its full community
    # fine-tune by the author of Chroma. Graph and defaults from the official
    # templates image_moss_image_t2i.json / image_moss_image_base_t2i.json
    # (comfyui-workflow-templates 0.11.139), checked against a real ComfyUI
    # 0.49.2 on 2026-12-18. The templates' optional prompt upsampler and
    # skip-layer guidance are off here (the second is off there by default too).
    ImageModel(
        id="moss-image",
        label="MOSS-Image — 寫實和動漫都行，圖上的中英文字排得好（5B，Apache-2.0）",
        file=ModelFile("Comfy-Org/MOSS-Image", "diffusion_models/moss_image_sft_int8_convrot.safetensors",
                       "diffusion_models", 5413698958),
        extra_files=(MOSS_TEXT_ENCODER, MOSS_VAE),
        loader="unet", clip_type="moss_image",
        latent_node="EmptyFlux2LatentImage",
        vram_gb=10,
        steps=25, cfg=2.5, sampler="er_sde", scheduler="simple",
        tag_style="natural",
        # The template's documented negative, minus its leading `nsfw`: this
        # app has no content filter, and silently negating a request is worse
        # than a plain default (same reasoning as NOOB_NEG).
        negative="worst quality, bad anatomy, watermark, jpeg artifact",
        prompt_style=("完整的句子，英文最好（官方說訓練資料以英文為主），中文也可以；"
                      "也吃標籤。要畫在圖上的字用引號寫出來，換行用 \\n。"),
        sizes=SDXL_SIZES,
        nsfw_note=("官方建議的負面提詞裡有 `nsfw`，這裡拿掉了。模型卡沒有寫內容限制；"
                   "CivitAI 上它最新的 LoRA 約六成帶成人內容。"),
        note=("約 13GB：主模型 5.4GB（int8）＋文字編碼器 7.3GB＋VAE。10GB 卡會把文字編碼器移到記憶體，"
              "算提詞那一下比較慢，生圖本身跑得動。官方範本裡的「提詞擴寫」沒有放進來。"),
        licence_note="Apache-2.0，可商用。",
        checked="2026-12-18",
    ),
    ImageModel(
        id="kromoss",
        label="Kromoss — MOSS-Image 的社群全量微調（Chroma 作者），可配 8 步加速 LoRA",
        file=ModelFile("lodestones/Kromoss", "diffusion_models/kromoss_int8_convrot_OPD-priming.safetensors",
                       "diffusion_models", 5413698958),
        extra_files=(MOSS_TEXT_ENCODER, MOSS_VAE),
        loader="unet", clip_type="moss_image",
        latent_node="EmptyFlux2LatentImage",
        vram_gb=10,
        # Kromoss is a MOSS-Image-Base fine-tune and a drop-in for it, so the
        # Base template's settings apply.
        steps=25, cfg=2.5, sampler="er_sde", scheduler="simple",
        tag_style="natural",
        negative="worst quality, bad anatomy, watermark, jpeg artifact",
        prompt_style="跟 MOSS-Image 一樣：完整的句子，英文最好，也吃標籤。",
        sizes=SDXL_SIZES,
        nsfw_note="模型卡沒有寫內容限制。它的作者的上一個模型 Chroma，是社群最常拿來畫成人內容的底模之一。",
        note=("文字編碼器和 VAE 跟 MOSS-Image 共用，兩個都裝只多 5.4GB。"
              "作者附了 8 步加速 LoRA：在 LoRA 分頁貼 https://huggingface.co/lodestones/Kromoss ，"
              "選 experimental/opd-priming-8-steps-dmd-lora_cfg-static_46000.safetensors，"
              "用的時候步數 8、CFG 1、取樣器 euler、排程 simple。"),
        licence_note="Apache-2.0，可商用。",
        checked="2026-12-18",
    ),
    # Qwen-Image 2.1 Edit: change a picture by instruction, with the picture
    # itself as the reference - the most used template in ComfyUI's index
    # (image_qwen_image_2_1_image_edit, 15644 uses, 2026-09-20). Built from
    # that template with its optional 9B prompt enhancer left out (off by
    # default there too), which saves a 9.5GB download.
    ImageModel(
        id="qwen-image-edit",
        label="Qwen-Image 2.1 Edit — 用一句話改圖（換衣服、換背景、加東西），原圖的人和畫風保留",
        file=ModelFile("Comfy-Org/Qwen-Image-2.1", "diffusion_models/qwen_image_2.1_int8_convrot.safetensors",
                       "diffusion_models", 7256783064),
        extra_files=(
            ModelFile("Comfy-Org/Qwen-Image-2.1", "text_encoders/qwen3vl_8b_int8_convrot.safetensors",
                      "text_encoders", 9350798360),
            ModelFile("Comfy-Org/Qwen-Image-2.1", "vae/qwen_image_2.1_vae_bf16.safetensors",
                      "vae", 675509688),
        ),
        loader="qwen_edit", clip_type="qwen_image", zero_negative=True,
        vram_gb=24,
        steps=25, cfg=1.0, sampler="euler", scheduler="simple",
        tag_style="natural",
        negative="",
        prompt_style=("寫「要怎麼改」，不是描述整張圖：例如「把她的衣服換成紅色洋裝」「背景換成夜晚的東京街頭」。"
                      "中文英文都可以。"),
        sizes=SDXL_SIZES,
        note=("編輯模式：「以圖生圖」那裡放要改的圖（必要）；「參考圖」那裡可以再放一張（例如要換上的衣服）。"
              "輸出尺寸跟著原圖比例走。17.3GB，建議 24GB 以上顯卡，10GB 卡請用雲端 GPU。"),
        licence_note="Qwen Research License：只限研究或評估用途，不能商用。",
        checked="2026-11-13",
    ),
]

BY_ID = {m.id: m for m in IMAGE_MODELS}


def get(model_id: str) -> ImageModel | None:
    return BY_ID.get(model_id)


CUSTOM_PREFIX = "custom:"


def custom_model(filename: str) -> ImageModel:
    """Wrap a checkpoint the user installed themselves (e.g. from CivitAI).

    We know nothing about it beyond the filename, so it gets neutral SDXL
    defaults and says so, rather than silently applying Pony's score tags or
    Illustrious's CLIP skip to a checkpoint that wants neither.
    """
    return ImageModel(
        id=CUSTOM_PREFIX + filename,
        label=f"（自己裝的）{filename}",
        file=ModelFile("", filename, "checkpoints", 0),
        steps=28, cfg=6.0, sampler="dpmpp_2m", scheduler="karras", clip_skip=-1,
        negative=ANIME_NEG,
        prompt_style=(
            "這是你自己裝的底模，我不知道它的習慣。"
            "動漫系通常要 danbooru 標籤 + CLIP skip -2；寫實系用自然句子 + CLIP skip -1。"
            "去它的 CivitAI 頁面看作者建議的參數。"
        ),
        sizes=SDXL_SIZES,
        note="用中性的 SDXL 預設值。參數請照該模型作者的建議自己調。",
        extra_files=(),
    )


def resolve(model_id: str, installed: list[str] | None = None) -> ImageModel | None:
    """A catalogue model, or a user-installed checkpoint by filename."""
    if model_id.startswith(CUSTOM_PREFIX):
        name = model_id[len(CUSTOM_PREFIX):]
        if installed is not None and name not in installed:
            return None
        return custom_model(name)
    return BY_ID.get(model_id)


# CivitAI baseModel strings that match SDXL-architecture checkpoints, so the
# LoRA browser can filter to things that will actually load.
CIVITAI_BASES = {
    "noobai": ("NoobAI", "Illustrious"),
    "illustrious": ("Illustrious", "NoobAI"),
    "pony": ("Pony",),
    "juggernaut": ("SDXL 1.0", "SDXL Lightning"),
    "sdxl-base": ("SDXL 1.0", "SDXL Lightning"),
    # The photoreal line. Which base a LoRA was trained on is not cosmetic:
    # a Pony LoRA will not load on a plain SDXL checkpoint, and CyberRealistic
    # Pony is Pony-derived however photoreal its output looks.
    "lustify": ("SDXL 1.0", "SDXL Lightning"),
    "biglust": ("SDXL 1.0", "SDXL Lightning"),
    "epicrealism-xl": ("SDXL 1.0", "SDXL Lightning"),
    "cyberrealistic-pony": ("Pony",),
    # The newer families, by the names CivitAI's API used on 2026-11-13.
    "z-image-turbo": ("ZImageTurbo",),
    "anima": ("Anima",),
    # Kromoss is a MOSS-Image fine-tune; CivitAI files both under one name
    # (as its API spelled it on 2026-12-18).
    "moss-image": ("MOSS Image",),
    "kromoss": ("MOSS Image",),
    # CivitAI files Qwen-Image LoRAs, edit ones included, under one base name.
    "qwen-image-edit": ("Qwen",),
}
CIVITAI_BASES_LOOSE = ("SDXL 1.0", "Illustrious", "Pony", "NoobAI", "SDXL Lightning")


# What every knob does, in one sentence each, shown next to the control.
HELP = {
    "steps": "畫幾次。20～30 是甜蜜點；再高多半只是變慢，不會更好看。",
    "cfg": "多聽話。低=有創意但可能跑題，高=照著寫但容易僵硬、顏色過飽和。",
    "sampler": "去噪的演算法。`euler_ancestral` 適合動漫、每次變化大；`dpmpp_2m` 穩定、適合寫實。",
    "scheduler": "配合 sampler 的噪聲排程。動漫用 `normal`，寫實用 `karras`。",
    "size": "SDXL 是在約 100 萬像素上訓練的，偏離太多會出現雙頭、肢體重複。用清單裡的比例最穩。",
    "batch": "一次生幾張。同一組設定不同種子，用來一次挑好的。越多越吃顯存。",
    "seed": "隨機起點。固定同一個 seed + 同樣設定 = 同一張圖。`-1` 是每次隨機。",
    "clip_skip": "跳過文字編碼器最後幾層。動漫模型（Pony / Illustrious）習慣 -2，寫實模型用 -1。",
    "denoise": "重畫多少。只有「以圖生圖」時才有意義：0.3=只改材質，0.5～0.6=保構圖換風格，0.8 以上≈重畫。",
    "hires": "先小圖再放大重畫一次，細節更好但時間大約多一倍。手和臉會明顯改善。",
    "hires_denoise": "放大後那一次要重畫多少。0.4～0.5 最安全；超過 0.6 構圖會跑掉。",
    "hires_steps": "放大那一次跑幾步。留 0 就跟上面一樣；想省時間可以設成一半。",
    "hires_upscaler": "放大的方式。用放大模型比純拉大清楚很多，但要先在「模型」分頁下載一個。",
    "upscaler": "生完之後直接放大成品，不重畫。快、絕對不會改構圖，但也不會多出新細節。",
    "lora": "外掛的畫風／角色／題材模型。強度 0.6～1.0，一次加一支比較好抓。",
    "lora_clip": "LoRA 對「文字理解」的影響力，通常和左邊一樣。畫風 LoRA 把它調低一點，可以避免它蓋掉你的提詞。",
    "prefix": "這個底模習慣的品質標籤，會自動加在你的提詞最前面。取消勾選就不加。",
    "init": "放一張圖進來就變成「以圖生圖」：照著這張的構圖重畫。要改多少看下面的「重畫強度」。",
    "freeu": "免費的畫質補丁，不用下載也不太花時間。通常讓細節更立體，但偶爾會讓顏色變重 —— 覺得怪就關掉。",
    "pag": "另一種畫質補丁，對「構圖崩掉、手畫壞」特別有效，代價是生成時間大約多一倍。建議值 3。",
    "rescale_cfg": "CFG 開很高時用來救回過飽和的顏色。CFG 沒開很高就不用動。0.7 是常見值。",
    "tiled_vae": "把最後解碼的步驟切成小塊做。畫大圖時顯存不夠會在最後一刻爆掉，開這個就能過關，只是慢一點。",
    "wildcards": "提詞裡寫 `{紅|藍|綠}` 就會每張隨機挑一個，一次生 8 張＝8 種變化。",
}


# -- IP-Adapter: a reference picture instead of a LoRA ------------------------
# From cubiq/ComfyUI_IPAdapter_plus's own README (the installation list, read
# 2026-11-13): the SDXL "plus" adapter and the ViT-H image encoder it needs,
# which has to be saved under exactly this name. Sizes from Hugging Face's
# headers that day. Apache-2.0 (h94/IP-Adapter model card). The FaceID models
# on the same list are deliberately not offered: their whole purpose is to
# copy a particular person's face, which this app does not do.
IPADAPTER_FILE = ModelFile("h94/IP-Adapter", "sdxl_models/ip-adapter-plus_sdxl_vit-h.safetensors",
                           "ipadapter", 847517512)
IPADAPTER_VISION = ModelFile("h94/IP-Adapter", "models/image_encoder/model.safetensors",
                             "clip_vision", 2528373448,
                             save_as="CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors")
IPADAPTER_FILES = (IPADAPTER_FILE, IPADAPTER_VISION)
# What to take from the reference -> the node's own `weight_type` names
# (IPAdapterPlus.py WEIGHT_TYPES), and one line saying what it does.
IPADAPTER_MODES = {
    "style": ("style transfer", "只學畫風（顏色、筆觸、質感），畫什麼照你的提詞"),
    "composition": ("composition", "只學構圖（位置、姿勢、取景），畫風照底模"),
    "both": ("style and composition", "畫風和構圖都學，內容照提詞"),
    "all": ("linear", "全部都學（最像原圖，但提詞的影響會變小）"),
}


@dataclass
class ImageSettings:
    """Every knob for one image job.

    One dataclass rather than twenty keyword arguments threaded through the API
    handler and the job runner, because those two used to read and write the
    same settings dict independently and could drift apart silently.
    """

    steps: int = 28
    cfg: float = 6.0
    sampler: str = "dpmpp_2m"
    scheduler: str = "karras"
    clip_skip: int = -1
    batch: int = 1
    denoise: float = 1.0
    # (name, strength_model, strength_clip)
    loras: list[tuple[str, float, float]] = field(default_factory=list)
    # Second diffusion pass at a higher resolution.
    hires_scale: float = 0.0
    hires_denoise: float = 0.45
    hires_steps: int = 0  # 0 = same as the main pass
    hires_upscaler: str = ""  # "" = latent upscale; else an upscale_models file
    # Plain enlargement of the finished image, no re-diffusion.
    upscaler: str = ""
    # Keep a reference picture's composition and redraw its contents. The
    # control picture itself is passed per call, not stored here, because a
    # comic page needs a different one for every panel.
    controlnet: str = ""            # a file in models/controlnet
    controlnet_strength: float = 0.75
    controlnet_start: float = 0.0
    controlnet_end: float = 0.75
    controlnet_preprocess: str = "canny"   # canny | none
    controlnet_low: float = 0.4
    controlnet_high: float = 0.8
    controlnet_union_type: str = ""  # "" = ask the catalogue what this model wants
    # Quality patches, all off by default.
    # IP-Adapter: a reference picture as a one-off LoRA. "" = off, otherwise a
    # key of IPADAPTER_MODES (what to take from the picture).
    ipadapter: str = ""
    ipadapter_weight: float = 0.8
    ipadapter_end: float = 1.0
    freeu: bool = False
    pag: float = 0.0
    rescale_cfg: float = 0.0
    tiled_vae: bool = False
    tile_size: int = 512

    @classmethod
    def from_dict(cls, raw: dict) -> "ImageSettings":
        """Tolerant of missing and legacy keys, so old history still replays."""
        known = {f.name: f for f in fields(cls)}
        out = cls()
        for key, value in (raw or {}).items():
            if key not in known or value is None:
                continue
            if key == "loras":
                out.loras = [normalize_lora(entry) for entry in value or []]
                continue
            current = getattr(out, key)
            try:
                setattr(out, key, type(current)(value) if not isinstance(current, bool)
                        else bool(value))
            except (TypeError, ValueError):
                pass
        return out

    def to_dict(self) -> dict:
        return {
            **{f.name: getattr(self, f.name) for f in fields(self) if f.name != "loras"},
            "loras": [list(entry) for entry in self.loras],
        }


def normalize_lora(entry) -> tuple[str, float, float]:
    """Accept (name, strength) from older records as well as the 3-tuple form."""
    if isinstance(entry, dict):
        name = str(entry.get("name", ""))
        model_s = float(entry.get("strength", entry.get("strength_model", 0.8)))
        clip_s = float(entry.get("strength_clip", model_s))
        return name, model_s, clip_s
    parts = list(entry)
    name = str(parts[0])
    model_s = float(parts[1]) if len(parts) > 1 else 0.8
    clip_s = float(parts[2]) if len(parts) > 2 else model_s
    return name, model_s, clip_s


class _ControlNet:
    """The ControlNet half of a graph, built once and applied many times.

    The model is loaded by a single node no matter how many panels use it - a
    nine-panel page must not load 2.5GB nine times - while each panel gets its
    own hint image and its own apply node, because the whole point is that each
    panel keeps *its own* composition.

    An instance is only ever created when the graph can actually carry it; the
    callers hold `None` otherwise, so every call site reads the same way.
    """

    def __init__(self, add, supported, settings: "ImageSettings") -> None:
        self.add = add
        self.supported = supported
        self.settings = settings
        node = add(
            "ControlNetLoader", {"control_net_name": settings.controlnet}, "ControlNet"
        )
        link: list = [node, 0]
        # The union models carry every control type in one file and have to be
        # told which one is meant. A plain ControlNet has no such input, so
        # setting it would make the graph invalid - hence asking the catalogue.
        known = controlnets.by_name(settings.controlnet)
        want = settings.controlnet_union_type or (
            known.union_type if known and known.union else ""
        )
        if want and want in controlnets.UNION_TYPES and supported("SetUnionControlNetType"):
            link = [add("SetUnionControlNetType",
                        {"control_net": link, "type": want}, "ControlNet type"), 0]
        self.link = link

    @staticmethod
    def usable(settings: "ImageSettings", supported) -> bool:
        return bool(
            settings.controlnet
            and supported("ControlNetLoader")
            and supported("ControlNetApplyAdvanced")
            and supported("LoadImage")
        )

    def apply(self, positive: list, negative: list, image_name: str,
              width: int, height: int, tag: str = "") -> tuple[list, list]:
        """Route one panel's conditioning through its own hint image."""
        if not image_name:
            return positive, negative
        s = self.settings
        loaded = self.add("LoadImage", {"image": image_name}, f"Control source{tag}")
        # The hint has to be the size of the thing being drawn, or the outlines
        # land in the wrong place and the result is a smeared double exposure.
        hint: list = [self.add(
            "ImageScale",
            {"image": [loaded, 0], "upscale_method": "lanczos",
             "width": width, "height": height, "crop": "center"},
            f"Fit control{tag}",
        ), 0]
        if s.controlnet_preprocess == "canny" and self.supported("Canny"):
            low = max(0.01, min(s.controlnet_low, 0.99))
            high = max(low + 0.01, min(s.controlnet_high, 0.99))
            hint = [self.add(
                "Canny",
                {"image": hint, "low_threshold": round(low, 2),
                 "high_threshold": round(high, 2)},
                f"Edges{tag}",
            ), 0]
        applied = self.add(
            "ControlNetApplyAdvanced",
            {
                "positive": positive, "negative": negative, "control_net": self.link,
                "image": hint,
                "strength": round(max(0.0, min(s.controlnet_strength, 2.0)), 2),
                "start_percent": round(max(0.0, min(s.controlnet_start, 1.0)), 3),
                "end_percent": round(max(0.0, min(s.controlnet_end, 1.0)), 3),
            },
            f"Apply ControlNet{tag}",
        )
        return [applied, 0], [applied, 1]


def _anima_lllite(add, supported, settings: "ImageSettings", model_link: list, image_name: str,
                  width: int, height: int) -> list:
    """Anima's ControlNet-LLLite: a patch on the model, guided by one picture.

    Nodes and order from the official image_anima_lllite_* templates: the
    hint is fitted to the canvas, and for line work it is Canny edges turned
    black-on-white with ImageInvert, as kohya's conditioning images are.
    """
    s = settings
    if not (supported("ModelPatchLoader") and supported("AnimaLLLiteApply")):
        raise ValueError("這個 ComfyUI 太舊，沒有 Anima 的 ControlNet-LLLite 節點。更新 ComfyUI（0.49 以上）。")
    patch = add("ModelPatchLoader", {"name": s.controlnet}, "ControlNet-LLLite")
    loaded = add("LoadImage", {"image": image_name}, "Control source")
    hint: list = [add("ImageScale", {"image": [loaded, 0], "upscale_method": "lanczos",
                                     "width": width, "height": height, "crop": "center"},
                      "Fit control"), 0]
    if s.controlnet_preprocess == "canny" and supported("Canny") and supported("ImageInvert"):
        low = max(0.01, min(s.controlnet_low, 0.99))
        high = max(low + 0.01, min(s.controlnet_high, 0.99))
        edges = add("Canny", {"image": hint, "low_threshold": round(low, 2),
                              "high_threshold": round(high, 2)}, "Edges")
        hint = [add("ImageInvert", {"image": [edges, 0]}, "Lines on white"), 0]
    applied = add("AnimaLLLiteApply", {
        "model": model_link, "model_patch": [patch, 0], "image": hint,
        "strength": round(max(0.0, min(s.controlnet_strength, 2.0)), 2),
        "start_percent": round(max(0.0, min(s.controlnet_start, 1.0)), 3),
        "end_percent": round(max(0.0, min(s.controlnet_end, 1.0)), 3),
    }, "Apply ControlNet-LLLite")
    return [applied, 0]


def defaults_for(model: ImageModel) -> ImageSettings:
    return ImageSettings(
        steps=model.steps, cfg=model.cfg, sampler=model.sampler,
        scheduler=model.scheduler, clip_skip=model.clip_skip,
    )


def build_comic(
    model: ImageModel,
    settings: ImageSettings,
    *,
    panels: list[tuple],
    negative: str,
    seed: int,
    available_nodes: set[str] | None = None,
    filename_prefix: str = "comic/out",
) -> dict:
    """One graph that renders every panel of a page, each at its own size.

    A panel is `(prompt, width, height)`, or `(prompt, width, height, control)`
    where `control` names an image already uploaded to ComfyUI. That fourth
    slot is how a restaged page keeps the original's shot composition: each
    panel is guided by the crop it was measured from.

    Panels are separate branches with their own SaveImage rather than one
    batched latent, for two reasons: a batch forces every image to the same
    dimensions, and a page wants a tall panel next to a wide one; and ImageBatch
    could not stitch them afterwards anyway. Each panel therefore lands as its
    own file and the page is assembled from those.

    Everything before the sampler - checkpoint, LoRAs, patches, CLIP skip - is
    built once and shared, so N panels cost one model load, not N.
    """
    nodes: dict[str, dict] = {}
    n = 0
    have = available_nodes

    def add(class_type: str, inputs: dict, title: str = "") -> str:
        nonlocal n
        n += 1
        nodes[str(n)] = {
            "class_type": class_type,
            "inputs": inputs,
            "_meta": {"title": title or class_type},
        }
        return str(n)

    def supported(class_type: str) -> bool:
        return have is None or class_type in have

    ckpt = add("CheckpointLoaderSimple", {"ckpt_name": model.file.name}, "Checkpoint")
    model_link: list = [ckpt, 0]
    clip_link: list = [ckpt, 1]
    vae_link: list = [ckpt, 2]

    for name, strength_model, strength_clip in settings.loras:
        node = add(
            "LoraLoader",
            {
                "model": model_link, "clip": clip_link, "lora_name": name,
                "strength_model": strength_model, "strength_clip": strength_clip,
            },
            f"LoRA {name}",
        )
        model_link, clip_link = [node, 0], [node, 1]

    if settings.freeu and supported("FreeU_V2"):
        node = add("FreeU_V2", {"model": model_link, "b1": 1.3, "b2": 1.4,
                                "s1": 0.9, "s2": 0.2}, "FreeU v2")
        model_link = [node, 0]
    if settings.pag > 0 and supported("PerturbedAttentionGuidance"):
        node = add("PerturbedAttentionGuidance",
                   {"model": model_link, "scale": round(settings.pag, 2)}, "PAG")
        model_link = [node, 0]
    if settings.rescale_cfg > 0 and supported("RescaleCFG"):
        node = add("RescaleCFG",
                   {"model": model_link,
                    "multiplier": round(min(settings.rescale_cfg, 1.0), 2)}, "Rescale CFG")
        model_link = [node, 0]

    if settings.clip_skip < -1:
        node = add("CLIPSetLastLayer",
                   {"clip": clip_link, "stop_at_clip_layer": settings.clip_skip}, "CLIP skip")
        clip_link = [node, 0]

    if supported("VAELoader") and any(f.folder == "vae" for f in model.extra_files):
        vae_name = next(f.name for f in model.extra_files if f.folder == "vae")
        vae_link = [add("VAELoader", {"vae_name": vae_name}, "VAE (fp16 fix)"), 0]

    neg = add("CLIPTextEncode", {"clip": clip_link, "text": negative}, "Negative")
    can_upscale = supported("UpscaleModelLoader") and supported("ImageUpscaleWithModel")

    # One loader for the whole page; the per-panel apply nodes come later.
    control = (
        _ControlNet(add, supported, settings)
        if _ControlNet.usable(settings, supported)
        and any(len(p) > 3 and p[3] for p in panels)
        else None
    )

    for index, panel in enumerate(panels):
        text, width, height = panel[0], panel[1], panel[2]
        control_image = str(panel[3]) if len(panel) > 3 and panel[3] else ""
        tag = f" P{index + 1}"
        pos = add("CLIPTextEncode", {"clip": clip_link, "text": text}, f"Prompt{tag}")
        pos_link: list = [pos, 0]
        neg_link: list = [neg, 0]
        if control is not None:
            pos_link, neg_link = control.apply(
                pos_link, neg_link, control_image, width, height, tag
            )
        latent = add("EmptyLatentImage",
                     {"width": width, "height": height, "batch_size": 1}, f"Latent{tag}")
        # Each panel gets its own seed so a page is not four variations of one
        # composition, but a fixed page seed still reproduces the whole page.
        sampled = add(
            "KSampler",
            {
                "model": model_link, "seed": seed + index, "steps": settings.steps,
                "cfg": settings.cfg, "sampler_name": settings.sampler,
                "scheduler": settings.scheduler, "positive": pos_link,
                "negative": neg_link, "latent_image": [latent, 0], "denoise": 1.0,
            },
            f"Sample{tag}",
        )
        if settings.tiled_vae and supported("VAEDecodeTiled"):
            decoded = add(
                "VAEDecodeTiled",
                {"samples": [sampled, 0], "vae": vae_link,
                 "tile_size": max(64, settings.tile_size), "overlap": 64,
                 "temporal_size": 64, "temporal_overlap": 8},
                f"Decode{tag}",
            )
        else:
            decoded = add("VAEDecode", {"samples": [sampled, 0], "vae": vae_link},
                          f"Decode{tag}")
        link: list = [decoded, 0]
        if settings.upscaler and can_upscale:
            loader = add("UpscaleModelLoader", {"model_name": settings.upscaler},
                         f"Upscale model{tag}")
            link = [add("ImageUpscaleWithModel",
                        {"upscale_model": [loader, 0], "image": link}, f"Upscale{tag}"), 0]
        # Zero-padded so the panels sort back into page order on disk.
        add("SaveImage",
            {"images": link, "filename_prefix": f"{filename_prefix}-p{index + 1:02d}"},
            f"Save{tag}")

    return nodes


def build(
    model: ImageModel,
    settings: ImageSettings,
    *,
    prompt: str | list[str],
    negative: str,
    seed: int,
    width: int,
    height: int,
    init_image: str = "",
    control_image: str = "",
    reference_image: str = "",
    use_vae: bool = True,
    available_nodes: set[str] | None = None,
    filename_prefix: str = "img/out",
) -> dict:
    """SDXL graph: text-to-image or image-to-image, with optional hi-res and upscale.

    The shape is the one every ComfyUI SDXL workflow converges on, assembled in
    code so the knobs stay data:

        checkpoint -> LoRA chain -> patches -> KSampler -> [hi-res] -> decode
                                 -> CLIP skip -> two CLIPTextEncode
        latent: EmptyLatentImage, or VAEEncode of an uploaded image

    `prompt` may be a list, one entry per image. That is how wildcards earn
    their keep: a batch of four with `{red|blue|green}` needs four *different*
    prompts, and a single batched latent can only carry one. When the list has
    more than one distinct entry the graph forks into one sampler per image and
    the results are stitched back together with ImageBatch; the plain batched
    latent is kept for the ordinary case because it is faster.
    """
    nodes: dict[str, dict] = {}
    n = 0
    have = available_nodes

    def add(class_type: str, inputs: dict, title: str = "") -> str:
        nonlocal n
        n += 1
        nodes[str(n)] = {
            "class_type": class_type,
            "inputs": inputs,
            "_meta": {"title": title or class_type},
        }
        return str(n)

    def supported(class_type: str) -> bool:
        return have is None or class_type in have

    if model.loader == "qwen_edit":
        return _build_qwen_edit(model, settings, add, prompt=prompt, seed=seed,
                                init_image=init_image, reference_image=reference_image,
                                supported=supported, filename_prefix=filename_prefix,
                                nodes=nodes)
    unet_family = model.loader == "unet"
    if unet_family:
        # The newer families: three files, three loaders, as in their templates.
        unet = add("UNETLoader", {"unet_name": model.file.name, "weight_dtype": "default"},
                   "Diffusion model")
        clip = add("CLIPLoader", {"clip_name": model.extra("text_encoders"),
                                  "type": model.clip_type, "device": "default"}, "Text encoder")
        vae = add("VAELoader", {"vae_name": model.extra("vae")}, "VAE")
        model_link, clip_link, vae_link = [unet, 0], [clip, 0], [vae, 0]
    else:
        ckpt = add("CheckpointLoaderSimple", {"ckpt_name": model.file.name}, "Checkpoint")
        model_link, clip_link, vae_link = [ckpt, 0], [ckpt, 1], [ckpt, 2]

    wanted = controlnets.family_of(settings.controlnet) if settings.controlnet else ""
    if control_image and not unet_family and wanted and wanted != "sdxl":
        raise ValueError(f"{settings.controlnet} 是 Anima 專用的 ControlNet-LLLite，SDXL 系底模用不了。")
    if control_image and unet_family:
        if not model.controlnet_family:
            raise ValueError(f"{model.label} 沒有對應的 ControlNet。拿掉構圖參考圖，或換一個底模。")
        if wanted != model.controlnet_family:
            raise ValueError(f"{settings.controlnet or '（沒選）'} 不是 {model.label.split('—')[0].strip()} "
                             "用的 ControlNet，請在「構圖參考」選它專用的那幾支。")
        # A model patch, not a conditioning: straight after the loader and
        # before any LoRA, the order of the official image_anima_lllite_*
        # templates. One hint drives the whole batch.
        model_link = _anima_lllite(add, supported, settings, model_link, control_image, width, height)

    # LoRAs affect both the model and the text encoder, so LoraLoader (not the
    # model-only variant used for video) is the right node here. The two
    # strengths are separate on purpose: style LoRAs often want a weaker CLIP
    # side so they do not hijack the wording of the prompt.
    for name, strength_model, strength_clip in settings.loras:
        node = add(
            "LoraLoader",
            {
                "model": model_link,
                "clip": clip_link,
                "lora_name": name,
                "strength_model": strength_model,
                "strength_clip": strength_clip,
            },
            f"LoRA {name}",
        )
        model_link, clip_link = [node, 0], [node, 1]

    for patch_class, patch_inputs in model.patches:
        patched = add(patch_class, {"model": model_link, **patch_inputs}, patch_class)
        model_link = [patched, 0]

    if settings.ipadapter and reference_image:
        if unet_family or settings.ipadapter not in IPADAPTER_MODES:
            raise ValueError(f"{model.label} 不能用 IP-Adapter 參考圖（只支援 SDXL 系底模）。")
        # After the LoRAs, before the SDXL patches - the order in the node
        # pack's own example workflows.
        adapter = add("IPAdapterModelLoader", {"ipadapter_file": IPADAPTER_FILE.name}, "IP-Adapter")
        vision = add("CLIPVisionLoader", {"clip_name": IPADAPTER_VISION.name}, "Image encoder")
        reference = add("LoadImage", {"image": reference_image}, "Reference picture")
        patched = add("IPAdapterAdvanced", {
            "model": model_link, "ipadapter": [adapter, 0], "image": [reference, 0],
            "weight": round(max(0.0, min(settings.ipadapter_weight, 2.0)), 2),
            "weight_type": IPADAPTER_MODES[settings.ipadapter][0],
            "combine_embeds": "concat", "start_at": 0.0,
            "end_at": round(max(0.1, min(settings.ipadapter_end, 1.0)), 2),
            "embeds_scaling": "V only", "clip_vision": [vision, 0],
        }, "IP-Adapter: " + settings.ipadapter)
        model_link = [patched, 0]

    # Model patches, in the order the ComfyUI examples chain them. All three
    # are UNet tricks tuned on SDXL; the newer families are transformers.
    if settings.freeu and supported("FreeU_V2") and not unet_family:
        patched = add(
            "FreeU_V2",
            {"model": model_link, "b1": 1.3, "b2": 1.4, "s1": 0.9, "s2": 0.2},
            "FreeU v2",
        )
        model_link = [patched, 0]
    if not unet_family and settings.pag > 0 and supported("PerturbedAttentionGuidance"):
        patched = add(
            "PerturbedAttentionGuidance",
            {"model": model_link, "scale": round(settings.pag, 2)},
            "PAG",
        )
        model_link = [patched, 0]
    if not unet_family and settings.rescale_cfg > 0 and supported("RescaleCFG"):
        patched = add(
            "RescaleCFG",
            {"model": model_link, "multiplier": round(min(settings.rescale_cfg, 1.0), 2)},
            "Rescale CFG",
        )
        model_link = [patched, 0]

    if settings.clip_skip < -1 and not unet_family:
        clip_node = add(
            "CLIPSetLastLayer",
            {"clip": clip_link, "stop_at_clip_layer": settings.clip_skip},
            "CLIP skip",
        )
        clip_link = [clip_node, 0]

    if use_vae and supported("VAELoader") and not unet_family:
        if any(f.folder == "vae" for f in model.extra_files):
            vae_name = next(f.name for f in model.extra_files if f.folder == "vae")
            vae_node = add("VAELoader", {"vae_name": vae_name}, "VAE (fp16 fix)")
            vae_link = [vae_node, 0]

    batch = max(1, min(settings.batch, 16))
    texts = [prompt] if isinstance(prompt, str) else list(prompt) or [""]
    texts = texts[:batch]
    # One branch per distinct prompt; the last one carries any leftover images.
    forked = len(set(texts)) > 1
    if not forked:
        texts = texts[:1]

    neg = (None if model.zero_negative
           else add("CLIPTextEncode", {"clip": clip_link, "text": negative}, "Negative"))
    control = (
        _ControlNet(add, supported, settings)
        if control_image and not unet_family and _ControlNet.usable(settings, supported)
        else None
    )

    source_image: list | None = None
    if init_image:
        # image-to-image: the uploaded picture becomes the starting latent, and
        # denoise decides how much of it survives.
        loaded = add("LoadImage", {"image": init_image}, "Source image")
        scaled = add(
            "ImageScale",
            {
                "image": [loaded, 0],
                "upscale_method": "lanczos",
                "width": width,
                "height": height,
                "crop": "center",
            },
            "Fit to size",
        )
        source_image = [scaled, 0]

    def make_latent(count: int) -> str:
        if source_image is not None:
            encoded = add("VAEEncode", {"pixels": source_image, "vae": vae_link}, "Encode")
            if count > 1:
                return add(
                    "RepeatLatentBatch", {"samples": [encoded, 0], "amount": count}, "Batch"
                )
            return encoded
        return add(
            model.latent_node,
            {"width": width, "height": height, "batch_size": count},
            "Empty latent",
        )

    denoise = max(0.05, min(settings.denoise, 1.0)) if init_image else 1.0

    def sample(
        latent_node: str, denoise_value: float, steps: int, title: str,
        positive: list, noise_seed: int, negative: list | None = None,
    ) -> str:
        return add(
            "KSampler",
            {
                "model": model_link,
                "seed": noise_seed,
                "steps": steps,
                "cfg": settings.cfg,
                "sampler_name": settings.sampler,
                "scheduler": settings.scheduler,
                "positive": positive,
                "negative": negative if negative is not None else [neg, 0],
                "latent_image": [latent_node, 0],
                "denoise": denoise_value,
            },
            title,
        )

    def decode(latent_node: str, title: str = "Decode") -> str:
        if settings.tiled_vae and supported("VAEDecodeTiled"):
            return add(
                "VAEDecodeTiled",
                {
                    "samples": [latent_node, 0],
                    "vae": vae_link,
                    "tile_size": max(64, settings.tile_size),
                    "overlap": 64,
                    "temporal_size": 64,
                    "temporal_overlap": 8,
                },
                title + " (tiled)",
            )
        return add("VAEDecode", {"samples": [latent_node, 0], "vae": vae_link}, title)

    can_upscale = supported("UpscaleModelLoader") and supported("ImageUpscaleWithModel")

    def branch(text: str, count: int, noise_seed: int, tag: str) -> list:
        """One prompt all the way to a decoded image, ready to save."""
        pos = add("CLIPTextEncode", {"clip": clip_link, "text": text}, f"Prompt{tag}")
        pos_link: list = [pos, 0]
        if model.zero_negative:
            zeroed = add("ConditioningZeroOut", {"conditioning": pos_link}, f"Negative (zeroed){tag}")
            neg_link: list = [zeroed, 0]
        else:
            neg_link = [neg, 0]
        if control is not None:
            pos_link, neg_link = control.apply(
                pos_link, neg_link, control_image, width, height, tag
            )
        latent = make_latent(count)
        sampled = sample(latent, denoise, settings.steps, f"Sample{tag}", pos_link,
                         noise_seed, neg_link)

        if settings.hires_scale and settings.hires_scale > 1.0:
            target_w = int(width * settings.hires_scale) // 8 * 8
            target_h = int(height * settings.hires_scale) // 8 * 8
            hires_steps = settings.hires_steps or settings.steps
            hires_denoise = max(0.05, min(settings.hires_denoise, 1.0))
            if settings.hires_upscaler and can_upscale:
                # Enlarge with a trained GAN, then re-diffuse. Sharper than
                # growing the latent, which just interpolates and leaves the
                # sampler to invent everything back.
                decoded = decode(sampled, f"Decode for upscale{tag}")
                loader = add(
                    "UpscaleModelLoader",
                    {"model_name": settings.hires_upscaler},
                    "Upscale model",
                )
                big = add(
                    "ImageUpscaleWithModel",
                    {"upscale_model": [loader, 0], "image": [decoded, 0]},
                    f"Upscale{tag}",
                )
                fitted = add(
                    "ImageScale",
                    {
                        "image": [big, 0],
                        "upscale_method": "lanczos",
                        "width": target_w,
                        "height": target_h,
                        "crop": "disabled",
                    },
                    f"Fit to target{tag}",
                )
                reencoded = add(
                    "VAEEncode", {"pixels": [fitted, 0], "vae": vae_link}, f"Re-encode{tag}"
                )
                sampled = sample(
                    reencoded, hires_denoise, hires_steps, f"Hi-res pass{tag}",
                    pos_link, noise_seed, neg_link,
                )
            else:
                up = add(
                    "LatentUpscale",
                    {
                        "samples": [sampled, 0],
                        "upscale_method": "nearest-exact",
                        "width": target_w,
                        "height": target_h,
                        "crop": "disabled",
                    },
                    f"Upscale latent{tag}",
                )
                sampled = sample(
                    up, hires_denoise, hires_steps, f"Hi-res pass{tag}", pos_link,
                    noise_seed, neg_link,
                )

        return [decode(sampled, f"Decode{tag}"), 0]

    if forked:
        # Each image gets its own prompt and its own noise, then they are
        # stitched into one batch so a single SaveImage writes them all.
        links = [
            branch(text, 1, seed + i, f" {i + 1}") for i, text in enumerate(texts)
        ]
        image_link = links[0]
        for extra in links[1:]:
            merged = add("ImageBatch", {"image1": image_link, "image2": extra}, "Combine")
            image_link = [merged, 0]
    else:
        image_link = branch(texts[0], batch, seed, "")

    # A final plain enlargement, after everything else. No sampler runs, so it
    # costs seconds rather than another full generation.
    if settings.upscaler and can_upscale:
        loader = add(
            "UpscaleModelLoader", {"model_name": settings.upscaler}, "Upscale model"
        )
        final = add(
            "ImageUpscaleWithModel",
            {"upscale_model": [loader, 0], "image": image_link},
            "Final upscale",
        )
        image_link = [final, 0]

    add("SaveImage", {"images": image_link, "filename_prefix": filename_prefix}, "Save")
    return nodes


def _build_qwen_edit(model: ImageModel, settings: ImageSettings, add, *, prompt, seed: int,
                     init_image: str, reference_image: str, supported, filename_prefix: str,
                     nodes: dict) -> dict:
    """Qwen-Image 2.1 Edit, as in ComfyUI's official template.

    The picture being edited is image_1 of the text encoder, which also hands
    back the starting latent at the picture's own proportions - so the size
    picker does not apply. A second picture (an outfit, an object) is image_2.
    """
    if not init_image:
        raise ValueError(f"{model.label} 是編輯模型：要先在「以圖生圖」放一張要改的圖。")
    text = prompt if isinstance(prompt, str) else (list(prompt) or [""])[0]
    unet = add("UNETLoader", {"unet_name": model.file.name, "weight_dtype": "default"}, "Diffusion model")
    model_link = [unet, 0]
    for name, strength_model, _clip in settings.loras:
        node = add("LoraLoaderModelOnly", {"model": model_link, "lora_name": name,
                                            "strength_model": strength_model}, f"LoRA {name}")
        model_link = [node, 0]
    cache = add("QwenImage21Cache", {"model": model_link, "device": "auto", "dtype": "default"},
                "Prefix cache")
    clip = add("CLIPLoader", {"clip_name": model.extra("text_encoders"), "type": model.clip_type,
                              "device": "default"}, "Text encoder")
    vae = add("VAELoader", {"vae_name": model.extra("vae")}, "VAE")
    pictures = {"images.image_1": [add("LoadImage", {"image": init_image}, "Picture to edit"), 0]}
    if reference_image:
        pictures["images.image_2"] = [add("LoadImage", {"image": reference_image}, "Second reference"), 0]
    encoded = add("TextEncodeQwenImage21", {"clip": [clip, 0], "vae": [vae, 0], "prompt": text,
                                            "negative_prompt": "", "resolution": 1024, **pictures},
                  "Edit instruction")
    latent: list = [encoded, 2]
    batch = max(1, min(settings.batch, 16))
    if batch > 1:
        latent = [add("RepeatLatentBatch", {"samples": latent, "amount": batch}, "Batch"), 0]
    sampled = add("KSampler", {
        "model": [cache, 0], "seed": seed, "steps": settings.steps, "cfg": settings.cfg,
        "sampler_name": settings.sampler, "scheduler": settings.scheduler,
        "positive": [encoded, 0], "negative": [encoded, 1], "latent_image": latent, "denoise": 1.0,
    }, "Sample")
    image_link: list = [add("VAEDecode", {"samples": [sampled, 0], "vae": [vae, 0]}, "Decode"), 0]
    if settings.upscaler and supported("UpscaleModelLoader") and supported("ImageUpscaleWithModel"):
        loader = add("UpscaleModelLoader", {"model_name": settings.upscaler}, "Upscale model")
        image_link = [add("ImageUpscaleWithModel", {"upscale_model": [loader, 0], "image": image_link},
                          "Final upscale"), 0]
    add("SaveImage", {"images": image_link, "filename_prefix": filename_prefix}, "Save")
    return nodes
