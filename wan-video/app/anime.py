"""Manga panels into anime frames: the picture side of 漫畫 → 動畫.

The reading (mangaread.py) says what happens; this module gets each panel
ready to be redrawn as a frame of a TV anime:

* **The lettering goes.** Speech bubbles and caption boxes are found from the
  drawing itself and painted out of the line art. The redraw then fills that
  area with picture, so no bubble survives into the video - which it did when
  the panel itself was the first frame (review item 16, seen on the 3080).
* **Widescreen.** The panel is placed on a 16:9 canvas. A little of a tall
  panel is cropped, the rest of the width is left blank for the redraw to
  extend the scene into, the way a key animator re-lays a manga panel out.
* **Colour that stays put.** Each character gets one colour design for the
  whole episode (hair, eyes, clothes), written into every frame's prompt, so
  the redraw does not invent a new hair colour every panel.

The redraw itself is an ordinary image job: an SDXL anime checkpoint with the
ControlNet Union model in its line-art mode, the panel's edges as the guide.
Nothing here needs a GPU or a download.

What it cannot do, said plainly: lettering drawn straight onto the art with no
balloon (most sound effects) is not found, and a balloon whose outline is
broken by the panel border can be missed. Both show up in the redraw as
shapes, not readable text, because the redraw does not copy text; they are
still worth a look.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from PIL import Image, ImageFilter

try:                                     # shipped with ComfyUI's own requirements
    import numpy as np
    from scipy import ndimage
except ImportError:                      # pragma: no cover - checked at use
    np = None
    ndimage = None

# SDXL's 16:9-ish bucket. Wan 2.2 then renders 832x480 (1.73), close enough
# that its centre crop takes a sliver.
WIDTH, HEIGHT = 1344, 768
# How much of a panel may be cut off to fill the frame, as a fraction of its
# long side. More keeps the frame fuller; less keeps more of the drawing.
MAX_CROP = 0.22


def available() -> bool:
    return ndimage is not None


# -- finding the lettering -------------------------------------------------------

@dataclass
class Lettering:
    """Where the text is in one panel, and how sure the finder is."""

    mask: "np.ndarray | None" = None     # True where lettering (with its balloon) is
    boxes: list[tuple[int, int, int, int]] = field(default_factory=list)

    @property
    def found(self) -> int:
        return len(self.boxes)


def find_lettering(panel: Image.Image) -> Lettering:
    """Speech balloons and caption boxes: light shapes full of small dark marks.

    A balloon is a closed, light region; the letters inside are holes in it -
    many of them, each small next to the balloon, together a real share of its
    area. A face or a white shirt is a light region with a few large holes (eyes,
    folds), and the page around the panels is one huge region; the thresholds
    below keep those out. They are a first judgement (balloons 0.3-30% of the
    panel, letters 2-45% of a balloon), checked against the synthetic pages in
    test_flow and one real run on the 3080 - not a measured corpus.
    """
    if not available():
        return Lettering()
    grey = np.asarray(panel.convert("L"), dtype=np.uint8)
    h, w = grey.shape
    if h < 32 or w < 32:
        return Lettering(mask=np.zeros((h, w), bool))
    light = grey > 200
    labels, count = ndimage.label(light)
    if not count:
        return Lettering(mask=np.zeros((h, w), bool))
    sizes = np.bincount(labels.ravel())
    total = float(h * w)
    mask = np.zeros((h, w), bool)
    boxes: list[tuple[int, int, int, int]] = []
    for index, where in enumerate(ndimage.find_objects(labels), 1):
        if where is None:
            continue
        size = sizes[index]
        if size < total * 0.003 or size > total * 0.30:
            continue
        rows, cols = where
        bh, bw = rows.stop - rows.start, cols.stop - cols.start
        # The page margin and gutters touch the panel's edges on two or more
        # sides; a balloon cut by the frame touches one at most.
        edges = (rows.start == 0) + (cols.start == 0) + (rows.stop == h) + (cols.stop == w)
        if edges >= 2:
            continue
        region = labels[where] == index
        filled = ndimage.binary_fill_holes(region)
        area = int(filled.sum())
        if area == 0 or area / float(bh * bw) < 0.45:
            continue                        # thin or ragged: a gap in the art
        holes = filled & ~region
        hole_labels, hole_count = ndimage.label(holes)
        if hole_count < 3:
            continue                        # one or two marks: eyes, a button
        hole_sizes = np.bincount(hole_labels.ravel())[1:]
        marks = np.nonzero(hole_sizes >= 4)[0] + 1          # specks are not letters
        if len(marks) < MIN_MARKS:
            continue
        kept = hole_sizes[marks - 1]
        share = float(kept.sum()) / area
        if not 0.02 <= share <= 0.45:
            continue
        if kept.max() > area * 0.12 or kept.max() > total * 0.0035:
            continue                        # a big hole: eyes in a close-up, a picture
        # Letters are much of a size; facial features and folds are not.
        if float(np.std(kept) / max(1.0, np.mean(kept))) > 2.2:
            continue
        if _in_lines(hole_labels, marks) < 0.6:
            continue
        mask[where] |= filled
        boxes.append((cols.start, rows.start, cols.stop, rows.stop))
    if boxes:
        # The balloon's own outline sits just outside the light region.
        grow = max(3, int(min(h, w) * 0.012))
        mask = ndimage.binary_dilation(mask, iterations=grow)
    return Lettering(mask=mask, boxes=boxes)


MIN_MARKS = 5      # two or three short words; "え!" alone is not worth the risk


def _in_lines(hole_labels, marks) -> float:
    """What share of the marks sit in a row or a column with other marks.

    Lettering is set in lines - horizontal, or vertical in Japanese - so its
    pieces line up. Two eyes line up too, which is why this is one test among
    several, not the deciding one.
    """
    centres = ndimage.center_of_mass(hole_labels > 0, hole_labels, marks)
    spans = ndimage.find_objects(hole_labels)
    heights = [(spans[m - 1][0].stop - spans[m - 1][0].start) for m in marks]
    widths = [(spans[m - 1][1].stop - spans[m - 1][1].start) for m in marks]
    size = max(2.0, float(np.median(heights + widths)))
    ys = np.array([c[0] for c in centres])
    xs = np.array([c[1] for c in centres])
    lined = 0
    for i in range(len(marks)):
        same_row = np.sum(np.abs(ys - ys[i]) <= size * 0.6) - 1
        same_col = np.sum(np.abs(xs - xs[i]) <= size * 0.6) - 1
        if max(same_row, same_col) >= 2:
            lined += 1
    return lined / len(marks)


def erase(panel: Image.Image, lettering: Lettering) -> Image.Image:
    """The panel with its balloons painted out in paper white."""
    out = panel.convert("L")
    if lettering.mask is None or not lettering.found:
        return out
    pixels = np.asarray(out, dtype=np.uint8).copy()
    pixels[lettering.mask] = 255
    return Image.fromarray(pixels, "L")


# -- the guide picture -------------------------------------------------------------

def _placement(size: tuple[int, int], width: int, height: int,
               max_crop: float) -> tuple[int, int, int, int]:
    """(new width, new height, left, top) of a panel of `size` on the canvas."""
    pw, ph = size
    fit = min(width / pw, height / ph)
    cover = max(width / pw, height / ph)
    scale = min(cover, fit / (1.0 - max_crop))
    new_w, new_h = max(1, round(pw * scale)), max(1, round(ph * scale))
    return new_w, new_h, (width - new_w) // 2, (height - new_h) // 2


def frame(panel: Image.Image, width: int = WIDTH, height: int = HEIGHT,
          max_crop: float = MAX_CROP, fill: int = 255) -> Image.Image:
    """The (lettering-free) panel placed on a widescreen canvas of blank paper.

    Scaled to fill as much of the frame as it can while losing at most
    `max_crop` of the drawing; whatever is still uncovered stays blank, which
    the line-art guide reads as "no lines here" and the redraw fills with
    scenery. Centred: a panel's subject is rarely at its edge.
    """
    source = trim(panel.convert("L"))
    new_w, new_h, left, top = _placement(source.size, width, height, max_crop)
    resized = source.resize((new_w, new_h), Image.LANCZOS)
    canvas = Image.new("L", (width, height), fill)
    canvas.paste(resized, (left, top))
    return canvas


def trim(panel: Image.Image) -> Image.Image:
    """The panel without its frame line.

    The crop comes with the panel's border, and a border in the guide is a
    line the redraw dutifully draws - a bar down the side of the picture.
    """
    w, h = panel.size
    inset = max(2, round(min(w, h) * 0.015))
    if w <= inset * 4 or h <= inset * 4:
        return panel
    return panel.crop((inset, inset, w - inset, h - inset))


def descreen(picture: Image.Image) -> Image.Image:
    """Soften screentone so it reads as shading, not as a field of edges.

    Edge detection on raw screentone finds every dot; a blur about one dot wide
    averages the dots into grey and leaves the ink lines, which are wider.
    """
    radius = max(0.8, min(picture.size) / 700)
    return picture.filter(ImageFilter.GaussianBlur(radius))


# How much darker than its surroundings a pixel must be to count as ink.
INK = 14


def lineart(picture: Image.Image) -> Image.Image:
    """White lines on black: the form the Union model's line-art mode takes.

    A line is a pixel clearly darker than the area around it. Not "a dark
    pixel": the first version took that, and on the 3080 a night scene's dark
    sky came out as one solid white block the redraw could only smear. Measured
    against the surroundings, a large dark area keeps its outline and loses its
    fill, which is what a key animator's line drawing is. Done here rather
    than with a Canny node, which outlines both sides of every ink line.

    Black is "no line": the blank sides of the widescreen frame and the
    painted-out balloons, which the redraw fills from the prompt and the rest
    of the frame.
    """
    soft = np.asarray(descreen(picture.convert("L")), dtype=np.float32)
    around = ndimage.gaussian_filter(soft, sigma=max(2.0, min(soft.shape) / 160))
    ink = (around - soft) > INK
    # Coarse screentone survives the blur as a field of separate dots, each
    # "darker than around it". A line is long and joined up; a dot is a speck
    # on its own. Drop the specks.
    labels, count = ndimage.label(ink, structure=np.ones((3, 3), bool))
    if count:
        sizes = np.bincount(labels.ravel())
        speck = max(12, int(ink.size * 0.00004))
        small = sizes < speck
        small[0] = False
        ink[small[labels]] = False
    return Image.fromarray(np.where(ink, 255, 0).astype(np.uint8), "L")


def guide(panel: Image.Image, width: int = WIDTH, height: int = HEIGHT
          ) -> tuple[Image.Image, Lettering]:
    """Everything above, in order: the picture handed to ControlNet.

    Where nothing is drawn - the canvas outside the panel, the balloons that
    were painted out - there must be no line at all, including at its edge:
    blank paper beside a dark picture is itself "a darker area", and the
    first try on the 3080 traced a ring round every removed balloon and a bar
    along the frame.
    """
    lettering = find_lettering(panel)
    lines = np.asarray(lineart(frame(erase(panel, lettering), width, height)))
    blank = np.zeros(panel.size[::-1], np.uint8)
    if lettering.mask is not None and lettering.found:
        blank[lettering.mask] = 255
    framed = np.asarray(frame(Image.fromarray(blank, "L"), width, height, fill=255)) > 127
    # Wide enough to swallow a panel border the crop half-kept, and the soft
    # edge of a balloon: about 2% of the frame.
    framed = ndimage.binary_dilation(framed, iterations=max(2, height // 48))
    out = np.where(framed, 0, lines).astype(np.uint8)
    return Image.fromarray(out, "L").convert("RGB"), lettering


# -- colour --------------------------------------------------------------------------

# Danbooru tags the tagger reads off a black-and-white page that would tell the
# redraw to stay black and white, or to draw the lettering back in.
DROP_TAGS = {
    "monochrome", "greyscale", "grayscale", "comic", "manga", "speech_bubble",
    "speech bubble", "text", "english_text", "english text", "japanese_text",
    "translated", "sound_effects", "sound effects", "onomatopoeia", "spoken_ellipsis",
    "screentone", "halftone", "lineart", "sketch", "border", "white_border",
    "black_border", "panel", "4koma", "multiple_views", "sequential", "dialogue",
    "commentary", "artist_name", "signature", "watermark", "page_number",
    "1koma", "2koma", "3koma", "split_screen", "inset",
    # Drawn effects a manga uses for speed. Said to the redraw, they come out
    # as a frame-wide smear (seen on the 3080); the video makes the motion.
    "motion_blur", "motion blur", "blurry", "blurry_background", "speed_lines", "speed lines",
    "motion_lines", "motion lines", "emphasis_lines", "emphasis lines", "afterimage",
    "chromatic_aberration", "film_grain", "jpeg_artifacts",
    "censored", "letterboxed",
}

STYLE = "anime screencap, anime coloring, colorful, detailed background"
NEGATIVE = ("monochrome, greyscale, comic, manga, speech bubble, text, letters, "
            "sound effects, screentone, halftone, sketch, border, panel, "
            "blurry, motion blur, speed lines, "
            "multiple views, watermark, signature, lowres, bad anatomy, bad hands, "
            "worst quality, low quality")


def keep_tags(tags: list[str]) -> list[str]:
    """The tagger's tags with the black-and-white-page ones taken out."""
    out = []
    for tag in tags:
        clean = tag.strip()
        if not clean or clean.lower() in DROP_TAGS or clean.lower().replace(" ", "_") in DROP_TAGS:
            continue
        if clean not in out:
            out.append(clean)
    return out


def prompt(scene: str, designs: list[str], tags: list[str]) -> str:
    """One frame's prompt: style, who is in it (in colour), what is drawn."""
    parts = [STYLE, *[d for d in designs if d], *keep_tags(tags)]
    if scene:
        parts.append(scene)
    return ", ".join(p.strip().strip(",") for p in parts if p and p.strip())
