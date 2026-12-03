"""Convertit une scène Excalidraw (.excalidraw) en SVG, sans dépendance (bibliothèque standard).

    python3 docs/excalidraw_svg.py docs/processus.excalidraw docs/processus.svg

Appelé par gen_processus.py, qui écrit le .excalidraw et le .svg côte à côte ; le SVG est l'image
affichée dans la méthodologie (methodologie.qmd). Ne gère que ce que gen_processus.py produit :
rectangles, losanges, ellipses, textes, lignes et flèches, sans effet « dessiné main » (roughness 0),
ce qui suffit pour un rendu fidèle.
"""
import json
import math
import sys
from xml.sax.saxutils import escape

MARGIN = 20
FONTS = {
    1: 'Virgil, "Segoe Print", cursive',
    2: 'Helvetica, Arial, "Liberation Sans", sans-serif',
    3: '"Cascadia Code", Consolas, Menlo, "DejaVu Sans Mono", monospace',
    5: 'Excalifont, Virgil, "Segoe Print", cursive',
}
HEAD_LEN, HEAD_ANGLE = 15, math.radians(25)


def num(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")


def attr(**kw) -> str:
    return " ".join(f'{k.rstrip("_").replace("_", "-")}="{escape(str(v), {chr(34): "&quot;"})}"'
                    for k, v in kw.items() if v is not None)


def stroke(e: dict) -> dict:
    sw = e.get("strokeWidth", 1)
    dash = {"dashed": f"8 {num(8 + sw)}", "dotted": f"1.5 {num(6 + sw)}"}.get(e.get("strokeStyle"))
    return {"stroke": e.get("strokeColor", "#000000"), "stroke_width": num(sw), "stroke_dasharray": dash}


def fill(e: dict) -> str:
    bg = e.get("backgroundColor") or "transparent"
    return "none" if bg == "transparent" else bg


def arrowhead(kind: str, tip: tuple, prev: tuple, e: dict) -> str:
    """Pointe en `tip`, orientée selon le segment prev -> tip."""
    angle = math.atan2(tip[1] - prev[1], tip[0] - prev[0])
    seg = math.dist(tip, prev)
    length = min(HEAD_LEN, seg / 2) if seg else HEAD_LEN
    wings = [(tip[0] - length * math.cos(angle + s * HEAD_ANGLE), tip[1] - length * math.sin(angle + s * HEAD_ANGLE))
             for s in (1, -1)]
    st = {**stroke(e), "stroke_dasharray": None}
    if kind == "triangle":
        pts = " ".join(f"{num(x)},{num(y)}" for x, y in (wings[0], tip, wings[1]))
        return f'<polygon {attr(points=pts, fill=st["stroke"], **st)}/>'
    pts = " ".join(f"{num(x)},{num(y)}" for x, y in (wings[0], tip, wings[1]))
    return f'<polyline {attr(points=pts, fill="none", stroke_linecap="round", stroke_linejoin="round", **st)}/>'


def element(e: dict) -> list[str]:
    t, x, y = e["type"], e["x"], e["y"]
    w, h = e.get("width", 0), e.get("height", 0)
    if t == "rectangle":
        return [f'<rect {attr(x=num(x), y=num(y), width=num(w), height=num(h), fill=fill(e), **stroke(e))}/>']
    if t == "diamond":
        pts = f"{num(x + w / 2)},{num(y)} {num(x + w)},{num(y + h / 2)} {num(x + w / 2)},{num(y + h)} {num(x)},{num(y + h / 2)}"
        return [f'<polygon {attr(points=pts, fill=fill(e), **stroke(e))}/>']
    if t == "ellipse":
        return [f'<ellipse {attr(cx=num(x + w / 2), cy=num(y + h / 2), rx=num(w / 2), ry=num(h / 2), fill=fill(e), **stroke(e))}/>']
    if t in ("line", "arrow"):
        pts = [(x + px, y + py) for px, py in e["points"]]
        out = [f'<polyline {attr(points=" ".join(f"{num(a)},{num(b)}" for a, b in pts), fill="none", stroke_linejoin="round", **stroke(e))}/>']
        if len(pts) >= 2:
            if e.get("endArrowhead"):
                out.append(arrowhead(e["endArrowhead"], pts[-1], pts[-2], e))
            if e.get("startArrowhead"):
                out.append(arrowhead(e["startArrowhead"], pts[0], pts[1], e))
        return out
    if t == "text":
        fs, lh = e.get("fontSize", 20), e.get("lineHeight", 1.25)
        align = e.get("textAlign", "left")
        anchor, ax = {"center": ("middle", x + w / 2), "right": ("end", x + w)}.get(align, ("start", x))
        spans = "".join(f'<tspan {attr(x=num(ax), y=num(y + (i + 0.5) * fs * lh + 0.35 * fs))}>{escape(line)}</tspan>'
                        for i, line in enumerate(e["text"].split("\n")))
        a = attr(font_family=FONTS.get(e.get("fontFamily"), "sans-serif"), font_size=num(fs),
                 fill=e.get("strokeColor", "#000000"), text_anchor=anchor)
        return [f'<text xml:space="preserve" {a}>{spans}</text>']
    return []


def to_svg(doc: dict) -> str:
    els = [e for e in doc["elements"] if not e.get("isDeleted")]
    xs, ys = [], []
    for e in els:
        if e["type"] in ("line", "arrow"):
            xs += [e["x"] + px for px, _ in e["points"]]
            ys += [e["y"] + py for _, py in e["points"]]
        else:
            xs += [e["x"], e["x"] + e.get("width", 0)]
            ys += [e["y"], e["y"] + e.get("height", 0)]
    x0, y0 = min(xs) - MARGIN, min(ys) - MARGIN
    w, h = max(xs) + MARGIN - x0, max(ys) + MARGIN - y0
    bg = (doc.get("appState") or {}).get("viewBackgroundColor") or "#ffffff"
    lines = [f'<svg xmlns="http://www.w3.org/2000/svg" {attr(viewBox=f"{num(x0)} {num(y0)} {num(w)} {num(h)}", width=num(w), height=num(h))}>',
             f'<rect {attr(x=num(x0), y=num(y0), width=num(w), height=num(h), fill=bg)}/>']
    for e in els:
        lines += element(e)
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage : python3 docs/excalidraw_svg.py ENTREE.excalidraw SORTIE.svg")
    with open(sys.argv[1], encoding="utf-8") as f:
        svg = to_svg(json.load(f))
    with open(sys.argv[2], "w", encoding="utf-8") as f:
        f.write(svg)
