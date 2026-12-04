#!/usr/bin/env python3
"""
VEILLE STRATÉGIQUE — générateur de page statique, sans IA, sans dépendance.

    python3 build.py              → récupère les flux et écrit public/
    python3 build.py --archive    → écrit aussi rapports/AAAA-MM-JJ.md
    python3 build.py --fixtures D → lit les flux depuis le dossier D (tests hors ligne)

Tout le paramétrage est dans config.toml. Python ≥ 3.11 (bibliothèque standard).
Seuls 3 fichiers sont nécessaires : build.py, config.toml, .github/workflows/veille.yml.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import shutil
import sys
import tomllib
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT / "public"
ASSETS = ROOT / "assets"
RAPPORTS = ROOT / "rapports"

USER_AGENT = "Mozilla/5.0 (compatible; VeilleStrategique/1.1; lecteur RSS personnel, 6 passages/jour)"
TIMEOUT = 20
MAX_BYTES = 5 * 1024 * 1024
ZONES_GENERIQUES = {"France", "États-Unis", "Union européenne"}  # trop larges pour juger la pertinence
NIVEAUX = {4: "CRITIQUE", 3: "ÉLEVÉ", 2: "MODÉRÉ", 1: "INFO"}


# ═══════════════════════════════════════════════════════════ normalisation

def _fold_char(c: str) -> str:
    c = c.lower()
    if c in "’‘`´":
        return "'"
    if c in "«»“”":
        return '"'
    if c in "‐‑‒–—":
        return "-"
    if c == "œ":
        return "oe"
    if c == "æ":
        return "ae"
    return "".join(ch for ch in unicodedata.normalize("NFKD", c) if not unicodedata.combining(ch))


def fold(text: str) -> str:
    """minuscules, sans accents, apostrophes et tirets uniformisés"""
    return "".join(_fold_char(c) for c in text)


def fold_with_map(text: str) -> tuple[str, list[int]]:
    """Comme fold(), mais renvoie aussi, pour chaque caractère produit, l'index d'origine."""
    out, idx = [], []
    for i, c in enumerate(text):
        f = _fold_char(c)
        out.append(f)
        idx.extend([i] * len(f))
    return "".join(out), idx


def compile_terms(terms: list[str]) -> re.Pattern | None:
    parts = []
    for t in sorted({fold(t.strip()) for t in terms if t.strip()}, key=len, reverse=True):
        p = re.escape(t)
        if t[0].isalnum():
            p = r"(?<![a-z0-9])" + p
        if t[-1].isalnum():
            p = p + r"(?![a-z0-9])"
        parts.append(p)
    return re.compile("|".join(parts)) if parts else None


def strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(html.unescape(s))).strip()


def shorten(s: str, n: int) -> str:
    if len(s) <= n:
        return s
    cut = s[:n].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "…"


# ═══════════════════════════════════════════════════════════ dates

_CG_FORMATS = ("%A, %B %d, %Y - %H:%M", "%B %d, %Y - %H:%M", "%d/%m/%Y - %H:%M")


def parse_date(s: str) -> datetime | None:
    s = (s or "").strip()
    if not s:
        return None
    d = None
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        pass
    if d is None:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            pass
    if d is None:
        for fmt in _CG_FORMATS:
            try:
                d = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


# ═══════════════════════════════════════════════════════════ modèle

@dataclass
class Article:
    titre: str
    lien: str
    date: datetime | None
    extrait: str
    source: str
    langue: str
    domaine_source: str
    bonus_source: float = 0.0
    filtre: bool = False          # source généraliste : ne garder que les articles dans le périmètre
    pertinent: bool = True
    domaines: list[str] = field(default_factory=list)
    zones: list[str] = field(default_factory=list)
    regles: list[str] = field(default_factory=list)
    surveille: bool = False
    score: float = 0.0
    niveau: int = 1
    echos: list["Article"] = field(default_factory=list)  # même fait, autres sources

    @property
    def uid(self) -> str:
        return hashlib.sha1(self.lien.encode()).hexdigest()[:12]


# ═══════════════════════════════════════════════════════════ récupération

def fetch(url: str) -> bytes:
    last = None
    for _ in range(2):  # 1 nouvel essai, pas plus : on reste poli avec les sites
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8",
            })
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = r.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("flux trop volumineux")
            return data
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(node, *names) -> str:
    for e in node:
        if _local(e.tag) in names:
            txt = "".join(e.itertext()).strip()
            if txt:
                return txt
    return ""


def parse_feed(data: bytes, src: dict, cfg: dict) -> list[Article]:
    if b"<!ENTITY" in data[:4096].upper():
        raise ValueError("flux refusé (entités XML)")
    root = ET.fromstring(data)
    nodes = [e for e in root.iter() if _local(e.tag) in ("item", "entry")]
    nodes = nodes[: cfg["general"]["max_articles_par_source"]]
    out = []
    for n in nodes:
        lien = _child_text(n, "link")
        if not lien:
            for e in n:
                if _local(e.tag) == "link" and e.get("href") and e.get("rel", "alternate") == "alternate":
                    lien = e.get("href")
                    break
        lien = lien.strip()
        titre = strip_html(_child_text(n, "title"))
        if not titre or not re.match(r"^https?://", lien, re.I):
            continue
        brut = _child_text(n, "description", "summary") or _child_text(n, "encoded", "content")
        if "news.google." in src["url"]:
            # Google Actualités : titre « … - Reuters » et extrait sans intérêt (liste de liens)
            titre = re.sub(r"\s+[-–]\s+[^-–]{2,40}$", "", titre)
            brut = ""
        out.append(Article(
            titre=titre,
            lien=lien,
            date=parse_date(_child_text(n, "pubdate", "published", "date", "updated", "issued")),
            extrait=shorten(strip_html(brut), cfg["general"]["longueur_extrait"]),
            source=src["nom"],
            langue=src.get("langue", ""),
            domaine_source=src["domaine"],
            bonus_source=float(src.get("bonus", 0)),
            filtre=bool(src.get("filtre", False)),
        ))
    return out


def collect(cfg: dict, fixtures: Path | None):
    def one(src):
        try:
            if fixtures:
                data = (fixtures / (slug(src["nom"]) + ".xml")).read_bytes()
            else:
                data = fetch(src["url"])
            arts = parse_feed(data, src, cfg)
            return src, arts, None
        except Exception as e:  # noqa: BLE001 — une source en panne ne bloque jamais les autres
            return src, [], f"{type(e).__name__}: {e}"[:160]

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(one, cfg["sources"]))
    statut = []
    articles = []
    for src, arts, err in results:
        dernier = max((a.date for a in arts if a.date), default=None)
        statut.append({"nom": src["nom"], "url": src["url"], "domaine": src["domaine"],
                       "remarque": src.get("remarque", ""),
                       "ok": err is None, "erreur": err, "articles": len(arts),
                       "dernier": dernier.isoformat() if dernier else None})
        print(f"  {'OK   ' if err is None else 'ÉCHEC'} {len(arts):3d}  {src['nom']}" + (f"  — {err}" if err else ""))
        articles.extend(arts)
    return articles, statut


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(s)).strip("-")


# ═══════════════════════════════════════════════════════════ analyse (règles)

class Analyseur:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.domaines = {d: compile_terms(m) for d, m in cfg["domaines"].items()}
        self.zones = {z: compile_terms(m) for z, m in cfg["zones"].items()}
        self.regles = [(r["nom"], float(r["poids"]), compile_terms(r["mots"])) for r in cfg["regles"]]
        self.surv = compile_terms(cfg["surveillance"]["mots"])
        self.bonus_surv = float(cfg["surveillance"]["bonus"])
        self.seuils = cfg["niveaux"]

    def analyser(self, a: Article):
        t, x = fold(a.titre), fold(a.extrait)
        tout = t + " \n " + x
        a.domaines = [a.domaine_source] + [d for d, rx in self.domaines.items()
                                           if rx and d != a.domaine_source and rx.search(tout)]
        a.zones = [z for z, rx in self.zones.items() if rx and rx.search(tout)]
        score, regles = a.bonus_source, []
        for nom, poids, rx in self.regles:
            if not rx:
                continue
            if rx.search(t):
                score += poids
                regles.append(nom)
            elif rx.search(x):
                score += poids / 2
                regles.append(nom + " (extrait)")
        # Pertinence (utilisée pour les sources avec filtre = true) : au moins un mot-clé
        # de domaine, ou une règle de gravité forte (poids ≥ 3 : combats, attentat, cyber…)
        regle_2 = any(rx and poids >= 2 and rx.search(tout) for _, poids, rx in self.regles)
        zone_strat = any(z not in ZONES_GENERIQUES for z in a.zones)
        a.pertinent = (any(rx and rx.search(tout) for rx in self.domaines.values())
                       or any(rx and poids >= 3 and rx.search(tout) for _, poids, rx in self.regles)
                       or (zone_strat and regle_2))   # ex. « Iran seized tanker in Hormuz »
        if self.surv and self.surv.search(tout):
            a.surveille = True
            score += self.bonus_surv
        a.score = score
        a.regles = regles

    def niveau(self, score: float) -> int:
        s = self.seuils
        return 4 if score >= s["critique"] else 3 if score >= s["eleve"] else 2 if score >= s["modere"] else 1

    def surligner(self, texte: str) -> str:
        """HTML échappé, avec <mark> sur les mots de la liste de surveillance."""
        if not self.surv:
            return html.escape(texte)
        f, idx = fold_with_map(texte)
        spans = [(idx[m.start()], idx[m.end() - 1] + 1) for m in self.surv.finditer(f)]
        out, pos = [], 0
        for s, e in spans:
            if s < pos:
                continue
            out.append(html.escape(texte[pos:s]))
            out.append("<mark>" + html.escape(texte[s:e]) + "</mark>")
            pos = e
        out.append(html.escape(texte[pos:]))
        return "".join(out)


STOP = set("""
avec dans pour sans plus apres selon contre entre leur leurs cette etre sont sera aussi encore deux trois
tout tous toute comme mais quand alors depuis vers chez sous nouvelle nouveau nouveaux nouvelles face
have with from that this after over says said amid into will more than what their about they were been
could would under against while which when where there these those other first last year years week news
update live report reports latest says
""".split())


def tokens(titre: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", fold(titre)) if len(w) >= 4 and w not in STOP}


def regrouper(articles: list[Article]) -> list[Article]:
    """Regroupe les articles qui relatent le même fait (sources différentes).
    Renvoie les articles « chefs de groupe », les autres sont dans .echos."""
    articles = sorted(articles, key=lambda a: a.score, reverse=True)
    toks = [tokens(a.titre) for a in articles]
    pris = [False] * len(articles)
    chefs = []
    for i, a in enumerate(articles):
        if pris[i]:
            continue
        pris[i] = True
        sources = {a.source}
        for j in range(i + 1, len(articles)):
            b = articles[j]
            if pris[j] or b.source in sources:
                continue
            if a.date and b.date and abs((a.date - b.date).total_seconds()) > 36 * 3600:
                continue
            inter = len(toks[i] & toks[j])
            if inter >= 3 and inter / max(1, min(len(toks[i]), len(toks[j]))) >= 0.5:
                pris[j] = True
                a.echos.append(b)
                sources.add(b.source)
        chefs.append(a)
    return chefs


def dedupe(articles: list[Article]) -> list[Article]:
    vus, out = set(), []
    for a in articles:
        k1 = a.lien.split("#")[0].rstrip("/")
        k2 = re.sub(r"[^a-z0-9]", "", fold(a.titre))[:90]
        if k1 in vus or k2 in vus:
            continue
        vus.update((k1, k2))
        out.append(a)
    return out


# ═══════════════════════════════════════════════════════════ rapport 24 h

def rapport(evts: list[Article], statut: list[dict], cfg: dict, now: datetime) -> dict:
    debut = now - timedelta(hours=24)
    r24 = [e for e in evts if e.date and e.date >= debut]
    par_niveau = {n: sum(1 for e in r24 if e.niveau == n) for n in (4, 3, 2, 1)}
    par_domaine = {d: sum(1 for e in r24 if d in e.domaines) for d in cfg["domaines"]}
    zones: dict[str, int] = {}
    for e in r24:
        for z in set(e.zones + [z for x in e.echos for z in x.zones]):
            zones[z] = zones.get(z, 0) + 1
    zones_top = sorted(zones.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    majeurs = sorted([e for e in r24 if e.niveau >= 3], key=lambda e: (-e.niveau, -e.score))[:12]
    par_dom_top = {}
    for d in cfg["domaines"]:
        lst = sorted([e for e in r24 if d in e.domaines], key=lambda e: -e.score)[:3]
        if lst:
            par_dom_top[d] = lst
    et = cfg["etat"]
    if par_niveau[4] >= et["alerte_si_critiques"]:
        etat = "ALERTE"
    elif par_niveau[4] >= et["vigilance_si_critiques"] or par_niveau[3] >= et["vigilance_si_eleves"]:
        etat = "VIGILANCE"
    else:
        etat = "VEILLE"
    return {
        "debut": debut, "fin": now, "total": len(r24), "par_niveau": par_niveau, "par_domaine": par_domaine,
        "zones": zones_top, "majeurs": majeurs, "par_domaine_top": par_dom_top, "etat": etat,
        "sources_ok": sum(1 for s in statut if s["ok"]), "sources_total": len(statut),
    }


def prochaine_maj(cfg: dict, now_local: datetime) -> datetime:
    tz = now_local.tzinfo
    creneaux = []
    for jour in (0, 1):
        base = (now_local + timedelta(days=jour)).date()
        for h in cfg["general"]["horaires"]:
            hh, mm = map(int, h.split(":"))
            creneaux.append(datetime(base.year, base.month, base.day, hh, mm, tzinfo=tz))
    futurs = sorted(c for c in creneaux if c > now_local + timedelta(minutes=5))
    return futurs[0]


# ═══════════════════════════════════════════════════════════ rendu HTML

def esc(s) -> str:
    return html.escape(str(s), quote=True)


def fmt_local(d: datetime | None, tz, fmt="%d/%m %H:%M") -> str:
    return d.astimezone(tz).strftime(fmt) if d else "—"


def barres_svg(items: list[tuple[str, int]], cls: str = "") -> str:
    """Barres horizontales en SVG (pas de style inline : compatible avec la CSP stricte)."""
    if not items:
        return '<p class="vide">Aucune donnée.</p>'
    mx = max(v for _, v in items) or 1
    rows = []
    for label, v in items:
        w = round(100 * v / mx, 1)
        rows.append(
            f'<div class="bar-row {cls}"><span class="bar-lbl">{esc(label)}</span>'
            f'<svg class="bar" viewBox="0 0 100 6" preserveAspectRatio="none" aria-hidden="true">'
            f'<rect class="bar-bg" x="0" y="0" width="100" height="6"/>'
            f'<rect class="bar-fg" x="0" y="0" width="{w}" height="6"/></svg>'
            f'<span class="bar-val">{v}</span></div>')
    return "\n".join(rows)


def carte(e: Article, an: Analyseur, tz) -> str:
    ts = int(e.date.timestamp()) if e.date else 0
    doms = " ".join(slug(d) for d in e.domaines)
    tags = "".join(f'<span class="tag">{esc(d)}</span>' for d in e.domaines)
    zones = "".join(f'<span class="tag zone">{esc(z)}</span>' for z in e.zones[:4])
    echos = ""
    if e.echos:
        li = "".join(f'<li><a href="{esc(x.lien)}" target="_blank" rel="noopener noreferrer">'
                     f'{esc(x.titre)}</a> <span class="src">· {esc(x.source)}</span></li>' for x in e.echos)
        echos = (f'<details class="echos"><summary>+{len(e.echos)} source{"s" if len(e.echos) > 1 else ""} '
                 f'concordante{"s" if len(e.echos) > 1 else ""}</summary><ul>{li}</ul></details>')
    pourquoi = esc(", ".join(e.regles) or "aucune règle") + (" · liste de surveillance" if e.surveille else "")
    ext = f'<p class="ext">{an.surligner(e.extrait)}</p>' if e.extrait else ""
    return (
        f'<article class="evt n{e.niveau}" data-n="{e.niveau}" data-d="{doms}" data-t="{ts}" data-id="{e.uid}">'
        f'<div class="lvl"><b>N{e.niveau}</b><span>{NIVEAUX[e.niveau]}</span></div>'
        f'<div class="body">'
        f'<button type="button" class="star" aria-pressed="false" title="Ajouter à ma sélection">☆</button>'
        f'<div class="meta"><time datetime="{e.date.isoformat() if e.date else ""}">{fmt_local(e.date, tz)}</time>'
        f' · <span class="src">{esc(e.source)}</span> <span class="score" title="Règles : {pourquoi}">'
        f'score {e.score:g}</span></div>'
        f'<h3><a href="{esc(e.lien)}" target="_blank" rel="noopener noreferrer">{an.surligner(e.titre)}</a></h3>'
        f'{ext}<div class="tags">{tags}{zones}</div>{echos}</div></article>')


def ligne_courte(e: Article, an: Analyseur, tz) -> str:
    plus = f' <span class="plus">+{len(e.echos)}</span>' if e.echos else ""
    return (f'<li class="n{e.niveau}"><span class="pill">N{e.niveau}</span> '
            f'<a href="{esc(e.lien)}" target="_blank" rel="noopener noreferrer">{an.surligner(e.titre)}</a>'
            f'{plus} <span class="src">· {esc(e.source)} · {fmt_local(e.date, tz, "%H:%M")}</span></li>')


def render_html(cfg, an, evts, statut, rap, now, tz) -> str:
    g = cfg["general"]
    nloc = now.astimezone(tz)
    proch = prochaine_maj(cfg, nloc)
    robots = "" if g.get("indexation_moteurs") else '<meta name="robots" content="noindex, nofollow">'
    pn = rap["par_niveau"]

    niveaux_html = "".join(
        f'<div class="kpi n{n}"><b>{pn[n]}</b><span>N{n} {NIVEAUX[n]}</span></div>' for n in (4, 3, 2, 1))
    majeurs = "".join(ligne_courte(e, an, tz) for e in rap["majeurs"]) or \
        '<li class="vide">Aucun événement de niveau N3 ou N4 sur la période.</li>'
    par_dom = ""
    for d, lst in rap["par_domaine_top"].items():
        par_dom += (f'<div class="dombloc"><h4>{esc(d)}</h4><ul class="courte">'
                    + "".join(ligne_courte(e, an, tz) for e in lst) + "</ul></div>")
    chips = "".join(f'<button type="button" class="chip" data-dom="{slug(d)}" aria-pressed="false">{esc(d)}</button>'
                    for d in cfg["domaines"])
    cartes = "\n".join(carte(e, an, tz) for e in evts)
    sources_rows = "".join(
        f'<tr class="{"ok" if s["ok"] else "ko"}"><td>{"●" if s["ok"] else "✕"}</td>'
        f'<td><a href="{esc(s["url"])}" target="_blank" rel="noopener noreferrer">{esc(s["nom"])}</a>'
        + (f'<br><span class="rq">{esc(s["remarque"])}</span>' if s.get("remarque") else "") + '</td>'
        f'<td>{esc(s["domaine"])}</td><td class="num">{s["articles"]}</td>'
        f'<td>{fmt_local(datetime.fromisoformat(s["dernier"]) if s["dernier"] else None, tz)}</td>'
        f'<td class="err">{esc(s["erreur"] or "")}</td></tr>' for s in statut)
    seuils = cfg["niveaux"]

    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'">
<meta name="referrer" content="no-referrer">
{robots}
<meta name="theme-color" content="#000000">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Veille">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="icon" href="icon-180.png">
<link rel="manifest" href="manifest.webmanifest">
<link rel="stylesheet" href="style.css?v={int(now.timestamp())}">
<title>{esc(g["titre"])} — {nloc:%d/%m %H:%M}</title>
</head>
<body data-page="veille">
<div class="crt" aria-hidden="true"></div>
<header class="hud">
  <div class="scope" aria-hidden="true"><i></i></div>
  <div class="ttl">
    <h1>{esc(g["titre"])}<span class="cur">_</span></h1>
    <p>{esc(g["sous_titre"])}</p>
  </div>
  <dl class="status">
    <div class="etat {rap["etat"].lower()}"><dt>ÉTAT</dt><dd>{rap["etat"]}</dd></div>
    <div><dt>MAJ</dt><dd>{nloc:%d/%m %H:%M}</dd></div>
    <div><dt>PROCHAINE</dt><dd>{proch:%H:%M}</dd></div>
    <div><dt>SOURCES</dt><dd>{rap["sources_ok"]}/{rap["sources_total"]}</dd></div>
  </dl>
</header>

<nav class="tabs" aria-label="Sections">
  <a href="#rapport" data-tab="rapport">RAPPORT 24H</a>
  <a href="#fil" data-tab="fil">FIL <span class="cnt">{len(evts)}</span></a>
  <a href="#sources" data-tab="sources">SOURCES</a>
  <a href="selection.html" class="tabsel">★ SÉLECTION <span class="cnt" id="selcnt">0</span></a>
</nav>

<main>
<section id="rapport" class="panel">
  <h2>&gt; RAPPORT DES DERNIÈRES 24 HEURES</h2>
  <p class="sub">Du {fmt_local(rap["debut"], tz, "%d/%m %H:%M")} au {fmt_local(rap["fin"], tz, "%d/%m %H:%M")} (heure de Paris)
   · {rap["total"]} événements distincts · état global : <b class="etat-txt {rap["etat"].lower()}">{rap["etat"]}</b></p>
  <div class="kpis">{niveaux_html}</div>
  <div class="grid2">
    <div class="box"><h3>ÉVÉNEMENTS MAJEURS (N4–N3)</h3><ul class="courte">{majeurs}</ul></div>
    <div class="box"><h3>ZONES LES PLUS CITÉES</h3>{barres_svg(rap["zones"])}
      <h3 class="mt">ACTIVITÉ PAR DOMAINE</h3>{barres_svg(list(rap["par_domaine"].items()), "dom")}</div>
  </div>
  <div class="box"><h3>FAITS MARQUANTS PAR DOMAINE</h3><div class="doms">{par_dom or '<p class="vide">Rien sur la période.</p>'}</div></div>
</section>

<section id="fil" class="panel">
  <h2>&gt; FIL DE VEILLE</h2>
  <form class="filters" role="search" id="filters">
    <input type="search" id="q" placeholder="rechercher…" autocomplete="off" aria-label="Rechercher">
    <select id="lvl" aria-label="Niveau minimal">
      <option value="1">Tous niveaux</option><option value="2">≥ N2 MODÉRÉ</option>
      <option value="3">≥ N3 ÉLEVÉ</option><option value="4">N4 CRITIQUE</option>
    </select>
    <select id="per" aria-label="Période">
      <option value="24">24 h</option><option value="72" selected>3 jours</option>
      <option value="168">7 jours</option><option value="0">Tout</option>
    </select>
    <label class="chk"><input type="checkbox" id="unread"> non lus</label>
    <button type="button" id="allread">tout marquer lu</button>
  </form>
  <div class="chips">{chips}</div>
  <p class="sub" id="count"></p>
  <div id="list">
{cartes}
  </div>
  <p class="vide" id="none" hidden>Aucun événement ne correspond aux filtres.</p>
</section>

<section id="sources" class="panel">
  <h2>&gt; ÉTAT DES SOURCES</h2>
  <div class="tblwrap"><table>
    <thead><tr><th></th><th>Source</th><th>Domaine</th><th class="num">Art.</th><th>Dernier</th><th>Erreur</th></tr></thead>
    <tbody>{sources_rows}</tbody>
  </table></div>
  <h3>MÉTHODE</h3>
  <p class="sub">Classement entièrement automatique par règles de mots-clés (config.toml) — aucune IA.
  Niveaux : N4 ≥ {seuils["critique"]:g} · N3 ≥ {seuils["eleve"]:g} · N2 ≥ {seuils["modere"]:g} points.
  Les mots trouvés dans le titre comptent double ; +1,5 point par source concordante ; mots de la liste de surveillance surlignés.
  La gradation est indicative et ne remplace pas la lecture des articles.</p>
  <p class="sub">Contenus © leurs éditeurs respectifs. Cette page n'affiche que les titres, de courts extraits et des liens vers les articles d'origine.</p>
</section>
</main>
<footer>GÉNÉRÉ LE {nloc:%d/%m/%Y À %H:%M} · {len(evts)} ÉVÉNEMENTS · <a href="data.json">data.json</a></footer>
<script src="app.js?v={int(now.timestamp())}" defer></script>
</body>
</html>
"""


def render_selection(cfg, now, tz) -> str:
    """Page « Ma sélection » : coquille statique, remplie par app.js depuis le navigateur."""
    g = cfg["general"]
    robots = "" if g.get("indexation_moteurs") else '<meta name="robots" content="noindex, nofollow">'
    v = int(now.timestamp())
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'">
<meta name="referrer" content="no-referrer">
{robots}
<meta name="theme-color" content="#000000">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="icon" href="icon-180.png">
<link rel="manifest" href="manifest.webmanifest">
<link rel="stylesheet" href="style.css?v={v}">
<title>Ma sélection — {esc(g["titre"])}</title>
</head>
<body data-page="selection">
<div class="crt" aria-hidden="true"></div>
<header class="hud">
  <div class="scope" aria-hidden="true"><i></i></div>
  <div class="ttl">
    <h1>MA SÉLECTION<span class="cur">_</span></h1>
    <p>Articles retenus depuis la veille · enregistrés dans ce navigateur</p>
  </div>
</header>
<nav class="tabs" aria-label="Navigation">
  <a href="./#rapport">RAPPORT 24H</a>
  <a href="./#fil">FIL</a>
  <a href="./#sources">SOURCES</a>
  <a href="selection.html" class="tabsel on">★ SÉLECTION <span class="cnt" id="selcnt">0</span></a>
</nav>
<main>
<section class="panel on">
  <div class="recue" id="recue" hidden>
    <span>Sélection partagée reçue : <b id="recuetitre"></b><b id="recuen">0</b> élément(s).</span>
    <button type="button" id="importer" class="primary">Ajouter à ma sélection</button>
    <button type="button" id="ignorer">Ignorer</button>
  </div>
  <div class="seltools">
    <input type="text" id="seltitre" placeholder="Titre de la sélection (ex. Point de situation du 4 décembre)" aria-label="Titre de la sélection">
    <select id="seltri" aria-label="Tri">
      <option value="niveau">Tri : niveau</option>
      <option value="date">Tri : date</option>
      <option value="ajout">Tri : ordre d'ajout</option>
    </select>
  </div>
  <div class="seltools">
    <button type="button" id="copier" class="primary">Copier en texte</button>
    <button type="button" id="partager">Partager / lien</button>
    <button type="button" id="imprimer">Imprimer / PDF</button>
    <button type="button" id="vider">Tout vider</button>
    <span class="sub" id="selnb"></span>
  </div>
  <div id="sel"></div>
  <p class="vide" id="selempty" hidden>Ta sélection est vide. Dans le fil de veille, touche ☆ sur un article pour l'ajouter ici.</p>
</section>
</main>
<footer>LA SÉLECTION EST ENREGISTRÉE DANS CE NAVIGATEUR · UTILISE « PARTAGER » POUR L'OUVRIR SUR UN AUTRE APPAREIL</footer>
<script src="app.js?v={v}" defer></script>
</body>
</html>
"""


def render_markdown(rap, an, tz) -> str:
    L = [f"# Rapport de veille — {fmt_local(rap['fin'], tz, '%d/%m/%Y %H:%M')} (Paris)", "",
         f"Période : {fmt_local(rap['debut'], tz)} → {fmt_local(rap['fin'], tz)} · "
         f"**{rap['total']} événements** · état global **{rap['etat']}** · "
         f"sources {rap['sources_ok']}/{rap['sources_total']}", "",
         "| N4 CRITIQUE | N3 ÉLEVÉ | N2 MODÉRÉ | N1 INFO |", "|---|---|---|---|",
         "| " + " | ".join(str(rap["par_niveau"][n]) for n in (4, 3, 2, 1)) + " |", "",
         "## Événements majeurs", ""]
    for e in rap["majeurs"] or []:
        L.append(f"- **N{e.niveau}** [{e.titre}]({e.lien}) — {e.source}"
                 + (f" (+{len(e.echos)} source{'s' if len(e.echos) > 1 else ''})" if e.echos else ""))
    if not rap["majeurs"]:
        L.append("- Aucun événement N3/N4.")
    L += ["", "## Zones les plus citées", ""] + [f"- {z} : {n}" for z, n in rap["zones"]]
    L += ["", "## Faits marquants par domaine", ""]
    for d, lst in rap["par_domaine_top"].items():
        L.append(f"### {d}")
        L += [f"- N{e.niveau} [{e.titre}]({e.lien}) — {e.source}" for e in lst]
        L.append("")
    return "\n".join(L) + "\n"


def to_json(evts, statut, rap, now) -> str:
    def a2d(a: Article):
        return {"titre": a.titre, "lien": a.lien, "date": a.date.isoformat() if a.date else None,
                "source": a.source, "extrait": a.extrait, "domaines": a.domaines, "zones": a.zones,
                "score": a.score, "niveau": a.niveau, "regles": a.regles,
                "echos": [{"titre": x.titre, "lien": x.lien, "source": x.source} for x in a.echos]}
    return json.dumps({"genere": now.isoformat(), "etat": rap["etat"], "sources": statut,
                       "evenements": [a2d(e) for e in evts]}, ensure_ascii=False, indent=1)


# ═══════════════════════════════════════════════════════════ fichiers statiques intégrés
# (style, script, manifeste et icônes sont fabriqués ici : un dossier assets/ est facultatif ;
#  s'il existe, ses fichiers remplacent ceux-ci)

def _png(n: int) -> bytes:
    """Icône radar dessinée en pur Python (aucune bibliothèque)."""
    import math, struct, zlib
    c, R = (n - 1) / 2, n * 0.42
    G, D, BG = (57, 255, 122), (22, 95, 48), (0, 0, 0)
    blips = [(40, .55, (255, 176, 0)), (200, .75, (255, 59, 59)), (120, .3, G)]
    blips = [(c + R * d * math.cos(math.radians(a)), c + R * d * math.sin(math.radians(a)), col) for a, d, col in blips]
    w = max(1.5, n / 90)
    raw = bytearray()
    for y in range(n):
        raw.append(0)
        for x in range(n):
            dx, dy = x - c, y - c
            r = math.hypot(dx, dy)
            px = BG
            if r <= R:
                ang = (math.degrees(math.atan2(dy, dx)) + 90) % 360   # balayage depuis le haut
                if ang < 72:
                    k = 1 - ang / 72
                    px = tuple(int(v * .7 * k) for v in G)
                if abs(dx) < w / 2 or abs(dy) < w / 2:
                    px = D
                for rr in (R * .33, R * .66):
                    if abs(r - rr) < w / 2:
                        px = D
            if abs(r - R) < w:
                px = G
            for bx, by, col in blips:
                if math.hypot(x - bx, y - by) < n * .028:
                    px = col
            raw += bytes(px)
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def ecrire_fichiers_statiques(dest: Path):
    (dest / "style.css").write_text(STYLE_CSS, encoding="utf-8")
    (dest / "app.js").write_text(APP_JS, encoding="utf-8")
    (dest / "manifest.webmanifest").write_text(MANIFEST, encoding="utf-8")
    (dest / "icon-180.png").write_bytes(_png(180))
    (dest / "icon-512.png").write_bytes(_png(512))
    if ASSETS.is_dir():
        for f in ASSETS.iterdir():
            if f.is_file():
                shutil.copy2(f, dest / f.name)


STYLE_CSS = r'''/* VEILLE STRATÉGIQUE — thème écran radar (phosphore vert sur noir) */
:root {
  --bg: #000;
  --bg2: #030a05;
  --panel: #04110a;
  --line: #0d3a1f;
  --line2: #155c31;
  --g: #39ff7a;        /* phosphore */
  --g2: #22c55e;
  --dim: #5f9f76;
  --faint: #2a5a3c;
  --n4: #ff3b3b;       /* critique */
  --n3: #ffb000;       /* élevé (ambre) */
  --n2: #39ff7a;       /* modéré */
  --n1: #2f7a4d;       /* info */
  --glow: 0 0 6px rgba(57, 255, 122, .55);
  --mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; background: #000; }
body {
  margin: 0; min-height: 100vh;
  background:
    linear-gradient(rgba(57,255,122,.035) 1px, transparent 1px) 0 0 / 100% 28px,
    linear-gradient(90deg, rgba(57,255,122,.035) 1px, transparent 1px) 0 0 / 28px 100%,
    radial-gradient(ellipse 120% 600px at top, #04140a 0%, #000 100%) no-repeat, #000;
  color: var(--g); font: 14px/1.5 var(--mono); letter-spacing: .2px;
  padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);
}
a { color: var(--g); text-decoration: none; }
a:hover, a:focus-visible { text-shadow: var(--glow); text-decoration: underline; }
:focus-visible { outline: 1px dashed var(--g); outline-offset: 2px; }
mark { background: rgba(255,176,0,.18); color: #ffd27a; padding: 0 2px; border-radius: 2px; }

/* lignes de balayage CRT, très discrètes */
.crt { pointer-events: none; position: fixed; inset: 0; z-index: 50;
  background: repeating-linear-gradient(0deg, rgba(0,0,0,.22) 0 1px, transparent 1px 3px); opacity: .35; }

/* ——— en-tête ——— */
.hud { display: flex; gap: 16px; align-items: center; flex-wrap: wrap;
  padding: 16px 20px; border-bottom: 1px solid var(--line2); background: rgba(0,0,0,.6); }
.scope { position: relative; width: 58px; height: 58px; flex: none; border-radius: 50%;
  border: 1px solid var(--g2); box-shadow: var(--glow), inset 0 0 12px rgba(57,255,122,.25);
  background:
    radial-gradient(circle, transparent 0 32%, rgba(57,255,122,.35) 33% 34%, transparent 35% 65%, rgba(57,255,122,.35) 66% 67%, transparent 68%),
    linear-gradient(transparent calc(50% - .5px), rgba(57,255,122,.35) 0 calc(50% + .5px), transparent 0),
    linear-gradient(90deg, transparent calc(50% - .5px), rgba(57,255,122,.35) 0 calc(50% + .5px), transparent 0); overflow: hidden; }
.scope i { position: absolute; inset: 0; border-radius: 50%;
  background: conic-gradient(from 0deg, rgba(57,255,122,.65), rgba(57,255,122,0) 70deg, transparent 360deg);
  animation: sweep 4s linear infinite; }
@keyframes sweep { to { transform: rotate(360deg); } }
.ttl { flex: 1 1 260px; min-width: 0; }
h1 { margin: 0; font-size: 20px; letter-spacing: 3px; text-shadow: var(--glow); }
.cur { animation: blink 1.1s steps(1) infinite; }
@keyframes blink { 50% { opacity: 0; } }
.ttl p { margin: 2px 0 0; color: var(--dim); font-size: 12px; }
.status { display: flex; gap: 6px; margin: 0; flex-wrap: wrap; }
.status div { border: 1px solid var(--line2); padding: 4px 10px; min-width: 78px; background: var(--panel); }
.status dt { color: var(--dim); font-size: 10px; letter-spacing: 1.5px; }
.status dd { margin: 0; font-size: 14px; font-weight: 700; }
.etat.veille dd { color: var(--g); }
.etat.vigilance { border-color: var(--n3); } .etat.vigilance dd { color: var(--n3); }
.etat.alerte { border-color: var(--n4); } .etat.alerte dd { color: var(--n4); text-shadow: 0 0 6px rgba(255,59,59,.6); }
.etat-txt.vigilance { color: var(--n3); } .etat-txt.alerte { color: var(--n4); }

/* ——— onglets ——— */
.tabs { display: flex; gap: 0; border-bottom: 1px solid var(--line2); position: sticky; top: 0; z-index: 10;
  background: rgba(0,0,0,.92); backdrop-filter: blur(4px); -webkit-backdrop-filter: blur(4px); overflow-x: auto; }
.tabs a { padding: 11px 18px; color: var(--dim); letter-spacing: 1.5px; font-size: 13px; white-space: nowrap;
  border-right: 1px solid var(--line); }
.tabs a.on { color: var(--bg); background: var(--g); text-shadow: none; }
.tabs a:hover { text-decoration: none; }
.cnt { opacity: .75; font-size: 11px; }

main { max-width: 1180px; margin: 0 auto; padding: 18px 20px 40px; }
.js .panel { display: none; } .js .panel.on { display: block; }
.panel + .panel { margin-top: 40px; } .js .panel + .panel { margin-top: 0; }
h2 { font-size: 15px; letter-spacing: 2px; margin: 4px 0 6px; text-shadow: var(--glow); }
h3 { font-size: 12px; letter-spacing: 2px; color: var(--dim); margin: 0 0 10px; font-weight: 700; }
h3.mt { margin-top: 18px; }
h4 { font-size: 12px; letter-spacing: 1.5px; margin: 0 0 6px; color: var(--g2); }
.sub { color: var(--dim); font-size: 12px; margin: 0 0 14px; }
.vide { color: var(--faint); font-style: italic; }

/* ——— rapport ——— */
.kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 14px; }
.kpi { border: 1px solid var(--line2); background: var(--panel); padding: 10px 12px; border-left-width: 4px; }
.kpi b { display: block; font-size: 28px; line-height: 1.1; }
.kpi span { font-size: 10px; letter-spacing: 1.5px; color: var(--dim); }
.kpi.n4 { border-left-color: var(--n4); } .kpi.n4 b { color: var(--n4); }
.kpi.n3 { border-left-color: var(--n3); } .kpi.n3 b { color: var(--n3); }
.kpi.n2 { border-left-color: var(--n2); }
.kpi.n1 { border-left-color: var(--n1); } .kpi.n1 b { color: var(--dim); }
.grid2 { display: grid; grid-template-columns: 1.4fr 1fr; gap: 12px; margin-bottom: 12px; }
.box { border: 1px solid var(--line2); background: rgba(4,17,10,.85); padding: 14px; }
.courte { list-style: none; margin: 0; padding: 0; }
.courte li { padding: 6px 0; border-bottom: 1px dashed var(--line); font-size: 13px; }
.courte li:last-child { border-bottom: 0; }
.pill { display: inline-block; font-size: 10px; padding: 0 5px; border: 1px solid currentColor; margin-right: 4px; font-weight: 700; }
li.n4 .pill { color: var(--n4); } li.n3 .pill { color: var(--n3); } li.n2 .pill { color: var(--n2); } li.n1 .pill { color: var(--n1); }
.plus { color: var(--n3); font-size: 11px; }
.src { color: var(--dim); font-size: 12px; }
.doms { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 16px; }
.bar-row { display: grid; grid-template-columns: minmax(90px, 40%) 1fr 34px; gap: 8px; align-items: center; font-size: 12px; margin: 4px 0; }
.bar-lbl { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bar { width: 100%; height: 8px; }
.bar-bg { fill: rgba(57,255,122,.07); }
.bar-fg { fill: var(--g2); }
.bar-row.dom .bar-fg { fill: var(--n3); }
.bar-val { text-align: right; color: var(--dim); }

/* ——— fil ——— */
.filters { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 8px; }
input, select, button { font: inherit; font-size: 13px; color: var(--g); background: var(--bg2);
  border: 1px solid var(--line2); padding: 7px 10px; border-radius: 0; }
input[type=search] { flex: 1 1 200px; -webkit-appearance: none; appearance: none; }
input::placeholder { color: var(--faint); }
button { cursor: pointer; } button:hover { border-color: var(--g); }
.chk { display: flex; gap: 6px; align-items: center; color: var(--dim); font-size: 13px; }
.chk input { accent-color: var(--g2); }
.chips { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 10px; }
.chip { font-size: 11px; letter-spacing: 1px; padding: 5px 10px; color: var(--dim); }
.chip[aria-pressed=true] { background: var(--g); color: #000; border-color: var(--g); }

.evt { display: grid; grid-template-columns: 74px 1fr; border: 1px solid var(--line); border-left-width: 4px;
  background: rgba(3,10,5,.88); margin-bottom: 8px; }
.evt.n4 { border-left-color: var(--n4); } .evt.n3 { border-left-color: var(--n3); }
.evt.n2 { border-left-color: var(--n2); } .evt.n1 { border-left-color: var(--n1); }
.lvl { padding: 10px 6px; text-align: center; border-right: 1px dashed var(--line); }
.lvl b { display: block; font-size: 18px; }
.lvl span { font-size: 9px; letter-spacing: 1px; color: var(--dim); }
.n4 .lvl b { color: var(--n4); text-shadow: 0 0 6px rgba(255,59,59,.6); }
.n3 .lvl b { color: var(--n3); } .n1 .lvl b { color: var(--n1); }
.body { padding: 9px 12px; min-width: 0; }
.meta { font-size: 11px; color: var(--dim); }
.score { color: var(--faint); margin-left: 6px; cursor: help; }
.evt h3 { font-size: 15px; letter-spacing: 0; color: var(--g); margin: 3px 0 4px; font-weight: 600; line-height: 1.35; }
.evt.n1 h3 { color: #9fdcb5; font-weight: 500; }
.ext { margin: 0 0 6px; color: var(--dim); font-size: 12.5px; }
.tags { display: flex; gap: 4px; flex-wrap: wrap; }
.tag { font-size: 10px; letter-spacing: .8px; border: 1px solid var(--line2); padding: 0 6px; color: var(--dim); }
.tag.zone { border-style: dashed; }
.echos { margin-top: 6px; font-size: 12px; }
.echos summary { cursor: pointer; color: var(--n3); }
.echos ul { margin: 6px 0 0; padding-left: 18px; }
.evt.lu { opacity: .45; }
.evt.lu h3 a::before { content: "✓ "; color: var(--faint); }

/* ——— sources ——— */
.tblwrap { overflow-x: auto; margin-bottom: 20px; }
table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
th, td { border-bottom: 1px solid var(--line); padding: 6px 8px; text-align: left; vertical-align: top; }
th { color: var(--dim); font-size: 10px; letter-spacing: 1.5px; }
td.num, th.num { text-align: right; }
tr.ok td:first-child { color: var(--g); } tr.ko td:first-child, tr.ko .err { color: var(--n4); }
.err { font-size: 11px; max-width: 320px; }
.rq { color: var(--dim); font-size: 11px; }
td:nth-child(5) { white-space: nowrap; }

footer { text-align: center; color: var(--faint); font-size: 11px; letter-spacing: 1.5px; padding: 20px; border-top: 1px solid var(--line); }

@media (max-width: 760px) {
  .hud { padding: 12px 14px; }
  .scope { width: 44px; height: 44px; }
  h1 { font-size: 16px; letter-spacing: 2px; }
  .status { width: 100%; } .status div { flex: 1; min-width: 0; padding: 4px 6px; }
  .status dd { font-size: 12px; }
  main { padding: 14px 12px 30px; }
  .kpis { grid-template-columns: repeat(2, 1fr); }
  .grid2 { grid-template-columns: 1fr; }
  .evt { grid-template-columns: 52px 1fr; }
  .lvl span { display: none; }
  .evt h3 { font-size: 14px; }
  input, select { font-size: 16px; } /* évite le zoom auto de Safari iOS */
  .tabs a { padding: 11px 9px; letter-spacing: .5px; font-size: 12px; }
  .star { padding: 6px 8px; font-size: 22px; top: 2px; right: 2px; }
}
@media (prefers-reduced-motion: reduce) {
  .scope i, .cur { animation: none; }
}
@media print {
  .crt, .scope, .tabs, .filters, .chips { display: none; }
  body { background: #fff; color: #000; } .js .panel { display: block; }
}
[hidden] { display: none !important; }

/* ——— sélection ——— */
.body { position: relative; }
.star { position: absolute; top: 6px; right: 8px; background: none; border: 0; padding: 2px 6px;
  font-size: 20px; line-height: 1; color: var(--faint); cursor: pointer; }
.star:hover { color: var(--g); }
.star[aria-pressed=true] { color: var(--n3); text-shadow: 0 0 6px rgba(255,176,0,.6); }
.evt h3, .evt .meta { padding-right: 32px; }
.tabs a.tabsel { margin-left: auto; color: var(--n3); border-left: 1px solid var(--line); border-right: 0; }
.tabs a.tabsel.on { background: var(--n3); color: #000; }
#toast { position: fixed; left: 50%; bottom: calc(20px + env(safe-area-inset-bottom)); transform: translateX(-50%) translateY(20px);
  background: var(--panel); color: var(--g); border: 1px solid var(--g2); padding: 8px 14px; font-size: 13px;
  opacity: 0; pointer-events: none; transition: opacity .2s, transform .2s; z-index: 60; box-shadow: var(--glow); }
#toast.on { opacity: 1; transform: translateX(-50%) translateY(0); }
.seltools { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
.seltools input { flex: 1 1 240px; }
.seltools button.primary { background: var(--g); color: #000; border-color: var(--g); font-weight: 700; }
.selactions { display: flex; gap: 8px; align-items: flex-start; margin-top: 8px; }
.note { flex: 1; min-height: 32px; resize: vertical; font: inherit; font-size: 12.5px; color: var(--g);
  background: var(--bg2); border: 1px dashed var(--line2); padding: 6px 8px; }
.rm { font-size: 11px; padding: 6px 10px; color: var(--dim); }
.rm:hover { color: var(--n4); border-color: var(--n4); }
.recue { border: 1px solid var(--n3); background: rgba(255,176,0,.06); padding: 10px 12px; margin-bottom: 12px;
  display: flex; gap: 10px; align-items: center; flex-wrap: wrap; font-size: 13px; }
.recue[hidden] { display: none; }
@media print {
  .seltools, .selactions, .recue, .star, #toast, footer { display: none !important; }
  .evt { break-inside: avoid; border-color: #999; background: #fff; }
  .evt h3, .evt h3 a, .lvl b, .meta, .src, .ext, .tag, h1, h2 { color: #000 !important; text-shadow: none !important; }
  .hud { border: 0; }
  .js .panel { display: block; }
}
'''

APP_JS = r'''/* VEILLE STRATÉGIQUE — interactions (onglets, filtres, articles lus, sélection).
   Aucune requête réseau : tout reste dans le navigateur. */
(function () {
  "use strict";
  document.documentElement.classList.add("js");

  var $ = function (s) { return document.querySelector(s); };
  var $$ = function (s) { return Array.prototype.slice.call(document.querySelectorAll(s)); };
  var PAGE = document.body.getAttribute("data-page") || "veille";
  var NIV = { 4: "CRITIQUE", 3: "ÉLEVÉ", 2: "MODÉRÉ", 1: "INFO" };

  /* ——— stockage local (protégé : Safari en navigation privée peut le refuser) ——— */
  function load(k, d) { try { var v = localStorage.getItem(k); return v ? JSON.parse(v) : d; } catch (e) { return d; } }
  function save(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* ignoré */ } }

  /* ——— sélection (partagée entre les deux pages) ——— */
  var SEL_KEY = "veille.selection";
  function getSel() { return load(SEL_KEY, []); }
  function setSel(list) { save(SEL_KEY, list); updateCount(list); }
  function updateCount(list) {
    var c = $("#selcnt");
    if (c) c.textContent = (list || getSel()).length;
  }
  function fmtDate(ts) {
    if (!ts) return "—";
    var d = new Date(ts * 1000);
    var p = function (n) { return (n < 10 ? "0" : "") + n; };
    return p(d.getDate()) + "/" + p(d.getMonth() + 1) + " " + p(d.getHours()) + ":" + p(d.getMinutes());
  }
  function toast(msg) {
    var t = $("#toast");
    if (!t) { t = document.createElement("div"); t.id = "toast"; t.setAttribute("role", "status"); document.body.appendChild(t); }
    t.textContent = msg; t.classList.add("on");
    clearTimeout(t._h); t._h = setTimeout(function () { t.classList.remove("on"); }, 2200);
  }
  updateCount();

  if (PAGE === "selection") { pageSelection(); return; }

  /* ══════════════════════ PAGE VEILLE ══════════════════════ */

  /* ——— onglets ——— */
  var tabs = $$(".tabs a[data-tab]");
  function show(id) {
    if (!document.getElementById(id)) id = "rapport";
    $$(".panel").forEach(function (p) { p.classList.toggle("on", p.id === id); });
    tabs.forEach(function (t) { t.classList.toggle("on", t.getAttribute("data-tab") === id); });
  }
  tabs.forEach(function (t) {
    t.addEventListener("click", function (ev) {
      ev.preventDefault();
      var id = t.getAttribute("data-tab");
      history.replaceState(null, "", "#" + id);
      show(id);
      window.scrollTo(0, 0);
    });
  });
  show((location.hash || "#rapport").slice(1));
  window.addEventListener("load", function () { window.scrollTo(0, 0); });
  window.addEventListener("hashchange", function () { show((location.hash || "#rapport").slice(1)); });

  /* ——— articles lus ——— */
  var lus = new Set(load("veille.lus", []));
  var items = $$(".evt");
  function markRead(el) {
    var id = el.getAttribute("data-id");
    lus.add(id); el.classList.add("lu");
    save("veille.lus", Array.from(lus).slice(-4000));
  }
  items.forEach(function (el) {
    if (lus.has(el.getAttribute("data-id"))) el.classList.add("lu");
    var a = el.querySelector("h3 a");
    if (a) a.addEventListener("click", function () { markRead(el); });
  });

  /* ——— bouton ☆ : ajouter / retirer de la sélection ——— */
  function cardData(el) {
    var a = el.querySelector("h3 a");
    var ext = el.querySelector(".ext");
    return {
      id: el.getAttribute("data-id"),
      titre: a ? a.textContent.trim() : "",
      lien: a ? a.href : "",
      source: (el.querySelector(".meta .src") || {}).textContent || "",
      niveau: +el.getAttribute("data-n") || 1,
      t: +el.getAttribute("data-t") || 0,
      domaines: Array.prototype.map.call(el.querySelectorAll(".tags .tag:not(.zone)"), function (x) { return x.textContent; }),
      zones: Array.prototype.map.call(el.querySelectorAll(".tags .tag.zone"), function (x) { return x.textContent; }),
      extrait: ext ? ext.textContent.trim() : "",
      note: "",
      ajoute: Date.now()
    };
  }
  function refreshStars() {
    var ids = new Set(getSel().map(function (s) { return s.id; }));
    $$(".star").forEach(function (b) {
      var on = ids.has(b.closest(".evt").getAttribute("data-id"));
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.textContent = on ? "★" : "☆";
      b.title = on ? "Retirer de ma sélection" : "Ajouter à ma sélection";
    });
  }
  $$(".star").forEach(function (b) {
    b.addEventListener("click", function () {
      var el = b.closest(".evt"), id = el.getAttribute("data-id");
      var sel = getSel(), i = sel.findIndex(function (s) { return s.id === id; });
      if (i >= 0) { sel.splice(i, 1); toast("Retiré de ma sélection"); }
      else { sel.push(cardData(el)); toast("Ajouté à ma sélection (" + sel.length + ")"); }
      setSel(sel); refreshStars();
    });
  });
  refreshStars();
  window.addEventListener("storage", function (e) { if (e.key === SEL_KEY) { refreshStars(); updateCount(); } });

  /* ——— filtres ——— */
  var prefs = load("veille.filtres", {});
  var q = $("#q"), lvl = $("#lvl"), per = $("#per"), unread = $("#unread");
  var chips = $$(".chip");
  if (prefs.lvl) lvl.value = prefs.lvl;
  if (prefs.per) per.value = prefs.per;
  if (prefs.unread) unread.checked = true;
  (prefs.doms || []).forEach(function (d) {
    chips.forEach(function (c) { if (c.getAttribute("data-dom") === d) c.setAttribute("aria-pressed", "true"); });
  });

  function fold(s) { return s.toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, ""); }
  items.forEach(function (el) { el._txt = fold(el.textContent); });

  function apply() {
    var text = fold(q.value.trim());
    var min = +lvl.value, h = +per.value, onlyUnread = unread.checked;
    var since = h ? Date.now() / 1000 - h * 3600 : 0;
    var doms = chips.filter(function (c) { return c.getAttribute("aria-pressed") === "true"; })
                    .map(function (c) { return c.getAttribute("data-dom"); });
    var n = 0;
    items.forEach(function (el) {
      var ok = +el.getAttribute("data-n") >= min;
      var t = +el.getAttribute("data-t");
      if (ok && since && t && t < since) ok = false;
      if (ok && onlyUnread && el.classList.contains("lu")) ok = false;
      if (ok && doms.length) {
        var d = " " + el.getAttribute("data-d") + " ";
        ok = doms.some(function (x) { return d.indexOf(" " + x + " ") !== -1; });
      }
      if (ok && text) ok = el._txt.indexOf(text) !== -1;
      el.hidden = !ok;
      if (ok) n++;
    });
    $("#count").textContent = n + " événement" + (n > 1 ? "s" : "") + " affiché" + (n > 1 ? "s" : "");
    $("#none").hidden = n !== 0;
    save("veille.filtres", { lvl: lvl.value, per: per.value, unread: unread.checked, doms: doms });
  }

  chips.forEach(function (c) {
    c.addEventListener("click", function () {
      c.setAttribute("aria-pressed", c.getAttribute("aria-pressed") === "true" ? "false" : "true");
      apply();
    });
  });
  [q, lvl, per, unread].forEach(function (el) { el.addEventListener("input", apply); el.addEventListener("change", apply); });
  $("#filters").addEventListener("submit", function (e) { e.preventDefault(); });
  $("#allread").addEventListener("click", function () {
    items.forEach(function (el) { if (!el.hidden) markRead(el); });
    apply();
  });
  apply();

  /* ══════════════════════ PAGE MA SÉLECTION ══════════════════════ */
  function pageSelection() {
    var list = $("#sel"), empty = $("#selempty"), titreIn = $("#seltitre"), tri = $("#seltri");
    titreIn.value = load("veille.selection.titre", "");
    tri.value = load("veille.selection.tri", "niveau");
    titreIn.addEventListener("input", function () { save("veille.selection.titre", titreIn.value); });
    tri.addEventListener("change", function () { save("veille.selection.tri", tri.value); render(); });

    /* sélection reçue par un lien de partage (#s=…) */
    var recue = null;
    if (location.hash.indexOf("#s=") === 0) {
      try {
        var b64 = location.hash.slice(3).replace(/-/g, "+").replace(/_/g, "/");
        var json = decodeURIComponent(escape(atob(b64)));
        var data = JSON.parse(json);
        recue = (data.i || []).map(function (x) {
          return { id: x[0], titre: x[1], lien: x[2], source: x[3], niveau: x[4], t: x[5], note: x[6] || "",
                   domaines: [], zones: [], extrait: "", ajoute: Date.now() };
        });
        if (data.titre) $("#recuetitre").textContent = "« " + data.titre + " » — ";
        $("#recuen").textContent = recue.length;
        $("#recue").hidden = false;
      } catch (e) { toast("Lien de partage illisible"); }
    }
    $("#importer").addEventListener("click", function () {
      var sel = getSel(), ids = new Set(sel.map(function (s) { return s.id; })), n = 0;
      (recue || []).forEach(function (r) { if (!ids.has(r.id)) { sel.push(r); n++; } });
      setSel(sel); recue = null; $("#recue").hidden = true;
      history.replaceState(null, "", location.pathname);
      toast(n + " élément(s) importé(s)"); render();
    });
    $("#ignorer").addEventListener("click", function () {
      recue = null; $("#recue").hidden = true; history.replaceState(null, "", location.pathname); render();
    });

    function sorted(sel) {
      var s = sel.slice();
      if (tri.value === "date") s.sort(function (a, b) { return b.t - a.t; });
      else if (tri.value === "ajout") s.sort(function (a, b) { return a.ajoute - b.ajoute; });
      else s.sort(function (a, b) { return (b.niveau - a.niveau) || (b.t - a.t); });
      return s;
    }

    function el(tag, cls, text) {
      var e = document.createElement(tag);
      if (cls) e.className = cls;
      if (text != null) e.textContent = text;
      return e;
    }

    function render() {
      var sel = recue || getSel();
      list.textContent = "";
      empty.hidden = sel.length !== 0;
      $("#selnb").textContent = sel.length + " élément" + (sel.length > 1 ? "s" : "");
      sorted(sel).forEach(function (s) {
        var art = el("article", "evt n" + s.niveau);
        var lv = el("div", "lvl"); lv.appendChild(el("b", null, "N" + s.niveau)); lv.appendChild(el("span", null, NIV[s.niveau] || ""));
        var body = el("div", "body");
        var meta = el("div", "meta", fmtDate(s.t) + " · "); meta.appendChild(el("span", "src", s.source));
        var h = el("h3"); var a = el("a", null, s.titre);
        if (/^https?:\/\//i.test(s.lien)) { a.href = s.lien; a.target = "_blank"; a.rel = "noopener noreferrer"; }
        h.appendChild(a);
        body.appendChild(meta); body.appendChild(h);
        if (s.extrait) body.appendChild(el("p", "ext", s.extrait));
        if (s.domaines && s.domaines.length) {
          var tg = el("div", "tags");
          s.domaines.concat(s.zones || []).forEach(function (d) { tg.appendChild(el("span", "tag", d)); });
          body.appendChild(tg);
        }
        if (!recue) {
          var note = el("textarea", "note"); note.placeholder = "Ma note / commentaire…"; note.value = s.note || "";
          note.rows = s.note ? 3 : 1;
          note.addEventListener("input", function () {
            var cur = getSel(), it = cur.find(function (x) { return x.id === s.id; });
            if (it) { it.note = note.value; save(SEL_KEY, cur); }
          });
          var rm = el("button", "rm", "Retirer"); rm.type = "button";
          rm.addEventListener("click", function () {
            setSel(getSel().filter(function (x) { return x.id !== s.id; })); render();
          });
          var actions = el("div", "selactions"); actions.appendChild(note); actions.appendChild(rm);
          body.appendChild(actions);
        } else if (s.note) {
          body.appendChild(el("p", "ext", "Note : " + s.note));
        }
        art.appendChild(lv); art.appendChild(body);
        list.appendChild(art);
      });
    }

    function asText() {
      var sel = sorted(getSel());
      var d = new Date(), p = function (n) { return (n < 10 ? "0" : "") + n; };
      var out = [(titreIn.value || "SÉLECTION DE VEILLE") + " — " + p(d.getDate()) + "/" + p(d.getMonth() + 1) + "/" + d.getFullYear(), ""];
      sel.forEach(function (s) {
        out.push("[N" + s.niveau + " " + (NIV[s.niveau] || "") + "] " + s.titre);
        out.push(s.source + " · " + fmtDate(s.t));
        out.push(s.lien);
        if (s.note) out.push("Note : " + s.note);
        out.push("");
      });
      return out.join("\n");
    }

    function copy(txt, ok) {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).then(function () { toast(ok); }, function () { fallback(txt, ok); });
      } else fallback(txt, ok);
    }
    function fallback(txt, ok) {
      var ta = el("textarea"); ta.value = txt; document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy"); toast(ok); } catch (e) { toast("Copie impossible"); }
      ta.remove();
    }

    $("#copier").addEventListener("click", function () {
      if (!getSel().length) return toast("Sélection vide");
      copy(asText(), "Texte copié : colle-le dans Notes ou un e-mail");
    });
    $("#imprimer").addEventListener("click", function () { window.print(); });
    $("#partager").addEventListener("click", function () {
      var sel = sorted(getSel());
      if (!sel.length) return toast("Sélection vide");
      var payload = JSON.stringify({ titre: titreIn.value || "", i: sel.map(function (s) {
        return [s.id, s.titre, s.lien, s.source, s.niveau, s.t, s.note || ""]; }) });
      var b64 = btoa(unescape(encodeURIComponent(payload))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
      var url = location.origin + location.pathname + "#s=" + b64;
      if (navigator.share) {
        navigator.share({ title: titreIn.value || "Sélection de veille", url: url }).catch(function () {});
      } else copy(url, "Lien de partage copié");
    });
    $("#vider").addEventListener("click", function () {
      if (!getSel().length) return;
      if ($("#vider").getAttribute("data-confirm") === "1") {
        setSel([]); render(); $("#vider").textContent = "Tout vider"; $("#vider").removeAttribute("data-confirm");
        toast("Sélection vidée");
      } else {
        $("#vider").textContent = "Confirmer ?"; $("#vider").setAttribute("data-confirm", "1");
        setTimeout(function () { $("#vider").textContent = "Tout vider"; $("#vider").removeAttribute("data-confirm"); }, 3000);
      }
    });
    window.addEventListener("storage", function (e) { if (e.key === SEL_KEY) { render(); updateCount(); } });
    render();
  }
})();
'''

MANIFEST = r'''{
  "name": "Veille stratégique",
  "short_name": "Veille",
  "start_url": "./",
  "scope": "./",
  "display": "standalone",
  "background_color": "#000000",
  "theme_color": "#000000",
  "icons": [
    { "src": "icon-180.png", "sizes": "180x180", "type": "image/png" },
    { "src": "icon-512.png", "sizes": "512x512", "type": "image/png" }
  ]
}
'''


# ═══════════════════════════════════════════════════════════ main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", action="store_true", help="écrire aussi rapports/AAAA-MM-JJ.md")
    ap.add_argument("--fixtures", type=Path, help="lire les flux dans ce dossier (tests)")
    ap.add_argument("--now", help="date ISO simulée (tests)")
    args = ap.parse_args()

    cfg = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["general"]["fuseau"])
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)

    print(f"{len(cfg['sources'])} sources")
    articles, statut = collect(cfg, args.fixtures)
    if not any(s["ok"] for s in statut):
        sys.exit("Aucune source n'a répondu : page précédente conservée.")  # échec → pas de déploiement

    limite = now - timedelta(days=cfg["general"]["jours_conserves"])
    articles = [a for a in articles if (a.date is None or limite <= a.date <= now + timedelta(hours=2))]
    articles = dedupe(sorted(articles, key=lambda a: a.date or limite, reverse=True))

    an = Analyseur(cfg)
    for a in articles:
        an.analyser(a)
    avant = len(articles)
    articles = [a for a in articles if a.pertinent or not a.filtre]
    if avant != len(articles):
        print(f"Filtre de pertinence : {avant - len(articles)} article(s) hors thématique écarté(s)")
    evts = regrouper(articles)
    for e in evts:
        e.score += min(4.5, 1.5 * len(e.echos))
        e.score = round(e.score, 1)
        e.niveau = an.niveau(e.score)
    negatives = {r["nom"] for r in cfg["regles"] if float(r["poids"]) < 0}
    evts = [e for e in evts  # règle négative (« Hors périmètre ») déclenchée → retiré de la page
            if not any(r.replace(" (extrait)", "") in negatives for r in e.regles)]
    evts.sort(key=lambda e: (e.date or limite), reverse=True)

    rap = rapport(evts, statut, cfg, now)

    if PUBLIC.exists():
        shutil.rmtree(PUBLIC)
    PUBLIC.mkdir()
    ecrire_fichiers_statiques(PUBLIC)
    (PUBLIC / "index.html").write_text(render_html(cfg, an, evts, statut, rap, now, tz), encoding="utf-8")
    (PUBLIC / "selection.html").write_text(render_selection(cfg, now, tz), encoding="utf-8")
    (PUBLIC / "data.json").write_text(to_json(evts, statut, rap, now), encoding="utf-8")
    md = render_markdown(rap, an, tz)
    (PUBLIC / "rapport.md").write_text(md, encoding="utf-8")
    (PUBLIC / ".nojekyll").write_text("")
    if args.archive:
        RAPPORTS.mkdir(exist_ok=True)
        (RAPPORTS / f"{now.astimezone(tz):%Y-%m-%d}.md").write_text(md, encoding="utf-8")

    print(f"\n{len(articles)} articles → {len(evts)} événements · 24 h : {rap['total']} · état {rap['etat']} "
          f"· N4={rap['par_niveau'][4]} N3={rap['par_niveau'][3]}")


if __name__ == "__main__":
    main()
