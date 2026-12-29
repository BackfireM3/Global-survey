/* VEILLE STRATÉGIQUE — interactions (console, carte, panneaux, sélection, briefing).
   Seule requête réseau : le fond de carte du site (fond-carte.json). Tout le reste demeure dans le navigateur. */
(function () {
  "use strict";
  document.documentElement.classList.add("js");

  var $ = function (s) { return document.querySelector(s); };
  var $$ = function (s) { return Array.prototype.slice.call(document.querySelectorAll(s)); };
  var PAGE = document.body.getAttribute("data-page") || "veille";
  var NIV = { 4: "Critique", 3: "Élevé", 2: "Modéré", 1: "Info" };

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
    b.textContent = "Données vieilles de " + Math.floor(h) + " h : la mise à jour automatique a du retard.";
    var m = document.querySelector("main"); m.parentNode.insertBefore(b, m);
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

  /* ══════════════════════ PAGES CONSOLE (veille globale et intérêts français) ══════════════════════ */

  var GEN = +document.body.getAttribute("data-gen") || Date.now() / 1000;
  var ETROIT = window.matchMedia("(max-width: 1000px)");

  /* ——— onglets ——— */
  var tabs = $$("a[data-tab]"), panneaux = $$(".panel");
  function show(id) {
    var cible = document.getElementById(id), p = cible && cible.closest(".panel") || panneaux[0];
    panneaux.forEach(function (x) { x.classList.toggle("on", x === p); });
    tabs.forEach(function (t) { t.classList.toggle("on", t.getAttribute("data-tab") === p.id); });
    document.body.setAttribute("data-vue", p.id);
    if (cible && cible !== p) { if (cible.tagName === "DETAILS") cible.open = true; cible.scrollIntoView(); }
    else window.scrollTo(0, 0);
  }
  tabs.forEach(function (t) {
    t.addEventListener("click", function (ev) {
      ev.preventDefault();
      var id = t.getAttribute("data-tab");
      history.replaceState(null, "", "#" + id); show(id);
    });
  });
  function depuisAdresse() { var h = location.hash.slice(1); show(h === "rapport" || h === "sitrep" || h === "fil" ? "console" : h || "console"); }
  window.addEventListener("hashchange", depuisAdresse);
  (function () {        // heure de Paris et UTC, à la minute
    var h = $("#horloge"); if (!h) return;
    function f(z) { return new Date().toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit", timeZone: z }); }
    function maj() { h.textContent = f("Europe/Paris") + " Paris  " + f("UTC") + " UTC"; } maj(); setInterval(maj, 10000);
  })();

  /* ——— carte du monde : fond vectoriel sur canvas, échos en boutons par-dessus ——— */
  var fonds = {};
  function chargerFond(url) {
    return fonds[url] || (fonds[url] = fetch(url).then(function (r) { if (!r.ok) throw r.status; return r.json(); }).then(function (f) {
      f.p = {}; Object.keys(f.couches).forEach(function (k) { f.p[k] = new Path2D(f.couches[k]); });
      return f;
    }));
  }
  function creerCarte(box, choisir) {
    var W = +box.getAttribute("data-w"), H = +box.getAttribute("data-h"), cv = box.querySelector("canvas"), cx = cv.getContext("2d");
    var calque = box.querySelector(".echos-carte"), volet = box.parentNode.querySelector(".volet");
    var fond = null, points = [], actif = "", v = { x: 0, y: 0, w: 1e6 }, net = null, attente = 0, prevu = 0;
    var css = getComputedStyle(box), T = {};
    ["mer", "p1", "p2", "p3", "p4", "terre", "glace", "eau", "fleuve", "ville", "cote", "halo", "front", "grille", "pays", "capitale", "nommer"]
      .forEach(function (k) { T[k] = css.getPropertyValue("--c-" + k).trim(); });
    function larg() { return box.clientWidth; }
    function haut() { return box.clientHeight; }
    /* largeur masquée par les filtres posés sur la carte, et vue la plus large possible */
    function cache() { return volet && getComputedStyle(volet).position === "absolute" ? volet.offsetWidth + 12 : 0; }
    function wMax() { return Math.max(W * larg() / (larg() - cache()), H * larg() / haut()); }
    function loin() { return v.w >= wMax() - .5; }
    function borner() {
      v.w = Math.max(W / 14, Math.min(wMax(), v.w));
      box.style.touchAction = loin() ? "pan-y" : "none";   // monde entier : le doigt fait défiler la page
      var k = v.w / larg(), c = cache() * k, vh = haut() * k, util = v.w - c;
      v.x = util >= W ? -c - (util - W) / 2 : Math.max(-c, Math.min(W - v.w, v.x));
      v.y = vh >= H ? (H - vh) / 2 : Math.max(0, Math.min(H - vh, v.y));
    }
    function ecran(x, y) { var k = larg() / v.w; return [(x - v.x) * k, (y - v.y) * k]; }
    /* pendant un geste, on déplace la dernière image nette ; le dessin complet suit dès l'arrêt */
    function brouillon() {
      if (!net) return;
      var k = net.v.w / v.w, e = cv.width / v.w;
      cx.setTransform(1, 0, 0, 1, 0, 0); cx.clearRect(0, 0, cv.width, cv.height);
      cx.drawImage(net.img, (net.v.x - v.x) * e, (net.v.y - v.y) * e, cv.width * k, cv.height * k);
      placer();
    }
    function dessiner() {
      if (!larg() || !fond) return;
      var r = Math.min(2, window.devicePixelRatio || 1), l = larg(), h = haut();
      if (cv.width !== Math.round(l * r) || cv.height !== Math.round(h * r)) { cv.width = Math.round(l * r); cv.height = Math.round(h * r); }
      var px = fond.k * v.w / l, z = Math.max(1, wMax() / v.w), p = fond.p;      // px : un pixel d'écran, en unités du fond
      function trait(c, e, a, d) { cx.strokeStyle = c; cx.lineWidth = e * px; cx.globalAlpha = a || 1; cx.setLineDash((d || []).map(function (q) { return q * px; })); }
      cx.setTransform(1, 0, 0, 1, 0, 0); cx.clearRect(0, 0, cv.width, cv.height);
      var e = r * l / v.w;
      cx.save();
      cx.setTransform(e / fond.k, 0, 0, e / fond.k, -v.x * e, -v.y * e);
      cx.lineJoin = "round";
      cx.fillStyle = T.mer; cx.fill(p.cadre); cx.clip(p.cadre);
      ["p1", "p2", "p3", "p4"].forEach(function (c) { cx.fillStyle = T[c]; cx.fill(p[c], "evenodd"); });
      trait(T.grille, .6); cx.stroke(p.grille);
      [[10, .05], [5.5, .1], [2.6, .2]].forEach(function (q) { trait(T.halo, q[0], q[1]); cx.stroke(p.terre); });
      cx.globalAlpha = 1; cx.fillStyle = T.terre; cx.fill(p.terre, "evenodd");
      cx.fillStyle = T.glace; cx.fill(p.glace, "evenodd");
      if (z > 1.8) { cx.globalAlpha = .6; cx.fillStyle = T.ville; cx.fill(p.villes, "evenodd"); }
      trait(T.fleuve, z > 2.5 ? .9 : .5); cx.stroke(p.fleuves);
      cx.globalAlpha = 1; cx.fillStyle = T.eau; cx.fill(p.lacs, "evenodd");
      trait(T.front, .7); cx.stroke(p.front);
      trait(T.front, .8, 1, [3, 2.5]); cx.stroke(p.litige);
      trait(T.cote, .75); cx.stroke(p.terre);
      cx.restore();
      cx.setLineDash([]); trait(T.grille, 0); cx.lineWidth = r; cx.globalAlpha = 1;
      cx.setTransform(e / fond.k, 0, 0, e / fond.k, -v.x * e, -v.y * e); cx.lineWidth = px; cx.stroke(p.cadre);
      placer();
      noms(r, z);
      net = { v: { x: v.x, y: v.y, w: v.w }, img: document.createElement("canvas") };
      net.img.width = cv.width; net.img.height = cv.height; net.img.getContext("2d").drawImage(cv, 0, 0);
    }
    /* noms : les échos d'abord, puis pays, capitales et mers là où il reste de la place */
    var pris = [];
    function libre(b) {
      if (b[0] < cache() + 2 || b[1] < 2 || b[2] > larg() - 2 || b[3] > haut() - 2) return false;
      return !pris.some(function (o) { return !(b[2] < o[0] || b[0] > o[2] || b[3] < o[1] || b[1] > o[3]); });
    }
    function noms(r, z) {
      cx.setTransform(r, 0, 0, r, 0, 0); cx.textBaseline = "middle";
      var police = css.getPropertyValue("--mono"), petit = larg() < 560;
      function ecrire(nom, x, y, taille, style, coul, point) {
        cx.font = style + " " + taille + "px " + police;
        var q = ecran(x, y), w = cx.measureText(nom).width, x0 = point ? q[0] + 6 : q[0] - w / 2;
        var b = [x0 - 4, q[1] - taille * .7, x0 + w + 4, q[1] + taille * .7];
        if (point) b[0] -= 8;
        if (!libre(b)) return;
        pris.push(b);
        cx.lineWidth = 3; cx.strokeStyle = T.nommer; cx.globalAlpha = .55; cx.strokeText(nom, x0, q[1]); cx.globalAlpha = 1;
        cx.fillStyle = coul; cx.fillText(nom, x0, q[1]);
        if (point) { cx.beginPath(); cx.arc(q[0], q[1], 1.7, 0, 7); cx.fill(); }
      }
      if (petit && z < 1.5) return;
      fond.pays.forEach(function (n) { if (n[3] <= z) ecrire(n[0].toUpperCase(), n[1], n[2], z > 3 ? 11 : 10, "500", T.pays); });
      if (z >= 2.2) fond.villes.forEach(function (n) { if (n[3] <= z) ecrire(n[0], n[1], n[2], 10.5, "400", T.capitale, true); });
      fond.mers.forEach(function (n) { if (n[3] <= z) ecrire(n[0].toUpperCase(), n[1], n[2], 10, "italic 400", T.capitale); });
    }
    function placer() {
      pris = [];
      var ordre = points.slice().sort(function (a, b) { return (b.s === actif) - (a.s === actif) || b.m - a.m || b.c - a.c; });
      ordre.forEach(function (p) {
        var q = ecran(p.x, p.y), hors = q[0] < -20 || q[1] < -20 || q[0] > larg() + 20 || q[1] > haut() + 20;
        p.el.hidden = hors; if (hors) return;
        p.el.style.left = 100 * q[0] / larg() + "%"; p.el.style.top = 100 * q[1] / haut() + "%";   // en % : reste juste à l'impression
        p.q = q; pris.push([q[0] - p.r, q[1] - p.r, q[0] + p.r, q[1] + p.r]);
      });
      var petit = larg() < 560, n = 0;
      ordre.forEach(function (p) {
        if (!p.q || p.el.hidden) return;
        var w = (p.n.length + String(p.c).length + 1) * 6.7 + 4, pose = "";
        if (n < (petit ? 5 : 40)) ["d", "g", "b"].some(function (c) {
          var x0 = c === "d" ? p.q[0] + p.r + 3 : c === "g" ? p.q[0] - p.r - 3 - w : p.q[0] - w / 2, y0 = c === "b" ? p.q[1] + p.r + 9 : p.q[1];
          var b = [x0, y0 - 8, x0 + w, y0 + 8]; if (!libre(b)) return false;
          pris.push(b); pose = c; n++; return true;
        });
        p.el.setAttribute("data-pose", pose);
      });
    }
    function geste() {
      if (!prevu) prevu = requestAnimationFrame(function () { prevu = 0; brouillon(); });
      clearTimeout(attente); attente = setTimeout(dessiner, 140);
    }
    function zoomer(f, cxp, cyp) {
      var l = larg(), k = v.w / l, x = v.x + cxp * k, y = v.y + cyp * k;
      v.w = Math.max(W / 14, Math.min(wMax(), v.w / f)); k = v.w / l;
      v.x = x - cxp * k; v.y = y - cyp * k; borner(); geste();
    }
    function cadrer(vb) {
      var l = larg() || 1, u = l - cache(), k = Math.max(vb[2] / u, vb[3] / haut());
      v = { w: k * l, x: vb[0] + vb[2] / 2 - k * (cache() + u / 2), y: vb[1] + vb[3] / 2 - k * haut() / 2 }; borner(); dessiner();
    }
      var doigts = {}, bouge = 0;
      box.addEventListener("wheel", function (e) {
        if (e.deltaY > 0 && loin()) return;                       // déjà au monde entier : la page défile
        e.preventDefault(); var b = box.getBoundingClientRect(); zoomer(Math.exp(-e.deltaY * .0018), e.clientX - b.left, e.clientY - b.top);
      }, { passive: false });
      box.addEventListener("pointerdown", function (e) { if (e.target.closest(".zoomeur")) return; doigts[e.pointerId] = [e.clientX, e.clientY]; bouge = 0; });
      window.addEventListener("pointermove", function (e) {
        var d = doigts[e.pointerId]; if (!d) return;
        var ids = Object.keys(doigts), k = v.w / larg(), dx = e.clientX - d[0], dy = e.clientY - d[1];
        if (ids.length === 2) {
          var o = doigts[ids[0] === String(e.pointerId) ? ids[1] : ids[0]], b = box.getBoundingClientRect();
          var avant = Math.hypot(d[0] - o[0], d[1] - o[1]), apres = Math.hypot(e.clientX - o[0], e.clientY - o[1]);
          zoomer(apres / (avant || 1), (e.clientX + o[0]) / 2 - b.left, (e.clientY + o[1]) / 2 - b.top);
        } else { v.x -= dx * k; v.y -= dy * k; borner(); geste(); }
        bouge += Math.abs(dx) + Math.abs(dy); doigts[e.pointerId] = [e.clientX, e.clientY];
      });
      ["pointerup", "pointercancel"].forEach(function (n) { window.addEventListener(n, function (e) { delete doigts[e.pointerId]; }); });
      box.addEventListener("click", function (e) { if (bouge > 6) { e.stopPropagation(); e.preventDefault(); bouge = 0; } }, true);
      box.addEventListener("dblclick", function (e) { if (e.target.closest("button")) return; var b = box.getBoundingClientRect(); zoomer(2, e.clientX - b.left, e.clientY - b.top); });
      box.querySelectorAll("[data-zoom]").forEach(function (b) {
        b.addEventListener("click", function () { var s = +b.getAttribute("data-zoom"); if (s) zoomer(s > 0 ? 1.7 : 1 / 1.7, (larg() + cache()) / 2, haut() / 2); else cadrer([0, 0, W, H]); });
      });
    new ResizeObserver(function () { if (larg()) { borner(); dessiner(); } }).observe(box);
    chargerFond(box.getAttribute("data-fond")).then(function (f) { fond = f; borner(); dessiner(); },
                                                    function () { box.classList.add("sans-fond"); placer(); });
    return {
      cadrer: cadrer,
      points: function (liste, sel) {
        calque.textContent = ""; actif = sel;
        points = liste.map(function (p) {
          var b = document.createElement("button"), i = document.createElement("i"), t = document.createElement("span");
          b.type = "button"; b.setAttribute("aria-pressed", p.s === sel ? "true" : "false"); b.addEventListener("click", function () { choisir(p.s); });
          b.className = "echo-carte n" + p.m; b.title = p.n + " : " + p.c + " événement" + (p.c > 1 ? "s" : "") + ", niveau maximal N" + p.m;
          p.r = Math.min(20, 5.5 + 2.4 * Math.sqrt(p.c)); i.style.width = i.style.height = 2 * p.r + "px"; i.style.backgroundImage = "conic-gradient(" + anneau(p.d) + ")"; i.appendChild(document.createElement("u")); b.style.setProperty("--r", p.r + "px");
          t.textContent = p.n + " " + p.c; b.appendChild(i); b.appendChild(t); calque.appendChild(b); p.el = b;
          return p;
        });
        if (net) dessiner(); else if (larg()) placer();
      }
    };
  }
  function anneau(d) {        // { domaine : nombre } → secteurs de couleur
    var cles = Object.keys(d), tot = cles.reduce(function (a, k) { return a + d[k]; }, 0), t = 0;
    return cles.map(function (k) { var a = t; t += 360 * d[k] / tot; return "var(--dm-" + k + ", var(--n1)) " + a.toFixed(1) + "deg " + t.toFixed(1) + "deg"; }).join(",") || "var(--n1) 0deg 360deg";
  }

  /* ——— articles lus ——— */
  var lus = new Set(load("veille.lus", []));
  function sauverLus() { save("veille.lus", Array.from(lus).slice(-4000)); }
  function markRead(el) { lus.add(el.getAttribute("data-id")); el.classList.add("lu"); sauverLus(); }

  function fold(s) { return s.toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, ""); }
  function mots(el, k) { return (el.getAttribute(k) || "").split(" ").filter(Boolean); }
  var items = $$("#list .evt").map(function (el) {
    var id = el.getAttribute("data-id");
    if (lus.has(id)) el.classList.add("lu");
    return { el: el, id: id, t: +el.getAttribute("data-t"), s: +el.getAttribute("data-s"), n: el.getAttribute("data-n"), dm: mots(el, "data-dm"),
             v: { n: [el.getAttribute("data-n")], d: mots(el, "data-d"), z: mots(el, "data-z"), ty: mots(el, "data-ty"), x: mots(el, "data-x") } };
  });
  var parId = {}; items.forEach(function (i) { parId[i.id] = i; });

  /* ——— bouton ☆ : ajouter / retirer de la sélection ——— */
  function textes(el, s) { return Array.prototype.map.call(el.querySelectorAll(s), function (x) { return x.textContent; }); }
  function cardData(el) {
    var a = el.querySelector("h3 a");
    return {
      id: el.getAttribute("data-id"), titre: a.textContent.trim(), lien: a.href, source: el.querySelector(".src").textContent,
      niveau: +el.getAttribute("data-n") || 1, t: +el.getAttribute("data-t") || 0,
      domaines: textes(el, ".tags .cat"), zones: textes(el, ".tags .zone"),
      extrait: el.querySelector(".ext").textContent.trim(), detail: (el.querySelector(".det") || {}).textContent || "",
      echos: Array.prototype.slice.call(el.querySelectorAll(".echos li"), 0, 3).map(function (li) {
        var x = li.querySelector("a"); return [x.textContent.trim(), li.querySelector(".src").textContent, x.href]; }),
      note: "", ajoute: Date.now()
    };
  }
  /* un même fait peut être regroupé sous une autre source d'un onglet à l'autre :
     on compare aussi les liens des sources concordantes */
  function memeArticle(s, c) {
    if (s.id === c.getAttribute("data-id")) return true;
    if (!c._liens) c._liens = Array.prototype.map.call(c.querySelectorAll("h3 a, .echos li a"), function (x) { return x.href; });
    return c._liens.indexOf(s.lien) !== -1 || (s.echos || []).some(function (x) { return x[2] === c._liens[0]; });
  }
  function dansSel(el) { return getSel().find(function (s) { return memeArticle(s, el); }); }
  function refreshStars() {
    var sel = getSel();
    items.forEach(function (i) {
      var on = sel.length > 0 && sel.some(function (s) { return memeArticle(s, i.el); }), b = i.el.querySelector(".star");
      if ((b.getAttribute("aria-pressed") === "true") === on) return;
      b.setAttribute("aria-pressed", on ? "true" : "false"); b.textContent = on ? "★" : "☆";
      b.title = on ? "Retirer de ma sélection" : "Ajouter à ma sélection";
    });
  }
  function basculer(el) {
    var sel = getSel(), n = sel.length;
    sel = sel.filter(function (s) { return !memeArticle(s, el); });
    if (sel.length < n) toast("Retiré de ma sélection");
    else { sel.push(cardData(el)); toast("Ajouté à ma sélection (" + sel.length + ")"); }
    setSel(sel); refreshStars();
  }
  refreshStars();
  function suivreSel() { refreshStars(); updateCount(); }
  window.addEventListener("storage", function (e) { if (e.key === SEL_KEY) suivreSel(); });
  window.addEventListener("pageshow", suivreSel);   // retour arrière : page gardée en mémoire par Safari

  /* ——— état de la console ——— */
  var CLE = "console." + PAGE, liste = $("#list"), q = $("#q"), tri = $("#tri"), fiche = $("#fiche");
  var etat = load(CLE, null) || { per: $("[data-per][aria-pressed=true]").getAttribute("data-per"), f: {}, tri: "t" };
  var choisi = null, tranche = null, visibles = [];
  var facettes = $$(".facette").map(function (s) {
    var k = s.getAttribute("data-f");
    etat.f[k] = etat.f[k] || [];
    return { k: k, el: s, ul: s.querySelector("ul"), trie: s.classList.contains("tri"), tout: false,
             vals: Array.prototype.map.call(s.querySelectorAll("button"), function (b) {
               return { v: b.getAttribute("data-v"), b: b, li: b.parentNode, n: b.querySelector("b"), u: b.querySelector("u") }; }) };
  });
  tri.value = etat.tri;

  function depuis() { return GEN - (+etat.per) * 3600; }
  function ouiX(i, v) { return v === "non-lu" ? !lus.has(i.id) : i.v.x.indexOf(v) !== -1; }
  function rate(i, k) {       // vrai si l'événement échoue au filtre k ; valeurs d'un même filtre : « ou », sauf options : « et »
    var c = etat.f[k]; if (!c.length) return false;
    if (k === "x") return !c.every(function (v) { return ouiX(i, v); });
    return !c.some(function (v) { return i.v[k].indexOf(v) !== -1; });
  }

  function appliquer() {
    var texte = fold(q.value.trim()), min = depuis(), cpt = {}, temps = [];
    facettes.forEach(function (f) { cpt[f.k] = {}; });
    visibles = [];
    items.forEach(function (i) {
      var ok = i.t >= min && (!texte || (i.txt || (i.txt = fold(i.el.textContent))).indexOf(texte) !== -1);
      var echecs = ok ? facettes.filter(function (f) { return rate(i, f.k); }) : [];
      if (ok && !echecs.length) temps.push(i);
      var dans = !tranche || i.t >= tranche[0] && i.t < tranche[1];
      if (ok && dans && echecs.length < 2) facettes.forEach(function (f) {
        if (echecs.length && echecs[0] !== f) return;
        if (f.k === "x") { if (!echecs.length) f.vals.forEach(function (x) { if (ouiX(i, x.v)) cpt.x[x.v] = (cpt.x[x.v] || 0) + 1; }); }
        else i.v[f.k].forEach(function (v) { cpt[f.k][v] = (cpt[f.k][v] || 0) + 1; });
      });
      var vu = ok && dans && !echecs.length;
      if (vu) visibles.push(i);
      if (i.el.hidden === vu) i.el.hidden = !vu;
    });
    facettes.forEach(function (f) {
      var c = cpt[f.k], max = Math.max.apply(null, f.vals.map(function (x) { return c[x.v] || 0; }).concat(1));
      var ordre = f.trie ? f.vals.slice().sort(function (a, b) { return (c[b.v] || 0) - (c[a.v] || 0); }) : f.vals, rang = 0;
      ordre.forEach(function (x) {
        var n = c[x.v] || 0, on = etat.f[f.k].indexOf(x.v) !== -1;
        x.n.textContent = n; x.u.style.width = 100 * n / max + "%"; x.b.setAttribute("aria-pressed", on ? "true" : "false");
        x.li.hidden = !on && (f.trie && (!n || !f.tout && rang >= 8)); if (n) rang++;
        if (f.trie) f.ul.appendChild(x.li);
      });
      if (f.trie) {
        if (!f.plus) { f.plus = document.createElement("button"); f.plus.type = "button"; f.plus.className = "lien"; f.el.appendChild(f.plus);
          f.plus.addEventListener("click", function () { f.tout = !f.tout; appliquer(); }); }
        f.plus.hidden = rang <= 8; f.plus.textContent = f.tout ? "Réduire" : "Voir les " + rang;
      }
    });
    var n = visibles.length, filtre = tranche || texte || facettes.some(function (f) { return etat.f[f.k].length; });
    $("#count").textContent = n + " événement" + (n > 1 ? "s" : "") + (tranche ? ", " + heure(tranche[0]) + " à " + heure(tranche[2]) : "");
    $("#none").hidden = n !== 0; $("#raz").hidden = !filtre;
    document.body.setAttribute("data-per", etat.per);
    $$("[data-per][aria-pressed]").forEach(function (b) { b.setAttribute("aria-pressed", b.getAttribute("data-per") === etat.per ? "true" : "false"); });
    frise(temps); echos(); remplir();
    if (!choisi || choisi.el.hidden) choisir(ETROIT.matches ? null : visibles.slice().sort(grave)[0] || null);
    save(CLE, etat);
  }
  function grave(a, b) { return b.n - a.n || b.s - a.s || b.t - a.t; }
  function trier() {
    items.sort(etat.tri === "s" ? grave : function (a, b) { return b.t - a.t; });
    var d = document.createDocumentFragment(); items.forEach(function (i) { d.appendChild(i.el); }); liste.appendChild(d);
    if (choisi && ETROIT.matches) choisi.el.after(fiche);
  }
  function heure(t) { return fmtDate(t); }

  /* ——— frise : une colonne par tranche horaire, empilée par niveau ——— */
  function frise(evts) {
    var nb = etat.per === "168" ? 28 : 24, pas = +etat.per * 3600 / nb, t0 = depuis(), cols = [], max = 1, h = $("#histo");
    for (var k = 0; k < nb; k++) cols.push([0, 0, 0, 0, 0]);
    evts.forEach(function (i) { var c = cols[Math.min(nb - 1, Math.max(0, Math.floor((i.t - t0) / pas)))]; c[i.n]++; c[0]++; max = Math.max(max, c[0]); });
    h.textContent = "";
    cols.forEach(function (c, k) {
      var b = document.createElement("button"), a = t0 + k * pas; b.type = "button";
      b.title = heure(a) + " à " + heure(a + pas) + " : " + c[0]; b.setAttribute("aria-label", b.title);
      b.setAttribute("aria-pressed", tranche && Math.abs(tranche[0] - a) < 1 ? "true" : "false"); b.disabled = !c[0];
      [1, 2, 3, 4].forEach(function (n) { if (!c[n]) return; var i = document.createElement("i"); i.className = "n" + n; i.style.height = 100 * c[n] / max + "%"; b.appendChild(i); });
      b.addEventListener("click", function () { tranche = b.getAttribute("aria-pressed") === "true" ? null : [a, k === nb - 1 ? a + pas + 7200 : a + pas, a + pas]; appliquer(); });
      h.appendChild(b);
    });
    var e = $("#ech"); e.textContent = "";
    for (k = 0; k <= 4; k++) { var s = document.createElement("span"), t = fmtDate(t0 + k * nb / 4 * pas); s.textContent = etat.per === "24" ? t.slice(6) : t.slice(0, 5); e.appendChild(s); }
  }

  /* ——— échos de la carte : un par zone citée ——— */
  var monde = $("#console .monde"), LIEUX = JSON.parse(monde.getAttribute("data-lieux"));
  var carte = creerCarte(monde, function (z) { etat.f.z = etat.f.z.length === 1 && etat.f.z[0] === z ? [] : [z]; appliquer(); });
  function echos() {
    var c = {}, m = {}, d = {};
    visibles.forEach(function (i) { i.v.z.forEach(function (z) {
      c[z] = (c[z] || 0) + 1; m[z] = Math.max(m[z] || 0, +i.n); d[z] = d[z] || {};
      i.dm.forEach(function (k) { d[z][k] = (d[z][k] || 0) + 1; }); }); });
    carte.points(LIEUX.filter(function (l) { return c[l.s]; }).map(function (l) { return { s: l.s, n: l.n, x: l.x, y: l.y, c: c[l.s], m: m[l.s], d: d[l.s] }; }),
                 etat.f.z.length === 1 ? etat.f.z[0] : "");
  }
  var vues = $$("[data-vue]").filter(function (b) { return b !== document.body; });
  function voir(b) {
    vues.forEach(function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
    carte.cadrer(b.getAttribute("data-vue").split(" ").map(Number));
  }
  vues.forEach(function (b) {
    b.addEventListener("click", function () {
      voir(b);
      if (PAGE === "zones") { var d = b.getAttribute("data-d"); etat.f.d = d ? [d] : []; etat.f.z = []; appliquer(); }   // un théâtre : cadre et filtre
    });
  });
  function vueDe(d) { return vues.filter(function (b) { return b.getAttribute("data-d") === d; })[0] || vues[0]; }

  /* ——— panneaux : les événements visibles, rangés par sujet ——— */
  var PANS = $$("[data-pan]").map(function (p) { var f = p.getAttribute("data-pan").split(":"); return { el: p, k: f[0], v: f[1], ul: p.querySelector("ul"), n: p.querySelector(".cpt") }; });
  function remplir() {
    var jour = fmtDate(GEN).slice(0, 5);
    PANS.forEach(function (p) {
      var l = visibles.filter(function (i) { return p.k === "maj" ? i.n >= 3 : i.v[p.k].indexOf(p.v) !== -1; });
      if (p.k === "maj") l.sort(grave); else l.sort(function (a, b) { return b.t - a.t; });
      if (p.ul.contains(fiche)) $("#console").appendChild(fiche);
      p.n.textContent = l.length; p.el.classList.toggle("creux", !l.length); p.ul.textContent = "";
      if (!l.length) { p.ul.appendChild(el("li", "vide", "Aucun événement sur la période.")); return; }
      l.slice(0, 40).forEach(function (i) {
        var li = el("li", "n" + i.n + (choisi === i ? " sel" : "")), h = el("div", "ligne"), d = fmtDate(i.t), b = el("button", "lien", i.el.querySelector("h3 a").textContent);
        h.appendChild(el("b", "niv", "N" + i.n)); h.appendChild(el("span", "srce", i.el.querySelector(".src").textContent));
        i.dm.forEach(function (k) { var s = el("i", "pt"); s.setAttribute("data-dm", k); h.appendChild(s); });
        h.appendChild(el("time", null, d.slice(0, 5) === jour ? d.slice(6) : d)); li.setAttribute("data-i", i.id);
        b.type = "button"; b.addEventListener("click", function () { choisir(i, li); });
        li.appendChild(h); li.appendChild(b); p.ul.appendChild(li);
      });
    });
  }
  function marquer() { $$(".flux .sel").forEach(function (x) { x.classList.remove("sel"); }); if (choisi) $$('.flux [data-i="' + choisi.id + '"]').forEach(function (x) { x.classList.add("sel"); }); }

  /* ——— fiche de l'événement choisi ——— */
  function el(tag, cls, txt) { var e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }
  function bloc(titre) { var b = el("section", "bloc"); if (titre) b.appendChild(el("h2", null, titre)); fiche.appendChild(b); return b; }
  function choisir(i, sous) {        // sous : sur téléphone, la fiche s'ouvre sous l'élément touché
    if (choisi) { choisi.el.classList.remove("sel"); choisi.el.removeAttribute("aria-current"); }
    choisi = i; fiche.textContent = ""; fiche.hidden = !i && ETROIT.matches;
    marquer();
    if (!i) { if (!ETROIT.matches) fiche.appendChild(el("p", "vide", "Choisis un événement pour voir son détail.")); return; }
    var c = i.el, a = c.querySelector("h3 a"), d = cardData(c);
    c.classList.add("sel"); c.setAttribute("aria-current", "true");
    if (ETROIT.matches) (sous || c).after(fiche);
    var b = bloc(), p = el("p"); p.appendChild(el("b", "c" + i.n, "N" + i.n + " " + NIV[i.n])); p.appendChild(el("span", "g", " score " + i.s)); b.appendChild(p);
    b.appendChild(el("h3", null, a.textContent));
    var texte = d.detail || d.extrait; if (texte) b.appendChild(el("p", "g extrait", texte));
    var act = el("div", "act"), o = el("a", "bouton primary", "Ouvrir l'article"); o.href = a.href; o.target = "_blank"; o.rel = "noopener noreferrer";
    o.addEventListener("click", function () { markRead(c); });
    var st = el("button", null, dansSel(c) ? "Retirer de la sélection" : "Sélectionner"); st.type = "button";
    st.addEventListener("click", function () { basculer(c); choisir(i); });
    act.appendChild(o); act.appendChild(st); b.appendChild(act);

    var dl = el("dl"), marques = textes(c, ".tags .tag:not(.cat):not(.typ):not(.zone)");
    [["Heure", fmtDate(i.t)], ["Source", d.source], [d.zones.length > 1 ? "Zones" : "Zone", d.zones.join(", ")],
     [PAGE === "zones" ? "Théâtre" : "Domaine", d.domaines.join(", ")], ["Type", textes(c, ".tags .typ").join(", ")],
     ["Chiffres cités", (c.getAttribute("data-c") || "").split("|").join(", ")], ["Repères", marques.join(", ")]].forEach(function (x) {
      if (x[1]) { dl.appendChild(el("dt", null, x[0])); dl.appendChild(el("dd", null, x[1])); } });
    bloc().appendChild(dl);

    var r = textes(c, ".regles li"), u;
    if (r.length || d.echos.length) {
      u = el("ul", "rel"); r.forEach(function (x) { u.appendChild(el("li", null, x)); });
      var ne = c.querySelectorAll(".echos li").length; if (ne) u.appendChild(el("li", null, ne + " source" + (ne > 1 ? "s" : "") + " concordante" + (ne > 1 ? "s" : "")));
      bloc("Pourquoi ce niveau").appendChild(u);
    }
    if (c.querySelector(".echos li")) {
      u = c.querySelector(".echos").cloneNode(true); u.className = "rel"; bloc("Sources concordantes").appendChild(u);
    }
    var voisins = items.filter(function (x) { return x !== i && x.t >= GEN - 86400 && x.v.z.some(function (z) { return i.v.z.indexOf(z) !== -1; }); }).sort(grave).slice(0, 5);
    if (voisins.length) {
      u = el("ul", "rel");
      voisins.forEach(function (x) {
        var li = el("li"), l = el("button", "lien", x.el.querySelector("h3 a").textContent); l.type = "button";
        l.addEventListener("click", function () { if (x.el.hidden) { etat.f = {}; facettes.forEach(function (f) { etat.f[f.k] = []; }); tranche = null; q.value = ""; choisi = x; appliquer(); } choisir(x); x.el.scrollIntoView({ block: "nearest" }); });
        li.appendChild(l); li.appendChild(el("span", "src", "N" + x.n + ", " + x.el.querySelector(".src").textContent + ", " + fmtDate(x.t))); u.appendChild(li);
      });
      bloc("Même zone, 24 h").appendChild(u);
    }
    b = bloc(); var lab = el("label", "titre", "Note pour le briefing"), ta = el("textarea"); ta.id = "note"; lab.htmlFor = "note"; ta.rows = 3;
    ta.placeholder = "Ajoute l'événement à ta sélection avec ce commentaire"; ta.value = (dansSel(c) || {}).note || "";
    ta.addEventListener("input", function () {
      var s = getSel(), x = s.find(function (y) { return memeArticle(y, c); });
      if (!x) { if (!ta.value.trim()) return; x = cardData(c); s.push(x); }
      x.note = ta.value; setSel(s); refreshStars();
    });
    b.appendChild(lab); b.appendChild(ta);
  }

  /* ——— commandes ——— */
  facettes.forEach(function (f) {
    f.vals.forEach(function (x) {
      x.b.addEventListener("click", function () {
        var c = etat.f[f.k], p = c.indexOf(x.v); if (p === -1) c.push(x.v); else c.splice(p, 1);
        if (PAGE === "zones" && f.k === "d") voir(vueDe(c.length === 1 ? c[0] : null));
        appliquer();
      });
    });
  });
  $$("[data-per][aria-pressed]").forEach(function (b) { b.addEventListener("click", function () { etat.per = b.getAttribute("data-per"); tranche = null; appliquer(); }); });
  $("#raz").addEventListener("click", function () {
    facettes.forEach(function (f) { etat.f[f.k] = []; }); tranche = null; q.value = ""; if (PAGE === "zones") voir(vues[0]); appliquer(); });
  tri.addEventListener("change", function () { etat.tri = tri.value; trier(); save(CLE, etat); });
  liste.addEventListener("click", function (e) {
    var c = e.target.closest(".evt"); if (!c) return;
    if (e.target.closest(".star")) { basculer(c); if (choisi && choisi.el === c) choisir(choisi); return; }
    if (e.target.closest("a")) { if (e.ctrlKey || e.metaKey || e.shiftKey) { markRead(c); return; } e.preventDefault(); }
    var i = parId[c.getAttribute("data-id")]; choisir(ETROIT.matches && choisi === i ? null : i);
  });
  liste.addEventListener("auxclick", function (e) { var c = e.target.closest("a") && e.target.closest(".evt"); if (c && e.button === 1) markRead(c); });
  $("#allread").addEventListener("click", function () { visibles.forEach(function (i) { lus.add(i.id); i.el.classList.add("lu"); }); sauverLus(); appliquer(); });
  var replier = $("#replier");
  replier.addEventListener("click", function () { var o = replier.getAttribute("aria-expanded") !== "true"; replier.setAttribute("aria-expanded", o ? "true" : "false"); });
  $$(".goto").forEach(function (b) {
    b.addEventListener("click", function () {
      var d = b.getAttribute("data-dom"); facettes.forEach(function (f) { etat.f[f.k] = f.k === "d" ? [d] : []; });
      history.replaceState(null, "", "#console"); show("console"); voir(vueDe(d)); appliquer();
    });
  });
  var attente;
  q.addEventListener("input", function () { clearTimeout(attente); attente = setTimeout(appliquer, 150); });   // après la frappe
  $("#filters").addEventListener("submit", function (e) { e.preventDefault(); });
  /* clavier : « / » recherche ; flèches (ou j et k) d'un événement à l'autre dans la liste ; Entrée ouvre l'article */
  document.addEventListener("keydown", function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
    if (e.key === "/") { e.preventDefault(); history.replaceState(null, "", "#console"); show("console"); q.focus(); return; }
    if (!$("#console").classList.contains("on")) return;
    var pas = e.key === "j" || e.key === "ArrowDown" ? 1 : e.key === "k" || e.key === "ArrowUp" ? -1 : 0, dedans = liste.contains(e.target);
    if (pas && (dedans || e.key === "j" || e.key === "k")) {
      e.preventDefault();
      var vis = items.filter(function (i) { return !i.el.hidden; }), n = vis[Math.max(0, Math.min(vis.length - 1, vis.indexOf(choisi) + pas))];
      if (n) { choisir(n); n.el.querySelector("h3 a").focus({ preventScroll: true }); n.el.scrollIntoView({ block: "nearest" }); }
    } else if (e.key === "Enter" && dedans && e.target.closest("h3 a") && choisi && choisi.el.contains(e.target)) {
      e.preventDefault(); fiche.querySelector("a.bouton").click();
    }
  });
  ETROIT.addEventListener("change", function () { if (!ETROIT.matches) $("#console").appendChild(fiche); choisir(choisi); });

  if (etat.tri !== "t") trier();
  depuisAdresse();
  if (PAGE === "zones" && etat.f.d.length === 1) setTimeout(function () { voir(vueDe(etat.f.d[0])); }, 0);
  appliquer();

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
      $("#brieftitre").textContent = titre;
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
