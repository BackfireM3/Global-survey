#!/usr/bin/env python3
"""Fabrique assets/fond-carte.json à partir de Natural Earth (domaine public).

À relancer seulement pour changer la carte ; la génération quotidienne n'en a pas besoin.
    git clone --depth 1 --filter=blob:none https://github.com/nvkelso/natural-earth-vector
    pip install shapely
    python3 outils/generer_fond.py natural-earth-vector/geojson
"""
import json
import sys
from pathlib import Path

from shapely import segmentize
from shapely.geometry import box, shape
from shapely.ops import transform

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from build import CARTE_LAT_MAX, CARTE_LAT_MIN, _projf  # noqa: E402

COURTS = {"République populaire de Chine": "Chine", "République démocratique du Congo": "RD Congo",
          "République du Congo": "Congo", "République centrafricaine": "Centrafrique", "Viêt Nam": "Viêt Nam",
          "États fédérés de Micronésie": "Micronésie", "Territoire britannique de l’océan Indien": "",
          "Cité du Vatican": "", "glacier de Siachen": "", "Chypre du Nord": ""}


def nom(n):
    n = COURTS.get(n, n)
    return n[:1].upper() + n[1:]

SRC = Path(sys.argv[1])
K = 20                       # coordonnées entières : 1 unité de carte = 20 pas (voir transform dans app.js)
FENETRE = box(-180, CARTE_LAT_MIN, 180, CARTE_LAT_MAX)


def lire(nom):
    return json.loads((SRC / f"ne_{nom}.geojson").read_text(encoding="utf-8"))["features"]


def _pt(x, y, z=None):
    return tuple(zip(*(_projf(a, b) for a, b in zip(x, y)))) if hasattr(x, "__iter__") else _projf(x, y)


def projeter(g, tol, aire=0.0):
    """Découpe à la fenêtre, projette, simplifie ; écarte les polygones plus petits que « aire »."""
    g = g if g.is_valid else g.buffer(0)
    g = transform(_pt, segmentize(g.intersection(FENETRE), 2)).simplify(tol)
    for p in getattr(g, "geoms", [g]):
        if p.is_empty or (p.geom_type == "Polygon" and p.area < aire) or p.geom_type == "Point":
            continue
        yield p


def trace(pts, ferme):
    q = [(round(x * K), round(y * K)) for x, y in pts]
    if ferme:
        q = q[:-1]
    d, prec = [f"M{q[0][0]} {q[0][1]}l"], q[0]
    for x, y in q[1:]:
        if (x, y) != prec:
            d.append(f"{x - prec[0]} {y - prec[1]} ")
            prec = (x, y)
    if len(d) < (3 if ferme else 2):
        return ""
    return "".join(d).rstrip().replace(" -", "-") + ("z" if ferme else "")


def chemin(feats, tol, aire=0.0, si=lambda p: True):
    d = []
    for f in feats:
        if not f["geometry"] or not si(f["properties"]):
            continue
        for p in projeter(shape(f["geometry"]), tol, aire):
            if p.geom_type == "Polygon":
                d.append(trace(p.exterior.coords, True))
                d += [trace(i.coords, True) for i in p.interiors if abs(shape({"type": "Polygon", "coordinates": [i.coords]}).area) >= aire]
            elif p.geom_type in ("LineString", "LinearRing"):
                d.append(trace(p.coords, False))
    return "".join(d)


def pos(lon, lat):
    x, y = _projf(lon, lat)
    return round(x, 1), round(y, 1)


dans = lambda lat: CARTE_LAT_MIN < lat < CARTE_LAT_MAX - 2  # noqa: E731
cadre = ([(lo, CARTE_LAT_MAX) for lo in range(-180, 181, 3)] + [(180, la) for la in range(CARTE_LAT_MAX, CARTE_LAT_MIN - 1, -2)]
         + [(lo, CARTE_LAT_MIN) for lo in range(180, -181, -3)] + [(-180, la) for la in range(CARTE_LAT_MIN, CARTE_LAT_MAX + 1, 2)])
grille = ([[(lo, la) for la in range(CARTE_LAT_MIN, CARTE_LAT_MAX + 1, 2)] for lo in range(-150, 180, 30)]
          + [[(lo, la) for lo in range(-180, 181, 3)] for la in range(-30, CARTE_LAT_MAX, 30)])
fond = {"v": 4, "k": K, "couches": {
    "cadre": trace([_projf(*p) for p in cadre + cadre[:1]], True),
    "grille": "".join(trace([_projf(*p) for p in l], False) for l in grille),
    "p1": chemin(lire("10m_bathymetry_K_200"), .18, .8),
    "p2": chemin(lire("10m_bathymetry_I_2000"), .2, 1.5),
    "p3": chemin(lire("10m_bathymetry_G_4000"), .3, 5),
    "p4": chemin(lire("10m_bathymetry_F_5000"), .32, 7),
    "terre": chemin(lire("50m_land"), .045, .012),
    "glace": chemin(lire("50m_glaciated_areas"), .12, .3),
    "lacs": chemin(lire("50m_lakes"), .05, .05),
    "fleuves": chemin(lire("50m_rivers_lake_centerlines"), .07, 0, lambda p: p["scalerank"] <= 5),
    "villes": chemin(lire("50m_urban_areas"), .1, .12),
    "front": chemin(lire("50m_admin_0_boundary_lines_land"), .045),
    "litige": chemin(lire("50m_admin_0_boundary_lines_disputed_areas"), .045),
}}
# Étiquettes : [nom, x, y, zoom minimal d'affichage]
pays = []
for f in lire("50m_admin_0_countries"):
    p = f["properties"]
    if dans(p["LABEL_Y"]) and p["TYPE"] != "Dependency" and p["ADM0_A3"] != "ATA" and nom(p["NAME_FR"]):
        pays.append([nom(p["NAME_FR"]), *pos(p["LABEL_X"], p["LABEL_Y"]), 1 if p["LABELRANK"] <= 2 else 1.6 if p["LABELRANK"] <= 3 else 2.6 if p["LABELRANK"] <= 4 else 4])
villes = []
for f in lire("50m_populated_places"):
    p = f["properties"]
    lon, lat = f["geometry"]["coordinates"]
    capitale = p["FEATURECLA"].startswith("Admin-0 capital")
    if dans(lat) and (capitale or p["SCALERANK"] <= 2):
        villes.append([p["NAME_FR"] or p["NAME"], *pos(lon, lat), (2.2 if p["SCALERANK"] <= 2 else 3 if p["SCALERANK"] <= 5 else 4.5) if capitale else 4.4 if p["SCALERANK"] <= 1 else 6, int(capitale)])
villes.sort(key=lambda v: (-v[4], v[3]))
mers = []
for f in lire("50m_geography_marine_polys"):
    p = f["properties"]
    if p["scalerank"] <= 3 and p.get("name_fr"):
        c = shape(f["geometry"]).representative_point()
        if dans(c.y):
            mers.append([nom(p["name_fr"]), *pos(c.x, c.y), 1 if p["scalerank"] == 0 else 2 if p["scalerank"] <= 1 else 3.4])
fond |= {"pays": pays, "villes": villes, "mers": mers}

sortie = ROOT / "assets" / "fond-carte.json"
sortie.write_text(json.dumps(fond, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
print({k: len(v) // 1024 for k, v in fond["couches"].items()}, len(pays), len(villes), len(mers), f"{sortie.stat().st_size // 1024} Ko")
