// Läuft in Node 18+: sammelt über web/app.js ein und schreibt eine ZIP-Datei.
const fs = require("fs");
const path = require("path");
const SC = require(path.join(__dirname, "..", "web", "app.js"));

(async () => {
  const [base, out] = process.argv.slice(2);
  const api = await SC.SchulCloud.login(base, "a@b.de", "pw");
  api.delay = 0;
  const progress = [];
  const report = await new SC.Crawler(api, { progress: (p) => progress.push(p) }).run();
  const planned = SC.planPaths(report.items);
  const blobs = [];
  const steps = [];
  const res = await SC.saveAsZip(api, planned, { onProgress: (p) => steps.push(p), onZip: (b) => blobs.push(b) });
  fs.writeFileSync(out, Buffer.from(await blobs[0].arrayBuffer()));

  // Kleine Teilgröße: mehrere ZIP-Teile
  const parts = [];
  const split = await SC.saveAsZip(api, planned, { onZip: (b, n) => parts.push(n), maxPart: 60 });

  // Abbruch vor dem Start: nichts wird geladen
  const ctrl = new AbortController();
  ctrl.abort();
  const aborted = await SC.saveAsZip(api, planned, { signal: ctrl.signal, onZip: () => { throw new Error("kein ZIP erwartet"); } });
  let cancelledScan = "";
  try { await new SC.Crawler(api).run({ signal: ctrl.signal }); } catch (e) { cancelledScan = e.constructor.name; }

  let badLogin = "";
  try { await SC.SchulCloud.login(base, "a@b.de", "falsch"); } catch (e) { badLogin = e.message; }
  const last = steps[steps.length - 1];
  console.log(JSON.stringify({
    found: report.items.length, warnings: report.warnings, result: res, paths: planned.map((p) => p.path), badLogin,
    scanProgress: progress[progress.length - 1], lastStep: last, splitParts: parts, splitFailed: split.failed,
    aborted: { cancelled: aborted.cancelled, downloaded: aborted.downloaded }, cancelledScan,
    order: report.items.map((i) => i.folders.join("/") + "/" + i.name),
  }));
})().catch((e) => { console.error(e); process.exit(1); });
