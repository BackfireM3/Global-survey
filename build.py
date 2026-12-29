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
import math
import re
import shutil
import base64
import functools
import hmac
import subprocess
import zlib
import sys
import time
import tomllib
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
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

@functools.lru_cache(maxsize=None)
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


@functools.lru_cache(maxsize=20000)
def fold(text: str) -> str:
    """minuscules, sans accents, apostrophes et tirets uniformisés"""
    return "".join(map(_fold_char, text))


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
    local: bool = False           # source locale (page Zones FR)
    agence: bool = False          # agence de presse : fil DÉPÊCHES
    zones_seul: bool = False      # n'alimente que la page Zones FR
    territoire: str = ""          # territoire par défaut (sources locales)
    influence: list[str] = field(default_factory=list)   # territoires d'influence française cités
    lien_fr: bool = False         # lien direct avec la France
    pert_zones: bool = False      # pertinent pour la page Zones FR
    types: list[str] = field(default_factory=list)       # typologie défense / sécurité
    chiffres: dict = field(default_factory=dict)         # chiffres extraits (tués, drones…)
    forces_fr: bool = False       # forces / opérations françaises citées
    pert_def: bool = False        # pertinent pour le tableau de bord défense
    domaines: list[str] = field(default_factory=list)
    zones: list[str] = field(default_factory=list)
    regles: list[str] = field(default_factory=list)
    surveille: bool = False
    detail: str = ""              # texte plus long du flux, pour les articles commentés de la sélection
    plafond: int = 4              # niveau maximal (voir [[plafonds]])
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
                "Accept-Encoding": "gzip",
            })
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = r.read(MAX_BYTES + 1)
            if data[:2] == b"\x1f\x8b":   # réponse compressée ; la taille décompressée reste bornée
                data = zlib.decompressobj(31).decompress(data, MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("flux trop volumineux")
            return data
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (400, 401, 403, 404, 410):   # refus définitif : inutile d'insister
                break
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


def couper_phrase(s: str, n: int) -> str:
    """Coupe à n caractères au plus, de préférence en fin de phrase."""
    s = re.sub(r"\s*(?:The post .{0,200}appeared first on|L.article .{0,200}est apparu en premier sur).*$", "", s)
    if len(s) <= n:
        return s
    fins = [m.end() for m in re.finditer(r"[.!?…][»\"”]?(?=\s)", s[:n + 1])]
    return s[:fins[-1]] if fins and fins[-1] > n / 2 else shorten(s, n)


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
        brut = _child_text(n, "description", "summary") or _child_text(n, "encoded", "content")
        if not titre and src.get("reseau"):
            # Publication de réseau social (Bluesky…) : pas de titre, on prend la première phrase du texte
            texte = " ".join(strip_html(brut).split())
            if len(texte) < 40:          # message trop court (réaction, simple lien) : ignoré
                continue
            m = re.match(r"(.{40,160}?[.!?…])(\s|$)", texte)
            titre = m.group(1) if m else shorten(texte, 140)
            brut = texte[len(titre):].strip() if m else ""
        if not titre or not re.match(r"^https?://", lien, re.I):
            continue
        if "news.google." in src["url"]:
            # Google Actualités : titre « … - Reuters » et extrait sans intérêt (liste de liens)
            titre = re.sub(r"\s+[-–]\s+[^-–]{2,40}$", "", titre)
            brut = ""
        detail = "" if "news.google." in src["url"] else max(
            (strip_html(x) for x in (brut, _child_text(n, "encoded"), _child_text(n, "content"))), key=len)
        out.append(Article(
            titre=titre,
            lien=lien,
            detail=couper_phrase(detail, cfg["general"].get("longueur_detail", 600)),
            date=parse_date(_child_text(n, "pubdate", "published", "date", "updated", "issued")),
            extrait=shorten(strip_html(brut), cfg["general"]["longueur_extrait"]),
            source=src["nom"],
            langue=src.get("langue", ""),
            domaine_source=src["domaine"],
            bonus_source=float(src.get("bonus", 0)),
            filtre=bool(src.get("filtre", False)),
        ))
    return out


def url_site(cfg: dict) -> str:
    """Adresse du site publié (GitHub Pages), déduite du dépôt si url_page n'est pas renseignée."""
    url = cfg["general"].get("url_page", "")
    depot = os.environ.get("GITHUB_REPOSITORY", "")
    if not url and "/" in depot:
        proprio, nom = depot.split("/", 1)
        url = f"https://{proprio.lower()}.github.io/{nom}/"
    return url.rstrip("/") + "/" if url else ""


# ═══════════════════════════════════════════════════════════ verrou (board chiffré)
# Mot de passe : secret GitHub VEILLE_MDP. Compression, AES-256-CBC puis HMAC-SHA256 ; clés PBKDF2 (600 000 tours).
# Seuls briefing.html et les fichiers sans contenu (style, script, icônes, fond de carte) restent en clair.
ITERATIONS = 600_000


def sel_verrou() -> str:
    return "veille-strategique:" + os.environ.get("GITHUB_REPOSITORY", "local").lower()


@functools.lru_cache
def _cles() -> bytes:
    mdp = unicodedata.normalize("NFC", os.environ.get("VEILLE_MDP", "").strip())
    if len(mdp) < 14:
        sys.exit("VERROU : secret GitHub VEILLE_MDP absent ou trop court (14 caractères minimum). "
                 "Rien n'est publié, la page précédente reste en ligne.")
    return hashlib.pbkdf2_hmac("sha256", mdp.encode(), sel_verrou().encode(), ITERATIONS, 64)


def _aes(sens: str, donnees: bytes, iv: bytes) -> bytes:
    return subprocess.run(["openssl", "enc", sens, "-aes-256-cbc", "-K", _cles()[:32].hex(), "-iv", iv.hex()],
                          input=donnees, capture_output=True, check=True).stdout


def chiffrer(texte: str) -> str:
    z = zlib.compressobj(9, zlib.DEFLATED, -15)
    iv = os.urandom(16)
    ct = _aes("-e", z.compress(texte.encode()) + z.flush(), iv)
    mac = hmac.new(_cles()[32:], iv + ct, "sha256").digest()
    b = lambda x: base64.b64encode(x).decode()  # noqa: E731
    return json.dumps({"v": 1, "sel": sel_verrou(), "n": ITERATIONS, "iv": b(iv), "mac": b(mac), "ct": b(ct)})


def dechiffrer(d: dict) -> str:
    iv, ct, mac = (base64.b64decode(d[k]) for k in ("iv", "ct", "mac"))
    if not hmac.compare_digest(mac, hmac.new(_cles()[32:], iv + ct, "sha256").digest()):
        raise ValueError("mot de passe incorrect")
    return zlib.decompress(_aes("-d", ct, iv), -15).decode()


def page_verrou(contenu: str, now) -> str:
    v = version_statique()
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self' blob:; base-uri 'none'; form-action 'none'; object-src 'none'">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex, nofollow">
<meta name="theme-color" content="#000000">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Veille">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="icon" href="icon-180.png">
<link rel="manifest" href="manifest.webmanifest">
<link rel="stylesheet" href="style.css?v={v}">
<title>Accès réservé</title>
</head>
<body>
<form class="verrou" id="verrou" hidden>
  <h2>&gt; ACCÈS RÉSERVÉ</h2>
  <input type="password" id="mdp" placeholder="mot de passe" autocomplete="current-password" aria-label="Mot de passe">
  <label class="chk"><input type="checkbox" id="garder" checked> mémoriser sur cet appareil</label>
  <button type="submit">Ouvrir</button>
  <p class="faux" id="faux" role="status"></p>
</form>
<script type="application/json" id="coffre">{contenu}</script>
<script src="verrou.js?v={v}" data-app="app.js?v={v}" defer></script>
</body>
</html>
"""


VERROU_JS = r'''/* Déchiffre la page dans le navigateur ; le mot de passe n'est jamais envoyé ni enregistré (seule la clé dérivée l'est). */
(function () {
  "use strict";
  var K = "veille.cle", app = document.currentScript.getAttribute("data-app");
  var c = JSON.parse(document.getElementById("coffre").textContent), form = document.getElementById("verrou");
  var faux = document.getElementById("faux"), S = crypto.subtle;
  function oct(b) { var s = atob(b), o = new Uint8Array(s.length); for (var i = 0; i < s.length; i++) o[i] = s.charCodeAt(i); return o; }
  function lire() { try { return sessionStorage.getItem(K) || localStorage.getItem(K); } catch (e) { return null; } }
  function oublier() { try { sessionStorage.removeItem(K); localStorage.removeItem(K); } catch (e) { /* ignoré */ } }
  async function deriver(mdp) {
    var e = new TextEncoder(), k = await S.importKey("raw", e.encode(mdp.trim().normalize("NFC")), "PBKDF2", false, ["deriveBits"]);
    return new Uint8Array(await S.deriveBits({ name: "PBKDF2", hash: "SHA-256", salt: e.encode(c.sel), iterations: c.n }, k, 512));
  }
  async function ouvrir(cle) {
    var iv = oct(c.iv), ct = oct(c.ct), tout = new Uint8Array(iv.length + ct.length); tout.set(iv); tout.set(ct, iv.length);
    var m = await S.importKey("raw", cle.slice(32), { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
    if (!await S.verify("HMAC", m, oct(c.mac), tout)) return null;
    var a = await S.importKey("raw", cle.slice(0, 32), "AES-CBC", false, ["decrypt"]);
    var z = await S.decrypt({ name: "AES-CBC", iv: iv }, a, ct);
    return new Response(new Blob([z]).stream().pipeThrough(new DecompressionStream("deflate-raw"))).text();
  }
  function afficher(html) {
    var d = new DOMParser().parseFromString(html, "text/html");
    d.querySelectorAll("script").forEach(function (x) { x.remove(); });
    document.title = d.title;
    document.body.replaceWith(document.adoptNode(d.body));
    var s = document.createElement("script"); s.src = app; document.body.appendChild(s);
  }
  async function demarrer() {
    var k = lire();
    if (k) {
      var h = await ouvrir(oct(k));
      if (h) return afficher(h);
      oublier();
    }
    form.hidden = false;
  }
  form.addEventListener("submit", async function (ev) {
    ev.preventDefault(); faux.textContent = "Vérification…";
    try {
      var cle = await deriver(document.getElementById("mdp").value), h = await ouvrir(cle);
      if (!h) { faux.textContent = "Mot de passe incorrect."; return; }
      try { (document.getElementById("garder").checked ? localStorage : sessionStorage)
              .setItem(K, btoa(String.fromCharCode.apply(null, cle))); } catch (e) { /* ignoré */ }
      afficher(h);
    } catch (e) { faux.textContent = "Navigateur trop ancien pour ouvrir cette page."; }
  });
  demarrer().catch(function () { form.hidden = false; });
})();
'''


MEMOIRE: dict = {}   # « depuis » : date de début de la collecte continue


def charger_memoire(cfg: dict, chemin: Path | None) -> dict[str, list[dict]]:
    """Articles de la génération précédente (data.json déjà publié), rangés par source.
    Sert de secours quand une source est momentanément en panne."""
    try:
        if chemin:
            data = json.loads(chemin.read_text(encoding="utf-8"))
        else:
            url = url_site(cfg)
            if not url:
                return {}
            req = urllib.request.Request(url + "data.json", headers={"User-Agent": USER_AGENT})
            for essai in range(3):   # l'historique de 7 jours en dépend : on insiste
                try:
                    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                        data = json.loads(r.read(20 * 1024 * 1024))
                    break
                except Exception:  # noqa: BLE001
                    if essai == 2:
                        raise
                    time.sleep(3)
    except Exception as e:  # noqa: BLE001 — pas de mémoire : on continue sans
        print(f"  (mémoire indisponible : {type(e).__name__})")
        return {}
    if "ct" in data:   # data.json chiffré (board verrouillé)
        try:
            data = json.loads(dechiffrer(data))
        except Exception:  # noqa: BLE001
            print("  (mémoire illisible : mot de passe changé ? on repart de zéro)")
            return {}
    if data.get("memoire_depuis"):
        MEMOIRE["depuis"] = data["memoire_depuis"]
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

    with ThreadPoolExecutor(max_workers=12) as pool:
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
                    extrait=m.get("extrait") or "", detail=m.get("detail") or "", source=src["nom"], langue=src.get("langue", ""),
                    domaine_source=src["domaine"], bonus_source=float(src.get("bonus", 0)),
                    filtre=bool(src.get("filtre", False))))
            cache = len(arts)
        elif memoire:
            # Les flux n'exposent que leurs articles récents : on conserve ceux déjà vus (jours_conserves),
            # sinon les jours passés paraissent artificiellement calmes.
            vus = {a.lien for a in arts}
            for m in memoire.get(src["nom"], []):
                d = parse_date(m.get("date") or "")
                if d and m["lien"] not in vus:
                    articles.append(Article(
                        titre=m["titre"], lien=m["lien"], date=d, extrait=m.get("extrait") or "", detail=m.get("detail") or "",
                        source=src["nom"], langue=src.get("langue", ""), domaine_source=src["domaine"],
                        bonus_source=float(src.get("bonus", 0)), filtre=bool(src.get("filtre", False))))
        dernier = max((a.date for a in arts if a.date), default=None)
        statut.append({"nom": src["nom"], "url": src["url"], "domaine": src["domaine"],
                       "remarque": src.get("remarque", ""),
                       "ok": err is None, "erreur": err, "articles": len(arts), "cache": cache,
                       "dernier": dernier.isoformat() if dernier else None})
        etat = "OK   " if err is None else ("CACHE" if cache else "ÉCHEC")
        print(f"  {etat} {len(arts):3d}  {src['nom']}" + (f"  — {err}" if err else ""))
        articles.extend(arts)
    return articles, statut


@functools.lru_cache(maxsize=None)
def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", fold(s)).strip("-")


# ═══════════════════════════════════════════════════════════ analyse (règles)

_NOMBRES_MOTS = {
    "deux": 2, "two": 2, "trois": 3, "three": 3, "quatre": 4, "four": 4, "cinq": 5, "five": 5, "six": 6,
    "sept": 7, "seven": 7, "huit": 8, "eight": 8, "neuf": 9, "nine": 9, "dix": 10, "ten": 10, "onze": 11,
    "eleven": 11, "douze": 12, "twelve": 12, "quinze": 15, "fifteen": 15, "vingt": 20, "twenty": 20,
    "trente": 30, "thirty": 30, "cinquante": 50, "fifty": 50, "cent": 100, "hundred": 100,
    "dizaines": 20, "dozens": 20, "centaines": 200, "hundreds": 200,
}
_NUM = (r"(?P<n>\d{1,3}(?:[   ,.]\d{3})+|\d+(?:[.,]\d+)?|"
        + "|".join(sorted(_NOMBRES_MOTS, key=len, reverse=True)) + r")")
_PRE = r"(?:au moins |at least |plus de |more than |pres de |nearly |some |environ |about |over )?"
_ADJ = r"(?:[a-z'-]+ ){0,2}"
_CHIFFRES_RX = [
    ("tués", re.compile(r"(?<![\w.,])" + _PRE + _NUM + r" " + _ADJ + r"(?:morts?|tues?|tuees?|killed|dead|deaths)\b")),
    ("tués", re.compile(r"\b(?:kill|kills|killing|killed|tue|tuent|tuant|left)\s+" + _PRE + _NUM
                        + r"(?: (?:people|personnes|civils|civilians|soldiers|soldats|militaires|persons))?\b")),
    ("blessés", re.compile(r"(?<![\w.,])" + _PRE + _NUM + r" " + _ADJ + r"(?:blesses?|blessees?|wounded|injured)\b")),
    ("drones", re.compile(r"(?<![\w.,])" + _PRE + _NUM + r" " + _ADJ + r"drones?\b")),
    ("missiles", re.compile(r"(?<![\w.,])" + _PRE + _NUM + r" " + _ADJ + r"(?:missiles?|roquettes?|rockets?)\b")),
    ("navires", re.compile(r"(?<![\w.,])" + _PRE + _NUM + r" " + _ADJ
                           + r"(?:navires?|ships?|vessels?|tankers?|petroliers?|fregates?|frigates?|batiments?|boats?)\b")),
    ("aéronefs", re.compile(r"(?<![\w.,])" + _PRE + _NUM + r" " + _ADJ
                            + r"(?:avions?|aircraft|jets?|chasseurs?|helicopteres?|helicopters?|rafale|mirage)\b")),
    ("militaires", re.compile(r"(?<![\w.,])" + _PRE + _NUM + r" " + _ADJ
                              + r"(?:soldats|militaires|troops|soldiers|personnels)\b"
                              + r"(?! (?:[a-z'-]+ )?(?:tues?|morts?|killed|dead|blesses?|wounded|injured))")),
    ("otages", re.compile(r"(?<![\w.,])" + _PRE + _NUM + r" " + _ADJ + r"(?:otages|hostages|enleves|kidnapped|abducted)\b")),
]
_MONTANT_RX = [
    re.compile(r"(?P<cur>[€$£])\s?(?P<n>\d+(?:[.,]\d+)?)\s?(?P<u>bn|billion|milliards?|md|mds|m|million|millions)?\b"),
    re.compile(r"(?<![\w.,])(?P<n>\d{1,3}(?:[   ,.]\d{3})+|\d+(?:[.,]\d+)?)\s?"
               r"(?P<u>milliards?|md|mds|billion|bn|millions?|m)\s?(?:d'|de |of )?(?P<cur>euros?|€|dollars?|\$|usd|eur)"),
]


def _valeur(s: str) -> float | None:
    s = s.replace(" ", " ").replace(" ", " ").strip()
    if s in _NOMBRES_MOTS:
        return float(_NOMBRES_MOTS[s])
    if re.fullmatch(r"\d{1,3}(?:[ ,.]\d{3})+", s):
        return float(re.sub(r"[ ,.]", "", s))
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


def extraire_chiffres(texte: str) -> dict:
    """Chiffres cités dans un titre / extrait (règles simples, sans IA). Garde la valeur la plus haute."""
    t = fold(texte)
    out: dict = {}
    for cle, rx in _CHIFFRES_RX:
        for m in rx.finditer(t):
            v = _valeur(m.group("n"))
            if v is None or v <= 0 or v > 1_000_000 or (1900 <= v <= 2100 and cle not in ("tués", "militaires")):
                continue
            out[cle] = max(out.get(cle, 0), int(v))
    best = None
    for rx in _MONTANT_RX:
        for m in rx.finditer(t):
            v = _valeur(m.group("n"))
            if v is None:
                continue
            u = (m.group("u") or "").lower()
            mult = 1000 if u.startswith(("bn", "billion", "milliard", "md")) else (1 if u.startswith("m") else 0.000001)
            millions = v * mult
            if millions < 1:
                continue
            cur = "€" if m.group("cur") in ("€", "euro", "euros", "eur") else ("£" if m.group("cur") == "£" else "$")
            if not best or millions > best[0]:
                best = (millions, cur)
    if best:
        out["montant_M"] = round(best[0], 1)
        out["devise"] = best[1]
    return out


LIBELLES_CHIFFRES = [("tués", "tués"), ("blessés", "blessés"), ("otages", "otages / enlevés"),
                     ("drones", "drones"), ("missiles", "missiles / roquettes"), ("navires", "navires"),
                     ("aéronefs", "aéronefs"), ("militaires", "militaires")]


def fmt_montant(m: float, dev: str) -> str:
    return (f"{m / 1000:.1f} Md{dev}" if m >= 1000 else f"{m:.0f} M{dev}").replace(".", ",")


class Analyseur:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.domaines = {d: compile_terms(m) for d, m in cfg["domaines"].items()}
        self.zones = {z: compile_terms(m) for z, m in cfg["zones"].items()}
        self.regles = [(r["nom"], float(r["poids"]), compile_terms(r["mots"])) for r in cfg["regles"]]
        self.surv = compile_terms(cfg["surveillance"]["mots"])
        self.bonus_surv = float(cfg["surveillance"]["bonus"])
        self.seuils = cfg["niveaux"]
        self.attaque = compile_terms(cfg.get("attaques", {}).get("mots", []))
        self.paliers = sorted(cfg.get("bilan_humain", {}).get("paliers", []), reverse=True)
        self.plafonds = [(c["nom"], int(c["niveau_max"]), compile_terms(c.get("mots", [])),
                          re.compile(c["motif"]) if c.get("motif") else None,
                          compile_terms(c.get("sauf", []))) for c in cfg.get("plafonds", [])]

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
        # « Cible sensible » (ministère, école…) qualifie une attaque mais ne rend pas un article pertinent seul
        regle_2 = any(rx and poids >= 2 and nom != "Cible sensible" and rx.search(tout) for nom, poids, rx in self.regles)
        zone_strat = any(z not in ZONES_GENERIQUES for z in a.zones)
        a.pertinent = (any(rx and rx.search(tout) for rx in self.domaines.values())
                       or any(rx and poids >= 3 and rx.search(tout) for _, poids, rx in self.regles)
                       or (zone_strat and regle_2))   # ex. « Iran seized tanker in Hormuz »
        # Mots ambigus (attack, strikes…) : comptés comme combats seulement si une zone stratégique est citée
        combats = any(r.startswith("Combats / frappes") for r in regles)
        if not combats and zone_strat and self.attaque and self.attaque.search(t):
            score += 3
            regles.append("Attaque en zone de conflit")
            combats = True
        # Bilan humain chiffré, seulement si c'est une attaque (pas un accident)
        if combats or any(r.startswith("Attentat") for r in regles):
            tues = extraire_chiffres(a.titre).get("tués", 0)
            for mini, pts in self.paliers:
                if tues >= mini:
                    score += pts
                    regles.append(f"Bilan ≥ {mini} tués")
                    break
        for nom, nmax, rx, motif, sauf in self.plafonds:
            if ((rx and rx.search(t)) or (motif and motif.search(t))) and not (sauf and sauf.search(t)):
                if nmax < a.plafond:
                    a.plafond = nmax
                    regles.append(f"plafonné N{nmax} : {nom}")
        if self.surv and self.surv.search(tout):
            a.surveille = True
            score += self.bonus_surv
        a.score = score
        a.regles = regles

    def preparer_perimetre(self, cfg: dict):
        p = cfg.get("perimetre", {})
        self.per_noyau = compile_terms(p.get("noyau", []))
        self.per_contexte = compile_terms(p.get("contexte", []))
        self.per_neutres = compile_terms(p.get("neutres", []))
        self.exclusions = [(x["nom"], compile_terms(x.get("mots", [])), re.compile(x["motif"]) if x.get("motif") else None,
                            compile_terms(x.get("sauf", []))) for x in cfg.get("exclusion", [])]

    def hors_perimetre(self, a: Article, mode: str) -> str:
        """Motif de rejet, ou "" si l'article relève de la géopolitique, des conflits, des armées ou du renseignement."""
        t, x = fold(a.titre), fold(a.extrait)
        # « depuis 1948 », « since World War II » situent un fait actuel : ce n'est pas un article d'histoire
        th = re.sub(r"\b(?:since|depuis)(?: the| la| le| les)? (?:\d{4}|world war (?:ii|two)|cold war|seconde guerre mondiale|guerre froide)", " ", t)
        for nom, rx, motif, sauf in self.exclusions:
            if ((rx and rx.search(th)) or (motif and motif.search(th))) and not (sauf and sauf.search(th)):
                return nom
        if mode == "coeur" or not self.per_noyau:
            return ""
        if self.per_neutres:
            t, x = self.per_neutres.sub(" ", t), self.per_neutres.sub(" ", x)
        # zones lues dans le titre seul : « La France » ou « Washington » ne suffisent pas
        zone = any(rx and rx.search(t) for z, rx in self.zones.items() if z not in ZONES_GENERIQUES) \
            or any(rx and rx.search(t) for _, _, outre_mer, rx in self.terr if not outre_mer)
        ctx = bool(self.per_contexte and self.per_contexte.search(t))
        if self.per_noyau.search(t) or (zone and (ctx or mode == "geo")):
            return ""
        # titre muet : il faut au moins deux mots du noyau différents dans l'extrait
        if len({m.group(0) for m in self.per_noyau.finditer(x)}) >= 2:
            return ""
        return "hors thème"

    def preparer_influence(self, cfg: dict):
        secteurs = cfg.get("secteur") or cfg.get("influence", [])
        self.mode_defense = bool(cfg.get("secteur"))
        self.terr = [(z["nom"], z.get("theatre") or z.get("groupe"), bool(z.get("outre_mer")), compile_terms(z["mots"]))
                     for z in secteurs]
        self.groupe_de = {z["nom"]: z.get("theatre") or z.get("groupe") for z in secteurs}
        self.role_de = {z["nom"]: z.get("role", "") for z in secteurs}
        self.outre_mer = {z["nom"] for z in secteurs if z.get("outre_mer")}
        self.types = [(t["nom"], t.get("outre_mer", True), compile_terms(t["mots"])) for t in cfg.get("type", [])]
        self.rx_forces = compile_terms(cfg.get("forces_francaises", {}).get("mots", []))
        self.rx_def = [rx for d, rx in self.domaines.items() if rx and d in ("DÉFENSE", "SÉCURITÉ", "RENSEIGNEMENT", "CYBER", "BITD")]
        self.rx_fr = compile_terms(cfg.get("influence_france", {}).get("mots", []))
        self.rx_pz = compile_terms(cfg.get("influence_pertinence", {}).get("mots", []))

    def analyser_influence(self, a: Article):
        tout = fold(a.titre) + " \n " + fold(a.extrait)
        zones = [nom for nom, _, _, rx in self.terr if rx and rx.search(tout)]
        if a.territoire and a.territoire in self.groupe_de and a.territoire not in zones:
            zones.insert(0, a.territoire)
        a.influence = zones
        a.lien_fr = bool(zones) and (any(z in self.outre_mer for z in zones)
                                     or bool(self.rx_fr and self.rx_fr.search(tout)))
        a.pert_zones = a.pertinent or bool(self.rx_pz and self.rx_pz.search(tout))
        if not self.mode_defense:
            return
        # ——— tableau de bord défense : typologie, forces françaises, chiffres, pertinence stricte
        a.forces_fr = bool(self.rx_forces and self.rx_forces.search(tout))
        a.lien_fr = a.lien_fr or a.forces_fr
        om_seul = bool(zones) and all(z in self.outre_mer for z in zones)
        a.types = [nom for nom, ok_om, rx in self.types if rx and rx.search(tout) and (ok_om or not om_seul)]
        a.chiffres = extraire_chiffres(a.titre + " . " + a.extrait)
        a.pert_def = bool(zones) and (bool(a.types) or a.forces_fr
                                      or (not om_seul and any(rx.search(tout) for rx in self.rx_def)))

    def niveler(self, e: Article):
        """Fixe score et niveau, en respectant le plafond (levé si une source concordante n'est pas plafonnée)."""
        plafond = max([e.plafond] + [x.plafond for x in e.echos])
        borne = {1: "modere", 2: "eleve", 3: "critique"}.get(plafond)
        if borne:
            e.score = min(e.score, self.seuils[borne] - 0.1)
        e.score = round(e.score, 1)
        e.niveau = self.niveau(e.score)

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

ETAT_LIBELLES = ["CALME", "HABITUEL", "SOUTENU", "TENDU", "CRISE"]


def etat_tempo(evts: list, now: datetime, cfg: dict) -> dict:
    """État global sur 5 crans, relatif à l'activité habituelle : l'indice des 24 dernières heures
    (4×N4 + 2×N3 + 0,5×N2 + 0,1×N1) est comparé à sa moyenne quotidienne sur les 6 jours précédents."""
    et = cfg.get("etat", {})
    poids = {4: 4.0, 3: 2.0, 2: 0.5, 1: 0.1}
    d1 = now - timedelta(hours=24)
    indice = sum(poids.get(e.niveau, 0) for e in evts if e.date and e.date >= d1)
    # Seuls comptent les jours entièrement couverts par la collecte continue (voir charger_memoire)
    depuis = parse_date(MEMOIRE.get("depuis", "")) or now
    jours = min(6, max(0, int((d1 - depuis).total_seconds() // 86400)))
    if jours < et.get("jours_calibrage", 2):
        return {"cran": 0, "libelle": "CALIBRAGE", "indice": round(indice, 1), "base": 0, "ratio": None}
    d7 = d1 - timedelta(days=jours)
    base = sum(poids.get(e.niveau, 0) for e in evts if e.date and d7 <= e.date < d1) / jours
    n4 = sum(1 for e in evts if e.date and e.date >= d1 and e.niveau == 4)
    libelles = et.get("libelles", ETAT_LIBELLES)
    if base >= et.get("base_minimale", 3):
        ratio = indice / base
        seuils, valeur = et.get("seuils_ratio", [0.7, 1.2, 1.6, 2.2]), ratio
    else:   # pas encore assez d'historique : seuils absolus
        ratio = None
        seuils, valeur = et.get("seuils_absolus", [5, 15, 30, 50]), indice
    cran = 1 + sum(1 for s in seuils if valeur >= s)
    if cran == 5 and n4 < et.get("crise_min_critiques", 3):
        cran = 4
    return {"cran": cran, "libelle": libelles[cran - 1], "indice": round(indice, 1),
            "base": round(base, 1), "ratio": round(ratio, 2) if ratio is not None else None}


def etat_html(t: dict) -> str:
    jauge = "".join(f'<i class="{"on" if k <= t["cran"] else ""}"></i>' for k in range(1, 6))
    aide = (f'Indice 24 h : {t["indice"]} — moyenne des jours précédents : {t["base"]}'
            + (f' (×{t["ratio"]})' if t["ratio"] is not None else " (historique insuffisant : seuils absolus)"))
    return (f'<div class="etat t{t["cran"]}" title="{esc(aide)}"><dt>ÉTAT {t["cran"] or "–"}/5</dt>'
            f'<dd>{esc(t["libelle"])}</dd><span class="jauge" aria-hidden="true">{jauge}</span></div>')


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
        lst = sorted([e for e in r24 if d in e.domaines and e not in majeurs], key=lambda e: -e.score)[:3]
        if lst:
            par_dom_top[d] = lst
    tempo = etat_tempo(evts, now, cfg)
    etat = tempo["libelle"]
    return {"tempo": tempo,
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


def depeche_de(e: Article) -> Article | None:
    """La dépêche d'agence du groupe (l'événement lui-même ou une source concordante)."""
    return next((x for x in [e] + e.echos if x.agence), None)


def telex_html(evts: list[Article], an: Analyseur, tz, now: datetime, n: int = 14) -> str:
    """Dernières dépêches d'agence (72 h), de la plus récente à la plus ancienne."""
    deps = [(d, e) for e in evts if (d := depeche_de(e)) and d.date and d.date >= now - timedelta(hours=72)]
    deps.sort(key=lambda de: de[0].date, reverse=True)
    jour = now.astimezone(tz).date()
    lignes = "".join(
        f'<li class="n{e.niveau}"><time datetime="{d.date.isoformat()}">'
        f'{fmt_local(d.date, tz, "%H:%M" if d.date.astimezone(tz).date() == jour else "%d/%m")}</time>'
        f'<span class="lt"><a href="{esc(d.lien)}" target="_blank" rel="noopener noreferrer">{an.surligner(d.titre)}</a> '
        f'<span class="src">{esc(re.sub(r" *[(–].*$", "", d.source))}</span></span></li>' for d, e in deps[:n])
    return lignes or '<li class="vide">Aucune dépêche sur 72 h.</li>'


def carte(e: Article, an: Analyseur, tz, mode: str = "veille") -> str:
    ts = int(e.date.timestamp()) if e.date else 0
    fr_attr = ""
    if mode == "defense":
        theatres = list(dict.fromkeys(an.groupe_de[z] for z in e.influence if z in an.groupe_de))
        doms = " ".join(slug(t) for t in theatres)
        chiffres = "".join(f'<span class="tag num">{e.chiffres[k]} {lib}</span>'
                           for k, lib in LIBELLES_CHIFFRES if e.chiffres.get(k))
        if e.chiffres.get("montant_M"):
            chiffres += f'<span class="tag num">{fmt_montant(e.chiffres["montant_M"], e.chiffres.get("devise", "€"))}</span>'
        tags = (('<span class="tag fr">FORCES FR</span>' if e.forces_fr else "")
                + ('<span class="tag corr">✓ CORROBORÉ LOCALEMENT</span>' if getattr(e, "corrobore", False) else "")
                + chiffres
                + "".join(f'<span class="tag typ">{esc(t)}</span>' for t in e.types[:3])
                + "".join(f'<span class="tag">{esc(t)}</span>' for t in theatres))
        zones = "".join(f'<span class="tag zone">{esc(z)}</span>' for z in e.influence[:4])
        fr_attr = (f' data-fr="{1 if e.forces_fr else 0}"'
                   f' data-ty="{" ".join(slug(t) for t in e.types)}"')
    elif mode == "zones":
        groupes = list(dict.fromkeys(an.groupe_de[z] for z in e.influence if z in an.groupe_de))
        doms = " ".join(slug(g) for g in groupes)
        tags = ("".join('<span class="tag fr">LIEN FRANCE</span>' for _ in [0] if e.lien_fr)
                + "".join('<span class="tag corr">✓ CORROBORÉ LOCALEMENT</span>' for _ in [0] if getattr(e, "corrobore", False))
                + "".join('<span class="tag loc">SOURCE LOCALE</span>' for _ in [0] if e.local and not getattr(e, "corrobore", False))
                + "".join(f'<span class="tag">{esc(g)}</span>' for g in groupes))
        zones = "".join(f'<span class="tag zone">{esc(z)}</span>' for z in e.influence[:4])
        fr_attr = f' data-fr="{1 if e.lien_fr else 0}"'
    else:
        dep = depeche_de(e) is not None
        doms = " ".join([slug(d) for d in e.domaines] + (["depeche"] if dep else []))
        tags = ('<span class="tag dep">DÉPÊCHE</span>' if dep else "") + "".join(
            f'<span class="tag">{esc(d)}</span>' for d in e.domaines)
        zones = "".join(f'<span class="tag zone">{esc(z)}</span>' for z in e.zones[:4])
    echos = ""
    if e.echos:
        li = "".join(f'<li><a href="{esc(x.lien)}" target="_blank" rel="noopener noreferrer">'
                     f'{esc(x.titre)}</a> <span class="src">· {esc(x.source)}</span></li>' for x in e.echos)
        echos = (f'<details class="echos"><summary>+{len(e.echos)} source{"s" if len(e.echos) > 1 else ""} '
                 f'concordante{"s" if len(e.echos) > 1 else ""}</summary><ul>{li}</ul></details>')
    pourquoi = esc(", ".join(e.regles) or "aucune règle") + (" · liste de surveillance" if e.surveille else "")
    ext = f'<p class="ext">{an.surligner(e.extrait)}</p>' if e.extrait else ""
    if mode in ("veille", "defense") and len(e.detail) > len(e.extrait):
        ext += f'<p class="det" hidden>{esc(e.detail)}</p>'
    if e.chiffres:
        c = "|".join(f"{e.chiffres[k]} {lib}" for k, lib in LIBELLES_CHIFFRES if e.chiffres.get(k))
        fr_attr += f' data-c="{esc(c)}"' if c else ""
    if e.forces_fr:
        fr_attr += ' data-ffr="1"'
    return (
        f'<article class="evt n{e.niveau}" data-n="{e.niveau}" data-d="{doms}" data-t="{ts}" data-id="{e.uid}"{fr_attr}>'
        f'<div class="lvl"><b>N{e.niveau}</b><span>{NIVEAUX[e.niveau]}</span></div>'
        f'<div class="body">'
        + ('' if mode in ("zones", "defense") else '<button type="button" class="star" aria-pressed="false" title="Ajouter à ma sélection">☆</button>')
        + f'<div class="meta"><time datetime="{e.date.isoformat() if e.date else ""}">{fmt_local(e.date, tz)}</time>'
        f' · <span class="src">{esc(e.source)}</span> '
        f'<details class="score"><summary>score {e.score:g}</summary>{pourquoi}</details></div>'
        f'<h3><a href="{esc(e.lien)}" target="_blank" rel="noopener noreferrer">{an.surligner(e.titre)}</a></h3>'
        f'{ext}<div class="tags">{tags}{zones}</div>{echos}</div></article>')


def ligne_courte(e: Article, an: Analyseur, tz) -> str:
    plus = f' <span class="plus">+{len(e.echos)}</span>' if e.echos else ""
    if getattr(e, "chiffres", None):
        plus += "".join(f' <span class="numc">{e.chiffres[k]} {lib}</span>'
                        for k, lib in LIBELLES_CHIFFRES[:5] if e.chiffres.get(k))
    if getattr(e, "forces_fr", False):
        plus += ' <span class="frc">FORCES FR</span>'
    return (f'<li class="n{e.niveau}"><span class="pill">N{e.niveau}</span> '
            f'<span class="lt"><a href="{esc(e.lien)}" target="_blank" rel="noopener noreferrer">{an.surligner(e.titre)}</a>'
            f'{plus}</span> <span class="src">{esc(e.source)} · {fmt_local(e.date, tz, "%H:%M")}</span></li>')



# ── Indicateurs externes ([[indicateur]] dans config.toml) : une valeur lue sur une page publique
INDICS: list[dict] = []


def lire_indicateurs(cfg: dict, fixtures: Path | None) -> list[dict]:
    out = []
    for ind in cfg.get("indicateur", []):
        r = {**ind, "ok": False, "valeur": None, "erreur": ""}
        try:
            if fixtures:
                f = fixtures / f"indicateur-{slug(ind['nom'])}.html"
                if not f.exists():
                    r["erreur"] = "pas de fichier de test"
                    out.append(r)
                    continue
                html = f.read_text(encoding="utf-8", errors="replace")
            else:
                req = urllib.request.Request(ind["url"], headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
                with urllib.request.urlopen(req, timeout=TIMEOUT) as rep_:
                    html = rep_.read(MAX_BYTES).decode("utf-8", "replace")
            m = re.search(ind["motif"], html, re.I | re.S)
            if m:
                r["valeur"], r["ok"] = m.group(1).strip(), True
            else:
                r["erreur"] = "valeur introuvable sur la page (présentation du site modifiée ?)"
        except Exception as e:  # noqa: BLE001
            r["erreur"] = f"{type(e).__name__}: {e}"[:160]
        print(f"  Indicateur {ind['nom']} : {r['valeur'] if r['ok'] else r['erreur']}")
        out.append(r)
    return out


def indics_html() -> str:
    out = ""
    for r in INDICS:
        lib = r.get("libelles", {}).get(str(r["valeur"]), "") if r["ok"] else ""
        val = r.get("affichage", "{v}").format(v=r["valeur"]) if r["ok"] else "N/D"
        out += (f'<div class="indic v{esc(str(r["valeur"]))}" title="{esc(r.get("remarque", ""))}">'
                f'<dt><a href="{esc(r["url"])}" target="_blank" rel="noopener noreferrer">{esc(r.get("court", r["nom"]))} ↗</a></dt>'
                f'<dd>{esc(val)}</dd>' + (f'<span class="ilib">{esc(lib)}</span>' if lib else "") + '</div>')
    return out

def lignes_sources(statut, tz) -> str:
    return "".join(
        f'<tr class="{"ok" if s["ok"] else ("cache" if s.get("cache") else "ko")}">'
        f'<td>{"●" if s["ok"] else ("◐" if s.get("cache") else "✕")}</td>'
        f'<td><a href="{esc(s["url"])}" target="_blank" rel="noopener noreferrer">{esc(s["nom"])}</a>'
        + (f'<br><span class="rq">{esc(s["remarque"])}</span>' if s.get("remarque") else "") + '</td>'
        f'<td>{esc(s["domaine"])}</td><td class="num">{s["articles"]}</td>'
        f'<td>{fmt_local(datetime.fromisoformat(s["dernier"]) if s["dernier"] else None, tz)}</td>'
        f'<td class="err">'
        + (f'En cache : articles de la génération précédente ({esc(s["erreur"])})' if s.get("cache")
           else esc(s["erreur"] or "")) + '</td></tr>' for s in statut) + "".join(
        f'<tr class="{"ok" if r["ok"] else "ko"}"><td>{"●" if r["ok"] else "✕"}</td>'
        f'<td><a href="{esc(r["url"])}" target="_blank" rel="noopener noreferrer">{esc(r["nom"])}</a>'
        + (f'<br><span class="rq">{esc(r["remarque"])}</span>' if r.get("remarque") else "") + '</td>'
        f'<td>INDICATEUR</td><td class="num">{esc(r.get("affichage", "{v}").format(v=r["valeur"])) if r["ok"] else "–"}</td>'
        f'<td></td><td class="err">{esc(r["erreur"])}</td></tr>' for r in INDICS)


def barre_sites(cfg, actif: str) -> str:
    """Bascule entre les deux grands onglets du site (veille globale / intérêts français)."""
    if not cfg.get("secteur") or cfg["general"].get("mode", "veille") == "zones":
        return ""
    return (f'<nav class="sites" aria-label="Pages">'
            f'<a href="./#rapport" class="{"on" if actif == "veille" else ""}">◎ VEILLE GLOBALE</a>'
            f'<a href="zones.html" class="{"on" if actif == "fr" else ""}">▲ INTÉRÊTS FRANÇAIS</a></nav>')

def render_html(cfg, an, evts, statut, rap, now, tz) -> str:
    g = cfg["general"]
    nloc = now.astimezone(tz)
    proch = prochaine_maj(cfg, nloc)
    robots = "" if g.get("indexation_moteurs") else '<meta name="robots" content="noindex, nofollow">'
    pn = rap["par_niveau"]

    niveaux_html = "".join(
        f'<a class="kpi n{n}" href="#fil" data-lvl="{n}" title="Ouvrir le fil à partir de ce niveau (24 h)">'
        f'<b>{pn[n]}</b><span>N{n} {NIVEAUX[n]}</span></a>' for n in (4, 3, 2, 1))
    majeurs = "".join(ligne_courte(e, an, tz) for e in rap["majeurs"]) or \
        '<li class="vide">Aucun événement de niveau N3 ou N4 sur la période.</li>'
    par_dom = ""
    for d, lst in rap["par_domaine_top"].items():
        par_dom += (f'<div class="dombloc"><h4>{esc(d)}</h4><ul class="courte">'
                    + "".join(ligne_courte(e, an, tz) for e in lst) + "</ul></div>")
    chips = "".join(f'<button type="button" class="chip" data-dom="{slug(d)}" aria-pressed="false">{esc(d)}</button>'
                    for d in cfg["domaines"])
    if any(s.get("agence") for s in cfg["sources"]):
        chips = '<button type="button" class="chip dep" data-dom="depeche" aria-pressed="false">DÉPÊCHES</button>' + chips
    cartes = "\n".join(carte(e, an, tz) for e in evts)
    sources_rows = lignes_sources(statut, tz)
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
<link rel="stylesheet" href="style.css?v={version_statique()}">
<title>{esc(g["titre"])} — {nloc:%d/%m %H:%M}</title>
</head>
<body data-page="veille" data-gen="{int(now.timestamp())}">
<div class="crt" aria-hidden="true"></div>
{barre_sites(cfg, "veille")}
<header class="hud">
  <div class="scope" aria-hidden="true"><i></i></div>
  <div class="ttl">
    <h1>{esc(g["titre"])}<span class="cur">_</span></h1>
    <p>{esc(g["sous_titre"])}</p>
  </div>
  <dl class="status">
    {etat_html(rap["tempo"])}
    {indics_html()}
    <div><dt>MAJ</dt><dd>{nloc:%d/%m %H:%M}</dd></div>
    <div><dt>PROCHAINE</dt><dd>{proch:%H:%M}</dd></div>
    <div><dt>SOURCES</dt><dd>{rap["sources_ok"]}/{rap["sources_total"]}</dd></div>
  </dl>
</header>

<nav class="tabs" aria-label="Sections">
  <a href="#rapport" data-tab="rapport">RAPPORT<span class="tl"> 24H</span></a>
  <a href="#fil" data-tab="fil">FIL <span class="cnt">{len(evts)}</span></a>
  <a href="#sources" data-tab="sources">SOURCES</a>
  <a href="selection.html" class="tabsel">★<span class="tl"> SÉLECTION</span> <span class="cnt" id="selcnt">0</span></a>
</nav>

<main>
<section id="rapport" class="panel">
  <h2>&gt; RAPPORT DES DERNIÈRES 24 HEURES</h2>
  <p class="sub">Du {fmt_local(rap["debut"], tz, "%d/%m %H:%M")} au {fmt_local(rap["fin"], tz, "%d/%m %H:%M")} (heure de Paris)
   · {rap["total"]} événements distincts · état global : <b class="etat-txt t{rap["tempo"]["cran"]}">{(str(rap["tempo"]["cran"]) + "/5 ") if rap["tempo"]["cran"] else ""}{rap["etat"]}</b></p>
  <div class="kpis">{niveaux_html}</div>
  <div class="une">
    <div class="box essentiel"><h3>L'ESSENTIEL — ÉVÉNEMENTS MAJEURS (N4–N3)</h3><ul class="courte">{majeurs}</ul></div>
    <div class="box telex"><h3>DÉPÊCHES D'AGENCE</h3><ul class="courte" tabindex="0" aria-label="Dernières dépêches">{telex_html(evts, an, tz, now)}</ul></div>
  </div>
  {carte_html(cfg, evts, an, tz, now)}
  <div class="grid2">
    <div class="box"><h3>ZONES LES PLUS CITÉES</h3>{barres_svg(rap["zones"])}</div>
    <div class="box"><h3>ACTIVITÉ PAR DOMAINE</h3>{barres_svg(list(rap["par_domaine"].items()), "dom")}</div>
  </div>
  <div class="box"><h3>AUTRES FAITS PAR DOMAINE</h3><div class="doms">{par_dom or '<p class="vide">Rien sur la période.</p>'}</div></div>
</section>

<section id="fil" class="panel">
  <h2>&gt; FIL DE VEILLE</h2>
  <form class="filters" role="search" id="filters">
    <input type="search" id="q" placeholder="rechercher…" title="Raccourci clavier : /" autocomplete="off" aria-label="Rechercher">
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
<script src="app.js?v={version_statique()}" defer></script>
</body>
</html>
"""


def render_selection(cfg, now, tz) -> str:
    """Page « Ma sélection » : coquille statique, remplie par app.js depuis le navigateur."""
    g = cfg["general"]
    robots = "" if g.get("indexation_moteurs") else '<meta name="robots" content="noindex, nofollow">'
    v = version_statique()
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
{barre_sites(cfg, "selection")}
<header class="hud">
  <div class="scope" aria-hidden="true"><i></i></div>
  <div class="ttl">
    <h1>MA SÉLECTION<span class="cur">_</span></h1>
    <p>Veille globale + intérêts français · enregistrés dans ce navigateur</p>
  </div>
</header>
<nav class="tabs" aria-label="Navigation">
  <a href="./#rapport">RAPPORT<span class="tl"> 24H</span></a>
  <a href="./#fil">FIL</a>
  <a href="zones.html">FRANCE</a>
  <a href="selection.html" class="tabsel on">★<span class="tl"> SÉLECTION</span> <span class="cnt" id="selcnt">0</span></a>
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
    <button type="button" id="partager">Envoyer le briefing</button>
    <button type="button" id="apercu">Aperçu du briefing</button>
    <button type="button" id="imprimer">Imprimer / PDF</button>
    <button type="button" id="vider">Tout vider</button>
    <span class="sub" id="selnb"></span>
  </div>
  <div id="sel"></div>
  <p class="vide" id="selempty" hidden>Ta sélection est vide. Touche ☆ sur un article, dans la veille globale ou les intérêts français, pour l'ajouter ici.</p>
</section>
</main>
<footer>LA SÉLECTION EST ENREGISTRÉE DANS CE NAVIGATEUR · OUVRE LE LIEN DU BRIEFING SUR UN AUTRE DE TES APPAREILS POUR L'Y RETROUVER</footer>
<script src="app.js?v={v}" defer></script>
</body>
</html>
"""


def render_briefing(cfg, now) -> str:
    """Page « Briefing » : lecture seule, contenu entièrement fourni par le lien (#z=…)."""
    v = version_statique()
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self' blob:; base-uri 'none'; form-action 'none'; object-src 'none'">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex, nofollow">
<meta name="theme-color" content="#000000">
<link rel="icon" href="icon-180.png">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="stylesheet" href="style.css?v={v}">
<title>Briefing de veille</title>
</head>
<body data-page="briefing">
<div class="crt" aria-hidden="true"></div>
<header class="hud">
  <div class="scope" aria-hidden="true"><i></i></div>
  <div class="ttl">
    <h1 id="brieftitre">BRIEFING<span class="cur">_</span></h1>
    <p id="briefmeta">Chargement…</p>
  </div>
</header>
<main>
<section class="panel on">
  <div class="kpis" id="briefkpis"></div>
  <div class="brieftools">
    <button type="button" id="briefcopier">Copier en texte</button>
    <button type="button" id="briefimprimer">Imprimer / PDF</button>
  </div>
  <div id="brief"></div>
  <p class="vide" id="briefvide" hidden>Ce briefing est vide.</p>
  <p class="briefpied">Sélection d'articles en sources ouvertes, classés automatiquement par règles (sans IA).
   Contenus © leurs éditeurs ; titres, courts extraits et liens vers les articles d'origine.</p>
</section>
</main>
<script src="app.js?v={v}" defer></script>
</body>
</html>
"""


def render_zones(cfg, an, zevts, now, tz, statut=()) -> str:
    """Page « Zones FR » : suivi des zones d'influence française."""
    g = cfg["general"]
    robots = "" if g.get("indexation_moteurs") else '<meta name="robots" content="noindex, nofollow">'
    v = version_statique()
    nloc = now.astimezone(tz)
    groupes = list(dict.fromkeys(z["groupe"] for z in cfg.get("influence", [])))
    d7, d3, d1 = now - timedelta(days=7), now - timedelta(hours=72), now - timedelta(hours=24)
    recents = [e for e in zevts if e.date and e.date >= d7]

    def du_groupe(e, gr):
        return any(an.groupe_de.get(z) == gr for z in e.influence)

    kpis = ""
    for gr in groupes:
        lst = [e for e in recents if du_groupe(e, gr)]
        fr = [e for e in lst if e.lien_fr]
        nmax = max((e.niveau for e in fr), default=0)
        kpis += (f'<div class="kpi g"><b>{len(fr)}</b><span>{esc(gr)}</span>'
                 f'<small>lien France · 7 j · {len(lst)} au total{f" · max N{nmax}" if nmax else ""}</small></div>')
    attention = sorted([e for e in zevts if e.date and e.date >= d3 and e.lien_fr and e.niveau >= 2],
                       key=lambda e: (-e.niveau, -e.score))[:10]
    attention_html = "".join(ligne_courte(e, an, tz) for e in attention) or \
        '<li class="vide">Aucun événement N2 ou plus avec un lien France sur 72 h.</li>'
    n24 = sum(1 for e in zevts if e.date and e.date >= d1 and e.lien_fr)
    alertes = sum(1 for e in zevts if e.date and e.date >= d1 and e.lien_fr and e.niveau >= 3)
    positions = {z["nom"]: tuple(z["position"]) for z in cfg.get("influence", []) if z.get("position")}
    carte_box = carte_html(cfg, [e for e in zevts if e.lien_fr], an, tz, now, positions=positions,
                       zones_de=lambda e: e.influence, titre="CARTE — ÉVÉNEMENTS AVEC LIEN FRANCE")
    chips = "".join(f'<button type="button" class="chip" data-dom="{slug(gr)}" aria-pressed="false">{esc(gr)}</button>'
                    for gr in groupes)
    cartes = "\n".join(carte(e, an, tz, mode="zones") for e in zevts)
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
<meta name="apple-mobile-web-app-title" content="Zones FR">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="icon" href="icon-180.png">
<link rel="stylesheet" href="style.css?v={v}">
<title>Zones d'influence française — {nloc:%d/%m %H:%M}</title>
</head>
<body data-page="zones">
<div class="crt" aria-hidden="true"></div>
<header class="hud">
  <div class="scope" aria-hidden="true"><i></i></div>
  <div class="ttl">
    <h1>ZONES D'INFLUENCE FRANÇAISE<span class="cur">_</span></h1>
    <p>Outre-mer · Djibouti &amp; océan Indien · Afrique francophone · Europe de l'Est · Méditerranée &amp; Levant</p>
  </div>
  <dl class="status">
    <div><dt>LIEN FR 24 H</dt><dd>{n24}</dd></div>
    <div class="etat {"alerte" if alertes >= 3 else ("vigilance" if alertes else "veille")}"><dt>N3+ 24 H</dt><dd>{alertes}</dd></div>
    <div><dt>MAJ</dt><dd>{nloc:%d/%m %H:%M}</dd></div>
  </dl>
</header>
<main>
<section id="fil" class="panel">
  <div class="kpis groupes">{kpis}</div>
  <div class="box"><h3>POINTS D'ATTENTION — LIEN FRANCE, N2 ET PLUS (72 H)</h3><ul class="courte">{attention_html}</ul></div>
  {carte_box}
  <h2>&gt; FIL ZONES D'INFLUENCE</h2>
  <form class="filters" role="search" id="filters">
    <input type="search" id="q" placeholder="rechercher…" title="Raccourci clavier : /" autocomplete="off" aria-label="Rechercher">
    <select id="lvl" aria-label="Niveau minimal">
      <option value="1">Tous niveaux</option><option value="2">≥ N2 MODÉRÉ</option>
      <option value="3">≥ N3 ÉLEVÉ</option><option value="4">N4 CRITIQUE</option>
    </select>
    <select id="per" aria-label="Période">
      <option value="24">24 h</option><option value="72">3 jours</option>
      <option value="168" selected>7 jours</option><option value="0">Tout</option>
    </select>
    <label class="chk fr"><input type="checkbox" id="direct" checked> lien France direct</label>
    <label class="chk"><input type="checkbox" id="unread"> non lus</label>
    <button type="button" id="allread">tout marquer lu</button>
  </form>
  <div class="chips">{chips}</div>
  <p class="sub" id="count"></p>
  <div id="list">
{cartes}
  </div>
  <p class="vide" id="none" hidden>Aucun événement ne correspond aux filtres.</p>
  <h3>SOURCES</h3>
  <div class="tblwrap"><table>
    <thead><tr><th></th><th>Source</th><th>Domaine</th><th class="num">Art.</th><th>Dernier</th><th>Erreur</th></tr></thead>
    <tbody>{lignes_sources(statut, tz)}</tbody>
  </table></div>
  <h3>MÉTHODE</h3>
  <p class="sub">Un article entre ici s'il cite un territoire de la section [[influence]] de config.toml.
  « Lien France » : mention de la France, de ses armées, forces prépositionnées, missions, entreprises ou diplomatie
  (section [influence_france]) — automatique pour l'outre-mer. « ✓ Corroboré localement » : le même fait est rapporté
  par une source locale et par au moins une autre source. Les sources locales n'alimentent que cette page.</p>
</section>
</main>
<footer>GÉNÉRÉ LE {nloc:%d/%m/%Y À %H:%M} · {len(zevts)} ÉVÉNEMENTS · CLASSEMENT PAR RÈGLES, SANS IA</footer>
<script src="app.js?v={v}" defer></script>
</body>
</html>
"""




def carte_evenements(cfg, zevts, an, tz, now) -> str:
    """Carte événement par événement (7 j) : un point par événement, zoom par théâtre, détail au toucher."""
    secteurs = [z for z in cfg.get("secteur", []) if z.get("position")]
    pos = {z["nom"]: _proj(z["position"][1], z["position"][0]) for z in secteurs}
    d7 = now - timedelta(days=7)
    evts = sorted([e for e in zevts if e.date and e.date >= d7 and any(z in pos for z in e.influence)],
                  key=lambda e: (-e.niveau, -(e.date.timestamp())))
    xs: dict[str, list[float]] = {}
    for z in secteurs:
        xs.setdefault(an.groupe_de[z["nom"]], []).append(pos[z["nom"]][0])
    a_cheval = {t for t, l in xs.items() if max(l) - min(l) > 0.6 * CARTE_W}
    par_s: dict[str, int] = {}
    points = []
    for e in evts:
        ts = int(e.date.timestamp())
        ty = " ".join(slug(t) for t in e.types)
        secs = [z for z in e.influence if z in pos]
        par_th: dict[str, str] = {}   # un point par théâtre cité ; seul le premier (data-p=1) s'affiche en vue MONDE
        for z in secs:
            par_th.setdefault(an.groupe_de[z], z)
        for j, (t, z) in enumerate(par_th.items()):
            k = par_s.get(z, 0)
            par_s[z] = k + 1
            x, y = pos[z]
            if k:   # spirale (angle d'or) : les événements d'un même secteur ne se recouvrent pas
                r = 2.6 * k ** 0.5
                x, y = x + r * math.cos(k * 2.39996), y + r * math.sin(k * 2.39996)
            # zone à cheval sur le 180e méridien (Polynésie) : position « à l'est » utilisée quand on zoome
            decal = f' data-x="{x + CARTE_W:.1f}"' if t in a_cheval and pos[z][0] < CARTE_W / 3 else ""
            points.append(
                f'<circle class="dot n{e.niveau}{" fr" if e.forces_fr else ""}{" off" if j else ""}" cx="{x:.1f}" cy="{y:.1f}" r="3.2" '
                f'data-i="{e.uid}" data-s="{slug(z)}" data-ss="{" ".join(slug(z2) for z2 in secs)}" data-sn="{esc(z)}" data-th="{slug(t)}" data-p="{0 if j else 1}" data-t="{ts}" data-ty="{ty}" {decal} tabindex="0" role="button"/>')
    labels = "".join(
        f'<text class="slbl" data-s="{slug(s)}" x="{pos[s][0] + 4:.1f}" y="{pos[s][1] - 4:.1f}"'
        + (f' data-x="{pos[s][0] + 4 + CARTE_W:.1f}"' if an.groupe_de[s] in a_cheval and pos[s][0] < CARTE_W / 3 else "")
        + f'>{esc(s)}</text>'
        for s in par_s)

    # cadrage de chaque théâtre (boîte englobante de ses secteurs, au format de la carte)
    ratio = CARTE_W / CARTE_H
    vues = [("MONDE", "", f"0 0 {CARTE_W} {CARTE_H}")]
    for t in cfg.get("theatre", []):
        pts = [pos[z["nom"]] for z in secteurs if (z.get("theatre") or z.get("groupe")) == t["nom"]]
        larg = CARTE_W
        if t["nom"] in a_cheval:
            pts, larg = [(x + CARTE_W if x < CARTE_W / 3 else x, y) for x, y in pts], 2 * CARTE_W
        if not pts:
            continue
        x0, x1 = min(p[0] for p in pts) - 25, max(p[0] for p in pts) + 25
        y0, y1 = min(p[1] for p in pts) - 20, max(p[1] for p in pts) + 20
        w, h = max(x1 - x0, 130), max(y1 - y0, 60)
        w, h = (h * ratio, h) if w / h < ratio else (w, w / ratio)
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        x = min(max(cx - w / 2, 0), larg - w) if w < CARTE_W else 0
        y = min(max(cy - h / 2, 0), CARTE_H - h) if h < CARTE_H else 0
        vues.append((t.get("court", t["nom"]), slug(t["nom"]), f"{x:.0f} {y:.0f} {w:.0f} {h:.0f}"))
    zooms = "".join(f'<button type="button" class="zoom" data-z="{z}" data-vb="{vb}" aria-pressed="{"true" if not i else "false"}">{esc(n)}</button>'
                    for i, (n, z, vb) in enumerate(vues))
    opts = "".join(f'<option value="{slug(t["nom"])}">{esc(t["nom"])}</option>' for t in cfg.get("type", []))
    pers = "".join(f'<button type="button" class="eper" data-h="{h}" aria-pressed="{"true" if h == 168 else "false"}">{t}</button>'
                   for h, t in ((24, "24 H"), (72, "3 J"), (168, "7 J")))
    return f"""<div class="box evmap">
  <div class="carte-head"><h3>CARTE DES ÉVÉNEMENTS</h3><div class="pers">{pers}</div></div>
  <div class="zooms">{zooms}</div>
  <svg class="carte" id="evsvg" viewBox="0 0 {CARTE_W} {CARTE_H}" role="img" aria-label="Carte des événements">
    <g id="fond-ev">{svg_fond_carte("clip-ev")}</g>
    <g class="slbls">{labels}</g>
    <g class="dots">{"".join(points)}</g>
  </svg>
  <div class="evtools">
    <select id="evtyp" aria-label="Type d'événement sur la carte"><option value="">Tous types</option>{opts}</select>
    <span class="legende"><span class="lg n4">●</span> N4 <span class="lg n3">●</span> N3 <span class="lg n2">●</span> N2
    <span class="lg n1">●</span> N1 · <span class="lg fr">◯</span> forces FR citées</span>
    <span class="sub" id="evcount"></span>
  </div>
  <p class="sub" id="evhint">Touche un point pour afficher l'événement et ceux du même secteur. Les boutons ne gardent que les articles d'une zone.</p>
  <button type="button" id="evfil" hidden>› voir les articles de cette zone</button>
  <ul class="courte evlist"></ul>
</div>"""

def render_theatres(cfg, an, zevts, now, tz, statut=()) -> str:
    """Tableau de bord défense / sécurité : théâtres d'intérêt des armées françaises."""
    g = cfg["general"]
    robots = "" if g.get("indexation_moteurs") else '<meta name="robots" content="noindex, nofollow">'
    v = version_statique()
    nloc = now.astimezone(tz)
    theatres = cfg.get("theatre", [])
    court = {t["nom"]: t.get("court", t["nom"]) for t in theatres}
    d7, d3, d1 = now - timedelta(days=7), now - timedelta(hours=72), now - timedelta(hours=24)
    r7 = [e for e in zevts if e.date and e.date >= d7]

    def th_de(e):
        return list(dict.fromkeys(an.groupe_de[z] for z in e.influence if z in an.groupe_de))

    def somme(lst, *cles):
        return sum(int(e.chiffres.get(k, 0)) for e in lst for k in cles)

    # ── tableau de situation
    lignes, par_th = "", {}
    for t in theatres:
        nom = t["nom"]
        lst = [e for e in r7 if nom in th_de(e)]
        par_th[nom] = lst
        n24 = sum(1 for e in lst if e.date >= d1)
        moy = (len(lst) - n24) / 6
        if n24 >= 2 and n24 > 1.5 * max(moy, 0.5):
            tend, tc = "▲", "up"
        elif moy >= 1 and n24 < 0.5 * moy:
            tend, tc = "▼", "down"
        else:
            tend, tc = "=", "eq"
        n3 = sum(1 for e in lst if e.niveau >= 3)
        cpt: dict[str, int] = {}
        for e in lst:
            for ty in e.types:
                cpt[ty] = cpt.get(ty, 0) + 1
        top = " · ".join(ty.split(" ")[0].title() for ty, _ in sorted(cpt.items(), key=lambda x: -x[1])[:2])
        tues, dm = somme(lst, "tués"), somme(lst, "drones", "missiles")
        lignes += (f'<tr><td><a href="#t-{slug(nom)}">{esc(court[nom])}</a></td>'
                   f'<td class="num">{n24}</td><td class="num">{len(lst)}</td>'
                   f'<td class="tend {tc}" title="24 h comparées à la moyenne quotidienne des 6 jours précédents ({moy:.1f})">{tend}</td>'
                   f'<td class="num{" hot" if n3 else ""}">{n3}</td>'
                   f'<td class="num">{tues or "–"}</td><td class="num">{dm or "–"}</td>'
                   f'<td class="typs">{esc(top) or "–"}</td></tr>')

    # ── points d'attention
    attention = sorted([e for e in zevts if e.date and e.date >= d3 and e.niveau >= 3],
                       key=lambda e: (-e.niveau, -e.score))
    # tous sont dans la page : le script affiche les 12 premiers de la zone choisie sur la carte
    attention_html = "".join(
        ligne_courte(e, an, tz).replace('<li ', f'<li data-d="{" ".join(slug(t) for t in th_de(e))}"{" hidden" if i >= 12 else ""} ', 1)
        for i, e in enumerate(attention)) or \
        '<li class="vide">Aucun événement N3 ou plus sur 72 h.</li>'

    # ── chiffres clés (7 j)
    tuiles = [("tués", somme(r7, "tués")), ("blessés", somme(r7, "blessés")),
              ("otages / enlevés", somme(r7, "otages")), ("drones", somme(r7, "drones")),
              ("missiles / roquettes", somme(r7, "missiles")), ("navires cités", somme(r7, "navires")),
              ("événements forces FR", sum(1 for e in r7 if e.forces_fr)),
              ("contrats / montants", sum(1 for e in r7 if e.chiffres.get("montant_M")))]
    tuiles_html = "".join(f'<div class="kpi"><b>{n}</b><span>{esc(lib)}</span></div>' for lib, n in tuiles)

    # ── types d'événements
    cpt_types: dict[str, int] = {}
    for e in r7:
        for ty in e.types:
            cpt_types[ty] = cpt_types.get(ty, 0) + 1
    types_noms = [t["nom"] for t in cfg.get("type", [])]
    barres = barres_svg(sorted(((t, cpt_types.get(t, 0)) for t in types_noms if cpt_types.get(t)),
                               key=lambda x: -x[1]))

    # ── carte
    carte_box = carte_evenements(cfg, zevts, an, tz, now)

    # ── fiches théâtres
    par_secteur = stats_zones(r7, d7, zones_de=lambda e: e.influence)
    fiches = ""
    for t in theatres:
        nom = t["nom"]
        lst = sorted(par_th[nom], key=lambda e: (-e.niveau, -e.score))
        secteurs = [z for z in cfg.get("secteur", []) if (z.get("theatre") or z.get("groupe")) == nom]
        def puce(z):
            n = len(par_secteur.get(z["nom"], []))
            return f'<span class="sect{" on" if n else ""}">{esc(z["nom"])} <b>{n}</b></span>'
        coeur = "".join(puce(z) for z in secteurs if z.get("role", "cœur") == "cœur")
        connexe = "".join(puce(z) for z in secteurs if z.get("role") == "connexe")
        top = "".join(ligne_courte(e, an, tz) for e in lst[:6]) or '<li class="vide">Rien sur 7 jours.</li>'
        n3 = sum(1 for e in lst if e.niveau >= 3)
        fiches += (f'<details class="theatre" id="t-{slug(nom)}"><summary><b>{esc(nom)}</b>'
                   f'<span class="cnt">{len(lst)} évt · 7 j{f" · {n3} N3+" if n3 else ""}</span></summary>'
                   + (f'<p class="disp"><b>DISPOSITIF FR</b> {esc(t["dispositif"])}</p>' if t.get("dispositif") else "")
                   + (f'<p class="sects"><b>CŒUR</b> {coeur}</p>' if coeur else "")
                   + (f'<p class="sects"><b>CONNEXES</b> {connexe}</p>' if connexe else "")
                   + f'<ul class="courte">{top}</ul>'
                   f'<button type="button" class="goto" data-dom="{slug(nom)}">› voir tout le fil de ce théâtre</button></details>')

    chips = "".join(f'<button type="button" class="chip" data-dom="{slug(t["nom"])}" aria-pressed="false">'
                    f'{esc(court[t["nom"]])}</button>' for t in theatres)
    opts_types = "".join(f'<option value="{slug(t)}">{esc(t)}</option>' for t in types_noms)
    cartes = "\n".join(carte(e, an, tz, mode="defense") for e in zevts)
    if barre_sites(cfg, "fr"):   # site complet : on peut aussi envoyer ces événements dans « ma sélection »
        cartes = cartes.replace('<div class="body">', '<div class="body"><button type="button" class="star" '
                                'aria-pressed="false" title="Ajouter à ma sélection">☆</button>')
    n24 = sum(1 for e in zevts if e.date and e.date >= d1)
    alertes = sum(1 for e in zevts if e.date and e.date >= d1 and e.niveau >= 3)
    nfr = sum(1 for e in r7 if e.forces_fr)
    tabs_fr = ("""<nav class="tabs" aria-label="Sections">
  <a href="#situation">SITUATION</a>
  <a href="#theatres">THÉÂTRES</a>
  <a href="#fil-h">FIL</a>
  <a href="selection.html" class="tabsel">★<span class="tl"> SÉLECTION</span> <span class="cnt" id="selcnt">0</span></a>
</nav>""" if barre_sites(cfg, "fr") else "")
    titre = g.get("titre_fr") or g.get("titre", "FOSINT — THÉÂTRES D'INTÉRÊT DES ARMÉES FRANÇAISES")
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
<meta name="apple-mobile-web-app-title" content="FOSINT">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="icon" href="icon-180.png">
<link rel="stylesheet" href="style.css?v={v}">
<title>{"Intérêts français" if barre_sites(cfg, "fr") else "FOSINT"} — {nloc:%d/%m %H:%M}</title>
</head>
<body data-page="zones" data-gen="{int(now.timestamp())}">
<div class="crt" aria-hidden="true"></div>
{barre_sites(cfg, "fr")}
<header class="hud">
  <div class="scope" aria-hidden="true"><i></i></div>
  <div class="ttl">
    <h1>{esc(titre)}<span class="cur">_</span></h1>
    <p>Défense · sécurité · géopolitique — zones de déploiement, d'influence et régions connexes</p>
  </div>
  <dl class="status">
    <div><dt>ÉVT 24 H</dt><dd>{n24}</dd></div>
    {etat_html(etat_tempo(zevts, now, cfg))}
    <div><dt>N3+ 24 H</dt><dd>{alertes}</dd></div>
    <div><dt>FORCES FR 7 J</dt><dd>{nfr}</dd></div>
    {indics_html()}
    <div><dt>MAJ</dt><dd>{nloc:%d/%m %H:%M}</dd></div>
  </dl>
</header>
{tabs_fr}
<main>
<section id="fil" class="panel">
  {carte_box}
  <div class="box" id="situation"><h3>SITUATION PAR THÉÂTRE</h3>
  <div class="tblwrap"><table class="situ">
    <thead><tr><th>Théâtre</th><th class="num">24 h</th><th class="num">7 j</th><th>Tend.</th><th class="num">N3+</th>
    <th class="num">Tués</th><th class="num">Drones / missiles</th><th>Dominante</th></tr></thead>
    <tbody>{lignes}</tbody>
  </table></div>
  <p class="sub">Tend. : nombre d'événements des 24 dernières heures comparé à la moyenne quotidienne des 6 jours précédents.</p></div>
  <div class="box"><h3>POINTS D'ATTENTION — N3 ET PLUS (72 H)</h3><ul class="courte" id="attn">{attention_html}</ul></div>
  <div class="box"><h3>CHIFFRES CLÉS (7 J)</h3><div class="kpis chiffres">{tuiles_html}</div>
  <p class="sub">Ordres de grandeur extraits automatiquement des titres et résumés (valeur maximale citée par événement) : pas un bilan officiel.</p></div>
  <div class="box"><h3>TYPES D'ÉVÉNEMENTS (7 J)</h3>{barres}</div>
  <h2 id="theatres">&gt; THÉÂTRES</h2>
  <div class="theatres">{fiches}</div>
  <h2 id="fil-h">&gt; FIL DÉFENSE &amp; SÉCURITÉ</h2>
  <form class="filters" role="search" id="filters">
    <input type="search" id="q" placeholder="rechercher…" title="Raccourci clavier : /" autocomplete="off" aria-label="Rechercher">
    <select id="lvl" aria-label="Niveau minimal">
      <option value="1">Tous niveaux</option><option value="2">≥ N2 MODÉRÉ</option>
      <option value="3">≥ N3 ÉLEVÉ</option><option value="4">N4 CRITIQUE</option>
    </select>
    <select id="per" aria-label="Période">
      <option value="24">24 h</option><option value="72">3 jours</option>
      <option value="168" selected>7 jours</option><option value="0">Tout</option>
    </select>
    <select id="typ" aria-label="Type d'événement"><option value="">Tous types</option>{opts_types}</select>
    <label class="chk fr"><input type="checkbox" id="direct"> forces FR citées</label>
    <label class="chk"><input type="checkbox" id="unread"> non lus</label>
    <button type="button" id="allread">tout marquer lu</button>
  </form>
  <div class="chips">{chips}</div>
  <p class="sub" id="count"></p>
  <div id="list">
{cartes}
  </div>
  <p class="vide" id="none" hidden>Aucun événement ne correspond aux filtres.</p>
  <h3>SOURCES</h3>
  <div class="tblwrap"><table>
    <thead><tr><th></th><th>Source</th><th>Domaine</th><th class="num">Art.</th><th>Dernier</th><th>Erreur</th></tr></thead>
    <tbody>{lignes_sources(statut, tz)}</tbody>
  </table></div>
  <h3>MÉTHODE</h3>
  <p class="sub">Un article entre ici s'il cite un secteur de config.toml ([[secteur]], rattaché à un [[theatre]],
  rôle « cœur » ou « connexe ») ET s'il relève de la défense ou de la sécurité : un type d'événement ([[type]]),
  une mention des forces françaises ([forces_francaises]) ou un domaine Défense / Sécurité / Renseignement / Cyber / BITD.
  Histoire et politique intérieure sont écartées ([perimetre] et [[exclusion]]).
  Pour l'outre-mer, seuls les types militaires et sécuritaires comptent : les faits divers sont écartés.
  Niveaux N1–N4 et regroupement des sources identiques à la veille ; « ✓ Corroboré localement » : même fait
  rapporté par une source locale et une autre source. Chiffres extraits par motifs (« 12 tués », « 450 drones »…).</p>
</section>
</main>
<footer>GÉNÉRÉ LE {nloc:%d/%m/%Y À %H:%M} · {len(zevts)} ÉVÉNEMENTS · CLASSEMENT PAR RÈGLES, SANS IA</footer>
<script src="app.js?v={v}" defer></script>
</body>
</html>
"""

def render_markdown(rap, an, tz) -> str:
    L = [f"# Rapport de veille — {fmt_local(rap['fin'], tz, '%d/%m/%Y %H:%M')} (Paris)", "",
         f"Période : {fmt_local(rap['debut'], tz)} → {fmt_local(rap['fin'], tz)} · "
         f"**{rap['total']} événements** · état global **{rap['tempo']['cran']}/5 {rap['etat']}** · "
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
                       "memoire_depuis": MEMOIRE.get("depuis") or now.isoformat(),
                       "evenements": [a2d(e) for e in evts],
                       "articles": [{"titre": a.titre, "lien": a.lien, "date": a.date.isoformat() if a.date else None,
                                     "extrait": a.extrait, "detail": a.detail, "source": a.source} for a in bruts]},
                      ensure_ascii=False, separators=(",", ":"))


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


@functools.lru_cache
def version_statique() -> str:
    """Empreinte du style et des scripts : le navigateur garde sa copie tant qu'ils ne changent pas."""
    h = hashlib.sha1((STYLE_CSS + APP_JS + VERROU_JS).encode())
    if ASSETS.is_dir():
        for f in sorted(ASSETS.iterdir()):
            if f.is_file():
                h.update(f.read_bytes())
    return h.hexdigest()[:10]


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
  --dim: #7dbd94;
  --faint: #6aa381;
  --txt: #d6efdf;      /* titres et textes à lire ; le vert vif est réservé aux signaux et aux éléments actifs */
  --fr: #7fb8ff;       /* forces françaises */
  --r: 4px;
  --n4: #ff3b3b;       /* critique */
  --n3: #ffb000;       /* élevé (ambre) */
  --n2: #39ff7a;       /* modéré */
  --n1: #4d9a6b;       /* info */
  --glow: 0 0 6px rgba(57, 255, 122, .55);
  --mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; background: #000; }
body {
  margin: 0; min-height: 100vh;
  background:
    linear-gradient(rgba(57,255,122,.022) 1px, transparent 1px) 0 0 / 100% 28px,
    linear-gradient(90deg, rgba(57,255,122,.022) 1px, transparent 1px) 0 0 / 28px 100%,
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
  background: repeating-linear-gradient(0deg, rgba(0,0,0,.22) 0 1px, transparent 1px 3px); opacity: .1; }

/* ——— en-tête ——— */
.hud { display: flex; gap: 16px; align-items: center; flex-wrap: wrap;
  padding: 14px max(20px, calc(50% - 660px)); border-bottom: 1px solid var(--line); background: rgba(0,0,0,.6); }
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
.status { display: flex; gap: 1px; margin: 0; flex-wrap: wrap; background: var(--line); border: 1px solid var(--line);
  border-radius: var(--r); overflow: hidden; }
.status div { flex: 1 0 auto; padding: 6px 12px; min-width: 78px; background: var(--panel); }
.status dt { color: var(--dim); font-size: 10px; letter-spacing: 1.5px; }
.status dd { margin: 0; font-size: 14px; font-weight: 700; color: var(--txt); font-variant-numeric: tabular-nums; }
.etat.veille dd { color: var(--g); }
.etat.vigilance { border-color: var(--n3); } .etat.vigilance dd { color: var(--n3); }
.etat.alerte { border-color: var(--n4); } .etat.alerte dd { color: var(--n4); }
.etat-txt.vigilance { color: var(--n3); } .etat-txt.alerte { color: var(--n4); }
.indic dt a { color: var(--dim); } .indic .ilib { display: block; font-size: 9px; color: var(--dim); letter-spacing: 1px; }
.indic.v1 dd, .indic.v2 dd { color: var(--n4); } .indic.v3 dd { color: var(--n3); }
/* état sur 5 crans (CALME → CRISE) */
.etat { position: relative; }
.etat .jauge { display: flex; gap: 2px; margin: 3px 0 1px; }
.etat .jauge i { flex: 1; height: 3px; background: var(--line); }
.etat.t1 dd, .etat-txt.t1 { color: var(--dim); }
.etat.t2 dd, .etat-txt.t2 { color: var(--g); }
.etat.t3 dd, .etat-txt.t3 { color: #c8f05a; } 
.etat.t4 dd, .etat-txt.t4 { color: var(--n3); } .status .etat.t4 { background: #1c1400; }
.etat.t5 dd, .etat-txt.t5 { color: var(--n4); } .status .etat.t5 { background: #240808; }
.etat.t1 .jauge i.on { background: var(--dim); } .etat.t2 .jauge i.on { background: var(--g); }
.etat.t3 .jauge i.on { background: #c8f05a; } .etat.t4 .jauge i.on { background: var(--n3); }
.etat.t5 .jauge i.on { background: var(--n4); }

/* ——— onglets ——— */
.tabs { display: flex; gap: 4px; border-bottom: 1px solid var(--line); position: sticky; top: 0; z-index: 10;
  padding: 0 max(8px, calc(50% - 672px)); background: rgba(0,6,3,.86); backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
  overflow-x: auto; scrollbar-width: none; }
.tabs a { padding: 13px 14px 11px; color: var(--dim); letter-spacing: 1.5px; font-size: 13px; white-space: nowrap;
  border-bottom: 2px solid transparent; transition: color .15s, border-color .15s; }
.tabs a:hover { color: var(--txt); }
.tabs a.on { color: var(--g); border-bottom-color: var(--g); text-shadow: var(--glow); }
.tabs a:hover { text-decoration: none; }
.cnt { opacity: .75; font-size: 11px; }

main { max-width: 1360px; margin: 0 auto; padding: 22px 20px 40px; }
.panel { scroll-margin-top: 400px; }   /* lien direct #fil : la page s'ouvre en haut */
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
.kpi { display: block; border: 1px solid var(--line); border-radius: var(--r); background: var(--panel); padding: 12px 14px; border-left-width: 3px; }
a.kpi { transition: background .15s, border-color .15s; } a.kpi:hover { background: #082014; text-decoration: none; text-shadow: none; }
.kpi b { font-variant-numeric: tabular-nums; }
.kpi b { display: block; font-size: 28px; line-height: 1.1; }
.kpi span { font-size: 10px; letter-spacing: 1.5px; color: var(--dim); }
.kpi.n4 { border-left-color: var(--n4); } .kpi.n4 b { color: var(--n4); }
.kpi.n3 { border-left-color: var(--n3); } .kpi.n3 b { color: var(--n3); }
.kpi.n2 { border-left-color: var(--n2); }
.kpi.n1 { border-left-color: var(--n1); } .kpi.n1 b { color: var(--dim); }
.grid2 { display: grid; grid-template-columns: 1.4fr 1fr; gap: 12px; margin-bottom: 12px; }
.box { border: 1px solid var(--line); border-radius: var(--r); background: rgba(4,17,10,.85); padding: 16px; margin-bottom: 12px; min-width: 0; }
.grid2 .box { margin-bottom: 0; }
.courte { list-style: none; margin: 0; padding: 0; }
.courte li { display: grid; grid-template-columns: 34px minmax(0, 1fr) auto; gap: 2px 8px; align-items: baseline;
  padding: 8px 0; border-bottom: 1px solid rgba(13,58,31,.6); font-size: 13px; }
.courte li[hidden] { display: none; }
.courte li.vide { display: block; }
.courte li .src { font-size: 11px; text-align: right; }
.courte a, .evt h3 a { color: var(--txt); } .courte a:hover, .evt h3 a:hover { color: var(--g); }
.courte a:visited { color: #9dbfaa; }
/* colonnes étroites : la source passe sous le titre */
.doms .courte li, .carte-cote .courte li, .theatre .courte li { grid-template-columns: 34px minmax(0, 1fr); }
.doms .courte li .src, .carte-cote .courte li .src, .theatre .courte li .src { grid-column: 2; text-align: left; }
.une { display: grid; grid-template-columns: minmax(0, 1.7fr) minmax(0, 1fr); gap: 12px; margin-bottom: 12px; }
.une .box { margin: 0; }
/* dépêches : la hauteur suit celle de l'essentiel, le reste défile */
.telex { display: flex; flex-direction: column; }
.telex .courte { flex: 1 1 0; min-height: 300px; overflow-y: auto; scrollbar-width: thin; scrollbar-color: var(--line2) transparent; }
.telex .courte li { grid-template-columns: 44px minmax(0, 1fr); }
.telex time { color: var(--g); font-size: 12px; font-variant-numeric: tabular-nums; }
.telex li.n4 time { color: var(--n4); } .telex li.n3 time { color: var(--n3); } .telex li.n1 time { color: var(--dim); }
.telex .courte li .src { display: block; text-align: left; letter-spacing: .5px; }
.courte li:last-child { border-bottom: 0; }
.pill { display: inline-block; font-size: 10px; padding: 0 5px; border: 1px solid currentColor; border-radius: 3px; font-weight: 700; text-align: center; }
li.n4 .pill { color: var(--n4); } li.n3 .pill { color: var(--n3); } li.n2 .pill { color: var(--n2); } li.n1 .pill { color: var(--n1); }
.plus { color: var(--n3); font-size: 11px; }
.src { color: var(--dim); font-size: 12px; }
.doms { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 330px), 1fr)); gap: 16px 24px; }
.bar-row { display: grid; grid-template-columns: minmax(90px, 40%) 1fr 34px; gap: 8px; align-items: center; font-size: 12px; margin: 4px 0; }
.bar-lbl { color: var(--txt); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bar { width: 100%; height: 8px; }
.bar-bg { fill: rgba(57,255,122,.07); }
.bar-fg { fill: var(--g2); }
.bar-row.dom .bar-fg { fill: var(--n3); }
.bar-val { text-align: right; color: var(--dim); }

/* ——— fil ——— */
.filters { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 8px; }
input, select, button { font: inherit; font-size: 13px; color: var(--g); background: var(--bg2);
  border: 1px solid var(--line2); padding: 8px 11px; border-radius: var(--r); transition: background .15s, border-color .15s, color .15s; }
input[type=search] { flex: 1 1 200px; -webkit-appearance: none; appearance: none; }
input::placeholder { color: var(--faint); }
button { cursor: pointer; } button:hover { border-color: var(--g); }
.chk { display: flex; gap: 6px; align-items: center; color: var(--dim); font-size: 13px; }
.chk input { accent-color: var(--g2); }
.chips { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 10px; }
.chip { font-size: 11px; letter-spacing: 1px; padding: 6px 11px; color: var(--dim); }
.chip.dep { color: var(--txt); border-color: var(--g2); }
.chip[aria-pressed=true] { background: var(--g); color: #000; border-color: var(--g); }

.evt { display: grid; grid-template-columns: 74px 1fr; border: 1px solid var(--line); border-left-width: 3px;
  border-radius: var(--r); background: rgba(3,12,6,.9); margin-bottom: 8px; transition: background .15s; }
.evt:hover { background: #06180e; }
.evt.n4 { border-left-color: var(--n4); } .evt.n3 { border-left-color: var(--n3); }
.evt.n2 { border-left-color: var(--n2); } .evt.n1 { border-left-color: var(--n1); }
.lvl { padding: 12px 6px; text-align: center; }
.lvl b { display: block; font-size: 18px; }
.lvl span { font-size: 9px; letter-spacing: 1px; color: var(--dim); }
.n4 .lvl b { color: var(--n4); text-shadow: 0 0 6px rgba(255,59,59,.6); }
.n3 .lvl b { color: var(--n3); } .n1 .lvl b { color: var(--n1); }
.body { padding: 11px 14px 12px 6px; min-width: 0; }
.meta { font-size: 11px; color: var(--dim); }
.score { display: inline-block; color: var(--faint); margin-left: 6px; }
.score summary { cursor: pointer; text-decoration: underline dotted; list-style: none; }
.score summary::-webkit-details-marker { display: none; }
.score[open] { display: block; margin: 2px 0 0; color: var(--dim); }
.essentiel { border-top: 2px solid var(--n3); } .telex { border-top: 2px solid var(--g2); }
.essentiel li { font-size: 14px; }
.perime { border: 1px solid var(--n3); border-radius: var(--r); color: var(--n3); padding: 8px 12px; margin: 0 0 12px; }
.evt h3 { font-size: 15px; letter-spacing: 0; color: var(--g); margin: 3px 0 4px; font-weight: 600; line-height: 1.35; }
.evt.n1 h3 { font-weight: 500; } .evt.n1 h3 a { color: #a9cfb8; }
.ext { margin: 0 0 6px; color: var(--dim); font-size: 12.5px; }
.tags { display: flex; gap: 4px; flex-wrap: wrap; }
.tag { font-size: 10px; letter-spacing: .8px; border: 1px solid var(--line2); border-radius: 3px; padding: 1px 6px; color: var(--dim); }
.tag.dep { color: #000; background: var(--g2); border-color: var(--g2); font-weight: 700; }
.tag.zone { border-style: dashed; }
.echos { margin-top: 6px; font-size: 12px; }
.echos summary { cursor: pointer; color: var(--n3); }
.echos ul { margin: 6px 0 0; padding-left: 18px; }
.evt.lu { opacity: .45; }
.evt.lu h3 a::before { content: "✓ "; color: var(--faint); }

/* les fiches hors écran ne sont mises en page qu'à l'approche du défilement */
#list .evt { content-visibility: auto; contain-intrinsic-size: auto 150px; }
@media print { #list .evt { content-visibility: visible; } }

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
  .status dd { font-size: 12px; }
  main { padding: 14px 12px 30px; }
  .kpis { gap: 5px; } .kpi { padding: 6px 7px; } .kpi b { font-size: 22px; } .kpi span { font-size: 9px; letter-spacing: 0; }
  .grid2, .une { grid-template-columns: minmax(0, 1fr); }
  .telex .courte { flex: none; max-height: 420px; }
  .courte li { grid-template-columns: 34px minmax(0, 1fr); } .courte li .src { grid-column: 2; text-align: left; }
  .chip, .zoom, .per, .eper, .zchip { min-height: 34px; }
  .evt { grid-template-columns: 52px 1fr; }
  .lvl span { display: none; }
  .evt h3 { font-size: 14px; }
  input, select { font-size: 16px; } /* évite le zoom auto de Safari iOS */
  .tabs { gap: 0; padding: 0 4px; } .tabs a { padding: 13px 9px 11px; letter-spacing: .5px; font-size: 12px; }
  .star { padding: 6px 8px; font-size: 22px; top: 2px; right: 2px; }
}
@media (prefers-reduced-motion: reduce) {
  .scope i, .cur { animation: none; }
  * { transition: none !important; }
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
.tabs a.tabsel { margin-left: auto; color: var(--n3); }
.tabs a.tabsel.on { border-bottom-color: var(--n3); text-shadow: none; }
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
  .courte a, .status dd, .bar-lbl, .kpi b,
  .evt h3, .evt h3 a, .lvl b, .meta, .src, .ext, .tag, h1, h2 { color: #000 !important; text-shadow: none !important; }
  .hud { border: 0; }
  .js .panel { display: block; }
}

/* ——— carte ——— */
.carte-box { margin-bottom: 12px; }
.carte-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }
.carte-head h3 { margin: 0; }
@media (min-width: 1100px) {   /* grand écran : la liste de la zone tient à côté de la carte */
  .carte-corps { display: grid; grid-template-columns: minmax(0, 1.75fr) minmax(0, 1fr); gap: 16px; }
  .carte-cote { display: flex; flex-direction: column; min-height: 0; }
  .carte-cote .zlists { flex: 1 1 0; min-height: 160px; overflow-y: auto; scrollbar-width: thin; scrollbar-color: var(--line2) transparent; }
}
.pers { display: flex; gap: 4px; }
.per { font-size: 11px; padding: 4px 9px; letter-spacing: 1px; color: var(--dim); }
.per[aria-pressed=true] { background: var(--g); color: #000; border-color: var(--g); }
.carte { display: block; width: 100%; height: auto; background: #000;
  border: 1px solid var(--line); border-radius: var(--r); }
.carte .grid { fill: none; stroke: var(--line); stroke-width: .6; vector-effect: non-scaling-stroke; }
.carte .grid.eq { stroke-dasharray: 4 4; stroke: var(--line2); }
.carte .ocean { fill: #020c06; }
.carte .cadre { fill: none; stroke: var(--line2); stroke-width: 1; vector-effect: non-scaling-stroke; }
.carte .ocean, .carte .cadre { pointer-events: none; }
.carte .land { fill: rgba(57,255,122,.07); stroke: var(--g2); stroke-width: .7; stroke-linejoin: round; }
.carte .sea { fill: #000; stroke: var(--g2); stroke-width: .5; }
.carte .borders { fill: none; stroke: var(--g2); stroke-opacity: .55; stroke-width: .5; stroke-dasharray: 1.5 1.2;
  stroke-linejoin: round; vector-effect: non-scaling-stroke; }
.carte .land, .carte .sea, .carte .grid, .carte .borders { pointer-events: none; }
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

/* ——— briefing ——— */
.ext.long { font-size: 13.5px; color: #b9e8c9; white-space: pre-line; }
.concord-t { margin: 6px 0 0; font-size: 12px; color: var(--dim); } .concord { margin: 2px 0 0; padding-left: 18px; font-size: 12px; }
.detzone { display: block; margin-top: 6px; font-size: 11px; color: var(--dim); } .detzone[hidden] { display: none; }
.detzone .note { display: block; width: 100%; margin-top: 3px; }
.verrou { max-width: 380px; margin: 0 auto; padding: 18vh 16px 0; } .verrou input[type=password], .verrou button { width: 100%; margin-bottom: 10px; }
.verrou .chk { margin-bottom: 12px; } .verrou .faux { color: var(--n4); }
.commentaire { margin: 6px 0 0; padding: 6px 8px; font-size: 12.5px; color: #ffd27a; border-left: 2px solid var(--n3);
  background: rgba(255,176,0,.06); white-space: pre-wrap; }
.brieftools { display: flex; gap: 8px; flex-wrap: wrap; margin: 4px 0 14px; }
.briefpied { font-size: 11px; color: var(--faint); margin-top: 18px; }
.briefpied a { color: var(--dim); }
@media print { .brieftools, .briefpied { display: none !important; } .commentaire { color: #000; background: #f4f4f4; } }

/* ——— Zones FR ——— */
.tabs a.tabz { color: var(--fr); }
.tabs a.tabz.on { background: var(--fr); color: #000; }
.tag.fr { border-color: var(--fr); color: var(--fr); font-weight: 700; }
.tag.corr { border-color: var(--g); color: var(--g); font-weight: 700; }
.tag.loc { border-style: dotted; }
.kpis.groupes { grid-template-columns: repeat(5, 1fr); }
.kpi small { display: block; font-size: 10px; color: var(--faint); margin-top: 2px; }
.kpi.g { border-left-color: var(--fr); } .kpi.g b { color: var(--fr); }
.chk.fr { color: var(--fr); }
@media (max-width: 360px) { .tabs .tl { display: none; } }
@media (max-width: 760px) {
  .kpis.groupes { grid-template-columns: repeat(2, 1fr); }
}
/* ——— tableau de bord théâtres (FOSINT) ——— */
.tag.num { border-color: var(--n3); color: var(--n3); font-weight: 700; }
.tag.typ { border-style: dashed; }
.numc { font-size: 10px; color: var(--n3); border: 1px solid var(--n3); padding: 0 4px; white-space: nowrap; }
.frc { font-size: 10px; color: var(--fr); border: 1px solid var(--fr); padding: 0 4px; white-space: nowrap; }
table.situ td a { color: var(--g); text-decoration: none; font-weight: 700; }
table.situ td.hot { color: var(--n3); font-weight: 700; }
table.situ td.typs { color: var(--dim); font-size: 11px; }
td.tend { text-align: center; font-weight: 700; }
td.tend.up { color: var(--n4); } td.tend.down { color: var(--g2); } td.tend.eq { color: var(--faint); }
.kpis.chiffres { grid-template-columns: repeat(4, 1fr); margin-bottom: 6px; }
.kpis.chiffres .kpi { border-left-color: var(--n3); }
.theatres { display: grid; gap: 6px; margin-bottom: 18px; }
details.theatre { border: 1px solid var(--line); border-radius: var(--r); background: var(--panel); padding: 8px 12px; }
details.theatre summary { cursor: pointer; display: flex; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
details.theatre summary b { color: var(--g); letter-spacing: 1px; }
details.theatre .cnt { color: var(--dim); font-size: 11px; }
details.theatre .disp { font-size: 12px; color: var(--dim); margin: 8px 0; }
details.theatre .disp b, details.theatre .sects > b { color: var(--fr); font-size: 10px; letter-spacing: 1.5px; margin-right: 6px; }
.sects { margin: 6px 0; line-height: 2; }
.sect { font-size: 11px; border: 1px solid var(--line); padding: 1px 6px; margin-right: 4px; color: var(--faint); white-space: nowrap; }
.sect.on { color: var(--g); border-color: var(--line2); }
.goto { margin-top: 6px; font-size: 11px; letter-spacing: 1px; }
@media (max-width: 760px) {
  .kpis.chiffres { grid-template-columns: repeat(2, 1fr); }
  table.situ th:nth-child(7), table.situ td:nth-child(7), table.situ th:nth-child(8), table.situ td:nth-child(8) { display: none; }
  table.situ { font-size: 12px; } table.situ th { letter-spacing: 0; }
  table.situ th, table.situ td { padding: 6px 4px; }
  table.situ td:first-child a { font-size: 11px; }
}
/* ——— carte des événements ——— */
.zooms { display: flex; gap: 4px; flex-wrap: wrap; margin-bottom: 6px; }
.zoom { font-size: 10px; padding: 3px 7px; letter-spacing: .5px; color: var(--dim); }
.zoom[aria-pressed=true], .eper[aria-pressed=true] { background: var(--g); color: #000; border-color: var(--g); }
.eper { font-size: 11px; padding: 4px 9px; letter-spacing: 1px; color: var(--dim); }
.carte .land, .carte .sea { vector-effect: non-scaling-stroke; }
.dot { cursor: pointer; outline: none; stroke: #000; stroke-width: .8; vector-effect: non-scaling-stroke; fill-opacity: .9; }
.dot.n4 { fill: var(--n4); } .dot.n3 { fill: var(--n3); } .dot.n2 { fill: var(--n2); } .dot.n1 { fill: var(--dim); }
.dot.fr { stroke: var(--fr); stroke-width: 2; }
.dot:hover, .dot:focus, .dot.actif { stroke: #fff; stroke-width: 2.5; fill-opacity: 1; }
.dot.off, .slbl.off { display: none; }
.slbl { display: none; fill: var(--g); font-family: var(--mono); paint-order: stroke; stroke: #000; stroke-width: 2px;
  vector-effect: non-scaling-stroke; pointer-events: none; }
.zoomed .slbl { display: inline; } .zoomed .slbl.off { display: none; }
#evtyp { max-width: 100%; }
#evsvg { max-height: 72vh; }
.evtools { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin: 8px 0 4px; }
.lg.fr { color: var(--fr); }
.evlist li.actif { background: rgba(57,255,122,.10); outline: 1px solid var(--line2); }
.evlist .sname { color: var(--fr); font-size: 11px; letter-spacing: .5px; }
.evlist .thn { font-size: 10px; color: var(--dim); letter-spacing: 1px; margin-right: 4px; }
.sects { overflow-wrap: anywhere; }
#situation, #theatres, #fil-h { scroll-margin-top: 56px; }
/* ——— bascule veille globale / intérêts français ——— */
select { max-width: 100%; min-width: 0; }
#evfil { margin: 0 0 8px; }
.sites { display: flex; border-bottom: 1px solid var(--line); background: #000; }
.sites a { flex: 1; text-align: center; padding: 9px 6px; font-size: 12px; letter-spacing: 2px; color: var(--dim);
  border-right: 1px solid var(--line); white-space: nowrap; }
.sites a:last-child { border-right: 0; }
.sites a.on { color: var(--g); background: var(--panel); box-shadow: inset 0 -2px 0 var(--g); }
.sites a:hover { text-decoration: none; color: var(--g); }
@media (max-width: 360px) { .sites a { letter-spacing: .5px; font-size: 11px; } }
@media (max-width: 760px) {
  .status { width: 100%; }
  .status div { flex: 1 1 30%; min-width: 0; padding: 6px 8px; }
  .status dt { letter-spacing: .5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .status dd { font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .indic .ilib { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
}
'''

APP_JS = r'''/* VEILLE STRATÉGIQUE — interactions (onglets, filtres, articles lus, sélection).
   Seule requête réseau : le fond de carte du site (fond-carte.json). Tout le reste demeure dans le navigateur. */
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

  /* ——— page périmée : la génération automatique a lieu toutes les 4 h ——— */
  (function () {
    var gen = +document.body.getAttribute("data-gen"), h = gen ? (Date.now() / 1000 - gen) / 3600 : 0;
    if (h < 6) return;
    var b = document.createElement("p"); b.className = "perime"; b.setAttribute("role", "status");
    b.textContent = "⚠ Données vieilles de " + Math.floor(h) + " h : la mise à jour automatique a du retard.";
    var m = document.querySelector("main"); m.insertBefore(b, m.firstChild);
  })();

  /* ——— encodage d'une sélection dans un lien (compressé si le navigateur le permet) ——— */
  function b64url(bytes) {
    var s = ""; for (var i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function unb64url(str) {
    var s = atob(str.replace(/-/g, "+").replace(/_/g, "/")), out = new Uint8Array(s.length);
    for (var i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
    return out;
  }
  function flux(bytes, Stream) {
    return new Response(new Blob([bytes]).stream().pipeThrough(new Stream("deflate-raw"))).arrayBuffer()
      .then(function (buf) { return new Uint8Array(buf); });
  }
  function encoder(obj) {
    var bytes = new TextEncoder().encode(JSON.stringify(obj));
    if (window.CompressionStream) {
      return flux(bytes, CompressionStream).then(function (z) { return "z=" + b64url(z); },
                                                function () { return "s=" + b64url(bytes); });
    }
    return Promise.resolve("s=" + b64url(bytes));
  }
  function decoderHash() {
    var h = location.hash;
    if (h.indexOf("#s=") === 0) {
      try { return Promise.resolve(JSON.parse(new TextDecoder().decode(unb64url(h.slice(3))))); }
      catch (e) { return Promise.reject(e); }
    }
    if (h.indexOf("#z=") === 0) {
      if (!window.DecompressionStream) return Promise.reject(new Error("navigateur trop ancien"));
      return flux(unb64url(h.slice(3)), DecompressionStream)
        .then(function (u) { return JSON.parse(new TextDecoder().decode(u)); });
    }
    return Promise.resolve(null);
  }
  function depuisPayload(data) {
    return (data.i || []).map(function (x) {
      return { id: x[0], titre: x[1], lien: x[2], source: x[3], niveau: x[4], t: x[5], note: x[6] || "",
               extrait: x[7] || "", detail: x[8] || "", domaines: x[9] || [], zones: [], echos: x[10] || [], ajoute: Date.now() };
    });
  }

  if (PAGE === "selection") { pageSelection(); return; }
  if (PAGE === "briefing") { pageBriefing(); return; }

  /* ══════════════════════ PAGE VEILLE ══════════════════════ */

  /* ——— fond de carte détaillé : chargé à part, puis gardé en cache par le navigateur ——— */
  (function () {
    var g = $(".fond[data-fond]"); if (!g || !window.fetch) return;
    fetch(g.getAttribute("data-fond")).then(function (r) { if (!r.ok) throw r.status; return r.json(); }).then(function (f) {
      $$(".fond").forEach(function (x) {          // y compris la copie faite pour la vue Pacifique
        x.textContent = "";
        [["land", f.terres], ["borders", f.frontieres]].forEach(function (c) {
          var p = document.createElementNS("http://www.w3.org/2000/svg", "path");
          p.setAttribute("class", c[0]); p.setAttribute("d", c[1]); x.appendChild(p);
        });
      });
    }).catch(function () { /* fond simplifié conservé */ });
  })();

  /* ——— onglets (page veille) ; la page Zones FR n'a qu'un panneau ——— */
  var tabs = $$(".tabs a[data-tab]");
  if (!tabs.length) $$(".panel").forEach(function (p) { p.classList.add("on"); });
  function show(id) {
    if (!tabs.length) return;
    if (!document.getElementById(id) || !document.getElementById(id).classList.contains("panel")) id = "rapport";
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

  /* ——— ligne courte d'un article, construite depuis sa fiche du fil (évite de répéter chaque article dans la page) ——— */
  var fiches = null;
  function fiche(id) {
    if (!fiches) { fiches = {}; $$(".evt").forEach(function (el) { fiches[el.getAttribute("data-id")] = el; }); }
    return fiches[id];
  }
  function ligne(id, secteur) {
    var el = fiche(id); if (!el) return null;
    var li = document.createElement("li"), n = el.getAttribute("data-n"), lien = el.querySelector("h3 a").cloneNode(true);
    function mot(cls, txt) { var x = document.createElement("span"); x.className = cls; x.textContent = txt; li.appendChild(x); li.appendChild(document.createTextNode(" ")); }
    li.className = "n" + n; li.setAttribute("data-i", id);
    mot("pill", "N" + n);
    var corps = document.createElement("span"); corps.className = "lt"; li.appendChild(corps);
    var li0 = li; li = corps;      // titre et badges dans la colonne centrale
    if (secteur) mot("sname", secteur);
    lien.addEventListener("click", function () { markRead(el); });
    li.appendChild(lien); li.appendChild(document.createTextNode(" "));
    var ec = el.querySelectorAll(".echos li").length;
    if (ec) mot("plus", "+" + ec);
    (el.getAttribute("data-c") || "").split("|").forEach(function (c) { if (c) mot("numc", c); });
    if (el.getAttribute("data-ffr")) mot("frc", "FORCES FR");
    li = li0;
    mot("src", el.querySelector(".meta .src").textContent + " · " + el.querySelector("time").textContent);
    return li;
  }

  /* ——— carte : période et zone sélectionnées ——— */
  (function carte() {
    var box = $(".carte-box"); if (!box) return;
    var CLE_CARTE = PAGE === "zones" ? "zones.carte" : "veille.carte";
    var etat = load(CLE_CARTE, { p: PAGE === "zones" ? "168" : "24", z: "" });
    function majCarte() {
      $$(".carte .couche").forEach(function (g) { g.classList.toggle("on", g.getAttribute("data-p") === etat.p); });
      $$(".zchips").forEach(function (c) { c.classList.toggle("on", c.getAttribute("data-p") === etat.p); });
      $$(".per").forEach(function (b) { b.setAttribute("aria-pressed", b.getAttribute("data-p") === etat.p ? "true" : "false"); });
      var dispo = $$('.zlist[data-p="' + etat.p + '"]');
      if (!dispo.some(function (l) { return l.getAttribute("data-z") === etat.z; }))
        etat.z = dispo.length ? dispo[0].getAttribute("data-z") : "";   // par défaut : la zone la plus citée
      $$(".zlist").forEach(function (l) { l.hidden = !(l.getAttribute("data-p") === etat.p && l.getAttribute("data-z") === etat.z);
        if (l.hidden || l._fait) return;
        l._fait = true;
        var ul = l.querySelector("ul"), fin = ul.firstChild;
        l.getAttribute("data-ids").split(" ").forEach(function (id) { var x = ligne(id); if (x) ul.insertBefore(x, fin); });
      });
      $$(".blip").forEach(function (b) { b.classList.toggle("sel", b.getAttribute("data-z") === etat.z); });
      $$(".zchip").forEach(function (c) { c.setAttribute("aria-pressed", c.getAttribute("data-z") === etat.z ? "true" : "false"); });
      save(CLE_CARTE, etat);
    }
    function choisir(z) { etat.z = z; majCarte(); }
    $$(".per").forEach(function (b) { b.addEventListener("click", function () { etat.p = b.getAttribute("data-p"); majCarte(); }); });
    $$(".blip, .zchip").forEach(function (b) {
      b.addEventListener("click", function () { choisir(b.getAttribute("data-z")); });
      b.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choisir(b.getAttribute("data-z")); } });
    });
    majCarte();
  })();

  /* ——— carte des événements (FOSINT) : période, type, zoom par théâtre, détail ——— */
  var majZone = null;   // renseigné par la carte : applique la zone choisie (les puces du fil font foi)
  (function carteEvts() {
    var box = $(".evmap"); if (!box) return;
    var svg = $("#evsvg"), dots = $$(".evmap .dot"), liste = $(".evmap .evlist"), lbls = $$(".evmap .slbl");
    var etat = load("fosint.carte", { h: 168, ty: "" });
    delete etat.vb;
    var zone = "", attn = $$("#attn li[data-d]");
    var sel = { s: "", i: "" };
    var W = +svg.getAttribute("viewBox").split(" ")[2];
    var evtyp = $("#evtyp");
    if (etat.ty) evtyp.value = etat.ty;
    function okEvt(el, since) {
      if (+el.getAttribute("data-t") < since) return false;
      if (evtyp.value && (" " + el.getAttribute("data-ty") + " ").indexOf(" " + evtyp.value + " ") === -1) return false;
      return true;
    }
    function a(el, attr, v) { return (" " + el.getAttribute(attr) + " ").indexOf(" " + v + " ") !== -1; }
    var est = null;
    function place(el, attr) {        // zone à cheval sur le 180e méridien : la Polynésie passe à droite du Pacifique
      var x = el.getAttribute("data-x"); if (!x) return;
      el.setAttribute(attr, zone && el.getAttribute("data-th") !== null || zone && attr === "x" ? x : (+x - W).toFixed(1));
    }
    function maj() {
      var since = Date.now() / 1000 - etat.h * 3600;
      var bz = $$(".zoom").filter(function (b) { return b.getAttribute("data-z") === zone; })[0];
      var vb = bz ? bz.getAttribute("data-vb") : svg.getAttribute("data-vb0");
      svg.setAttribute("viewBox", vb);
      var v = vb.split(" ").map(Number), deborde = v[0] + v[2] > W + 1;    // vue qui dépasse le bord est : on y répète la carte
      if (deborde && !est) {
        est = $("#fond-ev").cloneNode(true); est.removeAttribute("id"); est.setAttribute("transform", "translate(" + W + " 0)");
        $("#fond-ev").after(est);
      }
      if (est) est.style.display = deborde ? "" : "none";
      var k = (+vb.split(" ")[2]) / W;                    // facteur de zoom
      var visibles = {}, n = 0;
      var u = (+vb.split(" ")[2]) / (svg.clientWidth || 600);               // unités de carte par pixel d'écran
      var rayon = ((k < 0.6 ? 5 : 3.2) * u).toFixed(2), police = (10 * u).toFixed(2);   // taille constante à l'écran
      dots.forEach(function (d) {
        var ok = okEvt(d, since) && (zone ? d.getAttribute("data-th") === zone : d.getAttribute("data-p") === "1");
        d.classList.toggle("off", !ok);
        place(d, "cx");
        d.setAttribute("r", rayon);
        d.classList.toggle("actif", ok && d.getAttribute("data-i") === sel.i);
        if (ok) { n++; visibles[d.getAttribute("data-s")] = 1; }
      });
      svg.classList.toggle("zoomed", k < 0.6);
      lbls.forEach(function (t) {
        t.classList.toggle("off", !visibles[t.getAttribute("data-s")]);
        place(t, "x");
        t.setAttribute("font-size", police);
        var fin = +t.getAttribute("x") + t.textContent.length * 6.2 * u > v[0] + v[2];   // nom coupé à droite : écrit à gauche du point
        t.setAttribute("text-anchor", fin ? "end" : "start");
      });
      liste.textContent = "";
      var vus = {}, m = 0, max = sel.s ? 60 : zone ? 20 : 10;
      for (var i = 0; i < dots.length && m < max; i++) {      // points déjà triés du plus grave au moins grave
        var d = dots[i], id = d.getAttribute("data-i");
        if (vus[id] || d.classList.contains("off") && !(sel.s && okEvt(d, since) && (!zone || d.getAttribute("data-th") === zone))) continue;
        if (sel.s && !a(d, "data-ss", sel.s)) continue;
        vus[id] = 1;
        var li = ligne(id, d.getAttribute("data-sn"));
        if (li) { li.classList.toggle("actif", id === sel.i); liste.appendChild(li); m++; }
      }
      $("#evcount").textContent = n + " événement" + (n > 1 ? "s" : "") + " sur la carte";
      $("#evhint").textContent = sel.s ? "Secteur sélectionné — touche ailleurs sur la carte pour revenir aux plus graves."
                                       : (zone ? "Articles de la zone " + (bz ? bz.textContent : "") + " (20 au plus, les plus graves d'abord). MONDE pour tout revoir."
                                               : "Les 10 plus graves de la période. Touche un point pour voir son secteur.");
      var na = 0;
      attn.forEach(function (li) { var ok = na < 12 && (!zone || a(li, "data-d", zone)); li.hidden = !ok; if (ok) na++; });
      $("#evfil").hidden = !zone;
      $$(".eper").forEach(function (b) { b.setAttribute("aria-pressed", +b.getAttribute("data-h") === etat.h ? "true" : "false"); });
      $$(".zoom").forEach(function (b) { b.setAttribute("aria-pressed", b.getAttribute("data-z") === zone ? "true" : "false"); });
      etat.ty = evtyp.value;
      save("fosint.carte", etat);
    }
    svg.setAttribute("data-vb0", svg.getAttribute("viewBox"));
    function choisir(d) {
      sel.s = d.getAttribute("data-s"); sel.i = d.getAttribute("data-i"); maj();
      var li = $('.evmap .evlist li[data-i="' + sel.i + '"]');
      if (li && li.scrollIntoView && window.innerWidth < 760) li.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
    /* un seul écouteur pour tous les points ; infobulle créée au survol */
    function point(e) { return e.target.closest ? e.target.closest(".dot") : null; }
    function info(e) {
      var d = point(e), c = d && !d.firstChild && fiche(d.getAttribute("data-i")); if (!c) return;
      var t = document.createElementNS("http://www.w3.org/2000/svg", "title");
      t.textContent = "N" + c.getAttribute("data-n") + " · " + d.getAttribute("data-sn") + " — " + c.querySelector("h3 a").textContent;
      d.appendChild(t);
    }
    svg.addEventListener("pointerover", info); svg.addEventListener("focusin", info);
    svg.addEventListener("keydown", function (e) { var d = point(e); if (d && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); choisir(d); } });
    svg.addEventListener("click", function (e) { var d = point(e); if (d) { choisir(d); return; } sel.s = ""; sel.i = ""; maj(); });
    $$(".eper").forEach(function (b) { b.addEventListener("click", function () { etat.h = +b.getAttribute("data-h"); maj(); }); });
    $$(".zoom").forEach(function (b) { b.addEventListener("click", function () { choisirZone(b.getAttribute("data-z")); }); });
    $("#evfil").addEventListener("click", function () { $("#fil-h").scrollIntoView({ behavior: "smooth", block: "start" }); });
    majZone = function (z) { if (z !== zone) { zone = z; sel.s = ""; sel.i = ""; maj(); } };
    evtyp.addEventListener("change", maj);
    maj();
    var larg = window.innerWidth;      // sur téléphone, la barre d'adresse déclenche « resize » pendant le défilement
    window.addEventListener("resize", function () { if (window.innerWidth !== larg) { larg = window.innerWidth; maj(); } });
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
      detail: (el.querySelector(".det") || {}).textContent || "",
      echos: Array.prototype.slice.call(el.querySelectorAll(".echos li"), 0, 3).map(function (li) {
        var x = li.querySelector("a");
        return [x.textContent.trim(), li.querySelector(".src").textContent.replace(/^· /, ""), x.href]; }),
      note: "",
      ajoute: Date.now()
    };
  }
  /* un même fait peut être regroupé sous une autre source d'un onglet à l'autre :
     on compare aussi les liens des sources concordantes */
  function memeArticle(s, c) {
    if (s.id === c.getAttribute("data-id")) return true;
    if (!c._liens) c._liens = Array.prototype.map.call(c.querySelectorAll("h3 a, .echos li a"), function (x) { return x.href; });
    return c._liens.indexOf(s.lien) !== -1 || (s.echos || []).some(function (x) { return x[2] === c._liens[0]; });
  }
  function refreshStars() {
    var sel = getSel();
    $$(".star").forEach(function (b) {
      var c = b.closest(".evt"), on = sel.some(function (s) { return memeArticle(s, c); });
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.textContent = on ? "★" : "☆";
      b.title = on ? "Retirer de ma sélection" : "Ajouter à ma sélection";
    });
  }
  $$(".star").forEach(function (b) {
    b.addEventListener("click", function () {
      var el = b.closest(".evt"), sel = getSel(), n = sel.length;
      sel = sel.filter(function (s) { return !memeArticle(s, el); });
      if (sel.length < n) toast("Retiré de ma sélection");
      else { sel.push(cardData(el)); toast("Ajouté à ma sélection (" + sel.length + ")"); }
      setSel(sel); refreshStars();
    });
  });
  /* articles choisis avant l'ajout du détail : complétés s'ils sont encore dans le fil */
  (function () {
    var sel = getSel(), change = false;
    sel.forEach(function (s) {
      if (s.detail !== undefined) return;
      var c = items.find(function (x) { return x.getAttribute("data-id") === s.id; });
      if (c) { var d = cardData(c); s.detail = d.detail; s.echos = d.echos; change = true; }
    });
    if (change) setSel(sel);
  })();
  refreshStars();
  window.addEventListener("storage", function (e) { if (e.key === SEL_KEY) { refreshStars(); updateCount(); } });
  /* retour arrière (page gardée en mémoire par Safari) : étoiles et compteur remis à jour */
  window.addEventListener("pageshow", function () { refreshStars(); updateCount(); });

  /* ——— filtres ——— */
  var CLE_FILTRES = PAGE === "zones" ? "zones.filtres" : "veille.filtres";
  var prefs = load(CLE_FILTRES, {});
  var q = $("#q"), lvl = $("#lvl"), per = $("#per"), unread = $("#unread"), direct = $("#direct");
  var typ = $("#typ");
  if (direct && prefs.direct === false) direct.checked = false;
  if (direct && prefs.direct === true) direct.checked = true;
  if (typ && prefs.typ) typ.value = prefs.typ;
  var chips = $$(".chip");
  if (prefs.lvl) lvl.value = prefs.lvl;
  if (prefs.per) per.value = prefs.per;
  if (prefs.unread) unread.checked = true;
  (prefs.doms || []).forEach(function (d) {
    chips.forEach(function (c) { if (c.getAttribute("data-dom") === d) c.setAttribute("aria-pressed", "true"); });
  });

  function fold(s) { return s.toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, ""); }

  function choisirZone(z) {   // bouton de la carte : seule cette zone reste cochée dans le fil (aucune = MONDE)
    chips.forEach(function (c) { c.setAttribute("aria-pressed", z && c.getAttribute("data-dom") === z ? "true" : "false"); });
    apply();
  }
  function apply() {
    var text = fold(q.value.trim());
    var min = +lvl.value, h = +per.value, onlyUnread = unread.checked;
    var since = h ? Date.now() / 1000 - h * 3600 : 0;
    var doms = chips.filter(function (c) { return c.getAttribute("aria-pressed") === "true"; })
                    .map(function (c) { return c.getAttribute("data-dom"); });
    if (majZone) majZone(doms.length === 1 ? doms[0] : "");
    var n = 0;
    items.forEach(function (el) {
      var ok = +el.getAttribute("data-n") >= min;
      var t = +el.getAttribute("data-t");
      if (ok && since && t && t < since) ok = false;
      if (ok && onlyUnread && el.classList.contains("lu")) ok = false;
      if (ok && direct && direct.checked && el.getAttribute("data-fr") !== "1") ok = false;
      if (ok && typ && typ.value) ok = (" " + (el.getAttribute("data-ty") || "") + " ").indexOf(" " + typ.value + " ") !== -1;
      if (ok && doms.length) {
        var d = " " + el.getAttribute("data-d") + " ";
        ok = doms.some(function (x) { return d.indexOf(" " + x + " ") !== -1; });
      }
      if (ok && text) ok = (el._txt || (el._txt = fold(el.textContent))).indexOf(text) !== -1;
      if (el.hidden === ok) el.hidden = !ok;
      if (ok) n++;
    });
    $("#count").textContent = n + " événement" + (n > 1 ? "s" : "") + " affiché" + (n > 1 ? "s" : "");
    $("#none").hidden = n !== 0;
    save(CLE_FILTRES, { lvl: lvl.value, per: per.value, unread: unread.checked, doms: doms,
                        direct: direct ? direct.checked : undefined, typ: typ ? typ.value : undefined });
  }

  chips.forEach(function (c) {
    c.addEventListener("click", function () {
      c.setAttribute("aria-pressed", c.getAttribute("aria-pressed") === "true" ? "false" : "true");
      apply();
    });
  });
  $$(".goto").forEach(function (b) {
    b.addEventListener("click", function () {
      var d = b.getAttribute("data-dom");
      chips.forEach(function (c) { c.setAttribute("aria-pressed", c.getAttribute("data-dom") === d ? "true" : "false"); });
      apply();
      var h = $("#fil-h"); if (h) h.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });
  var attente;
  q.addEventListener("input", function () { clearTimeout(attente); attente = setTimeout(apply, 150); });   // après la frappe
  [lvl, per, unread, direct, typ].forEach(function (el) {
    if (el) el.addEventListener("change", apply);
  });
  /* compteurs de niveau du rapport → fil filtré ; touche « / » → recherche */
  $$(".kpi[data-lvl]").forEach(function (k) {
    k.addEventListener("click", function (e) {
      e.preventDefault(); lvl.value = k.getAttribute("data-lvl"); per.value = "24"; apply();
      history.replaceState(null, "", "#fil"); show("fil"); window.scrollTo(0, 0);
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
    e.preventDefault(); if (tabs.length) { history.replaceState(null, "", "#fil"); show("fil"); } q.focus();
  });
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

    /* sélection reçue par un lien de partage (#s=… ou #z=…) */
    var recue = null;
    decoderHash().then(function (data) {
      if (!data) return;
      recue = depuisPayload(data);
      if (data.titre) $("#recuetitre").textContent = "« " + data.titre + " » — ";
      $("#recuen").textContent = recue.length;
      $("#recue").hidden = false;
      render();
    }, function () { toast("Lien de partage illisible"); });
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
            zone.hidden = !note.value.trim();
          });
          /* détail : envoyé seulement si l'article est commenté ; modifiable avant l'envoi */
          var zone = el("label", "detzone", "Détail envoyé aux lecteurs (modifiable)");
          var det = el("textarea", "note"); det.rows = 5; det.value = s.detail || s.extrait || "";
          det.placeholder = "La source ne fournit pas de texte : tu peux écrire un résumé ici.";
          det.addEventListener("input", function () {
            var cur = getSel(), it = cur.find(function (x) { return x.id === s.id; });
            if (it) { it.detail = det.value; it.detailModifie = true; save(SEL_KEY, cur); }
          });
          zone.appendChild(det); zone.hidden = !(s.note || "").trim();
          var rm = el("button", "rm", "Retirer"); rm.type = "button";
          rm.addEventListener("click", function () {
            setSel(getSel().filter(function (x) { return x.id !== s.id; })); render();
          });
          var actions = el("div", "selactions"); actions.appendChild(note); actions.appendChild(rm);
          body.appendChild(actions); body.appendChild(zone);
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
        if ((s.note || "").trim() && (s.detail || s.extrait)) out.push(s.detail || s.extrait);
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
    function lienBriefing() {
      var sel = sorted(getSel());
      if (!sel.length) { toast("Sélection vide"); return Promise.reject(); }
      var payload = { titre: titreIn.value || "", cree: Date.now(), i: sel.map(function (s) {
        var base = [s.id, s.titre, s.lien, s.source, s.niveau, s.t, s.note || "", (s.extrait || "").slice(0, 200)];
        if (!(s.note || "").trim()) return base;
        var det = s.detailModifie ? s.detail : (s.detail || s.extrait || "");
        if (s.detailModifie && !det) base[7] = "";
        return base.concat([det.slice(0, 1500), (s.domaines || []).concat(s.zones || []).slice(0, 6), s.echos || []]); }) };
      return encoder(payload).then(function (code) {
        return location.origin + location.pathname.replace(/[^\/]*$/, "") + "briefing.html#" + code;
      });
    }
    $("#partager").addEventListener("click", function () {
      lienBriefing().then(function (url) {
        if (url.length > 8000) toast("Lien très long : certaines messageries peuvent le couper. Retire quelques articles.");
        if (navigator.share) {
          navigator.share({ title: titreIn.value || "Briefing de veille", url: url }).catch(function () {});
        } else copy(url, "Lien du briefing copié : colle-le dans un message ou un e-mail");
      }, function () {});
    });
    $("#apercu").addEventListener("click", function () {
      var w = window.open("about:blank", "_blank");
      lienBriefing().then(function (url) { if (w) w.location = url; else location.href = url; },
                          function () { if (w) w.close(); });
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
    window.addEventListener("pageshow", function (e) { if (e.persisted) { render(); updateCount(); } });
    render();
  }

  /* ══════════════════════ PAGE BRIEFING (lecture seule, ouverte par un lien) ══════════════════════ */
  function pageBriefing() {
    var list = $("#brief"), vide = $("#briefvide");
    function el(tag, cls, text) {
      var e = document.createElement(tag);
      if (cls) e.className = cls;
      if (text != null) e.textContent = text;
      return e;
    }
    decoderHash().then(function (data) {
      if (!data || !(data.i || []).length) { vide.hidden = false; return; }
      var items = depuisPayload(data);
      var titre = data.titre || "Briefing de veille";
      document.title = titre;
      $("#brieftitre").textContent = titre.toUpperCase();
      var d = new Date(data.cree || Date.now()), p = function (n) { return (n < 10 ? "0" : "") + n; };
      $("#briefmeta").textContent = items.length + " article" + (items.length > 1 ? "s" : "") + " sélectionné"
        + (items.length > 1 ? "s" : "") + " · préparé le " + p(d.getDate()) + "/" + p(d.getMonth() + 1) + "/"
        + d.getFullYear() + " à " + p(d.getHours()) + ":" + p(d.getMinutes());
      var compte = { 4: 0, 3: 0, 2: 0, 1: 0 };
      items.forEach(function (s) { compte[s.niveau] = (compte[s.niveau] || 0) + 1; });
      [4, 3, 2, 1].forEach(function (n) {
        var k = el("div", "kpi n" + n); k.appendChild(el("b", null, String(compte[n] || 0)));
        k.appendChild(el("span", null, "N" + n + " " + NIV[n])); $("#briefkpis").appendChild(k);
      });
      items.forEach(function (s, i) {
        var art = el("article", "evt n" + s.niveau);
        var lv = el("div", "lvl"); lv.appendChild(el("b", null, "N" + s.niveau)); lv.appendChild(el("span", null, NIV[s.niveau] || ""));
        var body = el("div", "body");
        var meta = el("div", "meta", (i + 1) + " · " + fmtDate(s.t) + " · "); meta.appendChild(el("span", "src", s.source));
        var h = el("h3"), a = el("a", null, s.titre);
        if (/^https?:\/\//i.test(s.lien)) { a.href = s.lien; a.target = "_blank"; a.rel = "noopener noreferrer"; }
        h.appendChild(a); body.appendChild(meta); body.appendChild(h);
        if (s.detail || s.extrait) body.appendChild(el("p", s.detail ? "ext long" : "ext", s.detail || s.extrait));
        if (s.domaines.length) {
          var tg = el("div", "tags");
          s.domaines.forEach(function (d) { tg.appendChild(el("span", "tag", d)); });
          body.appendChild(tg);
        }
        if (s.echos.length) {
          var ul = el("ul", "concord");
          s.echos.forEach(function (x) {
            if (!/^https?:\/\//i.test(x[2])) return;
            var li = el("li"), l = el("a", null, x[0]); l.href = x[2]; l.target = "_blank"; l.rel = "noopener noreferrer";
            li.appendChild(l); li.appendChild(el("span", "src", " · " + x[1])); ul.appendChild(li);
          });
          body.appendChild(el("p", "concord-t", "Aussi rapporté par :")); body.appendChild(ul);
        }
        if (s.note) { var n = el("p", "commentaire"); n.appendChild(el("b", null, "Commentaire : ")); n.appendChild(document.createTextNode(s.note)); body.appendChild(n); }
        art.appendChild(lv); art.appendChild(body); list.appendChild(art);
      });
      $("#briefcopier").addEventListener("click", function () {
        var out = [titre, $("#briefmeta").textContent, ""];
        items.forEach(function (s) {
          out.push("[N" + s.niveau + " " + (NIV[s.niveau] || "") + "] " + s.titre);
          out.push(s.source + " · " + fmtDate(s.t)); out.push(s.lien);
          if (s.detail) out.push(s.detail);
          if (s.note) out.push("Commentaire : " + s.note);
          out.push("");
        });
        var txt = out.join("\n");
        if (navigator.clipboard && navigator.clipboard.writeText)
          navigator.clipboard.writeText(txt).then(function () { toast("Texte copié"); }, function () { toast("Copie impossible"); });
      });
      $("#briefimprimer").addEventListener("click", function () { window.print(); });
      /* visible seulement sur un appareil où le board est déverrouillé (le tien) */
      var cle = null; try { cle = localStorage.getItem("veille.cle") || sessionStorage.getItem("veille.cle"); } catch (e) { /* ignoré */ }
      if (cle) {
        var imp = el("a", null, "Ajouter à ma sélection"); imp.href = "selection.html" + location.hash;
        $(".briefpied").appendChild(document.createTextNode(" · ")); $(".briefpied").appendChild(imp);
      }
    }, function () { vide.hidden = false; vide.textContent = "Ce lien de briefing est illisible ou incomplet (il a peut-être été coupé lors de l'envoi)."; });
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
_PHI1 = math.acos(2 / math.pi)


def _wt(lon: float, lat: float) -> tuple[float, float]:
    """Projection de Winkel-Tripel (celle de la National Geographic Society), en radians projetés."""
    lam, phi = math.radians(lon), math.radians(lat)
    alpha = math.acos(max(-1.0, min(1.0, math.cos(phi) * math.cos(lam / 2))))
    sinc = math.sin(alpha) / alpha if alpha else 1.0
    x = 0.5 * (lam * math.cos(_PHI1) + 2 * math.cos(phi) * math.sin(lam / 2) / sinc)
    y = 0.5 * (phi + math.sin(phi) / sinc)
    return x, y


_WT_X = _wt(180, 0)[0]
_WT_S = CARTE_W / (2 * _WT_X)
_WT_TOP = max(_wt(lo, CARTE_LAT_MAX)[1] for lo in range(-180, 181, 2))
_WT_BAS = min(_wt(lo, CARTE_LAT_MIN)[1] for lo in range(-180, 181, 2))
CARTE_H = round((_WT_TOP - _WT_BAS) * _WT_S)


def _projf(lon: float, lat: float) -> tuple[float, float]:
    x, y = _wt(lon, lat)
    return (x + _WT_X) * _WT_S, (_WT_TOP - y) * _WT_S


def _proj(lon: float, lat: float) -> tuple[float, float]:
    x, y = _projf(lon, lat)
    return round(x, 1), round(y, 1)


def _ligne(pts) -> str:
    return "M" + "L".join(_xy(_projf(lo, la)) for lo, la in pts)


def cadre_d() -> str:
    """Contour de la carte (bande 58° S – 84° N) : sert de fond océan et de masque."""
    n, s = CARTE_LAT_MAX, CARTE_LAT_MIN
    pts = ([(lo, n) for lo in range(-180, 181, 3)] + [(180, la) for la in range(n, s - 1, -2)]
           + [(lo, s) for lo in range(180, -181, -3)] + [(-180, la) for la in range(s, n + 1, 2)])
    return _ligne(pts) + "Z"


def graticule_d(pas: int = 30) -> str:
    n, s = CARTE_LAT_MAX, CARTE_LAT_MIN
    mer = "".join(_ligne([(lo, la) for la in range(s, n + 1, 2)]) for lo in range(-180 + pas, 180, pas))
    par = "".join(_ligne([(lo, la) for lo in range(-180, 181, 3)]) for la in range(-30, n, pas) if la != 0)
    return mer + par, _ligne([(lo, 0) for lo in range(-180, 181, 3)])


def svg_fond_carte(cid: str) -> str:
    """Océan, graticule, terres et frontières, masqués au contour de la carte."""
    grille, equateur = graticule_d()
    return (f'<defs><clipPath id="{cid}"><path d="{cadre_d()}"/></clipPath></defs>'
            f'<path class="ocean" d="{cadre_d()}"/>'
            f'<g clip-path="url(#{cid})"><path class="grid" d="{grille}"/><path class="grid eq" d="{equateur}"/>'
            f'{fond_svg()}</g><path class="cadre" d="{cadre_d()}"/>')


def _path(polys) -> str:
    return " ".join("M" + " L".join("%s,%s" % _proj(*p) for p in pts) + " Z" for pts in polys.values())

# ── Fond de carte détaillé (côtes + frontières, Natural Earth 1:50 m via le paquet npm « world-atlas »)
#    Téléchargé une fois, puis relu depuis le site publié (fond-carte.json) ; à défaut : fond simplifié intégré.
FOND_VERSION = 2   # 2 : Winkel-Tripel
FOND_URLS = ["https://cdn.jsdelivr.net/npm/world-atlas@2.0.2/countries-50m.json",
             "https://unpkg.com/world-atlas@2.0.2/countries-50m.json"]
FOND: dict = {}


def _dp(pts: list, tol: float) -> list:
    """Douglas-Peucker itératif (garde les extrémités, donc les frontières partagées restent jointives)."""
    if len(pts) < 3:
        return pts
    garde = [False] * len(pts)
    garde[0] = garde[-1] = True
    pile = [(0, len(pts) - 1)]
    t2 = tol * tol
    while pile:
        i, j = pile.pop()
        (x1, y1), (x2, y2) = pts[i], pts[j]
        dx, dy = x2 - x1, y2 - y1
        n2 = dx * dx + dy * dy
        dmax, kmax = -1.0, -1
        for k in range(i + 1, j):
            x, y = pts[k]
            if n2:
                t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / n2))
                ex, ey = x1 + t * dx - x, y1 + t * dy - y
            else:
                ex, ey = x - x1, y - y1
            d = ex * ex + ey * ey
            if d > dmax:
                dmax, kmax = d, k
        if kmax > 0 and dmax > t2:
            garde[kmax] = True
            pile += [(i, kmax), (kmax, j)]
    return [p for p, g in zip(pts, garde) if g]


def _xy(p) -> str:
    return ("%.1f,%.1f" % p).replace(".0,", ",").removesuffix(".0")


def _deroule(pts: list) -> list:
    """Longitudes rendues continues (pas de saut de 360° à l'antiméridien)."""
    out, dec = [], 0.0
    for k, (lo, la) in enumerate(pts):
        if k:
            d = lo + dec - out[-1][0]
            if d > 180:
                dec -= 360
            elif d < -180:
                dec += 360
        out.append((lo + dec, la))
    return out


def _decoupe(pts: list, ferme: bool) -> list[list]:
    """Coupe une géométrie (longitudes déroulées) à ±180° : on la recopie décalée de 360° si elle déborde,
    puis on découpe chaque copie dans la bande [-180, 180] (Sutherland-Hodgman pour les surfaces)."""
    copies = [pts]
    if max(p[0] for p in pts) > 180:
        copies.append([(lo - 360, la) for lo, la in pts])
    if min(p[0] for p in pts) < -180:
        copies.append([(lo + 360, la) for lo, la in pts])

    def inter(a, c, borne):
        t = (borne - a[0]) / (c[0] - a[0])
        return (borne, a[1] + t * (c[1] - a[1]))

    out = []
    for c in copies:
        if ferme:
            for borne, dedans in ((180, lambda p: p[0] <= 180), (-180, lambda p: p[0] >= -180)):
                if not c:
                    break
                res = []
                for k, cur in enumerate(c):
                    prev = c[k - 1]
                    if dedans(cur):
                        if not dedans(prev):
                            res.append(inter(prev, cur, borne))
                        res.append(cur)
                    elif dedans(prev):
                        res.append(inter(prev, cur, borne))
                c = res
            if len(c) >= 3:
                dense = []   # les bords de coupe suivent le méridien 180°, courbe en Winkel-Tripel
                for k, cur in enumerate(c):
                    prev = c[k - 1]
                    if abs(cur[0]) == 180 and abs(prev[0]) == 180 and abs(cur[1] - prev[1]) > 2:
                        n = int(abs(cur[1] - prev[1]) // 2)
                        dense += [(cur[0], prev[1] + (cur[1] - prev[1]) * i / n) for i in range(1, n)]
                    dense.append(cur)
                out.append(dense)
        else:
            morceau = []
            for k, cur in enumerate(c):
                if k and (abs(cur[0]) > 180) != (abs(c[k - 1][0]) > 180):
                    prev = c[k - 1]
                    x = inter(prev, cur, 180 if max(prev[0], cur[0]) > 180 else -180)
                    if abs(prev[0]) <= 180:
                        morceau.append(x)
                        out.append(morceau)
                        morceau = []
                    else:
                        morceau = [x]
                if abs(cur[0]) <= 180:
                    morceau.append(cur)
            if len(morceau) > 1:
                out.append(morceau)
    return out


def topo_vers_fond(topo: dict, tol: float) -> dict:
    """TopoJSON (world-atlas) → deux tracés SVG projetés (Winkel-Tripel) : terres et frontières terrestres."""
    tr = topo.get("transform")
    arcs = []
    for arc in topo["arcs"]:
        x = y = 0
        pts = []
        for p in arc:
            if tr:
                x, y = x + p[0], y + p[1]
                pts.append((x * tr["scale"][0] + tr["translate"][0], y * tr["scale"][1] + tr["translate"][1]))
            else:
                pts.append((p[0], p[1]))
        arcs.append(pts)

    def polygones(g):
        if g.get("type") == "Polygon":
            return [g["arcs"]]
        if g.get("type") == "MultiPolygon":
            return g["arcs"]
        return []

    def anneau(idx):
        pts = []
        for i in idx:
            a = arcs[i] if i >= 0 else arcs[~i][::-1]
            pts.extend(a if not pts else a[1:])
        return pts

    def aire(pts):
        return abs(sum(pts[k][0] * pts[k - 1][1] - pts[k - 1][0] * pts[k][1] for k in range(len(pts)))) / 2

    def trace(pts, ferme):
        out = []
        for c in _decoupe(_deroule(pts), ferme):
            if all(la < CARTE_LAT_MIN - 2 for _, la in c):   # Antarctique : hors carte
                continue
            xy = _dp([_projf(lo, max(-89.9, la)) for lo, la in c], tol)
            if ferme and (len(xy) < 4 or aire(xy) < 0.02):  # on garde les petites îles (Mayotte ≈ 0,2)
                continue
            if len(xy) > 1:
                out.append("M" + "L".join(_xy(p) for p in xy) + ("Z" if ferme else ""))
        return out

    objets = topo["objects"]
    terres = objets.get("land") or objets["countries"]
    d = []
    for g in terres.get("geometries", [terres]):
        for poly in polygones(g):
            for r in poly:
                d += trace(anneau(r), True)
    usage: dict[int, set] = {}
    for n, g in enumerate(objets["countries"].get("geometries", [])):
        for poly in polygones(g):
            for r in poly:
                for i in r:
                    usage.setdefault(i if i >= 0 else ~i, set()).add(n)
    f = []
    for i, s in sorted(usage.items()):
        if len(s) > 1:
            f += trace(arcs[i], False)
    return {"v": FOND_VERSION, "terres": "".join(d), "frontieres": "".join(f)}


def charger_fond(cfg: dict, fichier: Path | None = None) -> dict:
    """Fond détaillé : fichier local (tests) → copie déjà publiée sur le site → téléchargement world-atlas."""
    try:
        if fichier:
            topo = json.loads(fichier.read_text(encoding="utf-8"))
        else:
            url = url_site(cfg)
            if url:
                try:
                    req = urllib.request.Request(url + "fond-carte.json", headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                        fond = json.loads(r.read(MAX_BYTES))
                    if fond.get("v") == FOND_VERSION and fond.get("terres"):
                        print("Fond de carte : repris du site publié")
                        return fond
                except Exception:  # noqa: BLE001
                    pass
            topo = None
            for u in FOND_URLS:
                try:
                    topo = json.loads(fetch(u))
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"Fond de carte : {u} indisponible ({e})")
            if topo is None:
                return {}
        for tol in (0.12, 0.18, 0.25, 0.35, 0.5):   # on vise une page légère : ≤ 230 Ko de tracés
            fond = topo_vers_fond(topo, tol)
            if len(fond["terres"]) + len(fond["frontieres"]) <= 230_000:
                break
        print(f"Fond de carte : construit (tolérance {tol}, {(len(fond['terres']) + len(fond['frontieres'])) // 1024} Ko)")
        return fond
    except Exception as e:  # noqa: BLE001
        print(f"Fond de carte détaillé indisponible ({e}) : fond simplifié")
        return {}


def version_fond() -> str:
    return hashlib.sha1((FOND["terres"] + FOND["frontieres"]).encode()).hexdigest()[:10]


def fond_svg() -> str:
    """Contours simplifiés dans la page ; le fond détaillé (fond-carte.json, mis en cache par le navigateur
    et commun aux deux onglets) les remplace dès qu'il est chargé — voir app.js."""
    detail = f' data-fond="fond-carte.json?v={version_fond()}"' if FOND.get("terres") else ""
    return (f'<g class="fond"{detail}><path class="land" d="{_path(TERRES)}"/>'
            f'<path class="sea" d="{_path(MERS)}"/></g>')



def stats_zones(evts, debut, zones_de=None):
    """zone → liste des événements (récents d'abord par gravité) depuis `debut`."""
    zones_de = zones_de or (lambda e: e.zones + [z for x in e.echos for z in x.zones])
    out: dict[str, list] = {}
    for e in evts:
        if not e.date or e.date < debut:
            continue
        for z in set(zones_de(e)):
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


def carte_html(cfg, evts, an, tz, now, positions=None, zones_de=None, titre="CARTE DES ÉVÉNEMENTS") -> str:
    if positions is None:
        positions = {**POSITIONS_ZONES, **{z: tuple(p) for z, p in cfg.get("carte", {}).items()}}
    periodes = [("24", 24, "24 H"), ("72", 72, "3 JOURS"), ("168", 168, "7 JOURS")]
    couches, puces, listes = [], [], []
    for code, h, _ in periodes:
        par_zone = stats_zones(evts, now - timedelta(hours=h), zones_de)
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
                f'<div class="zlist" data-p="{code}" data-z="{slug(z)}" data-ids="{" ".join(e.uid for e in lst[:15])}" hidden><h4>{esc(z)} — {len(lst)} '
                f'événement{"s" if len(lst) > 1 else ""}</h4><ul class="courte">'
                + (f'<li class="vide">… et {len(lst) - 15} autres (onglet FIL, recherche « {esc(z)} »)</li>'
                   if len(lst) > 15 else "") + "</ul></div>")
    boutons = "".join(f'<button type="button" class="per" data-p="{c}" aria-pressed="{"true" if c == "24" else "false"}">{t}</button>'
                      for c, _, t in periodes)
    return f"""<div class="box carte-box">
  <div class="carte-head"><h3>{esc(titre)}</h3><div class="pers">{boutons}</div></div>
  <div class="carte-corps"><div>
  <svg class="carte" viewBox="0 0 {CARTE_W} {CARTE_H}" role="img" aria-label="Carte du monde des zones citées">
    {svg_fond_carte("clip-veille")}
    {"".join(couches)}
  </svg>
  <p class="legende"><span class="lg n4">●</span> N4 <span class="lg n3">●</span> N3 <span class="lg n2">●</span> N2 <span class="lg n1">●</span> N1
   · taille = nombre d'événements · touche une zone pour voir ses événements</p>
  </div><div class="carte-cote">
  {"".join(puces)}
  <div class="zlists" tabindex="0" aria-label="Événements de la zone">{"".join(listes)}</div>
  </div></div>
</div>"""


# ═══════════════════════════════════════════════════════════ main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", action="store_true", help="écrire aussi rapports/AAAA-MM-JJ.md")
    ap.add_argument("--fixtures", type=Path, help="lire les flux dans ce dossier (tests)")
    ap.add_argument("--now", help="date ISO simulée (tests)")
    ap.add_argument("--fond", type=Path, help="TopoJSON world-atlas local (tests)")
    ap.add_argument("--memoire", type=Path, help="data.json précédent à utiliser comme mémoire (tests)")
    ap.add_argument("--dechiffrer", type=Path, help="afficher un rapport archivé chiffré (VEILLE_MDP requis)")
    args = ap.parse_args()

    cfg = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["general"]["fuseau"])
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)

    verrou = bool(cfg["general"].get("verrou"))
    if args.dechiffrer:
        print(dechiffrer(json.loads(args.dechiffrer.read_text(encoding="utf-8"))))
        return
    if verrou:
        _cles()   # arrêt immédiat si le mot de passe manque : jamais de publication en clair par erreur
    print(f"{len(cfg['sources'])} sources")
    if args.fond or not args.fixtures:
        FOND.update(charger_fond(cfg, args.fond))
    memoire = charger_memoire(cfg, args.memoire) if (args.memoire or not args.fixtures) else {}
    articles, statut = collect(cfg, args.fixtures, memoire)
    INDICS[:] = lire_indicateurs(cfg, args.fixtures)
    if not any(s["ok"] for s in statut):
        sys.exit("Aucune source n'a répondu : page précédente conservée.")  # échec → pas de déploiement

    limite = now - timedelta(days=cfg["general"]["jours_conserves"])
    articles = [a for a in articles if (a.date is None or limite <= a.date <= now + timedelta(hours=2))]
    articles = dedupe(sorted(articles, key=lambda a: a.date or limite, reverse=True))
    bruts = list(articles)  # gardés dans data.json : mémoire de secours pour la prochaine génération

    sources_cfg = {s["nom"]: s for s in cfg["sources"]}
    for a in articles:
        s = sources_cfg.get(a.source, {})
        a.local, a.zones_seul = bool(s.get("local")), bool(s.get("zones_fr_seulement"))
        a.territoire = s.get("territoire", "")
        a.agence = bool(s.get("agence"))

    an = Analyseur(cfg)
    an.preparer_influence(cfg)
    negatives = {r["nom"] for r in cfg["regles"] if float(r["poids"]) < 0}
    hors = lambda x: any(r.replace(" (extrait)", "") in negatives for r in x.regles)  # noqa: E731
    for a in articles:
        an.analyser(a)
        an.analyser_influence(a)

    # Périmètre éditorial : géopolitique, conflits, armées, renseignement (les deux onglets)
    an.preparer_perimetre(cfg)
    if cfg.get("perimetre"):
        gardes, rejets = [], {}
        for a in articles:
            motif = an.hors_perimetre(a, sources_cfg.get(a.source, {}).get("perimetre", "strict"))
            if motif:
                rejets[motif] = rejets.get(motif, 0) + 1
            else:
                a.pertinent = True
                gardes.append(a)
        articles = gardes
        print("Périmètre : " + (", ".join(f"{n} {m}" for m, n in sorted(rejets.items())) or "rien") + " écarté(s)")

    # Page « Zones FR » : copies indépendantes (regroupement et scores propres à cette page)
    if an.mode_defense:   # tableau de bord défense : pertinence défense / sécurité obligatoire
        cand = [a for a in articles if a.influence and not hors(a) and a.pert_def]
    else:
        cand = [a for a in articles if a.influence and not hors(a)
                and (a.pert_zones if a.local else (a.pert_zones or a.lien_fr or not a.filtre))]
    zevts = regrouper([replace(a, echos=[]) for a in cand])
    for e in zevts:
        groupe = [e] + e.echos
        e.score = round(e.score + min(4.5, 1.5 * len(e.echos)), 1)
        an.niveler(e)
        e.influence = list(dict.fromkeys(z for x in groupe for z in x.influence))
        e.lien_fr = any(x.lien_fr for x in groupe)
        e.corrobore = any(x.local for x in groupe) and any(not x.local for x in groupe)
        e.local = e.local or any(x.local for x in groupe)
        e.types = list(dict.fromkeys(t for x in groupe for t in x.types))
        e.forces_fr = any(x.forces_fr for x in groupe)
        ch: dict = {}
        for x in groupe:
            for k, v in x.chiffres.items():
                if k == "devise":
                    continue
                if v > ch.get(k, 0):
                    ch[k] = v
                    if k == "montant_M":
                        ch["devise"] = x.chiffres.get("devise", "€")
        e.chiffres = ch
    zevts.sort(key=lambda e: (e.date or limite), reverse=True)
    print(f"Zones FR / théâtres : {len(zevts)} événements, dont {sum(1 for e in zevts if e.lien_fr)} avec lien France")

    articles = [a for a in articles if not a.zones_seul]   # les sources locales restent sur la page Zones FR
    avant = len(articles)
    articles = [a for a in articles if a.pertinent or not a.filtre]
    if avant != len(articles):
        print(f"Filtre de pertinence : {avant - len(articles)} article(s) hors thématique écarté(s)")
    evts = regrouper(articles)
    for e in evts:
        e.score += min(4.5, 1.5 * len(e.echos))
        an.niveler(e)
    evts = [e for e in evts  # règle négative (« Hors périmètre ») déclenchée → retiré de la page
            if not any(r.replace(" (extrait)", "") in negatives for r in e.regles)]
    evts.sort(key=lambda e: (e.date or limite), reverse=True)

    rap = rapport(evts, statut, cfg, now)

    if PUBLIC.exists():
        shutil.rmtree(PUBLIC)
    PUBLIC.mkdir()
    ecrire_fichiers_statiques(PUBLIC)
    if FOND:   # copie publiée : les générations suivantes la relisent au lieu de retélécharger
        (PUBLIC / "fond-carte.json").write_text(json.dumps(FOND, ensure_ascii=False), encoding="utf-8")
    if cfg["general"].get("mode", "veille") == "zones":
        # Site autonome : la page Zones FR est la page d'accueil, rien d'autre de la veille n'est publié
        page = render_theatres if cfg.get("secteur") else render_zones
        (PUBLIC / "index.html").write_text(page(cfg, an, zevts, now, tz, statut), encoding="utf-8")
    else:
        (PUBLIC / "index.html").write_text(render_html(cfg, an, evts, statut, rap, now, tz), encoding="utf-8")
        (PUBLIC / "selection.html").write_text(render_selection(cfg, now, tz), encoding="utf-8")
        (PUBLIC / "briefing.html").write_text(render_briefing(cfg, now), encoding="utf-8")
        if cfg.get("secteur"):
            (PUBLIC / "zones.html").write_text(render_theatres(cfg, an, zevts, now, tz, statut), encoding="utf-8")
        elif cfg.get("influence"):
            (PUBLIC / "zones.html").write_text(render_zones(cfg, an, zevts, now, tz, statut), encoding="utf-8")
    (PUBLIC / "data.json").write_text(to_json(evts, statut, rap, now, bruts), encoding="utf-8")
    md = render_markdown(rap, an, tz)
    (PUBLIC / "rapport.md").write_text(md, encoding="utf-8")
    (PUBLIC / ".nojekyll").write_text("")
    if args.archive:
        RAPPORTS.mkdir(exist_ok=True)
        nom = f"{now.astimezone(tz):%Y-%m-%d}" + (".json" if verrou else ".md")
        (RAPPORTS / nom).write_text(chiffrer(md) if verrou else md, encoding="utf-8")
    if verrou:
        for f in PUBLIC.glob("*.html"):
            if f.name != "briefing.html":
                f.write_text(page_verrou(chiffrer(f.read_text(encoding="utf-8")), now), encoding="utf-8")
        f = PUBLIC / "data.json"
        f.write_text(chiffrer(f.read_text(encoding="utf-8")), encoding="utf-8")
        (PUBLIC / "rapport.md").unlink()
        (PUBLIC / "verrou.js").write_text(VERROU_JS, encoding="utf-8")

    print(f"\n{len(articles)} articles → {len(evts)} événements · 24 h : {rap['total']} · état {rap['etat']} "
          f"· N4={rap['par_niveau'][4]} N3={rap['par_niveau'][3]}")


if __name__ == "__main__":
    main()
