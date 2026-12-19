"""漫畫轉分鏡: read comic pages with a local vision-language model and write a shot list.

Hand it a few pages; it finds the panels, reads them in order, and fills a 短劇
project with one shot per panel - the panel itself as the shot's keyframe, and
what the model read off the page (who is in it, what to animate, the dialogue)
as the shot's fields. From there the drama tab does what it already does:
generate a clip per shot, then join them.

How the reading works
---------------------
The panels are found by `pagelayout` (the XY-cut this app already has), not by
the language model. The page is then sent to the model ONCE, with a red number
drawn on each panel in reading order, and the model is asked for one shot per
number. One picture of the whole page rather than a crop per panel, because the
page is the context: who leapt at whom, which bubble belongs to which panel.
And the numbers come from us, so "panel 3" means the same rectangle to the
model, to the shot list and to the keyframe that gets imported.

The model runs inside the user's own ComfyUI, through its built-in
`TextGenerateV2` node - the node ComfyUI's official text-generation templates
use (`llm_qwen3_5_text_gen.json` in comfyui_workflow_templates 0.11.139). There
is nothing extra to install and nothing leaves the machine. That matters here
more than anywhere: the pages may be adult work, and this app's rule is that
adult content stays local. This module never talks to a cloud model.

Measured on the user's RTX 3080 10GB (2026-12-18), with a four-panel test page
drawn for the purpose: 70 seconds for the first page (most of it loading the
7.3GB model), 8 seconds for a page once it is loaded. It read the panels in
the right right-to-left order, copied all three speech bubbles and the sound
effect exactly, and kept the two characters' names consistent.

The line this module will not cross
-----------------------------------
A comic that puts a minor in frame stops the whole reading, three ways over:
the WD tagger on every panel against `posebook.BLOCKED_TAGS` (in the server,
before the model sees anything), the model's own `minor` flag on every
character, and a word scan of everything it wrote. Any one is enough. Nothing
is saved when it trips - no keyframe, no project.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import pagelayout
import posebook
import shortdrama
from registry import ModelFile

# -- the model -----------------------------------------------------------------

QWEN35_REPO = "Comfy-Org/Qwen3.5"


@dataclass(frozen=True)
class Reader:
    id: str
    label: str
    file: ModelFile
    note: str = ""

    def public(self, installed: bool) -> dict:
        return {"id": self.id, "label": self.label, "size": self.file.size,
                "file": self.file.name, "note": self.note, "installed": installed}


# Size and path read from the Hugging Face API on 2026-12-18
# (Comfy-Org/Qwen3.5, commit a3f61d21, Apache 2.0). The w4a8 file is the one
# ComfyUI's own template loads; it fits a 10GB card with room for the page.
READERS: tuple[Reader, ...] = (
    Reader(
        "qwen35-9b",
        "Qwen3.5 9B（w4a8，看得懂圖的語言模型）",
        ModelFile(QWEN35_REPO, "text_encoders/qwen3.5_9b_w4a8_gptq.safetensors",
                  "text_encoders", 7_343_591_088),
        note="讀漫畫、寫分鏡表用。在你自己的 ComfyUI 裡跑，不會把圖送到任何雲端服務。"
             "Apache 2.0。",
    ),
)
DEFAULT_READER = READERS[0].id


def get(reader_id: str) -> Reader | None:
    return next((r for r in READERS if r.id == reader_id), None)


def installed(models_dir: Path) -> list[str]:
    """Readers whose weights are on disk at their full size."""
    out = []
    for reader in READERS:
        path = models_dir / reader.file.folder / reader.file.name
        if path.is_file() and path.stat().st_size == reader.file.size:
            out.append(reader.id)
    return out


# -- limits ----------------------------------------------------------------------

MAX_PAGES = 20
# The page is shrunk to this before the model sees it. Qwen3.5 reads at nearly
# native resolution (ComfyUI's max_pixels is 12.8M), so this is what bounds the
# cost: 1600 on the long side is ~2,500 image tokens, and speech-bubble text on
# a scanned page is still legible at it.
MAX_SIDE = 1600
# Output budget. Four panels came to ~1,000 tokens; pagelayout stops at 12.
MAX_TOKENS = 4096
SECONDS = (2.0, 6.0)
DEFAULT_SECONDS = 3.0


# -- marking the page ------------------------------------------------------------

def _font(size: int):
    for name in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "Arial Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def mark(page: Image.Image, boxes: list[pagelayout.Box]) -> Image.Image:
    """The page with a red numbered disc on each panel, in reading order.

    The disc sits just inside the panel's top-left corner. Top-right is where
    Japanese pages put their first bubble, so that corner is left alone.
    """
    marked = page.convert("RGB").copy()
    draw = ImageDraw.Draw(marked)
    radius = max(18, int(min(page.size) * 0.035))
    font = _font(int(radius * 1.3))
    for number, box in enumerate(boxes, 1):
        cx = int(box.x * page.width) + radius + 10
        cy = int(box.y * page.height) + radius + 10
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius),
                     fill=(220, 0, 0), outline="white", width=max(2, radius // 6))
        draw.text((cx, cy), str(number), font=font, fill="white", anchor="mm")
    marked.thumbnail((MAX_SIDE, MAX_SIDE))
    return marked


def crop(page: Image.Image, box: pagelayout.Box) -> Image.Image:
    """The art inside one panel, at the page's own resolution.

    Not `pagelayout.crops`, which skips slivers: here every numbered panel has
    to come back, or the numbers the model was shown stop matching the crops.
    """
    left, top = int(box.x * page.width), int(box.y * page.height)
    right = max(left + 1, int((box.x + box.w) * page.width))
    bottom = max(top + 1, int((box.y + box.h) * page.height))
    return page.convert("RGB").crop((left, top, right, bottom))


# -- what to ask --------------------------------------------------------------

SIZES = tuple(shortdrama.SHOT_SIZES)
CAMERA = ("固定鏡頭", "緩慢推近", "緩慢拉遠", "向左橫移", "向右橫移",
          "由下往上搖", "由上往下搖", "手持晃動", "環繞")


@dataclass
class Context:
    """What earlier pages established, so page 5 still calls her 女忍者."""

    story: list[str] = field(default_factory=list)
    characters: list[dict] = field(default_factory=list)

    def text(self) -> str:
        lines = []
        if self.story:
            lines.append("Story so far (earlier pages): " + " ".join(self.story[-4:]))
        if self.characters:
            known = "; ".join(
                f"{c['name']} ({c.get('look', '')}"
                + (f"; colours: {c['colors']}" if c.get("colors") else "") + ")"
                for c in self.characters)
            lines.append("Characters already introduced - when one of them appears, "
                         f"use exactly the same name and the same colours: {known}")
        return "\n".join(lines)


# What changes when the pages are to become an anime rather than moving panels.
# The panels are redrawn in colour (anime.py), so each character needs one
# colour design for the whole story; consecutive panels of one movement are
# joined by a first-and-last-frame clip, so the model says which ones are; and
# the motion is the whole action, not a breath and a blink on a still.
# Colours, and the features that make a character the same person in every
# frame. Colours alone were not enough on the 3080: the samurai's close-up had
# a moustache, his full-body panel did not say so, and the redraw gave the
# episode two different men.
ANIME_CHARACTER = (', "colors": "their look as English danbooru tags, the same in every frame of a '
                   'colour anime: hair colour and style, eye colour, facial hair, scars, glasses, '
                   'build, each piece of clothing with its colour - e.g. short hair, black hair, '
                   'brown eyes, mustache, scar on cheek, muscular, black kimono, white hakama"')
ANIME_PANEL = (',\n   "flow": "true if the NEXT panel shows the same moment carrying straight on '
               '(same characters, same place, the movement continues), else false"')
ANIME_RULES = """
- This becomes a colour anime. The page is black and white: choose a colour design for every character that suits them, and keep it identical on every page. Look at the panels where each character is drawn largest and write down what makes them recognisable (facial hair, scars, glasses, hairstyle, build): a full-body panel draws the face too small to show it, and the colour design is what every panel is drawn from.
- motion is the whole action the panel shows or implies, performed from start to finish in the clip, the way an anime cut animates it: she draws the sword and swings it down; he turns around and runs out of frame; they lean in and hug. Large, clear, physical movement - not a blink or a breath on a still picture.
- motion never mentions lettering, speed lines or other drawn effects: those are not animated.
- flow is true only when the next panel continues this very movement, with the same characters, from a similar angle. Most neighbouring panels are cuts: another character, another place, a close-up of a face, a reaction - all false. When unsure, false. The last panel of the page may flow into the first panel of the next page."""


def prompt(panels: int, reading: str, context: Context | None = None,
           anime: bool = False) -> str:
    """The instruction for one page. English, because the model follows it more
    precisely; the answer is asked for in Traditional Chinese, because that is
    what the user reads and edits."""
    order = ("right to left, top to bottom (Japanese manga)" if reading == "rtl"
             else "left to right, top to bottom")
    background = context.text() if context else ""
    character_extra = ANIME_CHARACTER if anime else ""
    panel_extra = ANIME_PANEL if anime else ""
    motion_rule = ("" if anime else
                   "\n- motion describes movement only - no mood words, no lettering, no speed "
                   "lines or other drawn effects. Keep it small and physically plausible, "
                   "continuing from the drawing.")
    anime_rules = ANIME_RULES if anime else ""
    return f"""You are a storyboard artist turning one comic page into shots for an image-to-video model.
This page is read {order}. Each panel has a red circle with a white number: that number is its reading order. There are {panels} panels, numbered 1 to {panels}.
{background}

For EVERY numbered panel write one shot. Answer with one JSON object and nothing else:
{{"page": "one or two sentences: what happens on this page",
 "characters": [{{"name": "a short name, the same in every panel", "gender": "female|male|other", "look": "hair, clothes, build in one sentence", "minor": false{character_extra}}}],
 "panels": [{{"n": 1,
   "size": "one of: {' '.join(SIZES)}",
   "who": ["names of the characters visible in this panel"],
   "speaker": "name of who says the dialogue, or empty string",
   "still": "what is drawn in this panel",
   "motion": "the movement for a 2-5 second clip, as concrete physical actions: which body parts move, where, how fast; then one camera move from: {'、'.join(CAMERA)}",
   "dialogue": "the speech-bubble text in this panel, copied exactly in its original language; empty string if none",
   "dialogue_zh": "that dialogue translated into Traditional Chinese",
   "sfx": "sound-effect lettering, copied exactly; empty string if none",
   "seconds": 3{panel_extra}}}]}}

Rules:
- Write page, look, still, motion and dialogue_zh in Traditional Chinese as used in Taiwan (繁體中文、台灣用字). Never use Simplified Chinese characters.
- 所有中文一律用繁體字（台灣用字），不可以出現簡體字。{motion_rule}{anime_rules}
- Describe only what is drawn. Do not invent names: if the page gives none, call them 角色A, 角色B and so on.
- Use 空鏡 only for a panel with no person in it, and then leave "who" empty.
- Set "minor": true for any character who looks like a child.
- Output exactly {panels} entries in "panels", in reading order."""


def graph(clip_name: str, image_name: str, text: str, seed: int = 7,
          max_length: int = MAX_TOKENS) -> dict:
    """The ComfyUI graph: load the model, show it the page, keep the answer.

    Node names and the shape of the inputs follow ComfyUI's official template
    `llm_qwen3_5_text_gen.json` (CLIPLoader type "stable_diffusion" ->
    TextGenerateV2 -> PreviewAny). The dynamic inputs are flattened with dots,
    as ComfyUI's API format writes them: `images.image1` fills the first slot of
    the `images` list, `sampling_mode.temperature` sits under sampling "on".

    Sampling is on, but cool: greedy decoding is the classic way a small model
    falls into repeating one line of JSON until it runs out of tokens.
    """
    return {
        "1": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": clip_name, "type": "stable_diffusion", "device": "default"}},
        "2": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "3": {"class_type": "TextGenerateV2", "inputs": {
            "clip": ["1", 0], "prompt": text, "images.image1": ["2", 0],
            "max_length": max_length,
            "sampling_mode": "on",
            "sampling_mode.temperature": 0.3, "sampling_mode.top_k": 40,
            "sampling_mode.top_p": 0.9, "sampling_mode.min_p": 0.05,
            "sampling_mode.repetition_penalty": 1.05,
            "sampling_mode.presence_penalty": 0.0, "sampling_mode.seed": seed,
            "thinking": False, "use_default_template": True, "mtp": "auto"}},
        "4": {"class_type": "PreviewAny", "inputs": {"source": ["3", 0]}},
    }


# -- reading the answer ---------------------------------------------------------

@dataclass
class PanelRead:
    n: int
    size: str = "近景"
    who: list[str] = field(default_factory=list)
    speaker: str = ""
    still: str = ""
    motion: str = ""
    dialogue: str = ""
    dialogue_zh: str = ""
    sfx: str = ""
    seconds: float = DEFAULT_SECONDS
    flow: bool = False          # the next panel carries this movement on (anime)
    missing: bool = False       # the model wrote nothing for this panel

    def public(self) -> dict:
        return dict(self.__dict__)


@dataclass
class PageRead:
    page: str = ""
    characters: list[dict] = field(default_factory=list)
    panels: list[PanelRead] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


class Unreadable(ValueError):
    """The model's answer had no JSON object in it."""


def _json_object(text: str) -> dict:
    """The JSON object in a model answer, tolerating the usual wrapping.

    The model was asked for bare JSON and still fenced it in ```json on the
    3080 - every time. Trailing commas are the other common slip.
    """
    body = re.sub(r"^```(?:json)?\s*|\s*```\s*$", "", text.strip(), flags=re.S)
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        raise Unreadable("回答裡找不到 JSON。")
    chunk = body[start:end + 1]
    for attempt in (chunk, re.sub(r",\s*([}\]])", r"\1", chunk)):
        try:
            value = json.loads(attempt)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise Unreadable("回答的 JSON 格式壞掉了。")


def _text(value) -> str:
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def _names(value) -> list[str]:
    if isinstance(value, str):
        value = [value] if value.strip() else []
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        name = _text(item)
        if name and name not in out:
            out.append(name)
    return out


def _tags(value) -> str:
    """Comma-separated prompt tags, whatever shape they came back in.

    Only plain words survive: these are pasted into an image prompt, and a
    model's answer is not trusted to be only tags.
    """
    if isinstance(value, list):
        value = ", ".join(_text(v) for v in value)
    out = []
    for tag in _text(value).split(","):
        tag = tag.strip().lower()
        if re.search(r"[^\w\s\-']", tag):
            continue            # prompt syntax - <lora:...>, (weights:1.2) - is not a colour
        if tag and len(tag) <= 40 and tag not in out:
            out.append(tag)
    return ", ".join(out[:16])


def _seconds(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_SECONDS
    if number != number:          # NaN
        return DEFAULT_SECONDS
    return round(min(SECONDS[1], max(SECONDS[0], number)), 1)


def parse(text: str, panels: int) -> PageRead:
    """One page's answer, made to fit: exactly `panels` entries, sizes the shot
    list knows, seconds inside what a clip can be.

    Raises Unreadable when there is nothing to work with at all; anything less
    is repaired and recorded in `problems`, so the user is told which panels
    the model skipped rather than handed a blank row to find on their own.
    """
    raw = _json_object(text)
    out = PageRead(page=_text(raw.get("page")))
    for c in raw.get("characters") or []:
        if not isinstance(c, dict) or not _text(c.get("name")):
            continue
        gender = _text(c.get("gender")).lower()
        out.characters.append({
            "name": _text(c.get("name")),
            "gender": gender if gender in shortdrama.GENDERS else "other",
            "look": _text(c.get("look")),
            "minor": c.get("minor") is True or _text(c.get("minor")).lower() == "true",
            "colors": _tags(c.get("colors")),
        })

    by_number: dict[int, dict] = {}
    entries = [p for p in (raw.get("panels") or []) if isinstance(p, dict)]
    for index, entry in enumerate(entries, 1):
        try:
            number = int(entry.get("n") or index)
        except (TypeError, ValueError):
            number = index
        if 1 <= number <= panels and number not in by_number:
            by_number[number] = entry

    for number in range(1, panels + 1):
        entry = by_number.get(number)
        if entry is None:
            out.panels.append(PanelRead(n=number, missing=True))
            continue
        size = _text(entry.get("size"))
        out.panels.append(PanelRead(
            n=number,
            size=size if size in shortdrama.SHOT_SIZES else "近景",
            who=_names(entry.get("who")),
            speaker=_text(entry.get("speaker")),
            still=_text(entry.get("still")),
            motion=_text(entry.get("motion")),
            dialogue=_text(entry.get("dialogue")),
            dialogue_zh=_text(entry.get("dialogue_zh")),
            sfx=_text(entry.get("sfx")),
            seconds=_seconds(entry.get("seconds")),
            flow=entry.get("flow") is True or _text(entry.get("flow")).lower() == "true",
        ))
    skipped = [p.n for p in out.panels if p.missing]
    if skipped:
        out.problems.append(
            f"模型沒有寫到第 {'、'.join(map(str, skipped))} 格，那幾格的分鏡是空的，要自己補。")
    if len(entries) > panels:
        out.problems.append(f"模型寫了 {len(entries)} 格，這頁只有 {panels} 格，多的沒採用。")
    return out


# -- the age line -----------------------------------------------------------------

# Words in what the model WROTE that put a child in frame. The tagger and the
# model's own flag come first; this catches the description that says "a little
# girl" while the flag says false. Chinese because that is the language the
# answer is in, English because models slip into it. Whole words for English,
# substrings for Chinese (which has no spaces). False positives are the safe
# direction: the message names the word, so a wrong stop is easy to see.
BLOCKED_ZH = ("小孩", "兒童", "幼童", "孩童", "小女孩", "小男孩", "女童", "男童", "幼兒",
              "嬰兒", "未成年", "小學生", "國小", "幼稚園", "蘿莉", "正太", "小朋友")


def blocked(read: PageRead) -> list[str]:
    """Why this page must stop the reading, or [] if it need not."""
    reasons: list[str] = []
    for c in read.characters:
        if c.get("minor"):
            reasons.append(f"模型判斷「{c['name']}」看起來是小孩")
    words = [read.page, *(c.get("look", "") for c in read.characters),
             *(c.get("colors", "") for c in read.characters)]
    for p in read.panels:
        words += [p.still, p.motion]
    return reasons + blocked_words("\n".join(w for w in words if w))


def blocked_words(blob: str) -> list[str]:
    """The words in something a model wrote that put a child in frame."""
    reasons: list[str] = []
    lowered = blob.lower()
    for tag in sorted(posebook.BLOCKED_TAGS):
        if re.search(rf"(?<![a-z]){re.escape(tag)}(?![a-z])", lowered):
            reasons.append(f"描述裡有「{tag}」")
    for word in BLOCKED_ZH:
        if word in blob:
            reasons.append(f"描述裡有「{word}」")
    return reasons


# -- into a shot list -------------------------------------------------------------

@dataclass
class Panel:
    """One panel on its way to becoming a shot."""

    page: int                    # 1-based page number
    read: PanelRead
    keyframe: str = ""           # library record id of the imported crop
    aspect: float = 1.0
    guide: str = ""              # anime: the line-art file in the staging folder
    tags: str = ""               # anime: what the tagger saw - pose, framing, place


def build_cast(pages: list[PageRead]) -> tuple[list[shortdrama.Character], dict[str, str]]:
    """One Character per distinct name, in order of first appearance.

    Returns the cast and a name -> key map. Names a panel mentions that no
    page's character list did still get a cast entry: the shot would otherwise
    reference someone the project does not know, which the drama tab blocks.
    """
    cast: list[shortdrama.Character] = []
    keys: dict[str, str] = {}

    def add(name: str, gender: str = "other", look: str = "", colors: str = "") -> None:
        if name in keys:
            return
        key = f"c{len(cast) + 1}"
        keys[name] = key
        cast.append(shortdrama.Character(key=key, name=name, gender=gender, note=look,
                                         costume=colors))

    for page in pages:
        for c in page.characters:
            add(c["name"], c.get("gender") or "other", c.get("look") or "",
                c.get("colors") or "")
    for page in pages:
        for p in page.panels:
            for name in [*p.who, p.speaker]:
                if name:
                    add(name)
    return cast, keys


def to_shot(panel: Panel, keys: dict[str, str]) -> shortdrama.Shot:
    """A drama shot from what the model read, made to pass the drama tab's
    integrity check: a 空鏡 has nobody in it, and dialogue has a speaker who is
    in frame - or, when nobody can be named, it waits in the note instead of
    blocking the whole project."""
    read = panel.read
    who = [keys[n] for n in read.who if n in keys]
    size = read.size
    if shortdrama.SHOT_SIZES.get(size, {}).get("people") is False and who:
        size = "中景"
    notes = [f"漫畫第 {panel.page} 頁第 {read.n} 格"]
    dialogue, speaker = read.dialogue, ""
    if dialogue:
        named = keys.get(read.speaker, "")
        if named:
            speaker = named
            if named not in who:
                who.append(named)      # someone talking off-panel: still in the shot
        elif len(who) >= 1:
            speaker = who[0]
        if speaker and shortdrama.SHOT_SIZES.get(size, {}).get("people") is False:
            size = "中景"
        if not speaker:
            notes.append(f"台詞（不知道誰說的，先放這裡）：{dialogue}")
            dialogue = ""
    if read.dialogue_zh:
        notes.append(f"中譯：{read.dialogue_zh}")
    if read.sfx:
        notes.append(f"狀聲字：{read.sfx}")
    if read.missing:
        notes.append("模型沒有寫這一格，要自己填「影片怎麼動」。")
    if panel.guide and read.flow:
        notes.append(FLOW_NOTE)
    return shortdrama.Shot(
        seconds=read.seconds, size=size, who=who, speaker=speaker,
        action=read.still, motion=read.motion, dialogue=dialogue,
        method="flf" if panel.guide and read.flow else "i2v", note="　".join(notes),
        keyframe_jobs=[panel.keyframe] if panel.keyframe else [],
        active_keyframe=panel.keyframe,
        extra=panel.tags, flow=bool(panel.guide and read.flow), guide=panel.guide,
    )


FLOW_NOTE = "動作接到下一顆：影片會從這顆的畫面動到下一顆的畫面。"


def settle_flows(shots: list[shortdrama.Shot]) -> int:
    """Keep a flow only into a shot with exactly the same people; return how many.

    A first-and-last-frame clip between two different pictures is not a
    movement but a dissolve - on the 3080 a samurai's close-up "flowing" into
    a two-person fight came out as a flash of light halfway through. And the
    model calls flow far more often than panels really are one movement (a
    samurai standing, then a ninja leaping: "flow"). Never off the end either.
    """
    for here, after in zip(shots, [*shots[1:], None]):
        if here.flow and (after is None or not here.who or set(here.who) != set(after.who)):
            here.flow = False
            if here.method == "flf":
                here.method = "i2v"
            here.note = here.note.replace("　" + FLOW_NOTE, "")
    return sum(1 for s in shots if s.flow)


def delivery_for(panels: list[Panel]) -> shortdrama.DeliverySpec:
    """Landscape or portrait, whichever most panels are.

    `contain` rather than `cover`: a comic's panels come in every shape, and
    cropping a drawing to fit is losing part of someone's art. Letterboxing it
    is the honest default; the user can switch in step 0.
    """
    wide = sum(1 for p in panels if p.aspect >= 1.0)
    if wide * 2 >= len(panels):
        return shortdrama.DeliverySpec(width=1920, height=1080, fps=24, fit="contain")
    return shortdrama.DeliverySpec(width=1080, height=1920, fps=24, fit="contain")


# -- one picture: what should move -------------------------------------------------
# The same local model, asked about a single picture for the 做一段影片 card.
# Image-to-video models given "she moves" move a little; given "she spins round
# and throws the ball, camera follows" they move. Writing that sentence is the
# part people find hard, so the model drafts it and the person edits it.

MOTION_SECONDS = "3-5"


def motion_prompt(hint: str = "") -> str:
    wish = (f"\nThe user wants roughly this - build on it, keep their idea: {hint.strip()[:300]}"
            if hint and hint.strip() else "")
    return f"""You are an anime and film director writing the movement for a {MOTION_SECONDS} second image-to-video clip that starts on exactly this picture.
Write ONE motion instruction: who moves, which body parts, where to, how fast, from the start of the movement to its end; then one camera move from: {'、'.join(CAMERA)}.
Make it a real action, large and clear enough to see - not only blinking, breathing or hair in the wind - but one that can start from this exact pose. Keep the same people, clothes and place.
Never mention lettering, speed lines or other drawn effects, and nothing about mood, style or picture quality.
Write it in Traditional Chinese as used in Taiwan (繁體中文、台灣用字), never Simplified Chinese, in one or two sentences.{wish}
Answer with one JSON object and nothing else: {{"motion": "..."}}"""


def parse_motion(text: str) -> str:
    """The motion sentence out of the model's answer."""
    try:
        value = _text(_json_object(text).get("motion"))
    except Unreadable:
        # A raw line break inside the string is the usual way it is broken.
        quoted = re.search(r'"motion"\s*:\s*"(.*?)"\s*}', text, re.S)
        value = quoted.group(1) if quoted else re.sub(r"^```\w*|```$", "", text.strip()).strip()
    return re.sub(r"\s+", " ", value)[:400]
