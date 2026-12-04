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
import os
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


def charger_memoire(cfg: dict, chemin: Path | None) -> dict[str, list[dict]]:
    """Articles de la génération précédente (data.json déjà publié), rangés par source.
    Sert de secours quand une source est momentanément en panne."""
    try:
        if chemin:
            data = json.loads(chemin.read_text(encoding="utf-8"))
        else:
            url = cfg["general"].get("url_page", "")
            depot = os.environ.get("GITHUB_REPOSITORY", "")
            if not url and "/" in depot:
                proprio, nom = depot.split("/", 1)
                url = f"https://{proprio.lower()}.github.io/{nom}/"
            if not url:
                return {}
            req = urllib.request.Request(url.rstrip("/") + "/data.json", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = json.loads(r.read(20 * 1024 * 1024))
    except Exception as e:  # noqa: BLE001 — pas de mémoire : on continue sans
        print(f"  (mémoire indisponible : {type(e).__name__})")
        return {}
    bruts = data.get("articles") or [  # anciennes versions de data.json : on repart des événements
        {k: ev.get(k) for k in ("titre", "lien", "date", "extrait", "source")} for ev in data.get("evenements", [])]
    memo: dict[str, list[dict]] = {}
    for a in bruts:
        if a.get("titre") and a.get("lien") and a.get("source"):
            memo.setdefault(a["source"], []).append(a)
    print(f"  mémoire : {sum(len(v) for v in memo.values())} articles de la génération précédente")
    return memo


def collect(cfg: dict, fixtures: Path | None, memoire: dict | None = None):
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
        cache = 0
        if err and memoire and memoire.get(src["nom"]):
            # Source en panne : on reprend ses articles de la génération précédente
            for m in memoire[src["nom"]]:
                arts.append(Article(
                    titre=m["titre"], lien=m["lien"], date=parse_date(m.get("date") or ""),
                    extrait=m.get("extrait") or "", source=src["nom"], langue=src.get("langue", ""),
                    domaine_source=src["domaine"], bonus_source=float(src.get("bonus", 0)),
                    filtre=bool(src.get("filtre", False))))
            cache = len(arts)
        dernier = max((a.date for a in arts if a.date), default=None)
        statut.append({"nom": src["nom"], "url": src["url"], "domaine": src["domaine"],
                       "remarque": src.get("remarque", ""),
                       "ok": err is None, "erreur": err, "articles": len(arts), "cache": cache,
                       "dernier": dernier.isoformat() if dernier else None})
        etat = "OK   " if err is None else ("CACHE" if cache else "ÉCHEC")
        print(f"  {etat} {len(arts):3d}  {src['nom']}" + (f"  — {err}" if err else ""))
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
        f'<tr class="{"ok" if s["ok"] else ("cache" if s.get("cache") else "ko")}">'
        f'<td>{"●" if s["ok"] else ("◐" if s.get("cache") else "✕")}</td>'
        f'<td><a href="{esc(s["url"])}" target="_blank" rel="noopener noreferrer">{esc(s["nom"])}</a>'
        + (f'<br><span class="rq">{esc(s["remarque"])}</span>' if s.get("remarque") else "") + '</td>'
        f'<td>{esc(s["domaine"])}</td><td class="num">{s["articles"]}</td>'
        f'<td>{fmt_local(datetime.fromisoformat(s["dernier"]) if s["dernier"] else None, tz)}</td>'
        f'<td class="err">'
        + (f'En cache : articles de la génération précédente ({esc(s["erreur"])})' if s.get("cache")
           else esc(s["erreur"] or "")) + '</td></tr>' for s in statut)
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
  {carte_html(cfg, evts, an, tz, now)}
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


def to_json(evts, statut, rap, now, bruts=()) -> str:
    def a2d(a: Article):
        return {"titre": a.titre, "lien": a.lien, "date": a.date.isoformat() if a.date else None,
                "source": a.source, "extrait": a.extrait, "domaines": a.domaines, "zones": a.zones,
                "score": a.score, "niveau": a.niveau, "regles": a.regles,
                "echos": [{"titre": x.titre, "lien": x.lien, "source": x.source} for x in a.echos]}
    return json.dumps({"genere": now.isoformat(), "etat": rap["etat"], "sources": statut,
                       "evenements": [a2d(e) for e in evts],
                       "articles": [{"titre": a.titre, "lien": a.lien, "date": a.date.isoformat() if a.date else None,
                                     "extrait": a.extrait, "source": a.source} for a in bruts]},
                      ensure_ascii=False, indent=1)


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
tr.cache td:first-child, tr.cache .err { color: var(--n3); }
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

/* ——— carte ——— */
.carte-box { margin-bottom: 12px; }
.carte-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }
.carte-head h3 { margin: 0; }
.pers { display: flex; gap: 4px; }
.per { font-size: 11px; padding: 4px 9px; letter-spacing: 1px; color: var(--dim); }
.per[aria-pressed=true] { background: var(--g); color: #000; border-color: var(--g); }
.carte { display: block; width: 100%; height: auto; background: radial-gradient(ellipse at center, #031008 0%, #000 75%);
  border: 1px solid var(--line); }
.carte .grid line { stroke: var(--line); stroke-width: .6; }
.carte .grid line.eq { stroke-dasharray: 4 4; stroke: var(--line2); }
.carte .land { fill: rgba(57,255,122,.07); stroke: var(--g2); stroke-width: .7; stroke-linejoin: round; }
.carte .sea { fill: #000; stroke: var(--g2); stroke-width: .5; }
.carte .land, .carte .sea, .carte .grid { pointer-events: none; }
.js .carte .couche { display: none; } .js .carte .couche.on { display: inline; }
.blip { cursor: pointer; outline: none; }
.blip .halo { fill-opacity: .22; stroke-width: 1.2; }
.blip .core { stroke: none; }
.blip.n4 .halo { fill: var(--n4); stroke: var(--n4); } .blip.n4 .core { fill: var(--n4); }
.blip.n3 .halo { fill: var(--n3); stroke: var(--n3); } .blip.n3 .core { fill: var(--n3); }
.blip.n2 .halo { fill: var(--n2); stroke: var(--n2); } .blip.n2 .core { fill: var(--n2); }
.blip.n1 .halo { fill: var(--n1); stroke: var(--dim); } .blip.n1 .core { fill: var(--dim); }
.blip.n4 .halo { animation: ping 2.2s ease-out infinite; transform-box: fill-box; transform-origin: center; }
@keyframes ping { 0% { stroke-opacity: 1; } 70% { stroke-opacity: .15; } 100% { stroke-opacity: 1; } }
.blip:hover .halo, .blip:focus .halo, .blip.sel .halo { fill-opacity: .5; stroke-width: 2.4; }
.carte .lbl { fill: var(--g); font: 11px var(--mono); paint-order: stroke; stroke: #000; stroke-width: 3px; pointer-events: none; }
.legende { font-size: 11px; color: var(--dim); margin: 6px 0 8px; }
.lg.n4 { color: var(--n4); } .lg.n3 { color: var(--n3); } .lg.n2 { color: var(--n2); } .lg.n1 { color: var(--dim); }
.zchips { display: flex; gap: 5px; flex-wrap: wrap; margin-bottom: 8px; }
.js .zchips { display: none; } .js .zchips.on { display: flex; }
.zchip { font-size: 11px; padding: 4px 8px; border-left-width: 3px; }
.zchip b { margin-left: 3px; }
.zchip.n4 { border-left-color: var(--n4); } .zchip.n3 { border-left-color: var(--n3); }
.zchip.n2 { border-left-color: var(--n2); } .zchip.n1 { border-left-color: var(--n1); }
.zchip[aria-pressed=true] { background: rgba(57,255,122,.15); border-color: var(--g); }
.zlist h4 { margin-top: 6px; }
@media (max-width: 760px) { .carte .lbl { display: none; } }
@media (prefers-reduced-motion: reduce) { .blip.n4 .halo { animation: none; } }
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

  /* ——— carte : période et zone sélectionnées ——— */
  (function carte() {
    var box = $(".carte-box"); if (!box) return;
    var etat = load("veille.carte", { p: "24", z: "" });
    function majCarte() {
      $$(".carte .couche").forEach(function (g) { g.classList.toggle("on", g.getAttribute("data-p") === etat.p); });
      $$(".zchips").forEach(function (c) { c.classList.toggle("on", c.getAttribute("data-p") === etat.p); });
      $$(".per").forEach(function (b) { b.setAttribute("aria-pressed", b.getAttribute("data-p") === etat.p ? "true" : "false"); });
      var dispo = $$('.zlist[data-p="' + etat.p + '"]');
      if (!dispo.some(function (l) { return l.getAttribute("data-z") === etat.z; }))
        etat.z = dispo.length ? dispo[0].getAttribute("data-z") : "";   // par défaut : la zone la plus citée
      $$(".zlist").forEach(function (l) { l.hidden = !(l.getAttribute("data-p") === etat.p && l.getAttribute("data-z") === etat.z); });
      $$(".blip").forEach(function (b) { b.classList.toggle("sel", b.getAttribute("data-z") === etat.z); });
      $$(".zchip").forEach(function (c) { c.setAttribute("aria-pressed", c.getAttribute("data-z") === etat.z ? "true" : "false"); });
      save("veille.carte", etat);
    }
    function choisir(z) { etat.z = z; majCarte(); }
    $$(".per").forEach(function (b) { b.addEventListener("click", function () { etat.p = b.getAttribute("data-p"); majCarte(); }); });
    $$(".blip, .zchip").forEach(function (b) {
      b.addEventListener("click", function () { choisir(b.getAttribute("data-z")); });
      b.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choisir(b.getAttribute("data-z")); } });
    });
    majCarte();
  })();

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



# ═══════════════════════════════════════════════════════════ carte du monde
# Contours simplifiés des terres (lon, lat), volontairement grossiers (style écran radar).
TERRES = {
    "Amérique du Nord": [
        (-166, 68), (-162, 70.5), (-156, 71.3), (-141, 69.6), (-128, 70), (-117, 69), (-105, 68.5), (-95, 68.5),
        (-90, 69.5), (-82, 68), (-81, 64), (-87, 64), (-93, 61), (-94.5, 59), (-90, 57), (-85, 55.3), (-82, 52.5),
        (-79, 51.5), (-77, 55), (-78, 58.5), (-77, 60.5), (-72, 61.8), (-69, 58.8), (-64.5, 60.3), (-61, 56),
        (-57, 52), (-56, 50), (-60, 47.5), (-64, 46), (-66, 45), (-70, 43.5), (-70.5, 41.8), (-74, 40.5),
        (-75.5, 38), (-76, 35), (-78, 33.8), (-81, 31.5), (-80, 27), (-80.4, 25.2), (-81.8, 26.5), (-82.7, 28),
        (-84, 30), (-88, 30.3), (-90, 29), (-94, 29.6), (-97.3, 27.5), (-97.5, 24), (-97.4, 21.5), (-95, 18.6),
        (-91.5, 18.5), (-90.5, 21), (-87, 21.5), (-87.6, 18), (-88.3, 16), (-84, 15.8), (-83.5, 11), (-81.5, 9),
        (-79.5, 9.6), (-77.4, 8.6), (-78, 7.2), (-79.9, 7.3), (-82.5, 8.2), (-85.7, 10), (-87.5, 13),
        (-91.5, 13.9), (-94.5, 16), (-96.5, 15.7), (-101, 17.2), (-105.3, 20.6), (-105.7, 22.6), (-106.4, 23.2),
        (-108.8, 25.5), (-110.9, 27.9), (-112.8, 30), (-114.7, 31.7), (-113.5, 29), (-112, 26.5), (-110, 24.2),
        (-109.4, 23), (-111.7, 24.6), (-112.2, 26.5), (-114.1, 28), (-115.7, 30.3), (-117.1, 32.6),
        (-120.6, 34.5), (-122.5, 37.5), (-124, 40.5), (-124.2, 43), (-124, 46.3), (-124.7, 48.4), (-123, 49),
        (-127, 50.5), (-130, 54.5), (-133, 57.5), (-137.5, 59), (-141, 60), (-146, 61), (-150, 61),
        (-151.5, 59.2), (-154, 57.5), (-158, 56.5), (-162, 55), (-164.5, 54.5), (-158.5, 58.5), (-162, 60),
        (-165, 62), (-164.5, 63.5), (-161, 64.5), (-166, 65.5)],
    "Groenland": [
        (-73, 78), (-66, 81.5), (-50, 82.5), (-30, 83.5), (-20, 82), (-18, 77), (-21, 72), (-24, 69.5), (-32, 68),
        (-40, 65), (-43, 60), (-48, 61), (-51, 64), (-53.5, 67), (-54, 70.5), (-58, 75.5), (-67, 76.5)],
    "Baffin": [(-90, 72), (-80, 73.8), (-72, 71.5), (-66, 68.5), (-61.5, 66.6), (-65, 62.8), (-72, 63.5),
               (-78, 64.5), (-74, 67), (-82, 70)],
    "Ellesmere": [(-92, 80), (-78, 83), (-62, 82.5), (-72, 78.5), (-80, 76.5), (-90, 77)],
    "Victoria": [(-118, 73), (-104, 73.5), (-101, 70), (-110, 68.6), (-118, 69.5)],
    "Cuba": [(-85, 21.9), (-82, 23.2), (-77, 22.3), (-74.2, 20.2), (-77.7, 19.9), (-80.5, 21.8)],
    "Hispaniola": [(-74.4, 18.4), (-72.8, 19.9), (-68.3, 19), (-68.7, 18.2), (-71.5, 17.6)],
    "Amérique du Sud": [
        (-77.4, 8.6), (-75.5, 10.5), (-72, 11.8), (-70, 12.2), (-66, 10.6), (-62, 10.7), (-60, 8.5), (-57, 6),
        (-52, 5), (-51, 4), (-50, 0.5), (-48, -1), (-44, -2.5), (-40, -2.8), (-37, -5), (-35, -7), (-35, -9),
        (-37.2, -11.5), (-39, -13.5), (-39.2, -17.5), (-40.5, -20.5), (-42, -23), (-45, -23.8), (-48.5, -26),
        (-48.8, -28.5), (-51, -31), (-53.4, -33.8), (-56, -35), (-57.5, -36.5), (-57, -38.5), (-62, -39),
        (-62.5, -41), (-65, -42), (-64, -43), (-65.5, -45), (-67.5, -46.5), (-66, -48), (-68, -50), (-69, -52),
        (-68.5, -54.5), (-70, -55), (-74, -52.5), (-75.5, -48), (-74, -44), (-73.5, -40), (-73.6, -37),
        (-71.7, -33), (-71.4, -28), (-70.5, -24), (-70.2, -19), (-71.5, -17.5), (-76, -14), (-78, -10.5),
        (-79.8, -7), (-81.2, -5.5), (-80, -2.5), (-80.5, -0.5), (-80, 1), (-78.8, 1.8), (-77.5, 4), (-77.3, 7)],
    "Afrique": [
        (-17, 21), (-16.5, 24), (-14.5, 26), (-13, 27.7), (-10, 29.5), (-9.8, 31.5), (-8.5, 33.3), (-6, 35.8),
        (-2, 35.1), (1, 36.5), (5, 36.8), (10, 37.2), (11, 35.5), (10.5, 34), (11.5, 33), (15, 32.3),
        (19.5, 30.5), (20, 32), (23, 32.7), (25, 31.7), (29, 30.9), (32.3, 31.3), (32.6, 29.9), (33.5, 27.5),
        (35.5, 24), (37, 21), (37.4, 18), (39.3, 15.6), (41.2, 14.5), (43.3, 12.5), (43.2, 11.5), (45, 10.4),
        (51.2, 11.9), (51, 10.4), (49.5, 6.8), (47.5, 4.4), (45, 1.8), (42, -0.6), (40, -3), (39.2, -6.5),
        (39.5, -10), (40.5, -11), (40.6, -15), (37.5, -17.5), (35.5, -21), (35.5, -24), (32.6, -26),
        (32.5, -28.5), (31, -30), (28.5, -32.5), (25.7, -34), (22, -34.2), (20, -34.8), (18.4, -34.2), (18, -32),
        (17.2, -29), (15.3, -27), (14.5, -23), (12.5, -19), (11.8, -17), (12.5, -13.5), (13.7, -11),
        (13.2, -8.8), (12.2, -6), (11.5, -3.5), (9.4, -0.5), (9.5, 2.5), (9.7, 4), (8.5, 4.5), (6, 4.3),
        (4.5, 6.3), (1.5, 6.1), (-2, 4.8), (-4.5, 5.2), (-7.5, 4.4), (-10.5, 6.5), (-13, 8), (-13.7, 9.5),
        (-15, 11), (-16.7, 12.5), (-17.5, 14.7), (-16.5, 16.5), (-16.2, 19)],
    "Madagascar": [(49.3, -12), (50.5, -15.5), (47.5, -24.5), (45.2, -25.5), (43.3, -22), (44.5, -16.2),
                   (47.5, -14.5)],
    "Eurasie": [
        # Ibérie, France, mer du Nord
        (-9, 37), (-9.4, 39), (-8.8, 42), (-9.3, 43.2), (-7, 43.6), (-2, 43.4), (-1.4, 44.5), (-1.2, 46),
        (-2.5, 47.3), (-4.6, 48), (-1.6, 48.7), (1.5, 50.1), (2.5, 51), (4, 51.4), (5, 53), (7, 53.6), (8.6, 55),
        (8.2, 56.8), (10.5, 57.7), (10.6, 56), (10, 54.8),
        # Baltique
        (11, 54), (14, 54), (18.5, 54.7), (21, 55.2), (21, 56.8), (24, 57.2), (23.5, 59.2), (28, 59.6),
        (30, 60), (25, 60.2), (22.5, 60), (21.5, 61.5), (21.5, 63.5), (25.3, 65), (22, 65.8), (21, 64.5),
        (19, 63.5), (17.5, 62.5), (17.3, 60.6), (18.5, 59.3), (16.6, 57), (14.3, 55.4), (12.8, 55.5),
        (12.6, 56.5), (11.5, 58.2), (10.5, 59.4), (8, 58), (5.5, 58.8), (5, 61.5), (7, 62.8), (12, 65.3),
        (15, 68), (19, 70), (25, 71), (31, 70),
        # Arctique russe
        (33, 69.3), (41, 67.5), (44.5, 68.5), (53, 68.5), (60, 69.5), (68, 68.5), (69, 73), (72.5, 72.8),
        (80, 72.5), (87, 74.5), (98, 76.5), (105, 77.7), (113, 73.7), (127, 73.5), (140, 72.5), (150, 71.5),
        (160, 69.7), (170, 70), (180, 69), (180, 65), (178, 64.5), (173, 61.5), (164, 59.9), (163, 57.5),
        (156, 51), (155.5, 55), (156, 57.5), (152, 59), (143, 59.3), (137, 54), (141, 53), (140.5, 48.5),
        # Pacifique, Corée, Chine
        (135, 43.3), (131.5, 42.8), (129.5, 40.8), (128.5, 38.5), (129.5, 36), (129, 35.1), (126.5, 34.5),
        (126.3, 37), (124.8, 38), (125, 39.6), (121.5, 39), (121.5, 40.8), (119, 39.2), (117.7, 38.5),
        (119, 37.3), (122.5, 37.3), (120.3, 36), (119.3, 34.8), (121, 32), (121.9, 30.7), (121.5, 28.5),
        (119.5, 25.8), (117, 23.6), (114, 22.3), (110.5, 21), (109.7, 21.5), (108, 21.6), (106.5, 20),
        # Asie du Sud-Est, Inde
        (105.7, 18.5), (108.8, 15.3), (109.3, 12.5), (107, 10.4), (105, 8.6), (104.8, 10.2), (103, 10.6),
        (100.3, 13.5), (99.2, 10), (100.5, 7), (101.5, 6.8), (103.5, 4), (104.2, 1.4), (103.4, 1.3), (101, 2.8),
        (100.3, 5.5), (98.3, 8), (98.5, 10.5), (97.7, 16.5), (94.5, 16.3), (94, 19), (92, 22.3), (90.3, 21.8),
        (87, 21.4), (86.8, 20), (84, 18.3), (80.3, 15.5), (80.3, 13), (79.8, 10.2), (77.5, 8.1), (76.3, 10),
        (74.8, 13), (73.3, 17), (72.8, 20.5), (70.4, 21), (68.8, 22.4), (68.5, 23.7), (66.7, 25.3), (62, 25.2),
        # Iran, golfe Persique, Arabie
        (57.3, 25.8), (56.4, 27.2), (54.5, 26.7), (51.5, 27.9), (50.2, 30), (48.5, 30), (48.5, 28),
        (50, 26.5), (51.5, 25.8), (51.6, 24.2), (54, 24.2), (56, 26), (56.3, 24.8), (58.5, 23.6),
        (59.8, 22.4), (58.5, 20.5), (57, 18.9), (55, 17), (52.2, 15.6), (48.7, 14), (45, 12.8), (43.4, 12.7),
        (42.7, 15.5), (41.3, 19.5), (39.2, 21.5), (38.6, 24), (37, 25.9), (35.2, 28.1), (34.9, 29.5),
        (34.3, 27.8), (32.6, 29.9), (32.3, 31.3),
        # Levant, Turquie, mer Noire
        (34.5, 31.6), (35, 33), (35.9, 35), (36, 36.8), (34.6, 36.8), (32.5, 36.1), (30.5, 36.3), (28.2, 36.7),
        (26.5, 38.5), (26.2, 40), (28, 41), (29, 41.2), (31, 41.1), (35, 42), (38, 41), (41.5, 41.5),
        (40, 43.4), (37.7, 44.6), (38.5, 46.6), (35.5, 45.2), (33.5, 44.5), (32.5, 45.4), (31, 46.6),
        (30, 45.2), (29.6, 45.3), (28.6, 44), (27.7, 42.6), (28.2, 41.5),
        # Grèce, Adriatique, Italie, Méditerranée nord
        (26, 40.8), (23.7, 40.3), (22.6, 40), (23, 38.9), (24, 38), (23, 36.5), (21.7, 36.8), (21, 38.3),
        (19.4, 40.4), (19.5, 41.8), (16, 43.5), (13.7, 45.1), (12.3, 45.4), (12.5, 44), (14, 42.5),
        (16, 41.5), (18.5, 40.2), (16.5, 39.5), (16, 38), (15.6, 40), (14.5, 40.6), (12.5, 41.7), (10.5, 43),
        (9.5, 44.2), (8, 43.9), (6.5, 43.1), (4, 43.5), (3.1, 42.5), (3.2, 41.9), (0.8, 41), (0, 39.7),
        (-0.6, 38.3), (-2, 36.7), (-4.5, 36.7), (-5.6, 36), (-6.4, 36.8), (-7.4, 37.2)],
    "Grande-Bretagne": [(-5.7, 50), (1.4, 51.2), (1.7, 52.7), (0.2, 53.5), (-0.5, 54.5), (-1.6, 55.6), (-2, 57),
                        (-1.8, 57.6), (-3.5, 58.6), (-5, 58.6), (-5.7, 56.5), (-5.3, 55.5), (-3, 54.6),
                        (-3.2, 53.4), (-4.6, 53.2), (-4.2, 52.3), (-5.2, 51.8), (-3.3, 51.4)],
    "Irlande": [(-6, 52.1), (-6, 53.5), (-5.5, 55), (-7.3, 55.3), (-8.5, 54.5), (-10, 54), (-9.5, 52.5),
                (-10.3, 51.8), (-8, 51.6)],
    "Islande": [(-24, 65.5), (-22, 66.4), (-15, 66.5), (-13.5, 65), (-18, 63.4), (-22.5, 63.8)],
    "Svalbard": [(11, 78.5), (17, 80), (27, 79.8), (21, 77.5), (15, 76.8)],
    "Nouvelle-Zemble": [(52, 71.5), (55, 72.8), (57, 75), (68, 76.8), (60, 74), (56, 71.5)],
    "Sicile": [(12.4, 38), (15.6, 38.2), (15.1, 36.7)],
    "Sardaigne": [(8.2, 40.9), (9.6, 41), (9.6, 39.1), (8.4, 39)],
    "Corse": [(8.6, 42.6), (9.5, 43), (9.4, 41.4)],
    "Crète": [(23.5, 35.6), (26.3, 35.3), (24.5, 34.9)],
    "Chypre": [(32.3, 35), (34.6, 35.7), (33.9, 34.6)],
    "Sakhaline": [(142, 46), (143.5, 49), (142.7, 54.3), (142, 51.5)],
    "Honshu": [(130, 31.3), (131.5, 31.5), (132, 33.8), (135, 33.5), (136.8, 34.3), (139.8, 34.9), (140.9, 36),
               (141.5, 38.3), (141.9, 40.8), (140.8, 41.5), (140, 40), (139.8, 38.5), (138.5, 37.4),
               (136.6, 37), (135.5, 35.6), (133, 35.5), (131, 34.4), (129.8, 33.2)],
    "Hokkaido": [(140, 41.5), (141.5, 42.6), (143.3, 42), (145.5, 43.3), (144, 44.1), (141.7, 45.4),
                 (141.3, 43.3)],
    "Taïwan": [(120.1, 23), (120.9, 22), (121.9, 25), (121.5, 25.3)],
    "Hainan": [(108.6, 19.2), (110.5, 20.1), (111, 19.6), (109.6, 18.2)],
    "Sri Lanka": [(79.8, 6.2), (81.8, 7.5), (80.2, 9.8)],
    "Luçon": [(120.5, 18.5), (122.3, 18.4), (121.5, 15.8), (124, 13.9), (122, 13.3), (120.6, 14.4),
              (119.8, 16.3)],
    "Mindanao": [(122, 7), (126.5, 7), (126.2, 9.4), (125.5, 9.8), (123.5, 8.6)],
    "Sumatra": [(95.3, 5.6), (98, 4), (100.5, 2), (104, -1), (106, -3.2), (105.8, -5.8), (104.5, -5.8),
                (101.5, -3.5), (99, -0.5), (97.5, 2.3)],
    "Java": [(105.3, -6.8), (108.5, -6.4), (112.8, -6.8), (114.5, -7.8), (111, -8.3), (106, -7.5)],
    "Bornéo": [(109, 1.8), (111, 2.8), (113.5, 3.4), (116, 6.5), (117.3, 6.8), (119, 5.2), (118, 1),
               (117.5, 0), (116, -3.8), (114.5, -4), (110.5, -3), (109.5, -0.5)],
    "Sulawesi": [(119.5, -5.5), (120.5, -2.7), (119.8, 0), (121, 1.2), (125, 1.5), (123, 0.5), (121, -1),
                 (122.6, -4.5), (121, -3), (120.5, -5.6)],
    "Nouvelle-Guinée": [(131, -1), (135, -3.3), (138, -1.6), (141, -2.6), (145.7, -5), (147.5, -6.2),
                        (150.5, -10.5), (147, -10), (143, -9), (138.5, -8.3), (137.8, -5.2), (133, -4),
                        (132, -2.6)],
    "Australie": [
        (113.5, -22), (114.2, -26), (115, -30), (115.7, -33.5), (117.9, -35.1), (122, -34), (124, -33),
        (126, -32.3), (131, -31.5), (134.5, -32.8), (136, -34.8), (138, -35.6), (140, -38), (144, -38.3),
        (146.4, -39), (150, -37.5), (151.2, -33.9), (153.5, -28.5), (153.1, -25), (150.8, -22.5), (149, -20.5),
        (146, -18.5), (145.3, -15), (143.5, -14), (142.5, -10.7), (141.5, -13), (141.6, -16.5), (140, -17.6),
        (137, -16), (135.5, -14.7), (136.9, -12.2), (132.6, -11.5), (130, -12.4), (129, -15), (126, -14),
        (124.3, -16.4), (122.2, -18), (121, -19.5), (117, -20.6)],
    "Tasmanie": [(144.6, -40.7), (148.3, -40.9), (147.8, -43.2), (146, -43.6)],
    "Nouvelle-Zélande N": [(172.7, -34.4), (174.5, -36), (178.5, -37.7), (177, -39.6), (175.2, -41.6),
                           (174, -39.3)],
    "Nouvelle-Zélande S": [(172.7, -40.5), (174.3, -41.6), (173, -43.8), (171, -45.8), (168.3, -46.6),
                           (166.5, -45.8), (168.4, -44)],
    "Nouvelle-Calédonie": [(164, -20.2), (165.5, -21), (167, -22.3), (166.2, -22.2), (164.4, -20.8)],
}

# Mers intérieures dessinées « en creux » par-dessus les terres
MERS = {
    "Caspienne": [(47, 44.5), (49, 46.5), (53, 47), (54, 44.8), (52.8, 41), (54, 37.4), (51, 36.7), (49, 37.6),
                  (49.2, 40.5), (47.5, 42.5)],
}


CARTE_W = 1000
CARTE_LAT_MAX, CARTE_LAT_MIN = 84, -58
CARTE_H = round((CARTE_LAT_MAX - CARTE_LAT_MIN) / 360 * CARTE_W)


def _proj(lon: float, lat: float) -> tuple[float, float]:
    return round((lon + 180) / 360 * CARTE_W, 1), round((CARTE_LAT_MAX - lat) / 360 * CARTE_W, 1)


def _path(polys) -> str:
    return " ".join("M" + " L".join("%s,%s" % _proj(*p) for p in pts) + " Z" for pts in polys.values())


def stats_zones(evts, debut):
    """zone → liste des événements (récents d'abord par gravité) depuis `debut`."""
    out: dict[str, list] = {}
    for e in evts:
        if not e.date or e.date < debut:
            continue
        for z in set(e.zones + [z for x in e.echos for z in x.zones]):
            out.setdefault(z, []).append(e)
    for z in out:
        out[z].sort(key=lambda e: (-e.niveau, -e.score))
    return out


# Position (latitude, longitude) de l'écho de chaque zone de config.toml.
# Modifiable sans toucher au code : section [carte] de config.toml, ex. "Ukraine" = [49.0, 32.0]
# Une zone sans position (OTAN, Union européenne…) n'est pas dessinée.
POSITIONS_ZONES = {
    "Ukraine": (49.0, 32.0), "Russie": (60.0, 62.0), "Israël / Gaza / Liban": (31.5, 35.0),
    "Syrie / Irak": (35.0, 40.5), "Iran": (32.5, 54.0), "Yémen / mer Rouge / Golfe": (17.0, 44.0),
    "Chine": (34.0, 105.0), "Taïwan / Indo-Pacifique": (23.5, 121.0), "Corée du Nord": (40.0, 127.0),
    "Sahel / Afrique de l'Ouest": (15.0, 0.0), "Afrique de l'Est / centrale": (3.0, 31.0),
    "Libye / Maghreb": (30.0, 12.0), "Caucase": (41.0, 45.5), "Balkans": (44.0, 20.5),
    "Baltique / Arctique / Nord": (60.0, 20.0), "Biélorussie / Moldavie": (53.5, 28.0),
    "États-Unis": (39.0, -98.0), "France": (46.5, 2.5), "Inde / Pakistan": (26.0, 75.0),
    "Afghanistan": (34.0, 66.0), "Amérique latine": (-8.0, -60.0),
}


def carte_html(cfg, evts, an, tz, now) -> str:
    positions = {**POSITIONS_ZONES, **{z: tuple(p) for z, p in cfg.get("carte", {}).items()}}
    periodes = [("24", 24, "24 H"), ("72", 72, "3 JOURS"), ("168", 168, "7 JOURS")]
    grid = "".join(
        f'<line x1="{_proj(lo, 0)[0]}" y1="0" x2="{_proj(lo, 0)[0]}" y2="{CARTE_H}"/>' for lo in range(-150, 181, 30)
    ) + "".join(
        f'<line x1="0" y1="{_proj(0, la)[1]}" x2="{CARTE_W}" y2="{_proj(0, la)[1]}"/>' for la in (-30, 30, 60)
    ) + f'<line class="eq" x1="0" y1="{_proj(0, 0)[1]}" x2="{CARTE_W}" y2="{_proj(0, 0)[1]}"/>'

    couches, puces, listes = [], [], []
    for code, h, _ in periodes:
        par_zone = stats_zones(evts, now - timedelta(hours=h))
        dessin = sorted(((z, l) for z, l in par_zone.items() if z in positions), key=lambda zl: -len(zl[1]))
        # Étiquettes : nom court, placées à droite, sinon à gauche, sinon masquées (pas de chevauchement)
        geo = {z: (*_proj(positions[z][1], positions[z][0]), round(min(22, 5 + 3.2 * len(l) ** 0.5), 1))
               for z, l in dessin}
        occupe = [(x - r, y - r, x + r, y + r) for x, y, r in geo.values()]
        etiquettes = {}
        for z, lst in dessin[:8]:
            x, y, r = geo[z]
            texte = f"{z.split(' / ')[0]} {len(lst)}"
            w = len(texte) * 6.8
            for gauche in (False, True):
                x0 = x - r - 4 - w if gauche else x + r + 4
                boite = (x0, y - 8, x0 + w, y + 7)
                if x0 < 2 or x0 + w > CARTE_W - 2:
                    continue
                if any(not (boite[2] < o[0] or boite[0] > o[2] or boite[3] < o[1] or boite[1] > o[3])
                       for o in occupe if o != (x - r, y - r, x + r, y + r)):
                    continue
                occupe.append(boite)
                etiquettes[z] = (x0, texte)
                break
        blips = []
        for z, lst in sorted(dessin, key=lambda zl: len(zl[1])):   # les gros échos dessinés en dernier
            x, y, r = geo[z]
            n, nmax = len(lst), max(e.niveau for e in lst)
            zs = slug(z)
            lbl = ""
            if z in etiquettes:
                x0, texte = etiquettes[z]
                lbl = f'<text class="lbl" x="{x0:.1f}" y="{y + 4}">{esc(texte)}</text>'
            blips.append(
                f'<g class="blip n{nmax}" data-z="{zs}" tabindex="0" role="button" '
                f'aria-label="{esc(z)} : {n} événement{"s" if n > 1 else ""}, niveau max N{nmax}">'
                f'<title>{esc(z)} — {n} événement{"s" if n > 1 else ""} (max N{nmax})</title>'
                f'<circle class="halo" cx="{x}" cy="{y}" r="{r}"/>'
                f'<circle class="core" cx="{x}" cy="{y}" r="{max(2.5, r / 3):.1f}"/>{lbl}</g>')
        couches.append(f'<g class="couche" data-p="{code}">{"".join(blips)}</g>')
        chips = "".join(
            f'<button type="button" class="zchip n{max(e.niveau for e in lst)}" data-z="{slug(z)}">'
            f'{esc(z)} <b>{len(lst)}</b></button>' for z, lst in dessin)
        puces.append(f'<div class="zchips" data-p="{code}">{chips or "<span class=vide>Aucun événement localisé.</span>"}</div>')
        for z, lst in dessin:
            listes.append(
                f'<div class="zlist" data-p="{code}" data-z="{slug(z)}" hidden><h4>{esc(z)} — {len(lst)} '
                f'événement{"s" if len(lst) > 1 else ""}</h4><ul class="courte">'
                + "".join(ligne_courte(e, an, tz) for e in lst[:15])
                + (f'<li class="vide">… et {len(lst) - 15} autres (onglet FIL, recherche « {esc(z)} »)</li>'
                   if len(lst) > 15 else "") + "</ul></div>")
    boutons = "".join(f'<button type="button" class="per" data-p="{c}" aria-pressed="{"true" if c == "24" else "false"}">{t}</button>'
                      for c, _, t in periodes)
    return f"""<div class="box carte-box">
  <div class="carte-head"><h3>CARTE DES ÉVÉNEMENTS</h3><div class="pers">{boutons}</div></div>
  <svg class="carte" viewBox="0 0 {CARTE_W} {CARTE_H}" role="img" aria-label="Carte du monde des zones citées">
    <g class="grid">{grid}</g>
    <path class="land" d="{_path(TERRES)}"/>
    <path class="sea" d="{_path(MERS)}"/>
    {"".join(couches)}
  </svg>
  <p class="legende"><span class="lg n4">●</span> N4 <span class="lg n3">●</span> N3 <span class="lg n2">●</span> N2 <span class="lg n1">●</span> N1
   · taille = nombre d'événements · touche une zone pour voir ses événements</p>
  {"".join(puces)}
  <div class="zlists">{"".join(listes)}</div>
</div>"""


# ═══════════════════════════════════════════════════════════ main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", action="store_true", help="écrire aussi rapports/AAAA-MM-JJ.md")
    ap.add_argument("--fixtures", type=Path, help="lire les flux dans ce dossier (tests)")
    ap.add_argument("--now", help="date ISO simulée (tests)")
    ap.add_argument("--memoire", type=Path, help="data.json précédent à utiliser comme mémoire (tests)")
    args = ap.parse_args()

    cfg = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["general"]["fuseau"])
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)

    print(f"{len(cfg['sources'])} sources")
    memoire = charger_memoire(cfg, args.memoire) if (args.memoire or not args.fixtures) else {}
    articles, statut = collect(cfg, args.fixtures, memoire)
    if not any(s["ok"] for s in statut):
        sys.exit("Aucune source n'a répondu : page précédente conservée.")  # échec → pas de déploiement

    limite = now - timedelta(days=cfg["general"]["jours_conserves"])
    articles = [a for a in articles if (a.date is None or limite <= a.date <= now + timedelta(hours=2))]
    articles = dedupe(sorted(articles, key=lambda a: a.date or limite, reverse=True))
    bruts = list(articles)  # gardés dans data.json : mémoire de secours pour la prochaine génération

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
    (PUBLIC / "data.json").write_text(to_json(evts, statut, rap, now, bruts), encoding="utf-8")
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
