#!/usr/bin/env python3
"""
VEILLE STRATÉGIQUE — générateur de page statique, sans IA, sans dépendance.

    python3 build.py              → récupère les flux et écrit public/
    python3 build.py --archive    → écrit aussi rapports/AAAA-MM-JJ.md
    python3 build.py --fixtures D → lit les flux depuis le dossier D (tests hors ligne)

Tout le paramétrage est dans config.toml. Python ≥ 3.11 (bibliothèque standard).
Fichiers nécessaires : build.py, config.toml, assets/ (style, script, carte), .github/workflows/veille.yml.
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

USER_AGENT = "Mozilla/5.0 (compatible; VeilleStrategique/1.1; lecteur RSS personnel, 12 passages/jour)"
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
# Seuls b.html, briefing.html (coquilles vides) et les fichiers sans contenu (style, script, icônes, fond de carte) restent en clair.
# partage/ contient des articles chiffrés un par un, chacun avec son propre code (voir plus bas).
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


# ═══════════════════════════════════════════════════════════ partage : liens de briefing courts
# Chaque article affiché reçoit un code de 12 caractères, dérivé du mot de passe : impossible à deviner sans lui.
# Son contenu est publié dans partage/xx.json, chiffré avec une clé tirée de ce code et rangé sous une empreinte.
# Un lien de briefing ne contient donc que des codes et les commentaires ; qui n'a pas le lien ne peut rien lire.
JOURS_PARTAGE = 60   # durée de vie d'un lien, à compter de la dernière apparition de l'article sur le site


def code_partage(cfg: dict, lien: str) -> str:
    secret = _cles()[32:] if cfg["general"].get("verrou") else b"demonstration"
    return base64.urlsafe_b64encode(hmac.new(secret, b"partage:" + lien.encode(), "sha256").digest()[:9]).decode()


def _empreinte(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()[:20]


def _sceller(code: str, contenu: list) -> str:
    iv, cle = os.urandom(16), hashlib.sha256(b"cle:" + code.encode()).digest()
    ct = subprocess.run(["openssl", "enc", "-e", "-aes-256-cbc", "-K", cle.hex(), "-iv", iv.hex()], capture_output=True, check=True,
                        input=json.dumps(contenu, ensure_ascii=False, separators=(",", ":")).encode()).stdout
    return base64.b64encode(iv + ct).decode()


def charger_partage(cfg: dict, chemin: Path | None, hors_ligne: bool) -> dict:
    """Articles déjà déposés, relus sur le site : { empreinte : [dernier jour vu, contenu chiffré] }."""
    if chemin:
        return json.loads(chemin.read_text(encoding="utf-8"))
    url = url_site(cfg)
    if hors_ligne or not url:
        return {}
    for essai in range(4):
        try:
            req = urllib.request.Request(url + "partage/tout.json", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as rep:
                return json.loads(rep.read(40 * 1024 * 1024))
        except urllib.error.HTTPError as e:
            if e.code == 404:      # premier passage : rien n'a encore été déposé
                return {}
        except Exception:  # noqa: BLE001
            pass
        time.sleep(4)
    # publier sans ces articles casserait les liens déjà envoyés
    sys.exit("PARTAGE : dépôt des briefings illisible. Rien n'est publié, la page précédente reste en ligne.")


def publier_partage(cfg: dict, evts: list, depot: dict, now: datetime, dest: Path):
    jour = now.date().toordinal()
    neufs = []
    for e in {e.lien: e for e in evts}.values():
        code = code_partage(cfg, e.lien)
        emp = _empreinte(code)
        if emp in depot:
            depot[emp][0] = jour
        else:
            neufs.append((emp, code, [e.titre, e.lien, court(e.source), int(e.date.timestamp()) if e.date else 0, e.niveau]))
    with ThreadPoolExecutor(max_workers=8) as pool:
        for (emp, _, _), ct in zip(neufs, pool.map(lambda n: _sceller(n[1], n[2]), neufs)):
            depot[emp] = [jour, ct]
    depot = {k: v for k, v in sorted(depot.items()) if jour - v[0] <= JOURS_PARTAGE}
    dest.mkdir()
    (dest / "tout.json").write_text(json.dumps(depot, separators=(",", ":")), encoding="utf-8")
    lots: dict[str, dict] = {}
    for k, v in depot.items():
        lots.setdefault(k[:2], {})[k] = v[1]
    for p, lot in lots.items():
        (dest / f"{p}.json").write_text(json.dumps(lot, separators=(",", ":")), encoding="utf-8")
    print(f"Partage : {len(depot)} articles déposés, dont {len(neufs)} nouveaux")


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
<meta name="theme-color" content="#090c0b">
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
  <h2>Accès réservé</h2>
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


def depeche_de(e: Article) -> Article | None:
    """La dépêche d'agence du groupe (l'événement lui-même ou une source concordante)."""
    return next((x for x in [e] + e.echos if x.agence), None)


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


def court(source: str) -> str:
    """Nom de source sans le détour de collecte : « AFP (via …) » → « AFP »."""
    return re.sub(r" *\((?:via|Bluesky)\b.*?\)", "", source)


def entete(cfg, titre: str, page: str, attrs: str = "", csp: str = "connect-src 'self'") -> str:
    robots = "" if cfg["general"].get("indexation_moteurs") else '<meta name="robots" content="noindex, nofollow">'
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; {csp}; base-uri 'none'; form-action 'none'; object-src 'none'">
<meta name="referrer" content="no-referrer">
{robots}
<meta name="theme-color" content="#090c0b">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Veille">
<link rel="apple-touch-icon" href="icon-180.png">
<link rel="icon" href="icon-180.png">
<link rel="manifest" href="manifest.webmanifest">
<link rel="stylesheet" href="style.css?v={version_statique()}">
<title>{esc(titre)}</title>
</head>
<body data-page="{page}"{attrs}>
"""


def etat_html(t: dict) -> str:
    aide = (f'Indice 24 h : {t["indice"]} — moyenne des jours précédents : {t["base"]}'
            + (f' (×{t["ratio"]})' if t["ratio"] is not None else " (historique insuffisant : seuils absolus)"))
    cran = f'{t["cran"]}/5 ' if t["cran"] else ""
    return f'<b class="etat t{t["cran"]}" title="{esc(aide)}">{cran}{esc(t["libelle"])}</b>'


def indics_html() -> str:
    out = ""
    for r in INDICS:
        val = r.get("affichage", "{v}").format(v=r["valeur"]) if r["ok"] else "N/D"
        out += (f'<span title="{esc(r.get("remarque", ""))}"><a href="{esc(r["url"])}" target="_blank" rel="noopener noreferrer">'
                f'{esc(r.get("court", r["nom"]))}</a> <b>{esc(val)}</b></span>')
    return out


def barre(cfg, actif: str, infos: str = "") -> str:
    """Barre du haut, commune à toutes les pages du site."""
    seul = cfg["general"].get("mode", "veille") == "zones"
    liens = [("console", "./#console", "Veille globale"), ("fr", "zones.html", "Intérêts français"),
             ("sources", "./#sources", "Sources")]
    nav = "" if seul else "".join(
        f'<a href="{h}"{" data-tab=" + chr(34) + c + chr(34) if actif == "veille" and h.startswith("./") else ""}'
        f'{" class=" + chr(34) + "on" + chr(34) if c == actif else ""}>{t}</a>' for c, h, t in liens
        if c != "fr" or cfg.get("secteur")) + (
        f'<a href="selection.html"{" class=" + chr(34) + "on" + chr(34) if actif == "selection" else ""}>Sélection <span id="selcnt">0</span></a>')
    return (f'<header class="barre"><h1>{esc(cfg["general"]["titre"].capitalize())}</h1><nav aria-label="Pages">{nav}</nav>'
            f'<p class="infos">{infos}</p></header>')


def infos_maj(cfg, nloc, tempo, statut) -> str:
    return (f'<span class="horloge" id="horloge"></span><span>État {etat_html(tempo)}</span>{indics_html()}<span class="maj">Mise à jour <b>{nloc:%d/%m %H:%M}</b></span>'
            f'<span>Prochaine <b>{prochaine_maj(cfg, nloc):%H:%M}</b></span>'
            f'<span>Sources <b>{sum(1 for s in statut if s["ok"])}/{len(statut)}</b></span>')


def zones_evt(e: Article) -> list[str]:
    return list(dict.fromkeys(e.zones + [z for x in e.echos for z in x.zones]))


def carte(e: Article, an: Analyseur, tz, mode: str = "veille") -> str:
    """Un événement : une ligne du tableau ; le détail (masqué) alimente la fiche de droite."""
    if mode == "defense":
        cats = list(dict.fromkeys(an.groupe_de[z] for z in e.influence if z in an.groupe_de))
        lieux = e.influence
    else:
        cats, lieux = e.domaines, zones_evt(e)
    options = (["depeche"] if depeche_de(e) else []) + (["forces-fr"] if e.forces_fr else [])
    marques = "".join(f'<span class="tag">{t}</span>' for t, ok in (
        ("Dépêche", depeche_de(e)), ("Forces françaises", e.forces_fr),
        ("Corroboré localement", getattr(e, "corrobore", False)), ("Source locale", e.local)) if ok)
    tags = (marques + "".join(f'<span class="tag cat">{esc(phrase(t))}</span>' for t in cats)
            + "".join(f'<span class="tag typ">{esc(phrase(t))}</span>' for t in (e.types if mode == "defense" else []))
            + "".join(f'<span class="tag zone">{esc(z)}</span>' for z in lieux[:6]))
    chiffres = [f"{e.chiffres[k]} {lib}" for k, lib in LIBELLES_CHIFFRES if e.chiffres.get(k)]
    if e.chiffres.get("montant_M"):
        chiffres.append(fmt_montant(e.chiffres["montant_M"], e.chiffres.get("devise", "€")))
    regles = "".join(f"<li>{esc(r)}</li>" for r in e.regles + (["Liste de surveillance"] if e.surveille else []))
    echos = "".join(f'<li><a href="{esc(x.lien)}" target="_blank" rel="noopener noreferrer">{esc(x.titre)}</a> '
                    f'<span class="src">{esc(court(x.source))}, {fmt_local(x.date, tz)}</span></li>' for x in e.echos)
    return (
        f'<article class="evt n{e.niveau}" data-n="{e.niveau}" data-d="{" ".join(map(slug, cats))}" data-z="{" ".join(map(slug, lieux))}" '
        f'data-ty="{" ".join(map(slug, e.types))}" data-x="{" ".join(options)}" data-t="{int(e.date.timestamp()) if e.date else 0}" '
        f'data-s="{e.score:g}" data-c="{esc("|".join(chiffres))}" data-k="{code_partage(an.cfg, e.lien)}" data-id="{e.uid}">'
        f'<time datetime="{e.date.isoformat() if e.date else ""}"><i>{fmt_local(e.date, tz, "%d/%m")}</i> {fmt_local(e.date, tz, "%H:%M")}</time>'
        f'<b class="niv">N{e.niveau}</b>'
        f'<h3><a href="{esc(e.lien)}" target="_blank" rel="noopener noreferrer">{an.surligner(e.titre)}</a></h3>'
        f'<span class="zn">{esc(lieux[0]) if lieux else "–"}</span><span class="src">{esc(court(e.source))}</span>'
        f'<span class="nb">{len(e.echos) + 1}</span>'
        f'<button type="button" class="star" aria-pressed="false" title="Ajouter à ma sélection">☆</button>'
        f'<div class="plus" hidden><p class="ext">{esc(e.extrait)}</p>'
        + (f'<p class="det">{esc(e.detail)}</p>' if len(e.detail) > len(e.extrait) else "")
        + f'<div class="tags">{tags}</div><ul class="regles">{regles}</ul><ul class="echos">{echos}</ul></div></article>')


def phrase(s: str) -> str:
    """CAPITALES de config.toml → écriture normale (« DÉFENSE » → « Défense »), sigles gardés."""
    if not s.isupper():
        return s
    bas = re.sub(r"\b(bitd|otan|nrbc|bss|fr)\b", lambda m: m.group(0).upper(), s.lower())
    for nom in ("afrique", "aden", "guyane", "arctique", "atlantique", "caraïbes", "indo-pacifique", "ukraine", "balkans", "libye",
                "maghreb", "levant", "méditerranée", "médit.", "rouge", "guinée", "g.", "atl.", "indien", "est", "nord", "ouest"):
        bas = re.sub(rf"(?<![\w-]){re.escape(nom)}(?![\w-])", nom[:1].upper() + nom[1:], bas)
    return (bas[:1].upper() + bas[1:]).replace("Indo-pacifique", "Indo-Pacifique")


def ligne_courte(e: Article, tz, date: str = "%H:%M") -> str:
    plus = f' <span class="echo">+{len(e.echos)}</span>' if e.echos else ""
    plus += "".join(f' <span class="numc">{e.chiffres[k]} {lib}</span>' for k, lib in LIBELLES_CHIFFRES[:5] if e.chiffres.get(k))
    if e.forces_fr:
        plus += ' <span class="frc">Forces FR</span>'
    return (f'<li class="n{e.niveau}"><b class="niv">N{e.niveau}</b>'
            f'<span class="lt"><a href="{esc(e.lien)}" target="_blank" rel="noopener noreferrer">{esc(e.titre)}</a>{plus}</span>'
            f'<span class="src">{esc(court(e.source))} · {fmt_local(e.date, tz, date)}</span></li>')


def facette(cle: str, titre: str, valeurs: list[tuple[str, str]], cls: str = "") -> str:
    """Un groupe de filtres ; volumes et barres sont calculés par app.js."""
    li = "".join(f'<li><button type="button" data-v="{v}" aria-pressed="false"><span>{esc(t)}</span><b>0</b>'
                 f'<i aria-hidden="true"><u></u></i></button></li>' for v, t in valeurs)
    return f'<section class="facette {cls}" data-f="{cle}"><h2>{titre}</h2><ul>{li}</ul></section>'


# Cadrages de la carte du monde : (ouest, sud, est, nord) en degrés
VUES = [("Europe", (-12, 34, 45, 62)), ("Moyen-Orient", (25, 10, 66, 42)), ("Afrique", (-20, -36, 54, 38)),
        ("Asie-Pacifique", (66, -44, 160, 52)), ("Amériques", (-126, -56, -34, 60))]


def cadrage(pts: list[tuple[float, float]], marge: float = 18) -> str:
    x0, x1 = min(p[0] for p in pts) - marge, max(p[0] for p in pts) + marge
    y0, y1 = min(p[1] for p in pts) - marge, max(p[1] for p in pts) + marge
    return f"{x0:.0f} {y0:.0f} {x1 - x0:.0f} {y1 - y0:.0f}"


def carte_monde(lieux: list[dict]) -> str:
    """Emplacement de la carte : le fond et les échos sont dessinés par app.js (canvas)."""
    d = esc(json.dumps(lieux, ensure_ascii=False, separators=(",", ":")))
    return (f'<div class="monde" data-w="{CARTE_W}" data-h="{CARTE_H}" data-lieux="{d}" '
            f'data-fond="fond-carte.json?v={version_statique()}" role="group" aria-label="Carte du monde des événements">'
            '<canvas aria-hidden="true"></canvas><div class="echos-carte"></div>'
            '<div class="zoomeur"><button type="button" data-zoom="1" aria-label="Zoom avant">+</button>'
            '<button type="button" data-zoom="-1" aria-label="Zoom arrière">−</button>'
            '<button type="button" data-zoom="0" aria-label="Vue mondiale" title="Vue mondiale">⌂</button></div></div>')


def panneau(titre: str, filtre: str, cls: str = "") -> str:
    """Un panneau de la grille : app.js y range les événements visibles qui répondent au filtre « clé:valeur »."""
    return (f'<section class="pan {cls}" data-pan="{filtre}"><header><h2>{esc(titre)}</h2><span class="cpt">0</span></header>'
            f'<ul class="flux" tabindex="0" aria-label="{esc(titre)}"></ul></section>')


def lieu(nom: str, lat: float, lon: float, **k) -> dict:
    x, y = _proj(lon, lat)
    return {"s": slug(nom), "n": nom.split(" / ")[0], "x": x, "y": y, **k}


def console_html(cfg, titre: str, facettes: str, monde: str, vues: str, panneaux: str, cartes: str, per: str) -> str:
    pers = "".join(f'<button type="button" data-per="{v}" aria-pressed="{"true" if v == per else "false"}">{t}</button>'
                   for v, t in (("24", "24 h"), ("72", "3 j"), ("168", "7 j")))
    legende = "".join(f'<span class="ln n{n}">N{n} {NIVEAUX[n].capitalize()}</span>' for n in (4, 3, 2, 1))
    return f"""<section id="console" class="panel console">
<div class="gauche">
<section class="pan situation">
  <header><h2>{titre}</h2><span class="cpt" id="count"></span><button type="button" id="raz" hidden>Effacer les filtres</button><div class="seg" role="group" aria-label="Période">{pers}</div></header>
  <div class="scene">
    {monde}
    <aside class="volet" aria-label="Filtres">
      <form class="recherche" role="search" id="filters"><input type="search" id="q" placeholder="Événement, zone, source" autocomplete="off" aria-label="Rechercher" title="Raccourci clavier : /"></form>
      <button type="button" id="replier" aria-expanded="false">Filtres</button>
      <div class="facettes">{facettes}</div>
    </aside>
    {vues}
  </div>
  <p class="legende">{legende}<span class="aide">Repère : niveau le plus élevé de la zone ; taille selon le nombre d'événements</span></p>
  <div class="histo" id="histo" role="group" aria-label="Événements dans le temps"></div><div class="ech" id="ech" aria-hidden="true"></div>
</section>
<div class="grille">
<section class="pan fil">
  <header><h2>Fil des événements</h2><button type="button" id="allread">Tout marquer lu</button><select id="tri" aria-label="Trier"><option value="t">Plus récents</option><option value="s">Plus graves</option></select></header>
  <div class="defile"><div class="tetelist"><span>Heure</span><span>Niv.</span><span>Événement</span><span>Zone</span><span>Source</span><span title="Nombre de sources">Srces</span></div>
  <div id="list">
{cartes}
  </div>
  <p class="vide" id="none" hidden>Aucun événement ne correspond aux filtres.</p></div>
</section>
{panneaux}
</div>
</div>
<aside class="fiche" id="fiche" aria-label="Événement sélectionné" aria-live="polite"></aside>
</section>"""


def table_sources(statut, tz) -> str:
    return f"""<div class="tblwrap"><table>
<thead><tr><th scope="col"></th><th scope="col">Source</th><th scope="col">Domaine</th><th scope="col" class="num">Art.</th><th scope="col">Dernier</th><th scope="col">Erreur</th></tr></thead>
<tbody>{lignes_sources(statut, tz)}</tbody></table></div>"""


def positions_zones(cfg) -> dict:
    return {**POSITIONS_ZONES, **{z: tuple(p) for z, p in cfg.get("carte", {}).items()}}


def render_html(cfg, an, evts, statut, rap, now, tz) -> str:
    g = cfg["general"]
    nloc = now.astimezone(tz)
    pos = positions_zones(cfg)
    vues = '<div class="vues">' + f'<button type="button" data-vue="0 0 {CARTE_W} {CARTE_H}" aria-pressed="true">Monde</button>' + "".join(
        f'<button type="button" data-vue="{cadrage([_proj(lo, la) for lo in (o, (o + e) / 2, e) for la in (s, n)], 0)}" aria-pressed="false">{t}</button>'
        for t, (o, s, e, n) in VUES) + "</div>"
    options = [("non-lu", "Non lus")] + ([("depeche", "Dépêches d'agence")] if any(s.get("agence") for s in cfg["sources"]) else [])
    facettes = (facette("n", "Niveau", [(str(n), f"N{n} {NIVEAUX[n].capitalize()}") for n in (4, 3, 2, 1)], "niveaux")
                + facette("x", "Afficher seulement", options)
                + facette("d", "Domaine", [(slug(d), phrase(d)) for d in cfg["domaines"]])
                + facette("z", "Zone", [(slug(z), z) for z in cfg["zones"]], "tri"))
    monde = carte_monde([lieu(z, *pos[z]) for z in cfg["zones"] if z in pos])
    panneaux = (panneau("Faits majeurs", "maj", "majeurs") + panneau("Dépêches d'agence", "x:depeche")
                + "".join(panneau(phrase(d), f"d:{slug(d)}") for d in cfg["domaines"]))
    seuils = cfg["niveaux"]
    return entete(cfg, f'{g["titre"].capitalize()} — {nloc:%d/%m %H:%M}', "veille", f' data-gen="{int(now.timestamp())}"') + f"""{barre(cfg, "veille", infos_maj(cfg, nloc, rap["tempo"], statut))}
<main>
{console_html(cfg, "Situation mondiale", facettes, monde, vues, panneaux, chr(10).join(carte(e, an, tz) for e in evts), "24")}
<section id="sources" class="panel page">
<h2>État des sources</h2>
{table_sources(statut, tz)}
<h2>Méthode</h2>
<p>Classement entièrement automatique par règles de mots-clés (config.toml), sans IA.
Niveaux : N4 ≥ {seuils["critique"]:g} · N3 ≥ {seuils["eleve"]:g} · N2 ≥ {seuils["modere"]:g} points.
Les mots trouvés dans le titre comptent double ; +1,5 point par source concordante ; mots de la liste de surveillance surlignés.
La gradation est indicative et ne remplace pas la lecture des articles.</p>
<p>Contenus © leurs éditeurs respectifs. Cette page n'affiche que les titres, de courts extraits et des liens vers les articles d'origine.
Fond de carte : Natural Earth (domaine public) ; frontières de fait, lignes contestées en pointillé. <a href="data.json">data.json</a></p>
</section>
</main>
<script src="app.js?v={version_statique()}" defer></script>
</body>
</html>
"""


def render_theatres(cfg, an, zevts, now, tz, statut=()) -> str:
    """Page « Intérêts français » : console des théâtres d'intérêt des armées, et tableau de situation."""
    g = cfg["general"]
    nloc = now.astimezone(tz)
    theatres = cfg.get("theatre", [])
    nom_court = {t["nom"]: phrase(t.get("court", t["nom"])) for t in theatres}
    d7, d3, d1 = now - timedelta(days=7), now - timedelta(hours=72), now - timedelta(hours=24)
    r7 = [e for e in zevts if e.date and e.date >= d7]
    secteurs = [z for z in cfg.get("secteur", []) if z.get("position")]
    gr = lambda z: z.get("theatre") or z.get("groupe")  # noqa: E731

    def th_de(e):
        return {an.groupe_de[z] for z in e.influence if z in an.groupe_de}

    def somme(lst, *cles):
        return sum(int(e.chiffres.get(k, 0)) for e in lst for k in cles)

    # ── carte : un écho par secteur, un cadrage par théâtre
    vues = f'<div class="vues"><button type="button" data-vue="0 0 {CARTE_W} {CARTE_H}" aria-pressed="true">Monde</button>'
    for t in theatres:
        pts = [_proj(z["position"][1], z["position"][0]) for z in secteurs if gr(z) == t["nom"]]
        if not pts:
            continue
        large = max(p[0] for p in pts) - min(p[0] for p in pts) > 0.6 * CARTE_W   # à cheval sur le 180e méridien : vue mondiale
        vb = f"0 0 {CARTE_W} {CARTE_H}" if large else cadrage(pts)
        vues += f'<button type="button" data-vue="{vb}" data-d="{slug(t["nom"])}" aria-pressed="false">{esc(nom_court[t["nom"]])}</button>'
    monde = carte_monde([lieu(z["nom"], *z["position"]) for z in secteurs])
    vues += "</div>"
    panneaux = (panneau("Points d'attention", "maj", "majeurs") + panneau("Forces françaises citées", "x:forces-fr")
                + "".join(panneau(nom_court[t["nom"]], f"d:{slug(t['nom'])}") for t in theatres))

    # ── tableau de situation et fiches
    lignes, fiches = "", ""
    par_secteur: dict[str, int] = {}
    for e in r7:
        for z in e.influence:
            par_secteur[z] = par_secteur.get(z, 0) + 1
    for t in theatres:
        nom = t["nom"]
        lst = sorted([e for e in r7 if nom in th_de(e)], key=lambda e: (-e.niveau, -e.score))
        n24 = sum(1 for e in lst if e.date >= d1)
        moy = (len(lst) - n24) / 6
        tend, tc = (("▲", "up") if n24 >= 2 and n24 > 1.5 * max(moy, 0.5) else ("▼", "down") if moy >= 1 and n24 < 0.5 * moy else ("=", "eq"))
        n3 = sum(1 for e in lst if e.niveau >= 3)
        cpt: dict[str, int] = {}
        for e in lst:
            for ty in e.types:
                cpt[ty] = cpt.get(ty, 0) + 1
        top = ", ".join(phrase(ty) for ty, _ in sorted(cpt.items(), key=lambda x: -x[1])[:2])
        tues, dm = somme(lst, "tués"), somme(lst, "drones", "missiles")
        lignes += (f'<tr><td><a href="#t-{slug(nom)}">{esc(nom_court[nom])}</a></td><td class="num">{n24}</td><td class="num">{len(lst)}</td>'
                   f'<td class="tend {tc}" title="24 h comparées à la moyenne quotidienne des 6 jours précédents ({moy:.1f})">{tend}</td>'
                   f'<td class="num{" c3" if n3 else ""}">{n3}</td><td class="num">{tues or "–"}</td><td class="num">{dm or "–"}</td><td class="g">{esc(top) or "–"}</td></tr>')

        def puces(role):
            return "".join(f'<span class="sect{" on" if par_secteur.get(z["nom"]) else ""}">{esc(z["nom"])} <b>{par_secteur.get(z["nom"], 0)}</b></span>'
                           for z in cfg.get("secteur", []) if gr(z) == nom and z.get("role", "cœur") == role)
        coeur, connexe = puces("cœur"), puces("connexe")
        fiches += (f'<details class="theatre" id="t-{slug(nom)}"><summary><b>{esc(phrase(nom))}</b>'
                   f'<span class="g">{len(lst)} sur 7 jours{f", dont {n3} de niveau N3 ou N4" if n3 else ""}</span></summary>'
                   + (f'<p><b>Dispositif français</b> {esc(t["dispositif"])}</p>' if t.get("dispositif") else "")
                   + (f'<p class="sects"><b>Cœur</b> {coeur}</p>' if coeur else "")
                   + (f'<p class="sects"><b>Connexes</b> {connexe}</p>' if connexe else "")
                   + f'<ul class="courte">{"".join(ligne_courte(e, tz, "%d/%m %H:%M") for e in lst[:6]) or "<li>Rien sur 7 jours.</li>"}</ul>'
                   f'<button type="button" class="goto" data-dom="{slug(nom)}">Ouvrir ce théâtre dans la console</button></details>')
    attention = sorted([e for e in zevts if e.date and e.date >= d3 and e.niveau >= 3], key=lambda e: (-e.niveau, -e.score))[:12]
    attention_html = "".join(ligne_courte(e, tz, "%d/%m %H:%M") for e in attention) or "<li>Aucun événement N3 ou plus sur 72 h.</li>"
    tuiles = [("tués", somme(r7, "tués")), ("blessés", somme(r7, "blessés")), ("otages ou enlevés", somme(r7, "otages")),
              ("drones", somme(r7, "drones")), ("missiles et roquettes", somme(r7, "missiles")), ("navires cités", somme(r7, "navires")),
              ("événements citant les forces françaises", sum(1 for e in r7 if e.forces_fr)),
              ("contrats ou montants", sum(1 for e in r7 if e.chiffres.get("montant_M")))]
    facettes = (facette("n", "Niveau", [(str(n), f"N{n} {NIVEAUX[n].capitalize()}") for n in (4, 3, 2, 1)], "niveaux")
                + facette("x", "Afficher seulement", [("non-lu", "Non lus"), ("forces-fr", "Forces françaises citées"), ("depeche", "Dépêches d'agence")])
                + facette("d", "Théâtre", [(slug(t["nom"]), nom_court[t["nom"]]) for t in theatres])
                + facette("ty", "Type", [(slug(t["nom"]), phrase(t["nom"])) for t in cfg.get("type", [])], "tri")
                + facette("z", "Secteur", [(slug(z["nom"]), z["nom"]) for z in cfg.get("secteur", [])], "tri"))
    return entete(cfg, f"Intérêts français — {nloc:%d/%m %H:%M}", "zones", f' data-gen="{int(now.timestamp())}"') + f"""{barre(cfg, "fr", infos_maj(cfg, nloc, etat_tempo(zevts, now, cfg), statut))}
<nav class="sous" aria-label="Sections"><a href="#console" data-tab="console">Carte et événements</a><a href="#theatres" data-tab="theatres">Situation par théâtre</a></nav>
<main>
{console_html(cfg, "Théâtres d'intérêt français", facettes, monde, vues, panneaux, chr(10).join(carte(e, an, tz, mode="defense") for e in zevts), "168")}
<section id="theatres" class="panel page">
<h2>Situation par théâtre</h2>
<div class="tblwrap"><table class="situ"><thead><tr><th scope="col">Théâtre</th><th scope="col" class="num">24 h</th><th scope="col" class="num">7 j</th><th scope="col">Tend.</th><th scope="col" class="num">N3+</th>
<th scope="col" class="num">Tués</th><th scope="col" class="num">Drones, missiles</th><th scope="col">Dominante</th></tr></thead><tbody>{lignes}</tbody></table></div>
<p class="g">Tendance : événements des 24 dernières heures comparés à la moyenne quotidienne des 6 jours précédents.</p>
<h2>Points d'attention, 72 heures</h2><ul class="courte">{attention_html}</ul>
<h2>Chiffres cités, 7 jours</h2><dl class="tuiles">{"".join(f"<div><dd>{n}</dd><dt>{esc(lib)}</dt></div>" for lib, n in tuiles)}</dl>
<p class="g">Ordres de grandeur extraits automatiquement des titres et résumés (valeur maximale par événement) : pas un bilan officiel.</p>
<h2>Théâtres</h2>{fiches}
<h2>Méthode</h2>
<p>Un article entre ici s'il cite un secteur de config.toml et s'il relève de la défense ou de la sécurité : type d'événement, mention des forces françaises
ou domaine Défense, Sécurité, Renseignement, Cyber ou BITD. Pour l'outre-mer, les faits divers sont écartés.
« Corroboré localement » : même fait rapporté par une source locale et une autre source.</p>
</section>
</main>
<script src="app.js?v={version_statique()}" defer></script>
</body>
</html>
"""


def render_selection(cfg, now, tz) -> str:
    """Page « Sélection » : coquille statique, remplie par app.js depuis le navigateur."""
    return entete(cfg, "Ma sélection", "selection") + f"""{barre(cfg, "selection")}
<main><section class="panel page on">
<h2>Ma sélection</h2>
<div class="recue" id="recue" hidden><span>Sélection reçue par lien : <b id="recuen">0</b> article(s).</span>
<button type="button" id="importer" class="primary">Ajouter à ma sélection</button><button type="button" id="ignorer">Ignorer</button></div>
<div class="seltools"><button type="button" id="partager" class="primary">Partager le briefing</button><button type="button" id="copierlien">Copier le lien</button>
<button type="button" id="copier">Copier en texte</button><button type="button" id="apercu">Aperçu</button><button type="button" id="vider">Tout vider</button>
<span class="g" id="selnb"></span><select id="seltri" aria-label="Tri"><option value="niveau">Tri : niveau</option><option value="date">Tri : date</option><option value="ajout">Tri : ordre d'ajout</option></select></div>
<div id="sel"></div>
<p class="vide" id="selempty" hidden>Ta sélection est vide. Touche ☆ sur un événement de la console pour l'ajouter ici.</p>
<p class="g">La sélection est enregistrée dans ce navigateur. Ouvre le lien du briefing sur un autre de tes appareils pour l'y retrouver.
Le lien reste valable au moins {JOURS_PARTAGE} jours.</p>
</section></main>
<script src="app.js?v={version_statique()}" defer></script>
</body>
</html>
"""


def render_briefing(cfg) -> str:
    """Page « Veille OSINT » reçue par les lecteurs : la sélection et les commentaires, rien d'autre. Coquille vide, remplie par le lien."""
    return entete(cfg, "Veille OSINT", "briefing", csp="connect-src 'self' blob:").replace("</head>", """<meta property="og:title" content="Veille OSINT">
<meta property="og:description" content="Sélection d'articles commentée">
</head>""") + f"""<main><section class="panel sit on"><article class="doc">
<h1>Veille OSINT</h1>
<div id="brief"></div>
<p class="vide" id="briefvide" hidden>Ce briefing est vide.</p>
<p id="briefajout" hidden><a href="selection.html">Ajouter à ma sélection</a></p>
</article></section></main>
<script src="app.js?v={version_statique()}" defer></script>
</body>
</html>
"""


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
# (manifeste et icônes sont fabriqués ici ; style, script et fond de carte sont copiés depuis assets/)

def _png(n: int) -> bytes:
    """Icône radar dessinée en pur Python (aucune bibliothèque)."""
    import math, struct, zlib
    c, R = (n - 1) / 2, n * 0.42
    G, D, BG = (79, 208, 138), (30, 74, 52), (9, 12, 11)
    blips = [(40, .55, (240, 148, 60)), (200, .75, (240, 82, 82)), (120, .3, G)]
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
    h = hashlib.sha1(VERROU_JS.encode())
    if ASSETS.is_dir():
        for f in sorted(ASSETS.iterdir()):
            if f.is_file():
                h.update(f.read_bytes())
    return h.hexdigest()[:10]


def ecrire_fichiers_statiques(dest: Path):
    (dest / "manifest.webmanifest").write_text(MANIFEST, encoding="utf-8")
    (dest / "icon-180.png").write_bytes(_png(180))
    (dest / "icon-512.png").write_bytes(_png(512))
    if ASSETS.is_dir():
        for f in ASSETS.iterdir():
            if f.is_file():
                shutil.copy2(f, dest / f.name)


MANIFEST = r'''{
  "name": "Veille stratégique",
  "short_name": "Veille",
  "start_url": "./",
  "scope": "./",
  "display": "standalone",
  "background_color": "#090c0b",
  "theme_color": "#090c0b",
  "icons": [
    { "src": "icon-180.png", "sizes": "180x180", "type": "image/png" },
    { "src": "icon-512.png", "sizes": "512x512", "type": "image/png" }
  ]
}
'''


# ═══════════════════════════════════════════════════════════ carte du monde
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


# ═══════════════════════════════════════════════════════════ main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", action="store_true", help="écrire aussi rapports/AAAA-MM-JJ.md")
    ap.add_argument("--fixtures", type=Path, help="lire les flux dans ce dossier (tests)")
    ap.add_argument("--now", help="date ISO simulée (tests)")
    ap.add_argument("--memoire", type=Path, help="data.json précédent à utiliser comme mémoire (tests)")
    ap.add_argument("--partage", type=Path, help="partage/tout.json précédent (tests)")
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
    memoire = charger_memoire(cfg, args.memoire) if (args.memoire or not args.fixtures) else {}
    depot = charger_partage(cfg, args.partage, bool(args.fixtures))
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
    if cfg["general"].get("mode", "veille") == "zones":
        # Site autonome : la page « Intérêts français » est la page d'accueil, rien d'autre n'est publié
        (PUBLIC / "index.html").write_text(render_theatres(cfg, an, zevts, now, tz, statut), encoding="utf-8")
    else:
        (PUBLIC / "index.html").write_text(render_html(cfg, an, evts, statut, rap, now, tz), encoding="utf-8")
        (PUBLIC / "selection.html").write_text(render_selection(cfg, now, tz), encoding="utf-8")
        for nom in ("b.html", "briefing.html"):   # briefing.html : adresse des liens envoyés avant le 29/12/2026
            (PUBLIC / nom).write_text(render_briefing(cfg), encoding="utf-8")
        publier_partage(cfg, evts + zevts, depot, now, PUBLIC / "partage")
        if cfg.get("secteur"):
            (PUBLIC / "zones.html").write_text(render_theatres(cfg, an, zevts, now, tz, statut), encoding="utf-8")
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
            if f.name not in ("b.html", "briefing.html"):
                f.write_text(page_verrou(chiffrer(f.read_text(encoding="utf-8")), now), encoding="utf-8")
        f = PUBLIC / "data.json"
        f.write_text(chiffrer(f.read_text(encoding="utf-8")), encoding="utf-8")
        (PUBLIC / "rapport.md").unlink()
        (PUBLIC / "verrou.js").write_text(VERROU_JS, encoding="utf-8")

    print(f"\n{len(articles)} articles → {len(evts)} événements · 24 h : {rap['total']} · état {rap['etat']} "
          f"· N4={rap['par_niveau'][4]} N3={rap['par_niveau'][3]}")


if __name__ == "__main__":
    main()
