// Oberfläche für beide Varianten: Browser-Version (GitHub Pages) und lokale Version (sc-dl web).
"use strict";
(() => {
  const SC = window.SC;
  const $ = (id) => document.getElementById(id);
  const keyMeta = document.querySelector('meta[name="sc-local-key"]');
  const KEY = (keyMeta && keyMeta.content) || "";
  const LOCAL = KEY !== "";
  const TITLE = document.title;
  const ROW_CHUNK = 200; // so viele Dateizeilen auf einmal anzeigen
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  document.body.classList.add(LOCAL ? "is-local" : "is-browser");

  // ---------------------------------------------------------------- Formatierung
  const num = (v, digits = 1) => v.toLocaleString("de-DE", { maximumFractionDigits: digits });
  const fmtSize = (n) => {
    if (n == null) return "?";
    const u = ["B", "KB", "MB", "GB"];
    let i = 0;
    let v = n;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return num(v, i === 0 ? 0 : 1) + " " + u[i];
  };
  const fmtDate = (ts) => (ts ? new Date(ts).toLocaleDateString("de-DE") : "");
  const fmtDuration = (sec) => {
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return sec + " s";
    if (sec < 3600) return Math.round(sec / 60) + " min";
    return Math.floor(sec / 3600) + " h " + Math.round((sec % 3600) / 60) + " min";
  };
  const extOf = (name) => { const m = /\.([^./\\]{1,10})$/.exec(name); return m ? m[1].toLowerCase() : "(ohne)"; };
  const files = (n) => (n === 1 ? "1 Datei" : num(n, 0) + " Dateien");
  const sumSize = (list) => list.reduce((a, i) => a + (i.size || 0), 0);
  const fullName = (user) => [user && user.firstName, user && user.lastName].filter(Boolean).join(" ");

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function setMsg(node, text, cls) { node.className = "msg" + (cls ? " " + cls : ""); node.textContent = text; }
  function setLog(node, lines) { node.textContent = lines.join("\n"); node.scrollTop = node.scrollHeight; }

  // ---------------------------------------------------------------- Zugriff auf die Schul-Cloud
  // Beide Varianten bieten dieselben Funktionen an; die Oberfläche merkt den Unterschied nicht.
  function browserBackend() {
    let api = null;
    let me = null;
    let all = []; // alle Fundstellen der letzten Suche; die Nummer einer Datei ist ihre Position darin
    return {
      async defaults() {
        let url = "";
        try { url = localStorage.getItem("sc-url") || ""; } catch (e) { /* Speicher nicht verfügbar */ }
        return { url, saved: false, out: "" };
      },
      async login({ url, user, password }) {
        api = await SC.SchulCloud.login(url, user, password);
        try { localStorage.setItem("sc-url", api.base); } catch (e) { /* egal */ }
        me = await api.me();
        return { name: fullName(me.user), school: (me.school || {}).name || "" };
      },
      async scan({ filter }, onUpdate, signal) {
        const crawler = new SC.Crawler(api, { log: (line) => onUpdate({ line }), progress: onUpdate });
        const report = await crawler.run({ filter: filter ? [filter] : null, signal, me });
        all = report.items;
        return { items: all, warnings: report.warnings };
      },
      // `only`: beim erneuten Versuch nur diese Dateien laden. Die Zielnamen werden über alle
      // Fundstellen geplant, damit eine Datei immer denselben Namen bekommt, egal was ausgewählt ist.
      async download(chosen, opts, onProgress, signal, only) {
        const want = new Set(chosen.map((it) => it.id));
        const planned = SC.planPaths(all).filter((p, id) => want.has(id) && (!only || only.has(id)));
        const idOf = new Map(all.map((it, id) => [it, id]));
        const common = { onProgress, signal };
        let r;
        if (opts.mode === "folder") {
          r = await SC.saveToFolder(api, planned, opts.root, common);
          r.out = opts.root.name;
        } else {
          r = await SC.saveAsZip(api, planned, { ...common, onZip: offerZip });
        }
        r.failedIds = r.failedItems.map((it) => idOf.get(it));
        return r;
      },
      async logout() { api = null; me = null; all = []; },
    };
  }

  function offerZip(blob, part) {
    const a = document.createElement("a");
    const href = URL.createObjectURL(blob);
    a.href = href;
    a.download = "Schulcloud" + (part > 1 ? "-Teil" + part : "") + ".zip";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(href), 120000);
  }

  function localBackend() {
    async function call(path, body) {
      const opts = { headers: { "X-SC-Key": KEY } };
      if (body !== undefined) {
        opts.method = "POST";
        opts.headers["Content-Type"] = "application/json";
        opts.body = JSON.stringify(body);
      }
      let res;
      try {
        res = await fetch(path, opts);
      } catch (e) {
        throw new Error("Das Programm sc-dl antwortet nicht mehr. Läuft es noch im Terminal?");
      }
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || "HTTP " + res.status);
      return data;
    }
    // Fragt den Stand ab, bis `busyPhase` vorbei ist. Ein Abbruch wird an das Programm weitergegeben.
    async function poll(busyPhase, onStatus, signal) {
      let cancelSent = false;
      for (;;) {
        if (signal.aborted && !cancelSent) { cancelSent = true; await call("/api/cancel", {}); }
        await sleep(300);
        const st = await call("/api/status");
        onStatus(st);
        if (st.phase !== busyPhase) return st;
      }
    }
    return {
      async defaults() {
        // Seite neu geladen, während noch gesucht oder geladen wird: den alten Vorgang beenden.
        let st = await call("/api/status");
        if (st.phase === "scanning" || st.phase === "downloading") {
          await call("/api/cancel", {});
          while (st.phase === "scanning" || st.phase === "downloading") { await sleep(300); st = await call("/api/status"); }
        }
        return call("/api/defaults");
      },
      login: ({ url, user, password, useSaved }) => call("/api/login", { url, username: user, password, useSaved }),
      async scan({ filter }, onUpdate, signal) {
        await call("/api/scan", { filter });
        const st = await poll("scanning", (s) => onUpdate({ ...s.scan, log: s.log }), signal);
        if (st.phase === "error") throw new Error(st.error);
        if (st.phase !== "scanned") throw new SC.CancelError();
        return { items: await call("/api/items"), warnings: st.warnings || [] };
      },
      async download(chosen, opts, onProgress, signal, only) {
        await call("/api/download", { ids: chosen.map((it) => it.id), out: opts.out, only: only ? [...only] : null });
        const st = await poll("downloading", (s) => onProgress({ ...s.progress, log: s.log }), signal);
        if (st.phase === "error") throw new Error(st.error);
        return st.result;
      },
      openFolder: () => call("/api/open", {}),
      logout: () => call("/api/logout", {}),
    };
  }

  const backend = LOCAL ? localBackend() : browserBackend();
  const canFolder = typeof window.showDirectoryPicker === "function";

  // ---------------------------------------------------------------- Zustand
  let items = [];              // alle Fundstellen; id = Position in dieser Liste
  let selected = new Uint8Array(0);
  let visible = [];            // Fundstellen, die zu Suche und Filtern passen
  let nodes = [];              // Kurse/Räume im Baum
  const activeTypes = new Set();
  const openState = new Set();
  let abort = null;            // AbortController des laufenden Vorgangs
  let busy = false;
  let lastOpts = null;

  const STEPS = ["login", "scan", "select", "download"];
  function show(step) {
    for (const s of STEPS) $("step-" + s).classList.toggle("hidden", s !== step);
    const at = STEPS.indexOf(step);
    for (const li of $("steps").children) {
      const i = STEPS.indexOf(li.dataset.step);
      li.classList.toggle("current", i === at);
      li.classList.toggle("done", i < at);
      if (i === at) li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
    }
    const heading = $("step-" + step).querySelector("h2");
    if (heading && step !== "login") { heading.tabIndex = -1; heading.focus({ preventScroll: true }); }
    window.scrollTo({ top: 0 });
  }
  function setBusy(on) {
    busy = on;
    if (!on) document.title = TITLE;
  }
  window.addEventListener("beforeunload", (e) => { if (busy) { e.preventDefault(); e.returnValue = ""; } });

  // ---------------------------------------------------------------- Anmeldung
  async function login(useSaved) {
    const msg = $("login-msg");
    $("cors-box").classList.add("hidden");
    setMsg(msg, "Anmeldung läuft ...");
    $("btn-login").disabled = true;
    $("btn-saved").disabled = true;
    try {
      const info = await backend.login({
        url: $("url").value.trim(), user: $("user").value.trim(), password: $("pw").value, useSaved,
      });
      $("pw").value = "";
      setMsg(msg, "");
      $("who-name").textContent = [info.name, info.school].filter(Boolean).join(", ");
      $("who").classList.remove("hidden");
      await scan();
    } catch (e) {
      loginFailed(e);
    } finally {
      $("btn-login").disabled = false;
      $("btn-saved").disabled = false;
    }
  }

  function loginFailed(e) {
    show("login");
    setMsg($("login-msg"), e.message, "err");
    if (e instanceof SC.CorsError) $("cors-box").classList.remove("hidden");
  }

  async function logout() {
    try { await backend.logout(); } catch (e) { /* trotzdem zur Anmeldung */ }
    items = [];
    $("who").classList.add("hidden");
    $("saved-box").classList.add("hidden");
    setMsg($("login-msg"), "Abgemeldet.");
    show("login");
  }

  // ---------------------------------------------------------------- Suche
  async function scan() {
    show("scan");
    const bar = $("scan-bar");
    bar.removeAttribute("value");
    $("scan-info").textContent = "Kurse und Räume werden durchsucht ...";
    const lines = [];
    setLog($("scan-log"), lines);
    abort = new AbortController();
    setBusy(true);
    const started = Date.now();
    let pending = null;
    const paint = () => {
      const u = pending;
      pending = null;
      if (!u) return;
      if (u.log) setLog($("scan-log"), u.log);
      if (u.total) {
        bar.max = u.total;
        bar.value = u.done;
        $("scan-info").textContent = u.done + " von " + u.total + " Kursen und Räumen durchsucht, " +
          files(u.files || 0) + " gefunden";
      }
    };
    const onUpdate = (u) => {
      if (u.line) { lines.push(u.line); if (lines.length > 200) lines.shift(); u = { ...u, log: lines }; }
      if (!pending) setTimeout(paint, 80); // Zeitgeber statt Bild-Takt: läuft auch im Hintergrund-Tab weiter
      pending = { ...(pending || {}), ...u };
    };
    try {
      const report = await backend.scan({ filter: $("filter").value.trim() }, onUpdate, abort.signal);
      setItems(report.items, report.warnings || [], (Date.now() - started) / 1000);
      show("select");
    } catch (e) {
      if (e instanceof SC.CancelError) {
        show("login");
        setMsg($("login-msg"), "Suche abgebrochen.");
        if (LOCAL) $("saved-box").classList.remove("hidden");
      } else {
        loginFailed(e);
      }
    } finally {
      setBusy(false);
    }
  }

  function setItems(list, warnings, seconds) {
    items = list.map((it, id) => {
      const stamp = it.updated || it.created || null;
      const ts = stamp ? Date.parse(stamp) : NaN;
      return {
        ...it, id,
        ext: extOf(it.name),
        ts: Number.isNaN(ts) ? null : ts,
        cLabel: it.kind + ": " + it.container,
        gLabel: it.folders.length ? it.folders.slice(0, 2).join(" / ") : "(ohne Ordner)",
        sub: it.folders.slice(2).join(" / "),
        hay: [it.kind, it.container, it.folders.join(" "), it.name].join(" ").toLowerCase(),
      };
    });
    selected = new Uint8Array(items.length).fill(1);
    activeTypes.clear();
    openState.clear();
    $("search").value = "";
    $("since").value = "";
    const containers = new Set(items.map((it) => it.cLabel)).size;
    $("scan-summary").textContent = files(items.length) + " (" + fmtSize(sumSize(items)) + ") in " +
      (containers === 1 ? "1 Kurs/Raum" : containers + " Kursen und Räumen") + " gefunden, Suche dauerte " +
      fmtDuration(seconds) + ".";
    $("warn-box").classList.toggle("hidden", !warnings.length);
    $("warn-box").open = false;
    $("warn-sum").textContent = (warnings.length === 1 ? "1 Hinweis" : warnings.length + " Hinweise") + " bei der Suche";
    $("warn-list").replaceChildren(...warnings.slice(0, 100).map((w) => el("li", "", w)));
    setMsg($("select-msg"), "");
    buildChips();
    rebuild();
  }

  // ---------------------------------------------------------------- Filter
  function buildChips() {
    const counts = new Map();
    for (const it of items) counts.set(it.ext, (counts.get(it.ext) || 0) + 1);
    const sorted = [...counts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    $("chips").replaceChildren(...sorted.map(([e, n]) => {
      const chip = el("button", "chip", e);
      chip.type = "button";
      chip.setAttribute("aria-pressed", "false");
      chip.append(el("span", "n", String(n)));
      chip.onclick = () => {
        const on = !activeTypes.has(e);
        if (on) activeTypes.add(e); else activeTypes.delete(e);
        chip.setAttribute("aria-pressed", String(on));
        rebuild();
      };
      return chip;
    }));
    $("chips").classList.toggle("hidden", counts.size < 2);
  }

  function sinceTs() {
    const v = $("since").value;
    const ts = v ? new Date(v + "T00:00:00").getTime() : NaN;
    return Number.isNaN(ts) ? null : ts;
  }
  const isFiltering = () => $("search").value.trim() !== "" || activeTypes.size > 0 || sinceTs() != null;

  function computeVisible() {
    const words = $("search").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const since = sinceTs();
    return items.filter((it) => {
      if (activeTypes.size && !activeTypes.has(it.ext)) return false;
      if (since != null && (it.ts == null || it.ts < since)) return false;
      return words.every((w) => it.hay.includes(w));
    });
  }

  // ---------------------------------------------------------------- Baum
  // Zeilen entstehen erst beim Aufklappen. So bleibt die Seite auch bei tausenden Dateien flott.
  function makeNode(label, key, list, level) {
    return { label, key, list, level, children: [], rows: [], shown: 0, el: null, cb: null, meta: null, filled: false };
  }

  function rebuild() {
    visible = computeVisible();
    const byC = new Map();
    for (const it of visible) {
      let c = byC.get(it.cLabel);
      if (!c) { c = makeNode(it.cLabel, it.cLabel, [], 1); c.groups = new Map(); byC.set(it.cLabel, c); }
      let g = c.groups.get(it.gLabel);
      if (!g) { g = makeNode(it.gLabel, it.cLabel + "\u0000" + it.gLabel, [], 2); c.groups.set(it.gLabel, g); c.children.push(g); }
      g.list.push(it);
      c.list.push(it);
    }
    nodes = [...byC.values()];
    const tree = $("tree");
    const autoOpen = isFiltering() && visible.length <= 300;
    tree.replaceChildren(...nodes.map((n) => renderNode(n, autoOpen)));
    if (!nodes.length) tree.append(el("div", "empty", items.length ? "Keine Treffer für diese Suche." : "Keine Dateien gefunden."));
    refresh();
  }

  function renderNode(node, autoOpen) {
    const d = el("details", "lvl" + node.level);
    const s = el("summary");
    const cb = el("input");
    cb.type = "checkbox";
    cb.setAttribute("aria-label", node.label + " auswählen");
    cb.onclick = (ev) => ev.stopPropagation();
    cb.onchange = () => { for (const it of node.list) selected[it.id] = cb.checked ? 1 : 0; refresh(); };
    const name = el("span", "name", node.label);
    name.title = node.label;
    node.meta = el("span", "meta");
    s.append(el("span", "caret"), cb, name, node.meta);
    d.append(s);
    node.el = d;
    node.cb = cb;
    d.addEventListener("toggle", () => {
      if (d.open) { openState.add(node.key); fill(node, autoOpen); } else openState.delete(node.key);
    });
    if (autoOpen || openState.has(node.key)) { d.open = true; fill(node, autoOpen); }
    return d;
  }

  function fill(node, autoOpen) {
    if (node.filled) return;
    node.filled = true;
    if (node.level === 1) node.el.append(...node.children.map((g) => renderNode(g, autoOpen)));
    else addRows(node);
    refreshNode(node);
  }

  function addRows(node) {
    const old = node.el.querySelector(".more");
    if (old) old.remove();
    const frag = document.createDocumentFragment();
    for (const it of node.list.slice(node.shown, node.shown + ROW_CHUNK)) {
      const row = el("label", "file");
      const cb = el("input");
      cb.type = "checkbox";
      cb.checked = !!selected[it.id];
      cb.onchange = () => { selected[it.id] = cb.checked ? 1 : 0; refresh(); };
      const name = el("span", "name");
      if (it.sub) name.append(el("span", "path", it.sub + " / "));
      name.append(it.name);
      name.title = (it.sub ? it.sub + " / " : "") + it.name;
      row.append(cb, name, el("span", "meta date", fmtDate(it.ts)), el("span", "meta", fmtSize(it.size)));
      node.rows.push({ it, cb });
      frag.append(row);
    }
    node.shown = Math.min(node.list.length, node.shown + ROW_CHUNK);
    node.el.append(frag);
    if (node.shown < node.list.length) {
      const more = el("button", "more", "Weitere " + Math.min(ROW_CHUNK, node.list.length - node.shown) + " anzeigen (" +
        (node.list.length - node.shown) + " übrig)");
      more.type = "button";
      more.onclick = () => addRows(node);
      node.el.append(more);
    }
  }

  // Bringt Häkchen und Summen auf den Stand der Auswahl, ohne den Baum neu zu bauen.
  function refreshNode(node) {
    let n = 0;
    for (const it of node.list) n += selected[it.id];
    node.cb.checked = n === node.list.length && n > 0;
    node.cb.indeterminate = n > 0 && n < node.list.length;
    node.meta.textContent = (n === node.list.length ? "" : n + " von ") + files(node.list.length) + ", " + fmtSize(sumSize(node.list));
    for (const row of node.rows) row.cb.checked = !!selected[row.it.id];
    if (node.filled) for (const child of node.children) refreshNode(child);
  }

  function chosenItems() {
    return visible.filter((it) => selected[it.id]);
  }

  function refresh() {
    for (const node of nodes) refreshNode(node);
    const chosen = chosenItems();
    const hidden = items.length - visible.length;
    let text = num(chosen.length, 0) + " von " + files(visible.length) + " ausgewählt, " + fmtSize(sumSize(chosen));
    if (hidden) text += " (Filter aktiv: " + files(hidden) + " ausgeblendet und nicht dabei)";
    $("sum").textContent = text;
    $("btn-download").disabled = chosen.length === 0;
    $("btn-download").textContent = chosen.length ? files(chosen.length) + " herunterladen" : "Herunterladen";
    updateModeNote();
  }

  function setOpenAll(open) {
    if (open && visible.length > 3000 &&
        !confirm("Das sind " + files(visible.length) + ". Wirklich alles aufklappen?")) return;
    for (const node of nodes) {
      node.el.open = open;
      if (open) { openState.add(node.key); fill(node, false); } else openState.delete(node.key);
      for (const g of node.children) {
        if (open) { openState.add(g.key); if (g.el) { g.el.open = true; fill(g, false); } }
        else { openState.delete(g.key); if (g.el) g.el.open = false; }
      }
    }
  }

  function updateModeNote() {
    if (LOCAL) return;
    const folder = $("opt-folder").checked;
    const big = sumSize(chosenItems()) > 1.5 * 1024 ** 3;
    $("mode-note").textContent = folder
      ? "Du wählst gleich einen Ordner aus. Dateien, die dort schon mit gleicher Größe liegen, werden übersprungen."
      : "Alles wird im Browser gesammelt und als ZIP gespeichert." +
        (big ? " Die Auswahl ist groß: Es entstehen mehrere ZIP-Teile, der Browser fragt eventuell nach der Erlaubnis für mehrere Downloads." : "");
  }

  // ---------------------------------------------------------------- Download
  async function download(chosen, opts, only) {
    if (!opts) {
      opts = {};
      if (LOCAL) {
        opts.out = $("out").value.trim();
      } else {
        opts.mode = $("opt-folder").checked ? "folder" : "zip";
        if (opts.mode === "folder") {
          try {
            opts.root = await window.showDirectoryPicker({ mode: "readwrite", id: "schulcloud" });
          } catch (e) {
            return; // Ordnerauswahl abgebrochen
          }
        }
      }
    }
    lastOpts = opts;
    abort = new AbortController();
    setBusy(true);
    show("download");
    for (const id of ["btn-back", "btn-retry", "btn-open", "dl-errors-box"]) $(id).classList.add("hidden");
    $("btn-cancel").classList.remove("hidden");
    $("btn-cancel").disabled = false;
    const lines = [];
    setLog($("dl-log"), lines);
    setMsg($("dl-info"), "Lade herunter ...");
    $("dl-current").textContent = "";
    const bar = $("bar");
    bar.max = 1;
    bar.value = 0;

    const samples = []; // für die Geschwindigkeit der letzten Sekunden
    let pending = null;
    const paint = () => {
      const p = pending;
      pending = null;
      if (!p) return;
      if (p.log) setLog($("dl-log"), p.log);
      const now = performance.now();
      samples.push([now, p.bytesDone || 0]);
      while (samples.length > 2 && now - samples[0][0] > 5000) samples.shift();
      const dt = (now - samples[0][0]) / 1000;
      const speed = dt > 0.5 ? ((p.bytesDone || 0) - samples[0][1]) / dt : 0;
      const frac = p.bytesTotal > 0 ? Math.min(1, p.bytesDone / p.bytesTotal) : p.total ? p.done / p.total : 0;
      bar.value = frac;
      let text = p.done + " von " + files(p.total);
      if (p.bytesTotal > 0) text += " · " + fmtSize(p.bytesDone) + " von " + fmtSize(p.bytesTotal);
      if (speed > 0) {
        text += " · " + fmtSize(speed) + "/s";
        if (p.bytesTotal > p.bytesDone) text += " · noch ca. " + fmtDuration((p.bytesTotal - p.bytesDone) / speed);
      }
      setMsg($("dl-info"), text);
      $("dl-current").textContent = p.current || "";
      document.title = Math.round(frac * 100) + " % – " + TITLE;
    };
    const onProgress = (p) => {
      if (p.line) { lines.push(p.line); if (lines.length > 300) lines.shift(); p = { ...p, log: lines }; }
      if (!pending) setTimeout(paint, 80);
      pending = { ...(pending || {}), ...p };
    };

    try {
      const r = await backend.download(chosen, opts, onProgress, abort.signal, only);
      pending = null;
      finishDownload(r, opts, chosen);
    } catch (e) {
      pending = null;
      setMsg($("dl-info"), e.message, "err");
      if (SC.isAuthError(e)) setMsg($("dl-info"), "Die Anmeldung ist abgelaufen. Bitte abmelden, neu anmelden und erneut starten; bereits geladene Dateien bleiben erhalten.", "err");
    } finally {
      setBusy(false);
      $("dl-current").textContent = "";
      $("btn-cancel").classList.add("hidden");
      $("btn-back").classList.remove("hidden");
    }
  }

  function finishDownload(r, opts, chosen) {
    const where = r.out ? " Ordner: " + r.out : "";
    let text = (r.cancelled ? "Abgebrochen. " : "Fertig. ") + files(r.downloaded) + " geladen (" + fmtSize(r.bytes) + ")";
    if (r.skipped) text += ", " + num(r.skipped, 0) + " schon vorhanden";
    if (r.failed) text += ", " + num(r.failed, 0) + " fehlgeschlagen";
    text += "." + where;
    if (!LOCAL && opts.mode === "zip" && r.downloaded) {
      text += r.parts > 1 ? " Die ZIP-Datei wurde in " + r.parts + " Teilen gespeichert." : " Die ZIP-Datei liegt in deinem Download-Ordner.";
    }
    setMsg($("dl-info"), text, r.failed ? "err" : r.cancelled ? "" : "ok");
    if (!r.cancelled) $("bar").value = $("bar").max;
    const errors = r.errors || [];
    if (errors.length) {
      $("dl-errors-title").textContent = files(r.failed) + " fehlgeschlagen";
      const shown = errors.slice(0, 50).map((e) => el("li", "", e));
      if (errors.length > 50) shown.push(el("li", "", "... und " + (errors.length - 50) + " weitere"));
      if (!LOCAL && errors.some((e) => /erlaubt keinen Download|blockiert/.test(e))) {
        shown.push(el("li", "", "Tipp: Einige Dateien gibt die Schul-Cloud für Webseiten nicht frei. Die lokale Version (sc-dl web) lädt sie."));
      }
      $("dl-errors").replaceChildren(...shown);
      $("dl-errors-box").classList.remove("hidden");
    }
    const failed = new Set(r.failedIds || []);
    if (failed.size) {
      $("btn-retry").classList.remove("hidden");
      $("btn-retry").onclick = () => download(chosen, lastOpts, failed);
    }
    if (LOCAL && (r.downloaded || r.skipped)) $("btn-open").classList.remove("hidden");
  }

  // ---------------------------------------------------------------- Start
  $("login-form").addEventListener("submit", (e) => { e.preventDefault(); login(false); });
  $("btn-saved").onclick = () => login(true);
  $("btn-logout").onclick = () => { if (!busy) logout(); };
  $("btn-pw").onclick = () => {
    const showing = $("pw").type === "text";
    $("pw").type = showing ? "password" : "text";
    $("btn-pw").textContent = showing ? "Anzeigen" : "Verbergen";
    $("btn-pw").setAttribute("aria-pressed", String(!showing));
  };
  $("btn-scan-cancel").onclick = () => abort && abort.abort();
  $("btn-rescan").onclick = () => scan();
  let searchTimer = 0;
  $("search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(rebuild, 120); });
  $("since").addEventListener("change", rebuild);
  $("btn-all").onclick = () => { for (const it of visible) selected[it.id] = 1; refresh(); };
  $("btn-none").onclick = () => { for (const it of visible) selected[it.id] = 0; refresh(); };
  $("btn-expand").onclick = () => setOpenAll(true);
  $("btn-collapse").onclick = () => setOpenAll(false);
  $("btn-download").onclick = () => download(chosenItems(), null);
  $("btn-cancel").onclick = () => { if (abort) { abort.abort(); $("btn-cancel").disabled = true; } };
  $("btn-back").onclick = () => show("select");
  $("btn-open").onclick = async () => {
    try { await backend.openFolder(); } catch (e) { setMsg($("dl-info"), e.message, "err"); }
  };
  $("opt-folder").onchange = updateModeNote;
  $("opt-zip").onchange = updateModeNote;
  if (canFolder) {
    $("opt-folder").checked = true;
  } else {
    $("opt-folder-label").classList.add("hidden");
    $("opt-zip").checked = true;
  }
  show("login");
  backend.defaults().then((d) => {
    if (d.url) $("url").value = d.url;
    if (d.out) $("out").value = d.out;
    $("saved-box").classList.toggle("hidden", !d.saved);
  }).catch((e) => setMsg($("login-msg"), e.message, "err"));
})();
