// Demo UI for the fileconv API. No dependencies; every request goes to this server.

const $ = (id) => document.getElementById(id);
const PREFERRED_TARGET = { pdf: "md", docx: "pdf", md: "pdf", csv: "json", json: "csv", png: "webp", jpg: "webp", webp: "png", gif: "webp", bmp: "png", tiff: "png" };
const POLL_MS = [400, 600, 900, 1300, 1800];

let formats = [];        // [{id, label, category, extensions, ...}]
let conversions = [];    // [{source, target, direct, steps, available, unavailable_reason, options}]
let authRequired = false;
let nextId = 1;
const rows = new Map();  // id -> row state

// --------------------------------------------------------------------- helpers
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === false || value == null) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) if (child != null) node.append(child);
  return node;
}

function humanSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1048576) return `${(bytes / 1024).toFixed(bytes < 10240 ? 1 : 0)} KB`;
  return `${(bytes / 1048576).toFixed(1)} MB`;
}

function headers() {
  const key = $("api-key").value.trim();
  return key ? { "X-API-Key": key } : {};
}

async function api(path, init = {}) {
  const response = await fetch(path, { ...init, headers: { ...headers(), ...(init.headers || {}) } });
  if (response.ok) return response;
  let message = `The server answered ${response.status}.`;
  let code = "http_error";
  try {
    const body = await response.json();
    if (body.error) { message = body.error.message; code = body.error.code; }
  } catch { /* non-JSON error body */ }
  const error = new Error(message);
  error.code = code;
  throw error;
}

const formatById = (id) => formats.find((f) => f.id === id);
const optionsFor = (source, target) => conversions.find((c) => c.source === source && c.target === target)?.options ?? [];

function guessSource(filename) {
  const ext = filename.includes(".") ? filename.split(".").pop().toLowerCase() : "";
  return formats.find((f) => f.extensions.includes(ext))?.id ?? null;
}

function viaOf(conversion) {
  // "docx→pdf (LibreOffice)" -> intermediate formats between source and target
  return conversion.steps.slice(0, -1).map((s) => s.split("→")[1].split(" ")[0]);
}

// --------------------------------------------------------------------- rows
async function addFiles(fileList) {
  await ready; // formats must be loaded before files can be classified
  const files = [...fileList];
  const maxBytes = Number($("max-mb").textContent) * 1048576;
  for (const file of files) {
    const source = guessSource(file.name);
    const targets = conversions.filter((c) => c.source === source);
    const preferred = targets.find((c) => c.target === PREFERRED_TARGET[source] && c.available) ?? targets.find((c) => c.available);
    const row = { id: nextId++, file, source, target: preferred?.target ?? null, values: {}, busy: false, node: null };
    if (!source) row.error = `Unsupported file type. Supported formats: ${formats.map((f) => f.id).join(", ")}.`;
    else if (file.size > maxBytes) row.error = `This file is ${humanSize(file.size)}; the limit is ${$("max-mb").textContent} MB.`;
    else if (file.size === 0) row.error = "This file is empty.";
    rows.set(row.id, row);
    row.node = buildRow(row);
    $("rows").append(row.node);
  }
  refreshChrome();
}

function buildRow(row) {
  const fmt = row.source ? formatById(row.source) : null;
  const tag = el("span", { class: "tag", "data-cat": fmt?.category ?? "", text: row.source ?? "?" });
  const name = el("div", { class: "name" }, el("span", { class: "fname", text: row.file.name, title: row.file.name }), el("span", { class: "meta", text: humanSize(row.file.size) }));

  const select = el("select", { "aria-label": `Target format for ${row.file.name}` });
  const targets = conversions.filter((c) => c.source === row.source);
  for (const c of targets) {
    const via = c.direct ? "" : ` (via ${viaOf(c).join(", ")})`;
    select.append(el("option", { value: c.target, text: c.target + via, disabled: !c.available, title: c.unavailable_reason ?? "" }));
  }
  if (row.target) select.value = row.target;
  select.addEventListener("change", () => { row.target = select.value; row.values = {}; renderOptions(row); });

  const to = el("label", { class: "to" }, "Convert to", select);
  const remove = el("button", { type: "button", class: "icon remove", "aria-label": `Remove ${row.file.name}`, text: "×", onclick: () => removeRow(row) });
  const convert = el("button", { type: "button", class: "row-convert", text: "Convert", onclick: () => convertRow(row) });
  const msg = el("span", { class: "msg", text: "Ready" });
  const state = el("div", { class: "state" }, msg, convert);
  const extra = el("div", { class: "extra" });
  row.ui = { select, convert, msg, state, extra, remove };

  const node = el("li", { class: "row", "data-state": "idle" }, tag, name, targets.length ? to : null, remove, state, extra);
  row.node = node; // setState() below needs it before buildRow returns
  if (row.error) setState(row, "error", row.error);
  else renderOptions(row);
  return node;
}

function renderOptions(row) {
  row.ui.extra.querySelector("details")?.remove();
  const specs = row.target ? optionsFor(row.source, row.target) : [];
  if (!specs.length) return;
  const grid = el("div", { class: "opt-grid" });
  for (const spec of specs) {
    const id = `opt-${row.id}-${spec.name}`;
    const note = el("small", { text: spec.description });
    let input;
    if (spec.type === "bool") {
      input = el("input", { type: "checkbox", id, checked: !!spec.default });
      input.addEventListener("change", () => setValue(row, spec, input.checked));
      grid.append(el("div", { class: "opt" }, el("label", { class: "opt inline", for: id }, input, spec.name), note));
      continue;
    }
    if (spec.type === "choice") {
      input = el("select", { id }, spec.choices.map((c) => el("option", { value: c, text: c, selected: c === spec.default })));
    } else if (spec.type === "int" || spec.type === "float") {
      input = el("input", { type: "number", id, value: spec.default, min: spec.min, max: spec.max, step: spec.type === "int" ? 1 : "any" });
    } else {
      input = el("input", { type: spec.secret ? "password" : "text", id, value: spec.secret ? "" : spec.default ?? "", autocomplete: "off" });
    }
    input.addEventListener("change", () => setValue(row, spec, input.value));
    grid.append(el("div", { class: "opt" }, el("label", { for: id, text: spec.name }), input, note));
  }
  row.ui.extra.prepend(el("details", { class: "opts" }, el("summary", { text: "Options" }), grid));
}

function setValue(row, spec, raw) {
  const same = String(raw) === String(spec.default ?? "");
  if (same || raw === "") delete row.values[spec.name];
  else row.values[spec.name] = raw;
}

function setState(row, state, message, { progress = null, warnings = [] } = {}) {
  const { msg, state: area, extra } = row.ui;
  row.node.dataset.state = state;
  msg.textContent = message;
  area.querySelector(".download")?.remove();
  extra.querySelector(".bar")?.remove();
  extra.querySelector(".warn")?.remove();
  if (progress !== null) {
    const bar = el("div", { class: "bar" + (progress < 0 ? " indeterminate" : ""), role: "progressbar", "aria-label": "Conversion progress" }, el("span"));
    if (progress >= 0) bar.firstChild.style.width = `${progress}%`;
    extra.append(bar);
  }
  if (warnings.length) extra.append(el("ul", { class: "warn" }, warnings.map((w) => el("li", { text: w }))));
  const idle = state === "idle" || state === "error";
  row.ui.convert.hidden = !(idle && row.target && !row.error);
  row.ui.select.disabled = !idle || !!row.error; // a rejected file cannot be retried with another target
}

function removeRow(row) {
  if (row.taskId) api(`/v1/tasks/${row.taskId}`, { method: "DELETE" }).catch(() => {});
  row.removed = true;
  rows.delete(row.id);
  row.node.remove();
  refreshChrome();
}

function refreshChrome() {
  document.body.classList.toggle("has-files", rows.size > 0);
  $("actions").hidden = rows.size === 0;
  $("convert-all").disabled = ![...rows.values()].some((r) => r.target && !r.error && !r.busy && r.node.dataset.state !== "done");
}

// --------------------------------------------------------------------- conversion
async function convertRow(row) {
  if (row.busy || !row.target) return;
  row.busy = true;
  refreshChrome();
  try {
    setState(row, "working", "Uploading…", { progress: -1 });
    const form = new FormData();
    form.append("file", row.file);
    form.append("target", row.target);
    if (Object.keys(row.values).length) form.append("options", JSON.stringify(row.values));
    const created = await (await api("/v1/tasks", { method: "POST", body: form })).json();
    row.taskId = created.id;

    let task = created;
    for (let attempt = 0; !["succeeded", "failed", "cancelled"].includes(task.state) && !row.removed; attempt++) {
      const steps = task.steps.length;
      const text = task.state === "queued" ? "Waiting for a free converter…"
        : steps > 1 ? `Converting, step ${Math.max(task.progress.step, 1)} of ${steps}: ${task.steps[Math.max(task.progress.step, 1) - 1]}`
        : "Converting…";
      setState(row, "working", text, { progress: steps > 1 ? task.progress.percent : -1 });
      await new Promise((resolve) => setTimeout(resolve, POLL_MS[Math.min(attempt, POLL_MS.length - 1)]));
      task = await (await api(`/v1/tasks/${row.taskId}`)).json();
    }
    if (row.removed) return;
    if (task.state === "succeeded") showResult(row, task);
    else setState(row, "error", task.error?.message ?? "The conversion did not finish.", { warnings: task.warnings });
  } catch (error) {
    if (!row.removed) setState(row, "error", error.message);
  } finally {
    row.busy = false;
    if (!row.removed) refreshChrome();
  }
}

function showResult(row, task) {
  setState(row, "done", `${task.result.filename}, ${humanSize(task.result.size)}`, { warnings: task.warnings });
  const link = el("a", { class: "download", href: task.result.url, download: task.result.filename, text: "Download" });
  if (authRequired) {
    // The browser cannot attach the API-key header to a plain link, so fetch the bytes ourselves.
    link.addEventListener("click", async (event) => {
      event.preventDefault();
      try {
        const blob = await (await api(task.result.url)).blob();
        const url = URL.createObjectURL(blob);
        const temp = el("a", { href: url, download: task.result.filename });
        document.body.append(temp);
        temp.click();
        temp.remove();
        setTimeout(() => URL.revokeObjectURL(url), 10000);
      } catch (error) {
        row.ui.msg.textContent = error.message;
      }
    });
  }
  row.ui.state.append(link);
}

// --------------------------------------------------------------------- start up
function showNotice(text) {
  $("notice").textContent = text;
  $("notice").hidden = !text;
}

async function init() {
  try {
    const health = await (await fetch("/v1/health")).json();
    authRequired = health.auth_required;
    $("max-mb").textContent = health.max_upload_mb;
    $("key-field").hidden = !authRequired;
    const missing = Object.entries(health.dependencies).filter(([, d]) => !d.available);
    if (missing.length) showNotice(`Some conversions are unavailable: ${missing.map(([name, d]) => d.detail || name).join("; ")}.`);
  } catch {
    showNotice("Cannot reach the fileconv server.");
    return;
  }
  const load = async () => {
    const data = await (await api("/v1/formats")).json();
    formats = data.formats;
    conversions = data.conversions;
  };
  try { await load(); } catch (error) {
    if (error.code === "unauthorized") {
      showNotice("Enter the API key to continue.");
      $("api-key").addEventListener("change", async () => { try { await load(); showNotice(""); } catch (e) { showNotice(e.message); } });
    } else showNotice(error.message);
  }
}

const drop = $("drop");
const picker = $("picker");
drop.addEventListener("click", () => picker.click());
drop.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); picker.click(); } });
picker.addEventListener("change", () => { const chosen = [...picker.files]; picker.value = ""; addFiles(chosen); });
["dragenter", "dragover"].forEach((type) => drop.addEventListener(type, (event) => { event.preventDefault(); drop.classList.add("is-over"); }));
["dragleave", "drop"].forEach((type) => drop.addEventListener(type, (event) => { event.preventDefault(); drop.classList.remove("is-over"); }));
drop.addEventListener("drop", (event) => addFiles([...event.dataTransfer.files]));
// dropping a file outside the zone should not make the browser navigate to it
window.addEventListener("dragover", (event) => event.preventDefault());
window.addEventListener("drop", (event) => event.preventDefault());

$("convert-all").addEventListener("click", () => {
  for (const row of rows.values()) if (row.target && !row.error && !row.busy && row.node.dataset.state !== "done") convertRow(row);
});
$("clear").addEventListener("click", () => { for (const row of [...rows.values()]) removeRow(row); });

const ready = init();
