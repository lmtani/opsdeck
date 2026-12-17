// Projects: the places OpsDeck watches (the backend's sources), which the
// Logs and the Shield both read. This module owns their list, the top-bar
// control that manages it from any tab and the modal that adds or edits one.
// A view asks for the projects that feed it (`sourcesFor`) and listens to
// `sources:change` on `document`.

import { api } from "./api.js";
import { pulseIcon } from "./icons.js";
import { hideTooltip, setupTooltips } from "./tooltip.js";
import { closeModal, confirmDanger, escapeHtml, messageHtml, openModal, toast } from "./ui.js";

// How each kind of project is presented: its form fields and what reading it takes.
export const SOURCE_KINDS = {
  gcp: {
    label: "Google Cloud",
    tag: "GCP",
    fields: [{ key: "project", label: "GCP project", placeholder: "my-project-prod" }],
    hint:
      "Read with your Application Default Credentials (gcloud auth application-default login). " +
      "Saving checks what each view can read there and names the roles that are missing.",
  },
};

// The views a project feeds; it feeds all of them unless turned off for some.
export const FEATURES = [
  { key: "logs", label: "Logs", what: "Saved filters and queries read its logs." },
  {
    key: "shield",
    label: "Shield",
    what: "Watches what it exposes to the internet and who gets in.",
  },
  {
    key: "alerts",
    label: "Alerts",
    what: "Shows what its alert policies say is wrong, now and lately.",
  },
];

let sources = [];
let editingId = null;
// what a project's access check answered, by id: {checking} | {report} | {problem}
const reports = new Map();

export function kindOf(source) {
  return (
    SOURCE_KINDS[source?.kind] || {
      label: source?.kind || "unknown",
      tag: String(source?.kind || "?").toUpperCase(),
      fields: [],
      hint: "",
    }
  );
}

// The place a project reads, from its kind's fields (for GCP, the project ID).
export function sourcePlace(source) {
  return kindOf(source)
    .fields.map((field) => source.config?.[field.key])
    .filter(Boolean)
    .join(" · ");
}

export const getSources = () => sources;
export const sourceById = (id) => sources.find((source) => source.id === id) || null;
const feeds = (source, feature) => !(source.off || []).includes(feature);
export const sourcesFor = (feature) => sources.filter((source) => feeds(source, feature));

function plural(count, noun) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

// ----- the list ----------------------------------------------------------

export async function loadSources() {
  sources = await api.listSources();
  for (const id of [...reports.keys()]) {
    if (!sourceById(id)) reports.delete(id);
  }
  renderControl();
  renderList();
  document.dispatchEvent(new CustomEvent("sources:change"));
}

function renderControl() {
  const button = document.getElementById("projects-btn");
  button.classList.toggle("is-empty", sources.length === 0);
  document.getElementById("projects-label").textContent = sources.length
    ? plural(sources.length, "project")
    : "Add a project";
}

// The top bar's dot: whether the projects can be read at all (the
// credentials). `problem` says why not, in the button's tooltip.
export function setProjectsHealth(ok, problem = "") {
  const button = document.getElementById("projects-btn");
  button.classList.toggle("is-ok", ok === true);
  button.classList.toggle("is-down", ok === false);
  if (problem) button.dataset.hint = problem;
  else delete button.dataset.hint;
}

// One toggle per view: on while the view reads the project.
function featureChips(off) {
  return FEATURES.map(({ key, label, what }) => {
    const on = !off.includes(key);
    return (
      `<button type="button" class="feed-chip${on ? " is-on" : ""}" data-feature="${key}" ` +
      `aria-pressed="${on}" data-hint="${escapeHtml(label)}" data-hint-sub="${escapeHtml(what)}">` +
      `${escapeHtml(label)}</button>`
    );
  }).join("");
}

// One line per view that reads the project: whether it can, why not, and the
// parts of it that it cannot (each naming the role to grant).
function checklistHtml(report) {
  if (!report.checks.length) {
    return '<p class="access-none">No view reads this project: turn one on to check it.</p>';
  }
  const lines = report.checks.map((check) => {
    const label = FEATURES.find((feature) => feature.key === check.feature)?.label || check.feature;
    const state = !check.ok ? "fail" : check.message || check.notes.length ? "warn" : "ok";
    const mark = { ok: "✓", warn: "!", fail: "✕" }[state];
    const said = check.ok
      ? check.message || (check.notes.length ? "can be read, except:" : "can be read")
      : check.message || "cannot be read";
    const notes = check.notes.length
      ? `<ul class="access-notes">${check.notes.map((note) => `<li>${messageHtml(note)}</li>`).join("")}</ul>`
      : "";
    return (
      `<li class="is-${state}"><span class="access-mark" aria-hidden="true">${mark}</span>` +
      `<div><b>${escapeHtml(label)}</b> <span>${messageHtml(said)}</span>${notes}</div></li>`
    );
  });
  return `<ul class="access-list">${lines.join("")}</ul>`;
}

function reportHtml(entry) {
  if (!entry) return "";
  if (entry.checking) {
    return '<div class="source-check is-checking"><span class="btn-spin" aria-hidden="true">↻</span> Checking what each view can read…</div>';
  }
  if (entry.problem) {
    return `<div class="source-check is-error">${messageHtml(entry.problem)}</div>`;
  }
  return `<div class="source-check is-report">${checklistHtml(entry.report)}</div>`;
}

function renderList() {
  const container = document.getElementById("projects-list");
  if (!sources.length) {
    container.innerHTML =
      '<p class="projects-empty">None yet. A project is a place OpsDeck watches, such as a Google Cloud project: ' +
      "the Logs query it and the Shield watches what it exposes.</p>";
    return;
  }
  container.innerHTML = sources
    .map((source) => {
      const place = sourcePlace(source);
      const name = escapeHtml(source.name);
      // a project named after its ID shows it once
      const where =
        place === source.name ? "" : `<span class="source-place">${escapeHtml(place)}</span>`;
      const entry = reports.get(source.id);
      return `
        <div class="project-item" data-id="${escapeHtml(source.id)}">
          <div class="project-main">
            <span class="source-kind" data-hint="${escapeHtml(kindOf(source).label)}">${escapeHtml(kindOf(source).tag)}</span>
            <span class="project-names"><span class="source-name" data-tip="${name}">${name}</span>${where}</span>
            <span class="feed-chips">${featureChips(source.off || [])}</span>
            <span class="project-actions">
              <button type="button" class="card-action${entry ? " is-on" : ""}" data-check aria-label="Check access to ${name}"
                data-hint="Check access" data-hint-sub="Reads a little from it to tell what each view can see and which roles are missing.">${pulseIcon(12)}</button>
              <button type="button" class="card-action" data-edit aria-label="Edit ${name}" data-hint="Edit">✎</button>
              <button type="button" class="card-action danger" data-delete aria-label="Remove ${name}" data-hint="Remove">✕</button>
            </span>
          </div>
          ${reportHtml(entry)}
        </div>`;
    })
    .join("");
}

/** Turns a view on or off for a project; a refusal is told and the list read again. */
export async function setFeature(source, feature, on) {
  const off = (source.off || []).filter((item) => item !== feature);
  if (!on) off.push(feature);
  try {
    await api.updateSource(source.id, { name: source.name, config: source.config, off });
    reports.delete(source.id);
  } catch (error) {
    toast(error.message, "error", 6000);
  }
  await loadSources();
}

function toggleFeature(source, feature, chip) {
  chip.classList.toggle("is-on"); // at once; the list is drawn again with the answer
  return setFeature(source, feature, !feeds(source, feature));
}

async function checkAccess(source) {
  if (reports.has(source.id)) {
    reports.delete(source.id); // a second click folds the answer away
    renderList();
    return;
  }
  reports.set(source.id, { checking: true });
  renderList();
  let entry;
  try {
    const { kind, config, off } = source;
    entry = { report: await api.checkSource({ kind, config, off }) };
  } catch (error) {
    entry = { problem: error.message };
  }
  if (!reports.get(source.id)?.checking) return; // folded away meanwhile
  reports.set(source.id, entry);
  renderList();
}

function removeSource(source) {
  confirmDanger(
    `Remove the project “${source.name}”? The Shield forgets what it had accepted there.`,
    async () => {
      try {
        await api.deleteSource(source.id);
        toast("Project removed", "success");
      } catch (error) {
        toast(error.message, "error", 6000);
      }
      await loadSources();
    }
  );
}

function onListClick(event) {
  const source = sourceById(event.target.closest(".project-item")?.dataset.id);
  if (!source) return;
  hideTooltip(); // the row is drawn again: its tooltip would point at nothing
  const chip = event.target.closest("[data-feature]");
  if (chip) toggleFeature(source, chip.dataset.feature, chip);
  else if (event.target.closest("[data-check]")) checkAccess(source);
  else if (event.target.closest("[data-edit]")) openSourceModal(source);
  else if (event.target.closest("[data-delete]")) removeSource(source);
}

// ----- the top-bar control -------------------------------------------------

function setOpen(open) {
  const button = document.getElementById("projects-btn");
  const pop = document.getElementById("projects-pop");
  pop.hidden = !open;
  button.setAttribute("aria-expanded", String(open));
  hideTooltip();
  if (!open) return;
  // keep it on screen where the top bar wraps
  pop.style.left = "0px";
  const over = pop.getBoundingClientRect().right - (window.innerWidth - 12);
  if (over > 0) pop.style.left = `${-over}px`;
}

const isOpen = () => !document.getElementById("projects-pop").hidden;
const modalOpen = () => Boolean(document.querySelector(".modal-backdrop:not([hidden])"));

export function openProjects() {
  setOpen(true);
  document.getElementById("projects-btn").focus();
}

function setupControl() {
  const button = document.getElementById("projects-btn");
  const pop = document.getElementById("projects-pop");
  button.addEventListener("click", () => {
    // with nothing to list, the button is the way in
    if (!sources.length && !isOpen()) openSourceModal();
    else setOpen(!isOpen());
  });
  document.getElementById("project-new-btn").addEventListener("click", () => openSourceModal());
  document.getElementById("projects-list").addEventListener("click", onListClick);
  // a modal opened from the list (edit, remove) leaves the list open behind it
  document.addEventListener("pointerdown", (event) => {
    if (!isOpen() || pop.contains(event.target) || button.contains(event.target)) return;
    if (event.target.closest(".modal-backdrop, .gh-tooltip")) return;
    setOpen(false);
  });
  // in the capture phase: the modals close on the same key further down, and
  // by then nothing would tell that the Esc was theirs
  document.addEventListener(
    "keydown",
    (event) => {
      if (event.key !== "Escape" || !isOpen() || modalOpen()) return;
      setOpen(false);
      button.focus();
    },
    true
  );
}

// ----- the project modal ---------------------------------------------------

function renderSourceFields(kindName, config = {}) {
  const kind = kindOf({ kind: kindName });
  document.getElementById("source-config").innerHTML = kind.fields
    .map(
      (field) => `
        <label class="field">
          <span>${escapeHtml(field.label)} *</span>
          <input data-config="${escapeHtml(field.key)}" required maxlength="120" class="mono"
            spellcheck="false" placeholder="${escapeHtml(field.placeholder)}"
            value="${escapeHtml(config[field.key] || "")}" />
        </label>`
    )
    .join("");
  document.getElementById("source-hint").textContent = kind.hint;
}

// `preset` prefills a new project's configuration (e.g. a project the Shield
// found behind another one).
export function openSourceModal(source = null, preset = {}) {
  editingId = source?.id || null;
  const form = document.getElementById("source-form");
  form.reset();
  document.getElementById("source-modal-title").textContent = source
    ? "Edit project"
    : "New project";
  form.kind.innerHTML = Object.entries(SOURCE_KINDS)
    .map(([key, kind]) => `<option value="${key}">${escapeHtml(kind.label)}</option>`)
    .join("");
  form.kind.value = source?.kind || "gcp";
  form.kind.disabled = Boolean(source); // the filters on it are written in its kind's language
  // one kind to choose from is no choice
  document.getElementById("source-kind-field").hidden = Object.keys(SOURCE_KINDS).length < 2;
  const config = source?.config || preset;
  form.name.value = source?.name || Object.values(preset).filter(Boolean).join(" · ");
  form.name.dataset.touched = source ? "1" : "";
  renderSourceFields(form.kind.value, config);
  document.getElementById("source-features").innerHTML = featureChips(source?.off || []);
  resetSourceCheck();
  openModal("source-modal");
}

// Saving a new project, a changed configuration or a view turned on first
// reads from it (POST /api/sources/check). When the answer has something to
// say, it stays in the modal as one line per view and Save asks again: "Save
// anyway" after a failure (it may fail for a reason that will pass, e.g.
// offline), "Save as is" when only parts of it cannot be read. Changing the
// configuration or the views checks again.

function showSourceCheck(state, html) {
  const box = document.getElementById("source-check");
  box.className = `source-check is-${state}`;
  box.innerHTML = html;
  box.hidden = false;
}

function resetSourceCheck() {
  const form = document.getElementById("source-form");
  delete form.dataset.checked;
  document.getElementById("source-check").hidden = true;
  document.getElementById("source-save-btn").textContent = "Save";
}

const sameConfig = (a = {}, b = {}) =>
  Object.keys({ ...a, ...b }).every((key) => (a[key] || "") === (b[key] || ""));

const formOff = () =>
  [...document.querySelectorAll("#source-features [data-feature]")]
    .filter((chip) => !chip.classList.contains("is-on"))
    .map((chip) => chip.dataset.feature);

// Whether saving can go on: true when every view reads all of it.
async function checkBeforeSaving(kind, config, off) {
  const button = document.getElementById("source-save-btn");
  const place = Object.values(config).filter(Boolean).join(" · ");
  showSourceCheck(
    "checking",
    `<span class="btn-spin" aria-hidden="true">↻</span> ${escapeHtml(`Checking what each view can read in ${place}…`)}`
  );
  button.textContent = "Checking…";
  let report;
  try {
    report = await api.checkSource({ kind, config, off });
  } catch (error) {
    showSourceCheck("error", messageHtml(error.message));
    document.getElementById("source-form").dataset.checked = "1";
    button.textContent = "Save anyway";
    return false;
  }
  if (report.checks.every((check) => check.ok && !check.message && !check.notes.length)) {
    document.getElementById("source-check").hidden = true;
    return true;
  }
  showSourceCheck("report", checklistHtml(report));
  document.getElementById("source-form").dataset.checked = "1";
  button.textContent = report.ok ? "Save as is" : "Save anyway";
  return false;
}

async function submitSource(event) {
  event.preventDefault();
  const form = event.target;
  const config = Object.fromEntries(
    [...form.querySelectorAll("[data-config]")].map((input) => [
      input.dataset.config,
      input.value.trim(),
    ])
  );
  const name = form.name.value.trim();
  const off = formOff();
  const button = document.getElementById("source-save-btn");
  const existing = editingId ? sourceById(editingId) : null;
  const kind = existing?.kind || form.kind.value;
  // nothing new to read: the same place and no view turned on
  const turnedOn = FEATURES.some(({ key }) => !off.includes(key) && !feeds(existing || {}, key));
  const known = existing && sameConfig(existing.config, config) && !turnedOn;
  button.disabled = true;
  try {
    if (!form.dataset.checked && !known && !(await checkBeforeSaving(kind, config, off))) return;
    button.textContent = "Saving…";
    if (editingId) {
      await api.updateSource(editingId, { name, config, off });
      reports.delete(editingId);
    } else {
      await api.createSource({ name, kind, config, off });
    }
    toast(editingId ? "Project updated" : "Project added", "success");
    closeModal("source-modal");
    await loadSources();
  } catch (error) {
    toast(error.message, "error", 6000);
    resetSourceCheck();
  } finally {
    button.disabled = false;
  }
}

function setupModal() {
  const form = document.getElementById("source-form");
  form.addEventListener("submit", submitSource);
  form.kind.addEventListener("change", () => {
    renderSourceFields(form.kind.value);
    resetSourceCheck();
  });
  // a new project is named after what it reads until the name is typed
  form.name.addEventListener("input", () => {
    form.name.dataset.touched = "1";
  });
  document.getElementById("source-config").addEventListener("input", (event) => {
    if (!event.target.matches("[data-config]")) return;
    resetSourceCheck();
    if (!form.name.dataset.touched) form.name.value = event.target.value.trim();
  });
  document.getElementById("source-features").addEventListener("click", (event) => {
    const chip = event.target.closest("[data-feature]");
    if (!chip) return;
    const on = chip.classList.toggle("is-on");
    chip.setAttribute("aria-pressed", String(on));
    resetSourceCheck();
  });
}

export async function initSources() {
  setupTooltips(document.getElementById("projects"), document.getElementById("source-modal"));
  setupControl();
  setupModal();
  await loadSources();
}
