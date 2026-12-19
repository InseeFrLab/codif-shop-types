"""Génère docs/processus.excalidraw : le schéma du pipeline (entrées -> regex -> LLM -> sorties).

    uv run docs/gen_processus.py docs/processus.excalidraw

Écrit aussi docs/processus.svg (même nom, extension .svg, via excalidraw_svg.py) : c'est l'image
affichée dans la méthodologie (methodologie.qmd). Les deux fichiers sont commités ; la CI qui publie
la méthodologie les régénère avec ce script (bibliothèque standard seulement : python3 suffit).

À relancer après TOUT changement du pipeline (entrées, règles, prompt, colonnes de sortie, cache…) :
on modifie les textes ici plutôt que dans Excalidraw, pour que le schéma reste reproductible.
Le script vérifie qu'aucun bloc ne se chevauche, qu'aucune flèche ne traverse un texte et que chaque
bloc reste dans sa colonne.
"""
import json
import random
import sys
import textwrap
from pathlib import Path

from excalidraw_svg import to_svg  # même dossier que ce script

random.seed(7)
CW16 = 8.6   # largeur moyenne d'un caractère à 16 px (Helvetica), un peu généreuse
CW16_MONO = 9.7  # idem pour la police à chasse fixe (fontFamily 3) : 0,6 em, la plus large des polices de repli
LH = 1.25
PAD = 16
BOX_FS, ANN_FS, LAB_FS = 18, 15, 14
ANN_COLOR = "#555555"
INK = "#3a3a3a"        # traits
TXT = "#161616"        # texte
NAVY = "#000091"       # bleu institutionnel (titres)
elements, by_id = [], {}


def base(id_, type_, x, y, w, h, **kw):
    e = {"id": id_, "type": type_, "x": x, "y": y, "width": w, "height": h, "angle": 0,
         "strokeColor": INK, "backgroundColor": "transparent", "fillStyle": "solid",
         "strokeWidth": 1, "strokeStyle": "solid", "roughness": 0, "opacity": 100,
         "groupIds": [], "frameId": None, "roundness": None, "seed": random.randint(1, 2**31),
         "version": 1, "versionNonce": random.randint(1, 2**31), "isDeleted": False,
         "boundElements": [], "updated": 1, "link": None, "locked": False}
    e.update(kw)
    elements.append(e)
    by_id[id_] = e
    return e


def tsize(text, fs, family=2):
    lines = text.split("\n")
    cw = CW16_MONO if family == 3 else CW16
    return max(len(l) for l in lines) * cw * fs / 16, len(lines) * fs * LH


def text_el(id_, text, x, y, fs, container=None, align="center", color=TXT, family=2):
    w, h = tsize(text, fs, family)
    return base(id_, "text", x, y, w, h, strokeColor=color, text=text, fontSize=fs, fontFamily=family,
                textAlign=align, verticalAlign="middle", containerId=container, originalText=text,
                lineHeight=LH, autoResize=True)


def box(id_, text, x, y, bg, w=240, shape="rectangle", dashed=False):
    tw, th = tsize(text, BOX_FS)
    if shape == "diamond":
        w, h = tw * 2 + 30, th * 2 + 30
    else:
        w, h = max(w, tw + 2 * PAD), th + 2 * PAD
    r = base(id_, shape, x, y, w, h, backgroundColor=bg, strokeStyle="dashed" if dashed else "solid",
             roundness=None)
    t = text_el(id_ + "_t", text, x + (w - tw) / 2, y + (h - th) / 2, BOX_FS, container=id_)
    r["boundElements"].append({"type": "text", "id": t["id"]})
    return r


def move(e, x=None, y=None):
    """Déplace une bulle et son texte."""
    t = by_id.get(e["id"] + "_t")
    dx = 0 if x is None else x - e["x"]
    dy = 0 if y is None else y - e["y"]
    e["x"] += dx; e["y"] += dy
    if t:
        t["x"] += dx; t["y"] += dy


def ann(id_, text, x, y, chars=40):
    """Explication en langage naturel, texte libre gris."""
    wrapped = "\n".join(textwrap.fill(p, chars) for p in text.split("\n"))
    return text_el(id_, wrapped, x, y, ANN_FS, align="left", color=ANN_COLOR)


def bottom(e):
    return e["y"] + e["height"]


def cy(e):
    return e["y"] + e["height"] / 2


def anchor(e, side):
    x, y, w, h = e["x"], e["y"], e["width"], e["height"]
    return {"r": (x + w, y + h / 2), "l": (x, y + h / 2), "t": (x + w / 2, y), "b": (x + w / 2, y + h)}[side]


def arrow(id_, a, sa, b, sb, label=None, dashed=False, via=None, shift=(0, 0, 0, 0), label_seg=None):
    x0, y0 = anchor(by_id[a], sa)
    x1, y1 = anchor(by_id[b], sb)
    x0, y0, x1, y1 = x0 + shift[0], y0 + shift[1], x1 + shift[2], y1 + shift[3]
    pts = [(x0, y0)] + (via or []) + [(x1, y1)]
    rel = [[px - x0, py - y0] for px, py in pts]
    xs = [p[0] for p in rel]; ys = [p[1] for p in rel]
    e = base(id_, "arrow", x0, y0, max(xs) - min(xs), max(ys) - min(ys),
             strokeStyle="dashed" if dashed else "solid", roundness=None, strokeWidth=1.5,
             points=rel, lastCommittedPoint=None,
             startBinding={"elementId": a, "focus": 0, "gap": 4},
             endBinding={"elementId": b, "focus": 0, "gap": 4},
             startArrowhead=None, endArrowhead="arrow", elbowed=False)
    by_id[a]["boundElements"].append({"type": "arrow", "id": id_})
    by_id[b]["boundElements"].append({"type": "arrow", "id": id_})
    if label:
        segs = list(zip(pts, pts[1:]))
        seg = segs[label_seg] if label_seg is not None else max(segs, key=lambda s: abs(s[1][0] - s[0][0]) + abs(s[1][1] - s[0][1]))
        (ax, ay), (bx, by) = seg
        tw, th = tsize(label, LAB_FS)
        t = text_el(id_ + "_t", label, (ax + bx) / 2 - tw / 2, (ay + by) / 2 - th / 2, LAB_FS, container=id_)
        e["boundElements"].append({"type": "text", "id": t["id"]})
    return e


GRAY, BLUE, LBLUE, VIOLET, LVIOLET, GREEN, YELLOW, RED = (
    "#eeeeee", "#cfdcf2", "#e8eef8", "#d9d3ee", "#ebe8f6", "#d5eedd", "#fbefc9", "#f7dcd9")
TOP = 170
G = 14          # écart bulle -> explication
STEP = 60       # écart explication -> bulle suivante
W_IN, W_RX, W_LLM, W_OUT = 460, 520, 570, 380
BW_IN = 220     # largeur des bulles de la colonne 1
PREP = "#ffffff"  # étapes de préparation (bulles en pointillés : faites une seule fois, hors run)
X_IN = 40
X_RX = X_IN + W_IN + 120
X_LLM = X_RX + W_RX + 170
X_OUT = X_LLM + W_LLM + 150
ANN_DX = 240    # explication à droite d'une bulle de 220 px

# ---------------------------------------------------------------- 0. Préparation (une seule fois, avant les runs)
d1 = box("D1", "Liste annotée\n(DRTI)", X_IN, TOP, GRAY, w=BW_IN, dashed=True)
ad1 = ann("aD1", "Liste_Pointsdevente_BDF2026.csv : environ 1 100 enseignes que la DRTI a rangées dans la nomenclature. Elle ne sert pas pendant les runs, mais une seule fois avant : pour écrire les règles regex et pour choisir les exemples donnés au modèle.",
          X_IN, bottom(d1) + G, 54)
p2 = box("P2", "Écriture des règles\n(une fois)", X_RX, 0, PREP, w=200, dashed=True)
move(p2, x=X_RX + 100 - p2["width"] / 2, y=cy(d1) - p2["height"] / 2)
ap2 = ann("aP2", "À la main, à partir de la liste annotée (rules/rules.py). Contrôle : aucune enseigne annotée ne doit recevoir un autre code que le sien (rules.evaluate_rules).",
          X_RX + 220, p2["y"], 36)
arrow("D1P2", "D1", "r", "P2", "l", dashed=True)

# ---------------------------------------------------------------- 2. Regex
r1 = box("R1", "Règles regex", X_RX, max(bottom(ad1) + 70, bottom(ap2) + 50), BLUE, w=200)
a = ann("aR1", "Chaque libellé est comparé à environ 270 expressions régulières. Les règles qui ont décidé sont notées dans la colonne regex_rules.",
        X_RX + 220, r1["y"], 36)
arrow("P2R1", "P2", "b", "R1", "t", dashed=True)
d = box("R2", "Une règle\nconclut ?", 0, max(bottom(r1), bottom(a)) + 40, LBLUE, shape="diamond")
move(d, x=X_RX + 100 - d["width"] / 2)
r3 = box("R3", "Oui : code trouvé", X_RX, bottom(d) + 50, GREEN, w=200)
r4 = box("R4", "Non : au LLM", X_RX + 300, 0, RED, w=200)
move(r4, y=cy(d) - r4["height"] / 2)
a3 = ann("aR3", "Y compris le code 99 quand le libellé n'est pas un magasin (« ILLISIBLE », « VIREMENT »…). Le LLM n'est pas appelé.",
         X_RX, bottom(r3) + G, 26)
a4 = ann("aR4", "Aucune règle ne reconnaît le libellé, ou plusieurs règles proposent des codes différents.",
         r4["x"], bottom(r4) + G, 26)
arrow("R1R2", "R1", "b", "R2", "t")
arrow("R2R3", "R2", "b", "R3", "t")
arrow("R2R4", "R2", "r", "R4", "l")
rx_bottom = max(bottom(a3), bottom(a4))

# ---------------------------------------------------------------- 3. LLM
def llm_step(id_, label, bg, text, y, below=False):
    b = box(id_, label, X_LLM, y, bg, w=230)
    if below:   # explication sous la bulle (quand des flèches partent à droite)
        t = ann("a" + id_, text, X_LLM, bottom(b) + G, 60)
    else:
        t = ann("a" + id_, text, X_LLM + max(ANN_DX, b["width"] + 20), y, 38)
    return b, t


def nxt(*es):
    return max(bottom(e) for e in es) + STEP


l1, t1 = llm_step("L1", "Couples à classer", LVIOLET,
                  "Une même enseigne dans une même commune n'est envoyée qu'une fois. Plusieurs couples sont traités en parallèle.", TOP)
l2, t2 = llm_step("L2", "Déjà dans le\ncache du run ?", LVIOLET,
                  "Seulement à la reprise d'un run interrompu (--resume) : les couples déjà classés par ce run sont relus dans son cache, sans nouvel appel au modèle.", nxt(l1, t1))
l5, t5 = llm_step("L5", "Prompt", LVIOLET,
                  "Le prompt, versionné dans Langfuse (version fixée à la création du run), donne au modèle la nomenclature et ses exemples annotés, le libellé et la commune. Il demande un code, une justification et une confiance (haute, moyenne, basse) ; 99 si l'enseigne n'est que probable. Chaque couple laisse une trace dans Langfuse : messages, recherches, réponse.", nxt(l2, t2))
l6 = box("L6", "Modèle llm.lab", X_LLM, nxt(l5, t5), VIOLET, w=230)
l7 = box("L7", "Recherche web", X_LLM + W_LLM - 220, l6["y"], BLUE, w=220)
t6 = ann("aL6", "Par défaut, une première recherche web (SearXNG ou Serper) est imposée au modèle ; avec --no-force-search, il décide seul s'il cherche. Il choisit combien de résultats lire (5 par défaut, jusqu'à 10 si les premiers ne suffisent pas). Si ce qu'il a lu ne permet pas de conclure, il peut chercher à nouveau, avec une autre requête ou plus de résultats : 3 recherches au plus par défaut (--max-searches, --max-results).\n"
         "Si la recherche reste indisponible (même après 2 nouvelles tentatives, aucune pour une erreur définitive comme des crédits épuisés), le couple est abandonné, sans code : ligne en erreur, refaite à la reprise. Après 5 abandons d'affilée, ou dès une erreur définitive, la passe s'arrête ; le reste attend la reprise.",
         X_LLM + ANN_DX, bottom(l6) + G, 38)
l8, t8 = llm_step("L8", "Vérification du code", LVIOLET,
                  "Le code proposé doit exister dans la nomenclature. Sinon la ligne est marquée en erreur et sera retentée à la reprise. La confiance va dans la colonne llm_confidence : les lignes « basse » sont à relire.",
                  nxt(l6, t6), below=True)
arrow("L1L2", "L1", "b", "L2", "t")
arrow("L2L5", "L2", "b", "L5", "t", label="non")
arrow("L5L6", "L5", "b", "L6", "t")
arrow("L6L7", "L6", "r", "L7", "l", shift=(0, -10, 0, -10))
arrow("L7L6", "L7", "l", "L6", "r", shift=(0, 10, 0, 10))
arrow("L6L8", "L6", "b", "L8", "t")
cx = X_RX + W_RX + 60   # couloir regex -> LLM
arrow("R4L1", "R4", "r", "L1", "l", via=[(cx, cy(r4)), (cx, cy(l1))])

# ---------------------------------------------------------------- 1. Entrées (et préparation de la nomenclature)
i1 = box("I1", "Liste d'enseignes", X_IN, 0, GRAY, w=BW_IN)
move(i1, y=cy(r1) - i1["height"] / 2)
ai1 = ann("aI1", "Un fichier Parquet (sur le S3 ou en local, colonnes MAG_DEP et COM_DEP) : une ligne par magasin, avec son libellé et sa commune.",
          X_IN, bottom(i1) + G, 26)
# Cache (--cache) : sorties de runs précédents, consultées avant la regex
k1 = box("K1", "Dans\n--cache ?", X_IN + BW_IN + 40, 0, LBLUE, shape="diamond")
move(k1, y=cy(r1) - k1["height"] / 2)
k3 = box("K3", "Oui : prédiction\nreprise", 0, bottom(k1) + 40, GREEN, w=190)
move(k3, x=k1["x"] + k1["width"] / 2 - k3["width"] / 2)
ak3 = ann("aK3", "--cache <runs ou fichiers de sortie> : un couple déjà codé reprend la prédiction la plus récente, sans regex ni LLM (colonne cache_source). Par défaut, réponses du LLM seulement.",
          k3["x"], bottom(k3) + G, 24)
d3 = box("D3", "Choix des exemples\n(une fois)", X_IN, max(bottom(ai1), bottom(ak3)) + STEP, PREP, w=BW_IN, dashed=True)
ad3 = ann("aD3", "llm.nomenclature_exemples, lancé une seule fois : jusqu'à 10 enseignes annotées par code, ajoutées à la nomenclature brute de la BdF (nmcl_magasins.csv).",
          X_IN + BW_IN + 20, d3["y"], 27)
i2 = box("I2", "Nomenclature\nenrichie", X_IN, max(bottom(d3), bottom(ad3)) + STEP, GRAY, w=BW_IN)
move(i2, y=max(i2["y"], rx_bottom + 60))
ai2 = ann("aI2", "nmcl_magasins_exemples.csv (S3) : les 76 codes, la plupart avec des exemples annotés. Lue à chaque run : elle est donnée au modèle dans le prompt, puis sert à vérifier sa réponse.",
          X_IN, bottom(i2) + G, 54)
i3 = box("I3", ".env", X_IN, bottom(ai2) + STEP, GRAY, w=BW_IN)
ai3 = ann("aI3", "Les réglages : clé d'API llm.lab, nom du modèle, moteur de recherche web utilisé, clés Langfuse.",
          X_IN, bottom(i3) + G, 54)
arrow("I1K1", "I1", "r", "K1", "l")
arrow("K1R1", "K1", "r", "R1", "l", label="non")
arrow("K1K3", "K1", "b", "K3", "t")
arrow("D1D3", "D1", "l", "D3", "l", dashed=True, via=[(X_IN - 12, cy(d1)), (X_IN - 12, cy(d3))])
arrow("D3I2", "D3", "b", "I2", "t", dashed=True)
cx2 = cx + 30
arrow("I2L5", "I2", "r", "L5", "l", dashed=True, via=[(cx2, cy(i2)), (cx2, cy(l5))], label_seg=0)
cx3 = cx + 60
arrow("I3L6", "I3", "r", "L6", "l", dashed=True, via=[(cx3, cy(i3)), (cx3, cy(l6))], label_seg=0)

# ---------------------------------------------------------------- 4. Outputs
o1 = box("O1", "Cache du run\n(local + S3)", X_OUT + (W_OUT - 240) / 2, 0, YELLOW)
move(o1, y=cy(l2) - o1["height"] / 2)
ao1 = ann("aO1", "Chaque réponse réussie est ajoutée à un fichier local dès qu'elle arrive, et toutes les 100 réponses, un Parquet est déposé dans cache/ du dossier du run sur le S3. Après un crash, --resume <identifiant> reprend le run là où il s'était arrêté. Quand le run est complet, le cache fait doublon avec la sortie et il est supprimé.",
          X_OUT, bottom(o1) + G, 46)
o2 = box("O2", "Fichier codé\n(_coded.parquet)", X_OUT + (W_OUT - 240) / 2, 0, GREEN)
move(o2, y=max(cy(l8) - o2["height"] / 2, bottom(ao1) + STEP))
ao2 = ann("aO2", "Écrit à la fin du run (et réécrit à chaque reprise) : il contient tout ce qui a été codé, avec le détail des recherches (trace_json), la version du prompt et le lien vers la trace Langfuse de chaque couple. Il est écrit dans le dossier du run (runs/<identifiant>/ sur le S3 par défaut), à côté de run.json (entrée et options du run). Juste avant l'écriture, un contrôle de cohérence regroupe les libellés équivalents (SAS, pluriel, article : « LES VERGERS DE VENDEE » = « VERGER DE VENDEE ») et signale ceux qui ont des codes différents (colonne coherence_codes). Voir l'exemple en bas.",
          X_OUT, bottom(o2) + G, 46)
gx = X_LLM + W_LLM + 60   # couloir LLM -> sorties
arrow("L8O2", "L8", "r", "O2", "l", via=[(gx + 30, cy(l8)), (gx + 30, cy(o2))] if abs(cy(l8) - cy(o2)) > 2 else None)
arrow("L8O1", "L8", "r", "O1", "l", via=[(gx, cy(l8) - 12), (gx, cy(o1))], shift=(0, -12, 0, 0))
ymid = l2["y"] - 28
arrow("O1L2", "O1", "t", "L2", "t", label="relu à la reprise (--resume)", dashed=True, shift=(0, 0, 60, 0),
      via=[(o1["x"] + o1["width"] / 2, ymid), (l2["x"] + l2["width"] / 2 + 60, ymid)], label_seg=1)

content_bottom = max(bottom(e) for e in elements if e["type"] != "arrow")
bus = content_bottom + 50
arrow("R3O2", "R3", "l", "O2", "r", label="code posé par la regex : directement dans le fichier codé",
      via=[(X_RX - 12, cy(r3)), (X_RX - 12, bus), (X_OUT + W_OUT + 40, bus), (X_OUT + W_OUT + 40, cy(o2))], label_seg=2)
arrow("K3O2", "K3", "r", "O2", "r", label="prédiction reprise du cache (--cache) : directement dans le fichier codé",
      via=[(X_RX - 40, cy(k3)), (X_RX - 40, bus + 30), (X_OUT + W_OUT + 60, bus + 30), (X_OUT + W_OUT + 60, cy(o2) + 14)],
      shift=(0, 0, 0, 14), label_seg=2)

# ---------------------------------------------------------------- 5. Exemple de sortie
ty = bus + 190
cols = [("libelle", 220, False), ("city", 230, False), ("code", 70, True), ("store_type", 330, True),
        ("method", 95, True), ("cache_source", 270, True), ("regex_rules", 130, True), ("llm_websearch", 135, True), ("llm_confidence", 140, True),
        ("llm_justification", 330, True), ("coherence_codes", 150, True)]
# (valeurs, exemple fictif ?) : lignes réelles d'abord, puis deux lignes fictives (en gris)
rows = [
    (["SUPER U", "ERQUY", "112", "Supermarchés, magasins multi-commerces", "regex", "", "112-01A", "", "", "", ""], False),
    (["ELEPHANT BLEU", "COUDEKERQUE-BRANCHE", "641", "Service d'entretien, de réparation…", "regex", "", "641-03A", "", "", "", ""], False),
    (["A KABOUL", "ALENCON", "411", "Restauration classique", "llm", "", "", "true", "haute", "A KABOUL est un restaurant…", ""], False),
    (["VERGER DE VENDEE", "SAINT-GILLES-CROIX-DE-VIE", "323", "Vente du producteur", "llm", "", "", "true", "haute",
      "Les Vergers de Vendée est un producteur…", "129,323"], False),
    (["LES VERGERS DE VENDEE", "OLONNE-SUR-MER", "129", "Autres commerces alimentaires spécialisés…", "llm", "", "", "true", "moyenne",
      "…une enseigne de producteurs vendéens…", "129,323"], False),
    (["LE FOURNIL DE LA GARE", "VANNES", "121", "Boulangerie, pâtisserie, viennoiserie…", "llm", "runs/<identifiant>/…_coded.parquet", "",
      "true", "haute", "Boulangerie artisanale à Vannes…", ""], True),
    (["ILLISIBLE", "", "99", "Commerce sans précision", "regex", "", "99-01A", "", "", "", ""], True),
    (["NOUVELLE ENSEIGNE", "LYON", "", "", "pending", "", "", "", "", "", ""], True),
]
CELL_H, CELL_FS = 34, 14
tx0 = X_IN
table_w = sum(w for _, w, _ in cols)
# accolades : colonnes d'entrée / colonnes ajoutées
w_in = sum(w for _, w, added in cols if not added)
for key, x, w, label, color in [("in", tx0, w_in, "colonnes du fichier d'entrée", ANN_COLOR),
                                ("add", tx0 + w_in, table_w - w_in, "colonnes ajoutées par run.py (extrait : il y en a d'autres)", "#1e7a3c")]:
    base(f"BR_{key}", "line", x + 4, ty - 8, w - 8, 0, strokeColor=color, strokeWidth=2, points=[[0, 0], [w - 8, 0]],
         lastCommittedPoint=None, startArrowhead=None, endArrowhead=None)
    text_el(f"BRT_{key}", label, x + 6, ty - 32, 14, align="left", color=color)


def cell(id_, text, x, y, w, bg, color=TXT, family=2):
    r = base(id_, "rectangle", x, y, w, CELL_H, backgroundColor=bg, strokeColor="#9a9a9a")
    if not text:  # cellule vide : pas d'élément texte
        return
    tw, th = tsize(text or " ", CELL_FS, family)
    assert tw <= w - 10, (text, tw, w)
    t = text_el(id_ + "_t", text, x + 8, y + (CELL_H - th) / 2, CELL_FS, container=id_, align="left", color=color, family=family)
    r["boundElements"].append({"type": "text", "id": t["id"]})


x = tx0
for j, (name, w, added) in enumerate(cols):
    cell(f"H{j}", name, x, ty, w, GREEN if added else GRAY, family=3)
    for i, (row, fictif) in enumerate(rows):
        cell(f"C{i}_{j}", row[j], x, ty + CELL_H * (i + 1), w, "#f6f6f6" if fictif else "#ffffff",
             color="#6a6a6a" if fictif else TXT)
    x += w
table_bottom = ty + CELL_H * (len(rows) + 1)
atab = ann("aTAB", "Lignes 1 à 5 : extraits réels de fichiers codés ; la colonne llm_confidence des lignes 3 à 5 est illustrative (extraits antérieurs à ce champ). Lignes 6 à 8 (en gris) : exemples fictifs d'une ligne reprise d'un run précédent avec --cache, d'un libellé qui n'est pas un magasin (codé 99) et d'une ligne pas encore traitée.\n"
    "« method » dit qui a posé le code : regex, llm, error (pas de code : échec du LLM, ou recherche web restée indisponible ; ligne refaite à la reprise) "
    "ou pending (pas encore traité, par exemple avec --limit, --no-llm, ou après l'arrêt de la passe LLM sur une panne de la recherche web).\n"
    "« cache_source » : vide pour les lignes codées par ce run. Ligne 6, le couple était déjà codé dans la sortie d'un run précédent donnée à --cache : la prédiction est reprise telle quelle, "
    "sans regex ni LLM (method, justification, recherches… sont ceux du run d'origine), et cache_source donne la sortie du run qui l'a produite (l'origine, même si elle a été reprise plusieurs fois).\n"
    "« regex_rules » donne les règles regex qui ont décidé, au format code-numéro-tier : 112-01A = 1re règle du code 112, "
    "tier A (déduite de la liste annotée ; B = extension à relire). Vide si aucune règle ne reconnaît le libellé ; "
    "pour un libellé ambigu, elle liste les règles en conflit (ex. 413-04B,652-02A) et regex_candidate_codes les codes concernés.\n"
    "« llm_websearch » : true quand le modèle a cherché sur le web avant de répondre, ce qui est le cas par défaut (une première recherche lui est imposée).\n"
    "« coherence_codes » : rempli par le contrôle de cohérence, à la fin du run. Lignes 4 et 5, deux écritures de la même enseigne ont reçu des codes différents (323 et 129) : "
    "les deux lignes portent la liste des codes du groupe (ces deux lignes viennent de deux tests distincts, réunies ici comme si elles étaient dans le même fichier). "
    "Le contrôle signale l'écart, il ne le corrige pas.\n"
    "« llm_confidence » : confiance déclarée par le modèle (haute, moyenne, basse). Pour relire en priorité : les lignes « basse », les codes 99, "
    "puis les lignes où coherence_codes n'est pas vide.",
    tx0, table_bottom + 14, 150)
# une ligne du cache du run (sous le tableau, à droite des explications : la colonne cache_source élargit le tableau)
cx0 = atab["x"] + atab["width"] + 60
cy0 = table_bottom + 14 + 32
text_el("CACHE_T", "Une ligne du cache du run", cx0, cy0 - 32, 14, align="left", color="#8a6d00")
cache_txt = ('{"label": "A KABOUL",\n "city": "ALENCON",\n "code": "411",\n "confidence": "haute",\n "justification": "A KABOUL est un\n    restaurant situé à Alençon…",\n'
             ' "model": "…", "provider": "serper",\n "tokens": 4055,\n "searches": "[ …1 recherche web… ]",\n'
             ' "calls": 2, "prompt_tokens": …,\n "completion_tokens": …,\n "duration_s": …, "inference_s": …,\n "search_s": …}')
tw, th = tsize(cache_txt, 13, family=3)
cb = base("CACHE", "rectangle", cx0, cy0, tw + 30, th + 24, backgroundColor=YELLOW, strokeColor="#9a9a9a")
ct = text_el("CACHE_tx", cache_txt, cx0 + 15, cy0 + 12, 13, container="CACHE", align="left", family=3)
cb["boundElements"].append({"type": "text", "id": ct["id"]})
doc_bottom = max(bottom(atab) + 10, cy0 + th + 24)

# ---------------------------------------------------------------- Cadres, titres
frames = []
HB = 40  # hauteur des bandeaux de titre
for key, title, x, w, y0, y1 in [("in", "1. Entrées, cache et préparation", X_IN, W_IN, TOP - 75, bus - 25),
                                 ("rx", "2. Règles regex", X_RX, W_RX, TOP - 75, bus - 25),
                                 ("llm", "3. LLM + recherche web", X_LLM, W_LLM, TOP - 75, bus - 25),
                                 ("out", "4. Sorties", X_OUT, W_OUT, TOP - 75, bus - 25),
                                 ("ex", "5. Ce qui sort, concrètement : le fichier codé et le cache du run", X_IN, X_OUT + W_OUT - X_IN, bus + 105, doc_bottom + 20)]:
    if key == "ex":
        frames.append(base(f"F_{key}", "rectangle", x - 25, y0 - 45, w + 50, y1 - y0 + 45, strokeColor="#cccccc"))
        frames.append(base(f"B_{key}", "rectangle", x - 25, y0 - 45, w + 50, HB, strokeColor=NAVY, backgroundColor=NAVY))
        frames.append(text_el(f"T_{key}", title, x, y0 - 45 + (HB - 20 * LH) / 2, 20, align="left", color="#ffffff"))
        continue
    frames.append(base(f"F_{key}", "rectangle", x - 25, y0, w + 50, y1 - y0, strokeColor="#cccccc"))
    frames.append(base(f"B_{key}", "rectangle", x - 25, y0, w + 50, HB, strokeColor=NAVY, backgroundColor=NAVY))
    frames.append(text_el(f"T_{key}", title, x, y0 + (HB - 20 * LH) / 2, 20, align="left", color="#ffffff"))
frames.append(text_el("TITLE", "Codage des enseignes dans la nomenclature de magasins : fonctionnement de run.py", 40, 24, 28, align="left", color=NAVY))
frames.append(text_el("NOTE", "Un run = « uv run run.py <fichier> » (reprise : --resume <identifiant>). Flèches pleines : le chemin d'une ligne du fichier. Pointillés : ce qui est lu en plus (nomenclature, réglages, cache). Bulles en pointillés : préparation faite une seule fois, avant les runs.",
                      40, 66, 15, align="left", color=ANN_COLOR))
for e in frames:
    elements.remove(e)
elements[:0] = frames

# ---------------------------------------------------------------- Contrôles
ids = {e["id"] for e in elements}
for e in elements:
    if e["type"] == "arrow":
        assert e["startBinding"]["elementId"] in ids and e["endBinding"]["elementId"] in ids
    if e["type"] == "text" and e["containerId"] and by_id[e["containerId"]]["type"] != "arrow":
        c = by_id[e["containerId"]]
        assert e["width"] <= c["width"] + 1, (e["id"], e["width"], c["width"])
solid = [e for e in elements if e["type"] in ("rectangle", "diamond", "text") and not e["id"].startswith(("F_", "T_", "B_", "TITLE", "NOTE", "H", "C", "BR", "aTAB"))
         and not (e["type"] == "text" and e["containerId"])]
for i, p in enumerate(solid):
    for q in solid[i + 1:]:
        if p["x"] < q["x"] + q["width"] and q["x"] < p["x"] + p["width"] and p["y"] < q["y"] + q["height"] and q["y"] < p["y"] + p["height"]:
            sys.exit(f"chevauchement {p['id']} / {q['id']}")
for key, x, w in [("in", X_IN, W_IN), ("rx", X_RX, W_RX), ("llm", X_LLM, W_LLM), ("out", X_OUT, W_OUT)]:
    for e in solid:
        if x - 25 <= e["x"] < x + w + 25:
            assert e["x"] + e["width"] <= x + w + 10, ("déborde de sa colonne", e["id"])

free = [e for e in solid if e["type"] == "text"]
for e in elements:
    if e["type"] != "arrow":
        continue
    P = [(e["x"] + px, e["y"] + py) for px, py in e["points"]]
    for (ax, ay), (bx, by) in zip(P, P[1:]):
        for k in range(1, 60):
            px, py = ax + (bx - ax) * k / 60, ay + (by - ay) * k / 60
            for t in free:
                if t["x"] - 4 < px < t["x"] + t["width"] + 4 and t["y"] - 4 < py < t["y"] + t["height"] + 4:
                    sys.exit(f"la flèche {e['id']} traverse le texte {t['id']}")
doc = {"type": "excalidraw", "version": 2, "source": "https://excalidraw.com", "elements": elements,
       "appState": {"gridSize": None, "viewBackgroundColor": "#ffffff"}, "files": {}}
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(doc, f, ensure_ascii=False, indent=1)
Path(sys.argv[1]).with_suffix(".svg").write_text(to_svg(doc), encoding="utf-8")
print(len(elements), "éléments ; bas", bus)
