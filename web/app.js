// Schul-Cloud Massendownload: Kern (API-Client, Einsammeln, ZIP, Speichern).
// In der Browser-Version gehen alle Anfragen direkt vom Browser an die Schul-Cloud.
"use strict";

const PAGE_SIZE = 50;
const CARD_CHUNK = 20;
const RETRY = new Set([429, 500, 502, 503, 504]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

class ApiError extends Error {
  constructor(status, message, path) {
    super(message);
    this.status = status;
    this.path = path;
  }
}

class CorsError extends Error {}

class CancelError extends Error {
  constructor() {
    super("Abgebrochen.");
  }
}

const isAuthError = (e) => e instanceof ApiError && e.status === 401;
// Fehler, die den ganzen Vorgang beenden statt nur eine Datei zu überspringen.
const isFatal = (e) => isAuthError(e) || e instanceof CancelError;

function retryWait(res, attempt) {
  const header = res.headers.get("Retry-After") || "";
  return /^\d+$/.test(header) ? Math.min(Number(header), 60) * 1000 : Math.min(1000 * 2 ** attempt, 30000);
}

// ------------------------------------------------------------------ API-Client
class SchulCloud {
  // delay: Mindestabstand zwischen zwei Anfragen in ms. maxParallel: gleichzeitige Anfragen.
  constructor(baseUrl, token, delay = 30, maxParallel = 6) {
    this.base = SchulCloud.normalize(baseUrl);
    this.token = token;
    this.delay = delay;
    this.maxParallel = maxParallel;
    this.active = 0;
    this.waiting = [];
    this.nextStart = 0;
  }

  static normalize(baseUrl) {
    let base = String(baseUrl || "").trim().replace(/\/+$/, "");
    if (base && !/^https?:\/\//i.test(base)) base = "https://" + base;
    return base;
  }

  static async login(baseUrl, username, password) {
    const base = SchulCloud.normalize(baseUrl);
    let res;
    try {
      res = await fetch(base + "/api/v3/authentication/local", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
    } catch (e) {
      throw new CorsError(
        "Die Schul-Cloud hat die Anfrage von dieser Seite blockiert oder ist nicht erreichbar."
      );
    }
    if (res.status === 401 || res.status === 403) throw new ApiError(res.status, "E-Mail oder Passwort falsch.");
    if (!res.ok) throw new ApiError(res.status, "Anmeldung fehlgeschlagen (HTTP " + res.status + ").");
    const data = await res.json();
    if (!data.accessToken) throw new ApiError(res.status, "Antwort enthält kein Token.");
    return new SchulCloud(base, data.accessToken);
  }

  url(path) {
    return /^https?:\/\//.test(path) ? path : this.base + path;
  }

  // Begrenzt gleichzeitige Anfragen. Abfragen (paced) halten zusätzlich den Mindestabstand ein,
  // Datei-Downloads nicht: dort bremst schon die Zahl gleichzeitiger Downloads.
  async acquire(paced) {
    if (this.active >= this.maxParallel) await new Promise((r) => this.waiting.push(r));
    else this.active++;
    if (!paced) return;
    const now = Date.now();
    const start = Math.max(now, this.nextStart);
    this.nextStart = start + this.delay;
    if (start > now) await sleep(start - now);
  }

  release() {
    const next = this.waiting.shift();
    if (next) next(); // der Platz geht direkt an die nächste wartende Anfrage
    else this.active--;
  }

  async request(path, params, signal, paced = true) {
    let url = this.url(path);
    if (params) {
      const qs = new URLSearchParams();
      for (const [k, v] of params) qs.append(k, v);
      url += (url.includes("?") ? "&" : "?") + qs.toString();
    }
    // Den Token nur an die Schul-Cloud selbst schicken, nie an fremde Hosts.
    const headers = new URL(url).origin === new URL(this.base).origin ? { Authorization: "Bearer " + this.token } : {};
    for (let attempt = 1; ; attempt++) {
      if (signal && signal.aborted) throw new CancelError();
      let res = null;
      await this.acquire(paced);
      try {
        res = await fetch(url, { headers, signal });
      } catch (e) {
        if (signal && signal.aborted) throw new CancelError();
        if (attempt > 3) throw new CorsError("Netzwerkfehler oder von der Schul-Cloud blockiert: " + path);
      } finally {
        this.release();
      }
      if (!res) {
        await sleep(1000 * 2 ** attempt);
        continue;
      }
      if (RETRY.has(res.status) && attempt <= 3) {
        const wait = retryWait(res, attempt);
        if (res.status === 429) this.nextStart = Math.max(this.nextStart, Date.now() + wait);
        await sleep(wait);
        continue;
      }
      if (res.status === 401) throw new ApiError(401, "Anmeldung abgelaufen. Bitte neu anmelden.", path);
      if (!res.ok) throw new ApiError(res.status, "HTTP " + res.status, path);
      return res;
    }
  }

  async json(path, params, signal) {
    return (await this.request(path, params, signal)).json();
  }

  async all(path, signal) {
    const out = [];
    for (let skip = 0; ; ) {
      const page = await this.json(path, [["skip", skip], ["limit", PAGE_SIZE]], signal);
      const data = page.data || [];
      out.push(...data);
      skip += data.length;
      if (!data.length || (page.total != null && skip >= page.total)) break;
    }
    return out;
  }

  me(signal) { return this.json("/api/v3/me", null, signal); }
  courses(signal) { return this.all("/api/v3/courses", signal); }
  courseBoard(id, signal) { return this.json(`/api/v3/course-rooms/${id}/board`, null, signal); }
  lesson(id, signal) { return this.json(`/api/v3/lessons/${id}`, null, signal); }
  async rooms(signal) { return (await this.json("/api/v3/rooms", null, signal)).data || []; }
  async roomBoards(id, signal) { return (await this.json(`/api/v3/rooms/${id}/boards`, null, signal)).data || []; }
  board(id, signal) { return this.json(`/api/v3/boards/${id}`, null, signal); }
  async cards(ids, signal) {
    const page = await this.json("/api/v3/cards", ids.map((id) => ["ids", id]), signal);
    return page.data || [];
  }
  listFiles(schoolId, parentType, parentId, signal) {
    return this.all(`/api/v3/file/list/school/${schoolId}/${parentType}/${parentId}`, signal);
  }
  async legacyFiles(ownerId, parentId, signal) {
    const params = [["owner", ownerId]];
    if (parentId) params.push(["parent", parentId]);
    const data = await this.json("/api/v1/fileStorage", params, signal);
    return Array.isArray(data) ? data : data.data || [];
  }
  async legacySignedUrl(fileId, signal) {
    const data = await this.json("/api/v1/fileStorage/signedUrl", [["file", fileId], ["download", "true"]], signal);
    if (!data.url) throw new ApiError(200, "Keine Download-URL");
    return data.url;
  }

  // Liefert die Datei als Response (Stream). Der Token geht nur an die Schul-Cloud selbst.
  async fetchFile(item, signal) {
    if (item.source === "text") return new Response(new Blob([item.text], { type: "text/html" }));
    if (item.source === "legacy") {
      const signed = await this.legacySignedUrl(item.ref, signal);
      let res;
      try {
        res = await fetch(signed, { signal });
      } catch (e) {
        if (signal && signal.aborted) throw new CancelError();
        throw new CorsError("Der Dateispeicher erlaubt keinen Download von dieser Seite.");
      }
      if (!res.ok) throw new ApiError(res.status, "HTTP " + res.status);
      return res;
    }
    return this.request(item.ref, null, signal, false);
  }
}

// ------------------------------------------------- Texte von Aufgaben und Themen
// Aus den Texten werden eigene HTML-Dateien, die mit heruntergeladen werden.
const TASK_FILE = "Aufgabenstellung.html";
const LESSON_FILE = "Thema.html";
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#x27;" }[c]));
const richText = (v) => { if (v && typeof v === "object") v = v.content; return typeof v === "string" ? v : ""; };
const hasText = (html) => html.replace(/<[^>]*>/g, "").replace(/&nbsp;/g, " ").trim() !== "" || html.includes("<img");
const isLink = (u) => typeof u === "string" && /^https?:\/\//.test(u);
function formatDate(stamp) {
  const d = new Date(stamp);
  return Number.isNaN(d.getTime()) ? String(stamp) : d.toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "short" });
}

function htmlPage(title, meta, body) {
  // Die Seite wird später lokal geöffnet: Skripte aus dem Text dürfen dort nicht laufen.
  return '<!doctype html>\n<html lang="de">\n<head>\n<meta charset="utf-8">\n' +
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n' +
    "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; img-src https: data:; style-src 'unsafe-inline'\">\n" +
    "<title>" + esc(title) + "</title>\n" +
    "<style>body{font:16px/1.55 system-ui,sans-serif;max-width:760px;margin:2em auto;padding:0 1em}" +
    "img{max-width:100%}.meta{color:#555}h2{margin-top:1.6em}</style>\n</head>\n<body>\n" +
    "<h1>" + esc(title) + "</h1>\n" +
    (meta.length ? '<p class="meta">' + meta.map(esc).join(" · ") + "</p>\n" : "") +
    body + "\n</body>\n</html>\n";
}

function taskPage(course, content) {
  const text = richText(content.description);
  if (!hasText(text)) return null;
  const meta = ["Kurs: " + course];
  if (content.availableDate) meta.push("Verfügbar ab: " + formatDate(content.availableDate));
  if (content.dueDate) meta.push("Abgabe bis: " + formatDate(content.dueDate));
  return htmlPage(content.name || "Aufgabe", meta, text);
}

function lessonPage(course, title, lesson) {
  const sections = [];
  for (const part of lesson.contents || []) {
    if (part.hidden) continue;
    const content = part.content || {};
    const heading = part.title ? "<h2>" + esc(part.title) + "</h2>\n" : "";
    const text = richText(content.text);
    if (hasText(text)) sections.push(heading + text);
    else if (isLink(content.url)) {
      sections.push(heading + '<p><a href="' + esc(content.url) + '">' + esc(part.title || content.title || content.url) + "</a></p>");
    }
  }
  const links = (lesson.materials || []).filter((m) => isLink(m.url))
    .map((m) => '<li><a href="' + esc(m.url) + '">' + esc(m.title || m.url) + "</a></li>");
  if (links.length) sections.push("<h2>Material</h2>\n<ul>\n" + links.join("\n") + "\n</ul>");
  return sections.length ? htmlPage(title, ["Kurs: " + course], sections.join("\n")) : null;
}

function textItem(container, folders, topic, name, page, content) {
  return {
    kind: "Kurs", container, folders: [...folders], topic, name,
    size: new TextEncoder().encode(page).length, mime: "text/html",
    created: content.createdAt || null, updated: content.updatedAt || null,
    source: "text", ref: "", fileId: content.id, text: page,
  };
}

// --------------------------------------------------------------------- Crawler
const LEGACY_LINK = /file=([0-9a-fA-F]{24})/g;

function matchesAny(name, needles) {
  if (!needles || !needles.length) return true;
  const low = (name || "").toLowerCase();
  return needles.some((n) => low.includes(n.toLowerCase()));
}

function pad(n) { return String(n).padStart(2, "0"); }

// Sammelt alle Fundstellen ein. Kurse, Themen, Boards und Ordner werden gleichzeitig abgefragt;
// die Reihenfolge der Ergebnisse bleibt trotzdem die aus der Schul-Cloud.
class Crawler {
  constructor(api, { log, progress } = {}) {
    this.api = api;
    this.log = log || (() => {});
    this.progress = progress || (() => {});
    this.items = [];
    this.warnings = [];
    this.schoolId = "";
    this.done = 0;
    this.total = 0;
    this.found = 0;
    this.signal = null;
  }

  warn(msg) {
    this.warnings.push(msg);
    this.log("Hinweis: " + msg);
  }

  emit() {
    this.progress({ done: this.done, total: this.total, files: this.found });
  }

  async safe(what, fn, fallback) {
    try {
      return await fn();
    } catch (e) {
      if (isFatal(e) || e instanceof CorsError) throw e;
      if (!(e instanceof ApiError) || ![403, 404].includes(e.status)) this.warn(what + ": " + e.message);
      return fallback;
    }
  }

  async v3Files(schoolId, parentType, parentId, kind, container, folders, topic) {
    const records = await this.safe(
      `Dateien ${parentType}`,
      () => this.api.listFiles(schoolId, parentType, parentId, this.signal),
      []
    );
    const out = [];
    for (const r of records) {
      if (r.deletedSince || r.isUploading) continue;
      if (r.securityCheckStatus === "blocked") {
        this.warn("Vom Virenscanner blockiert: " + r.name);
        continue;
      }
      out.push({
        kind, container, folders: [...folders], topic,
        name: r.name || r.id, size: r.size ?? null, mime: r.mimeType || null,
        created: r.createdAt || null, updated: r.contentLastModifiedAt || r.updatedAt || null,
        source: "v3", ref: r.url || `/api/v3/file/download/${r.id}/${encodeURIComponent(r.name)}`, fileId: r.id,
      });
    }
    this.found += out.length;
    this.emit();
    return out;
  }

  async run({ filter = null, signal = null, me = null } = {}) {
    // Eigener Abbruch-Schalter: bei einem Fehler sollen die übrigen Anfragen sofort enden.
    const ctrl = new AbortController();
    const onAbort = () => ctrl.abort();
    if (signal) {
      if (signal.aborted) ctrl.abort();
      else signal.addEventListener("abort", onAbort);
    }
    this.signal = ctrl.signal;
    try {
      me = me || (await this.api.me(this.signal));
      this.schoolId = (me.school || {}).id || "";
      const [courses, rooms] = await Promise.all([
        this.api.courses(this.signal),
        this.safe("Räume", () => this.api.rooms(this.signal), []),
      ]);
      const jobs = [];
      for (const c of courses) {
        if (!matchesAny(c.title, filter)) continue;
        if (c.isLocked) { this.warn("Kurs gesperrt: " + c.title); continue; }
        jobs.push({ label: "Kurs: " + (c.title || c.id), work: () => this.course(c) });
      }
      for (const r of rooms) {
        if (!matchesAny(r.name, filter)) continue;
        jobs.push({ label: "Raum: " + (r.name || r.id), work: () => this.room(r) });
      }
      this.total = jobs.length;
      this.emit();
      const lists = await Promise.all(jobs.map(async (job) => {
        const items = await job.work();
        this.done++;
        this.log(job.label + " (" + (items.length === 1 ? "1 Datei" : items.length + " Dateien") + ")");
        this.emit();
        return items;
      }));
      this.items = lists.flat();
      return { items: this.items, warnings: this.warnings, user: me.user || {}, school: me.school || {} };
    } catch (e) {
      ctrl.abort();
      if (signal && signal.aborted && !isAuthError(e)) throw new CancelError();
      throw e;
    } finally {
      if (signal) signal.removeEventListener("abort", onAbort);
    }
  }

  async course(course) {
    const name = course.title || course.id;
    const legacyById = new Map();
    const [legacy, board] = await Promise.all([
      this.legacyTree(course.id, name, ["Kursdateien"], null, legacyById, 0),
      this.safe("Kurs " + name, () => this.api.courseBoard(course.id, this.signal), {}),
    ]);
    let lessonNo = 0;
    const parts = [];
    for (const el of board.elements || []) {
      const content = el.content || {};
      if (el.type === "lesson") {
        parts.push(this.lesson(content, name, ++lessonNo, legacyById));
      } else if (el.type === "task") {
        const title = content.name || content.id;
        const folders = ["Aufgaben", title];
        // Der Text über der Aufgabe kommt als eigene Datei mit in den Ordner der Aufgabe.
        const page = taskPage(name, content);
        if (page) { parts.push([textItem(name, folders, title, TASK_FILE, page, content)]); this.found++; }
        parts.push(this.v3Files(this.schoolId, "tasks", content.id, "Kurs", name, folders, title));
      } else if (el.type === "column-board") {
        parts.push(this.board(content.columnBoardId, "Kurs", name, this.schoolId, "Board - " + (content.title || "Board")));
      }
    }
    return [...legacy, ...(await Promise.all(parts)).flat()];
  }

  async lesson(content, courseName, no, legacyById) {
    const title = content.name || content.id;
    const folders = ["Themen", pad(no) + " " + title];
    const [files, lesson] = await Promise.all([
      this.v3Files(this.schoolId, "lessons", content.id, "Kurs", courseName, folders, title),
      this.safe("Thema " + title, () => this.api.lesson(content.id, this.signal), {}),
    ]);
    const page = lessonPage(courseName, title, lesson);
    const texts = page ? [textItem(courseName, folders, title, LESSON_FILE, page, content)] : [];
    const seen = new Set();
    const linked = [];
    for (const part of lesson.contents || []) {
      const text = String((part.content || {}).text || "");
      for (const m of text.matchAll(LEGACY_LINK)) {
        const id = m[1];
        if (seen.has(id) || !legacyById.has(id)) continue;
        seen.add(id);
        linked.push({ ...legacyById.get(id), folders: [...folders], topic: title });
      }
    }
    this.found += linked.length + texts.length;
    return [...texts, ...files, ...linked];
  }

  async legacyTree(ownerId, courseName, folders, parentId, index, depth) {
    if (depth > 20) {
      this.warn("Ordner zu tief verschachtelt, abgebrochen: " + folders.join("/"));
      return [];
    }
    const entries = await this.safe(
      "Kursdateien " + courseName,
      () => this.api.legacyFiles(ownerId, parentId, this.signal),
      []
    );
    const parts = entries.map((e) => {
      const id = String(e._id || e.id);
      if (e.isDirectory) return this.legacyTree(ownerId, courseName, [...folders, e.name || id], id, index, depth + 1);
      const item = {
        kind: "Kurs", container: courseName, folders: [...folders], topic: folders.slice(1).join("/"),
        name: e.name || id, size: e.size ?? null, mime: e.type || null,
        created: e.createdAt || null, updated: e.updatedAt || null, source: "legacy", ref: id, fileId: id,
      };
      index.set(id, item);
      this.found++;
      return [item];
    });
    this.emit();
    return (await Promise.all(parts)).flat();
  }

  async room(room) {
    const name = room.name || room.id;
    const schoolId = room.schoolId || this.schoolId;
    const boards = await this.safe("Raum " + name, () => this.api.roomBoards(room.id, this.signal), []);
    const parts = boards.map((b) => this.board(b.id, "Raum", name, schoolId, "Board - " + (b.title || "Board")));
    return (await Promise.all(parts)).flat();
  }

  async board(boardId, kind, container, schoolId, boardFolder) {
    const board = await this.safe(boardFolder, () => this.api.board(boardId, this.signal), {});
    const cols = board.columns || [];
    const perColumn = cols.map((col) => (col.cards || []).map((c) => c.cardId).filter(Boolean));
    // Alle Karten des Boards in wenigen Anfragen holen statt einer Anfrage je Spalte.
    const allIds = perColumn.flat();
    const chunks = [];
    for (let i = 0; i < allIds.length; i += CARD_CHUNK) chunks.push(allIds.slice(i, i + CARD_CHUNK));
    const fetched = await Promise.all(
      chunks.map((ids) => this.safe("Karten in " + boardFolder, () => this.api.cards(ids, this.signal), []))
    );
    const byId = new Map(fetched.flat().map((card) => [card.id, card]));

    const parts = [];
    cols.forEach((col, ci) => {
      const colTitle = col.title || "Abschnitt " + (ci + 1);
      const cards = perColumn[ci].filter((id) => byId.has(id)).map((id) => byId.get(id));
      cards.forEach((card, k) => {
        const cardTitle = card.title || "Karte " + (k + 1);
        const base = [boardFolder, pad(ci + 1) + " " + colTitle, pad(k + 1) + " " + cardTitle];
        const topic = boardFolder.replace(/^Board - /, "") + " / " + colTitle + " / " + cardTitle;
        for (const el of card.elements || []) {
          if (el.type === "file") {
            parts.push(this.v3Files(schoolId, "boardnodes", el.id, kind, container, base, topic));
          } else if (el.type === "fileFolder") {
            const sub = (el.content || {}).title || el.title || "Ordner";
            parts.push(this.v3Files(schoolId, "boardnodes", el.id, kind, container, [...base, sub], topic));
          }
        }
      });
    });
    return (await Promise.all(parts)).flat();
  }
}

// ---------------------------------------------------------- Pfade und Namen
const INVALID = /[<>:"/\\|?*\x00-\x1f]/g;
const RESERVED = new Set(["CON", "PRN", "AUX", "NUL", ...[1, 2, 3, 4, 5, 6, 7, 8, 9].flatMap((i) => ["COM" + i, "LPT" + i])]);

function safeName(name, maxLen = 120) {
  let s = String(name).replace(INVALID, "_").trim().replace(/\.+$/, "").replace(/\s+/g, " ");
  if (!s) s = "_";
  if (RESERVED.has(s.split(".")[0].toUpperCase())) s = "_" + s;
  if (s.length > maxLen) {
    const dot = s.lastIndexOf(".");
    const ext = dot > 0 ? s.slice(dot + 1) : "";
    s = ext && ext.length <= 10 ? s.slice(0, maxLen - ext.length - 1).trimEnd() + "." + ext : s.slice(0, maxLen).trimEnd();
  }
  return s;
}

function planPaths(items) {
  const used = new Set();
  return items.map((it) => {
    const parts = [safeName((it.kind === "Raum" ? "Raum " : "") + it.container), ...it.folders.map((f) => safeName(f))];
    const name = safeName(it.name);
    let candidate = [...parts, name].join("/");
    for (let n = 2; used.has(candidate.toLowerCase()); n++) {
      const dot = name.lastIndexOf(".");
      const alt = dot > 0 ? `${name.slice(0, dot)} (${n})${name.slice(dot)}` : `${name} (${n})`;
      candidate = [...parts, alt].join("/");
    }
    used.add(candidate.toLowerCase());
    return { item: it, path: candidate };
  });
}

// --------------------------------------------------------------- ZIP (Store)
// Unkomprimiertes ZIP. Reicht für PDFs/Bilder, die ohnehin schon komprimiert sind.
const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c >>> 0;
  }
  return t;
})();

function crc32(bytes, crc = 0) {
  crc = ~crc >>> 0;
  for (let i = 0; i < bytes.length; i++) crc = CRC_TABLE[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  return ~crc >>> 0;
}

function dosTime(d) {
  const time = (d.getHours() << 11) | (d.getMinutes() << 5) | (d.getSeconds() >> 1);
  const date = ((Math.max(d.getFullYear(), 1980) - 1980) << 9) | ((d.getMonth() + 1) << 5) | d.getDate();
  return { time, date };
}

class ZipWriter {
  constructor() {
    this.parts = [];
    this.central = [];
    this.offset = 0;
  }

  add(path, bytes, mtime) {
    const name = new TextEncoder().encode(path);
    const crc = crc32(bytes);
    const valid = mtime instanceof Date && !Number.isNaN(mtime.getTime());
    const { time, date } = dosTime(valid ? mtime : new Date());
    const h = new DataView(new ArrayBuffer(30));
    h.setUint32(0, 0x04034b50, true);
    h.setUint16(4, 20, true);
    h.setUint16(6, 0x0800, true); // UTF-8-Dateinamen
    h.setUint16(8, 0, true); // Store
    h.setUint16(10, time, true);
    h.setUint16(12, date, true);
    h.setUint32(14, crc, true);
    h.setUint32(18, bytes.length, true);
    h.setUint32(22, bytes.length, true);
    h.setUint16(26, name.length, true);
    h.setUint16(28, 0, true);
    this.parts.push(h.buffer, name, bytes);

    const c = new DataView(new ArrayBuffer(46));
    c.setUint32(0, 0x02014b50, true);
    c.setUint16(4, 20, true);
    c.setUint16(6, 20, true);
    c.setUint16(8, 0x0800, true);
    c.setUint16(10, 0, true);
    c.setUint16(12, time, true);
    c.setUint16(14, date, true);
    c.setUint32(16, crc, true);
    c.setUint32(20, bytes.length, true);
    c.setUint32(24, bytes.length, true);
    c.setUint16(28, name.length, true);
    c.setUint32(42, this.offset, true);
    this.central.push(c.buffer, name);
    this.offset += 30 + name.length + bytes.length;
  }

  get size() { return this.offset; }
  get count() { return this.central.length / 2; }

  finish() {
    const cdSize = this.central.reduce((a, p) => a + p.byteLength, 0);
    const e = new DataView(new ArrayBuffer(22));
    e.setUint32(0, 0x06054b50, true);
    e.setUint16(8, this.count, true);
    e.setUint16(10, this.count, true);
    e.setUint32(12, cdSize, true);
    e.setUint32(16, this.offset, true);
    return new Blob([...this.parts, ...this.central, e.buffer], { type: "application/zip" });
  }
}

// ------------------------------------------------------------------ Speichern
// Liest eine Antwort vollständig und meldet dabei laufend die geladenen Bytes.
async function readAll(res, onBytes) {
  if (!res.body || !res.body.getReader) {
    const bytes = new Uint8Array(await res.arrayBuffer());
    onBytes(bytes.length);
    return bytes;
  }
  const reader = res.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    size += value.length;
    onBytes(value.length);
  }
  if (chunks.length === 1) return chunks[0];
  const bytes = new Uint8Array(size);
  let pos = 0;
  for (const c of chunks) { bytes.set(c, pos); pos += c.length; }
  return bytes;
}

// Gemeinsamer Ablauf für beide Speicherarten: mehrere Dateien gleichzeitig, Fortschritt, Abbruch.
// saveOne(entry, addBytes) lädt und speichert eine Datei; Rückgabe "skipped", wenn sie schon da ist.
async function runDownloads(planned, { workers, onProgress, signal }, saveOne) {
  const result = { downloaded: 0, skipped: 0, failed: 0, bytes: 0, cancelled: false, errors: [], failedItems: [] };
  const state = {
    done: 0,
    total: planned.length,
    bytesDone: 0,
    bytesTotal: planned.reduce((a, p) => a + (p.item.size || 0), 0),
    current: "",
  };
  const emit = () => onProgress && onProgress({ ...state });
  let next = 0;
  let fatal = null;
  emit();

  async function worker() {
    while (next < planned.length && !fatal) {
      if (signal && signal.aborted) { result.cancelled = true; return; }
      const entry = planned[next++];
      const expected = entry.item.size || 0;
      let got = 0;
      const addBytes = (n) => { got += n; state.bytesDone += n; emit(); };
      state.current = entry.path;
      try {
        if ((await saveOne(entry, addBytes)) === "skipped") {
          result.skipped++;
        } else {
          result.downloaded++;
          result.bytes += got;
        }
        // Wich die echte Größe von der angekündigten ab, die Gesamtsumme nachziehen.
        state.bytesTotal += got - expected;
        state.done++;
        state.line = "[" + state.done + "/" + state.total + "] " + entry.path;
      } catch (e) {
        state.bytesDone -= got;
        if ((signal && signal.aborted) || e instanceof CancelError) { result.cancelled = true; return; }
        if (isAuthError(e)) { fatal = e; return; }
        state.bytesTotal -= expected;
        result.failed++;
        result.failedItems.push(entry.item);
        result.errors.push(entry.path + ": " + e.message);
        state.done++;
        state.line = "[" + state.done + "/" + state.total + "] FEHLER " + entry.path + ": " + e.message;
      }
      emit();
      delete state.line;
    }
  }
  await Promise.all(Array.from({ length: Math.max(1, workers) }, worker));
  if (fatal) throw fatal;
  if (signal && signal.aborted) result.cancelled = true;
  return result;
}

// Speichert direkt in einen Ordner (Chrome/Edge). Vorhandene Dateien mit gleicher Größe werden übersprungen.
async function saveToFolder(api, planned, root, { onProgress, signal, workers = 4 } = {}) {
  const dirs = new Map(); // Ordner-Handles merken: spart bei vielen Dateien tausende Aufrufe
  const getDir = (parts) => {
    const key = parts.join("/");
    if (!dirs.has(key)) {
      const parent = parts.length > 1 ? getDir(parts.slice(0, -1)) : Promise.resolve(root);
      dirs.set(key, parts.length ? parent.then((d) => d.getDirectoryHandle(parts[parts.length - 1], { create: true })) : parent);
    }
    return dirs.get(key);
  };

  return runDownloads(planned, { workers, onProgress, signal }, async ({ item, path }, addBytes) => {
    const parts = path.split("/");
    const fileName = parts.pop();
    const dir = await getDir(parts);
    let existing = null;
    try { existing = await (await dir.getFileHandle(fileName)).getFile(); } catch (e) { /* neu */ }
    if (existing && item.size != null && existing.size === item.size) {
      addBytes(item.size);
      return "skipped";
    }
    const res = await api.fetchFile(item, signal);
    const handle = await dir.getFileHandle(fileName, { create: true });
    try {
      const writable = await handle.createWritable();
      if (res.body && res.body.pipeThrough) {
        const counter = new TransformStream({
          transform(chunk, ctl) { addBytes(chunk.byteLength); ctl.enqueue(chunk); },
        });
        // Bei Abbruch oder Fehler verwirft der Browser die halb geschriebenen Daten von selbst.
        await res.body.pipeThrough(counter).pipeTo(writable, { signal });
      } else {
        const blob = await res.blob();
        await writable.write(blob);
        await writable.close();
        addBytes(blob.size);
      }
    } catch (e) {
      // Keine leere Datei zurücklassen, wenn es sie vorher nicht gab.
      if (!existing) await dir.removeEntry(fileName).catch(() => {});
      throw e;
    }
    return "saved";
  });
}

// ZIP-Dateien zum Herunterladen. Bei sehr großen Mengen in mehrere Teile (je max. ca. 1,5 GB).
async function saveAsZip(api, planned, { onProgress, signal, onZip, workers = 3, maxPart = 1.5 * 1024 ** 3 } = {}) {
  let zip = new ZipWriter();
  let part = 1;
  let result;
  try {
    result = await runDownloads(planned, { workers, onProgress, signal }, async ({ item, path }, addBytes) => {
      const bytes = await readAll(await api.fetchFile(item, signal), addBytes);
      if (zip.count > 0 && (zip.size + bytes.length > maxPart || zip.count >= 65000)) {
        onZip(zip.finish(), part++);
        zip = new ZipWriter();
      }
      zip.add(path, bytes, item.updated ? new Date(item.updated) : null);
      return "saved";
    });
  } catch (e) {
    // Anmeldung abgelaufen: das bisher Geladene trotzdem als ZIP herausgeben.
    if (zip.count > 0) onZip(zip.finish(), part);
    throw e;
  }
  if (zip.count > 0 && !result.cancelled) onZip(zip.finish(), part);
  result.parts = zip.count > 0 && !result.cancelled ? part : part - 1;
  return result;
}

// Für Tests in Node exportieren, im Browser global machen.
const SC = {
  SchulCloud, Crawler, ApiError, CorsError, CancelError, safeName, planPaths, ZipWriter, crc32,
  saveAsZip, saveToFolder, isAuthError, taskPage, lessonPage,
};
if (typeof module !== "undefined") module.exports = SC;
else window.SC = SC;
