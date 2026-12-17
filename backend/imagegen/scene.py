"""
Prompt -> Scene: the closed-vocabulary conditioning stage (design doc 6.3).

The document's staged plan starts with structured conditioning (shape, colour,
size, position, background, style) because those are exactly the attributes a
small model, or a deterministic renderer, can be held accountable for. This
module turns a sentence into that structured description and - importantly -
reports which words it understood and which it ignored, so the UI can be honest
about what a prompt actually controlled.

It is pure Python (no NumPy, no randomness): the same prompt always parses to
the same Scene. Randomness (auto colours, layout jitter) is applied later by
the renderer from the request seed, which is what makes results reproducible.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict

RGB = tuple[int, int, int]

COLORS: dict[str, RGB] = {
    "red": (220, 50, 47), "orange": (245, 130, 32), "yellow": (250, 205, 40),
    "green": (46, 160, 80), "lime": (160, 220, 50), "teal": (20, 150, 150),
    "cyan": (40, 200, 225), "blue": (50, 100, 230), "navy": (20, 35, 100),
    "purple": (130, 70, 200), "violet": (150, 100, 230), "magenta": (210, 40, 160),
    "pink": (245, 130, 180), "brown": (130, 80, 45), "black": (15, 15, 18),
    "white": (245, 245, 245), "gray": (140, 140, 145), "grey": (140, 140, 145),
    "silver": (192, 196, 204), "gold": (214, 156, 46), "golden": (214, 156, 46),
    "coral": (255, 111, 97), "turquoise": (64, 224, 208), "beige": (225, 205, 170),
    "maroon": (120, 25, 40), "olive": (110, 120, 40), "indigo": (75, 50, 160),
    "lavender": (190, 170, 235), "mint": (150, 230, 190), "peach": (255, 200, 160),
    "cream": (250, 240, 205),
}
DARKEN = {"dark", "deep"}
LIGHTEN = {"light", "pale", "pastel"}

# canonical shape -> synonyms (singular; plurals are normalised before lookup)
SHAPES: dict[str, tuple[str, ...]] = {
    "circle": ("circle", "ball", "dot", "disc", "disk", "sphere", "orb"),
    "square": ("square", "box", "cube", "tile"),
    "rectangle": ("rectangle", "rect"),
    "triangle": ("triangle", "pyramid"),
    "star": ("star",),
    "hexagon": ("hexagon", "hex"),
    "pentagon": ("pentagon",),
    "diamond": ("diamond", "rhombus", "gem"),
    "heart": ("heart",),
    "ring": ("ring", "donut", "doughnut", "halo"),
    "cross": ("cross", "plus"),
    "crescent": ("crescent",),
}
# Things (not geometric shapes) the renderer can draw by combining shapes.
COMPOSITES: dict[str, tuple[str, ...]] = {
    "car": ("car", "automobile", "vehicle", "sedan"),
    "house": ("house", "home", "cottage", "cabin"),
    "tree": ("tree", "pine"),
    "flower": ("flower", "blossom"),
    "rocket": ("rocket", "spaceship"),
    "boat": ("boat", "ship", "sailboat"),
    "mountain": ("mountain", "hill", "peak"),
    "fish": ("fish",),
    "balloon": ("balloon",),
    "cloud": ("cloud",),
}
_SHAPE_LOOKUP = {w: canon for canon, words in {**SHAPES, **COMPOSITES}.items() for w in words}


def supported_subjects() -> dict[str, list[str]]:
    """What the shapes engine can draw, for 'I can't draw that' messages."""
    return {"things": list(COMPOSITES), "shapes": list(SHAPES)}

# words that mean "a shape with its own default colour/style"
SCENE_OBJECTS = {
    "sun": ("circle", "gold", {"glow"}, (0.5, 0.42)),
    "moon": ("crescent", "cream", {"glow"}, (0.5, 0.42)),
}

SIZES = {"tiny": 0.18, "mini": 0.18, "small": 0.32, "little": 0.32, "medium": 0.5,
         "big": 0.72, "large": 0.72, "huge": 0.95, "giant": 0.95, "massive": 0.95}
NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
           "seven": 7, "eight": 8, "nine": 9, "ten": 10, "pair": 2, "couple": 2,
           "trio": 3, "dozen": 12}
STYLE_WORDS = {
    "shadow": "shadow", "shadowed": "shadow", "soft": "shadow",
    "glow": "glow", "glowing": "glow", "neon": "glow",
    "outline": "outline", "outlined": "outline", "stroke": "outline", "wireframe": "outline",
    "grain": "grain", "grainy": "grain", "noisy": "grain", "film": "grain",
    "shaded": "shade", "3d": "shade", "lit": "shade",
    "flat": "flat", "minimal": "flat", "minimalist": "flat",
}
POSITION_WORDS = {"left", "right", "top", "bottom", "center", "centre", "middle", "corner",
                  "upper", "lower"}
TILT_WORDS = {"tilted", "rotated", "slanted", "angled"}
LAYOUT_WORDS = {"row", "line", "grid", "scattered", "scatter", "cluster", "pattern"}
ABSTRACT_WORDS = {"abstract", "waves", "wave", "flow", "flowing", "swirl", "swirls",
                  "aurora", "texture", "gradient", "background", "backdrop"}

# background presets: ordered colour stops, top -> bottom
BACKGROUND_PRESETS: dict[str, list[RGB]] = {
    "sunset": [(35, 24, 80), (200, 60, 90), (250, 160, 70)],
    "dusk": [(25, 20, 60), (120, 50, 110), (240, 140, 90)],
    "sunrise": [(70, 90, 170), (250, 170, 120), (255, 220, 150)],
    "dawn": [(70, 90, 170), (250, 170, 120), (255, 220, 150)],
    "night": [(5, 8, 25), (15, 25, 70)],
    "midnight": [(5, 8, 25), (15, 25, 70)],
    "space": [(2, 2, 10), (20, 10, 45)],
    "ocean": [(10, 60, 120), (20, 140, 170), (190, 230, 235)],
    "sea": [(10, 60, 120), (20, 140, 170), (190, 230, 235)],
    "sky": [(70, 140, 230), (190, 225, 250)],
    "forest": [(10, 40, 25), (30, 100, 55), (120, 170, 90)],
    "desert": [(240, 200, 140), (225, 150, 80), (150, 80, 50)],
    "aurora": [(5, 12, 30), (20, 120, 110), (110, 60, 170)],
    "candy": [(255, 170, 200), (200, 170, 255), (160, 220, 255)],
}

STOPWORDS = {
    "a", "an", "the", "of", "with", "and", "on", "in", "at", "to", "is", "are", "some",
    "image", "picture", "drawing", "illustration", "render", "generate", "make", "create",
    "draw", "me", "please", "showing", "shape", "shapes", "simple", "it", "its", "that",
    "this", "for", "my", "by", "next", "over", "under", "against", "from", "there", "i",
    "want", "like", "just", "very", "one", "background", "backdrop", "style", "color",
    "colour", "colored", "coloured",
}


@dataclass
class Obj:
    shape: str
    color: RGB | None = None           # None -> picked from the seed by the renderer
    color_name: str = "auto"
    size: float = 0.5                  # radius as a fraction of half the short side
    pos: tuple[float, float] | None = None   # (x, y) as fractions of width/height
    tilt: bool = False
    styles: tuple[str, ...] = ()       # extra per-object styles (e.g. sun -> glow)
    alpha: float = 1.0                 # coverage multiplier (used by composite parts such as ground shadows)


@dataclass
class Background:
    kind: str = "auto"                 # auto | solid | gradient | preset
    stops: list[RGB] = field(default_factory=list)
    name: str = ""


@dataclass
class Scene:
    mode: str = "shapes"               # shapes | abstract
    objects: list[Obj] = field(default_factory=list)
    background: Background = field(default_factory=Background)
    styles: list[str] = field(default_factory=list)
    palette: list[RGB] = field(default_factory=list)   # abstract mode colours
    layout: str = "auto"
    understood: list[dict] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------

def _singular(tok: str) -> str:
    if tok in _SHAPE_LOOKUP or tok in SCENE_OBJECTS:
        return tok
    for suffix, repl in (("ies", "y"), ("es", ""), ("s", "")):
        if tok.endswith(suffix) and len(tok) > len(suffix) + 2:
            cand = tok[: -len(suffix)] + repl
            if cand in _SHAPE_LOOKUP or cand in SCENE_OBJECTS:
                return cand
    return tok


def _shade(rgb: RGB, mods: set[str]) -> RGB:
    if mods & DARKEN:
        return tuple(int(c * 0.55) for c in rgb)  # type: ignore[return-value]
    if mods & LIGHTEN:
        return tuple(int(c + (255 - c) * 0.5) for c in rgb)  # type: ignore[return-value]
    return rgb


def parse_prompt(prompt: str) -> Scene:
    """Parse a sentence into a Scene. Deterministic; never raises on odd input."""
    text = (prompt or "").lower()[:600]
    toks = re.findall(r"[a-z0-9']+", text)
    scene = Scene()
    consumed = [False] * len(toks)

    def mark(*idx: int) -> None:
        for i in idx:
            consumed[i] = True

    # 1) "gradient from <colour> to <colour>"
    for i in range(len(toks) - 3):
        if toks[i] == "from" and toks[i + 1] in COLORS and toks[i + 2] == "to" and toks[i + 3] in COLORS:
            scene.background = Background("gradient", [COLORS[toks[i + 1]], COLORS[toks[i + 3]]], "custom")
            scene.understood.append({"kind": "background", "value": f"{toks[i + 1]} to {toks[i + 3]} gradient"})
            mark(i, i + 1, i + 2, i + 3)

    # 2) walk tokens, attaching modifiers to the next shape
    pending: dict = {"color": None, "mods": set(), "size": None, "count": None, "tilt": False, "idx": []}
    recent_bg: list[int] = []          # colour/preset/gradient token indices since the last boundary
    last_obj_group: list[Obj] = []     # objects created by the most recent shape phrase
    pos_open = False                   # position words may still attach to last_obj_group
    pos_words: list[str] = []
    abstract_hits: list[str] = []
    leftover_colors: list[RGB] = []

    def reset_pending() -> None:
        pending.update(color=None, mods=set(), size=None, count=None, tilt=False, idx=[])

    def apply_pos(words: list[str]) -> tuple[float, float]:
        fx = 0.5
        fy = 0.5
        for w in words:
            if w == "left":
                fx = 0.25
            elif w == "right":
                fx = 0.75
            elif w in ("top", "upper"):
                fy = 0.25
            elif w in ("bottom", "lower"):
                fy = 0.75
        return (fx, fy)

    for i, raw in enumerate(toks):
        tok = _singular(raw)

        if tok in SCENE_OBJECTS or tok in _SHAPE_LOOKUP:
            if tok in SCENE_OBJECTS:
                canon, cname, extra, dpos = SCENE_OBJECTS[tok]
                color = COLORS[cname] if pending["color"] is None else pending["color"]
                cname = cname if pending["color"] is None else pending["cname"]
                styles = tuple(sorted(extra))
                pos = dpos
            else:
                canon = _SHAPE_LOOKUP[tok]
                color, cname, styles, pos = pending["color"], pending.get("cname", "auto"), (), None
            count = pending["count"] or (3 if (raw != tok and raw.endswith("s") and pending["count"] is None) else 1)
            size = pending["size"] if pending["size"] is not None else 0.5
            group = [Obj(canon, color, cname if color else "auto", size, pos, pending["tilt"], styles)
                     for _ in range(min(count, 12))]
            scene.objects.extend(group)
            desc = {"kind": "shape", "value": canon if count == 1 else f"{count} × {canon}"}
            if color:
                desc["color"] = cname
            scene.understood.append(desc)
            mark(i, *pending["idx"])
            last_obj_group = group
            pos_open, pos_words = True, []
            reset_pending()
            recent_bg = []
            continue

        if tok == "background" or tok == "backdrop":
            mark(i)
            cols = [j for j in recent_bg if toks[j] in COLORS or toks[j] in BACKGROUND_PRESETS]
            if scene.background.kind == "auto" and cols:
                stops: list[RGB] = []
                name_parts = []
                mods: set[str] = set()
                for j in recent_bg:
                    if toks[j] in DARKEN | LIGHTEN:
                        mods.add(toks[j])
                    elif toks[j] in BACKGROUND_PRESETS:
                        stops = list(BACKGROUND_PRESETS[toks[j]]); name_parts = [toks[j]]
                        scene.background = Background("preset", stops, toks[j])
                    elif toks[j] in COLORS:
                        stops.append(_shade(COLORS[toks[j]], mods)); name_parts.append(toks[j]); mods = set()
                if scene.background.kind != "preset":
                    gradient = any(toks[j] == "gradient" for j in recent_bg) or len(stops) > 1
                    scene.background = Background("gradient" if gradient else "solid", stops, " ".join(name_parts))
                scene.understood.append({"kind": "background", "value": scene.background.name or "custom"})
                mark(*recent_bg)
                if pending["color"] is not None and recent_bg:
                    reset_pending()
            recent_bg = []
            continue

        if tok in BACKGROUND_PRESETS and scene.background.kind == "auto":
            scene.background = Background("preset", list(BACKGROUND_PRESETS[tok]), tok)
            scene.understood.append({"kind": "background", "value": tok})
            mark(i)
            pos_open = False
            continue

        if tok in COLORS:
            rgb = _shade(COLORS[tok], pending["mods"])
            pending["color"], pending["cname"] = rgb, ("dark " if pending["mods"] & DARKEN else
                                                       "light " if pending["mods"] & LIGHTEN else "") + tok
            pending["idx"].append(i)
            recent_bg.append(i)
            leftover_colors.append(rgb)
            pos_open = False
            continue
        if tok in DARKEN | LIGHTEN:
            pending["mods"].add(tok); pending["idx"].append(i); recent_bg.append(i); mark(i)
            continue
        if tok in SIZES:
            pending["size"] = SIZES[tok]; mark(i); pos_open = False
            scene.understood.append({"kind": "size", "value": tok})
            continue
        if tok in NUMBERS or (tok.isdigit() and 1 <= int(tok) <= 12):
            pending["count"] = NUMBERS.get(tok) or int(tok); mark(i); pos_open = False
            continue
        if tok in TILT_WORDS:
            pending["tilt"] = True; mark(i)
            continue
        if tok in STYLE_WORDS:
            style = STYLE_WORDS[tok]
            if style not in scene.styles:
                scene.styles.append(style)
                scene.understood.append({"kind": "style", "value": style})
            mark(i)
            continue
        if tok in POSITION_WORDS:
            mark(i)
            if pos_open and last_obj_group:
                pos_words.append(tok)
                fx_fy = apply_pos(pos_words)
                for o in last_obj_group:
                    o.pos = fx_fy
                if scene.understood and scene.understood[-1]["kind"] == "shape":
                    scene.understood[-1]["position"] = " ".join(pos_words)
            continue
        if tok == "gradient" and i not in recent_bg:
            recent_bg.append(i); mark(i)
            continue
        if tok in LAYOUT_WORDS:
            scene.layout = "grid" if tok == "grid" else "row" if tok in ("row", "line") else "scatter"
            scene.understood.append({"kind": "layout", "value": scene.layout})
            mark(i)
            continue
        if tok in ABSTRACT_WORDS:
            abstract_hits.append(tok); mark(i)
            continue
        if tok in STOPWORDS:
            mark(i)
            if tok in ("on", "with", "and", "in", "at"):
                recent_bg = []  # boundary: colours before it belong to a shape, not the background
            continue
        # unknown word: it breaks any open attachment
        pos_open = False

    # 3) what is left over
    if not scene.objects:
        scene.mode = "abstract"
        scene.palette = [c for c in leftover_colors][:4]
        scene.notes.append("No shapes were recognised, so I made an abstract composition.")
        if leftover_colors:
            scene.understood.append({"kind": "palette", "value": f"{len(scene.palette)} colour(s)"})
    elif pending["color"] is not None and scene.background.kind == "auto":
        # a trailing colour with no shape ("... on blue") reads as the background
        scene.background = Background("solid", [pending["color"]], pending.get("cname", ""))
        scene.understood.append({"kind": "background", "value": scene.background.name})
        mark(*pending["idx"])

    ignored = [t for j, t in enumerate(toks) if not consumed[j] and t not in STOPWORDS
               and t not in COLORS and t not in DARKEN | LIGHTEN]
    seen: list[str] = []
    for t in ignored:
        if t not in seen:
            seen.append(t)
    scene.ignored = seen[:8]
    if scene.ignored:
        scene.notes.append("Not part of this engine's vocabulary yet: " + ", ".join(scene.ignored) + ".")
    return scene
