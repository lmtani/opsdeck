// Alerts view: what the alert policies of every project (sources.js) say is
// wrong right now, and what they said over the window, on one time axis so
// that incidents of different projects line up. The backend reads the
// incidents and the policies; this module draws them. An incident is read in
// a side panel, so the timeline stays in sight, with what the logs say around
// it, which the Logs tab opens whole (logs.js). Muting a policy is this
// browser's own state: nothing changes in the provider.

import { api } from "./api.js";
import { setBadgeCount } from "./badge.js";
import { bellIcon } from "./icons.js";
import { openIncidentLogs } from "./logs.js";
import { openChoiceMenu } from "./menu.js";
import { createNotifier, notificationsBlocked, notificationsSupported } from "./notifications.js";
import { createPoller } from "./poller.js";
import { getSources, openProjects, openSourceModal, sourcesFor } from "./sources.js";
import { setupTooltips } from "./tooltip.js";
import { escapeHtml, LOCALE, messageHtml, toast } from "./ui.js";

const WINDOW_KEY = "opsdeck.alerts.window";
const FOLDED_KEY = "opsdeck.alerts.folded";
const MUTED_KEY = "opsdeck.alerts.muted";
const NAMES_KEY = "opsdeck.alerts.names"; // the width given to the names, in px
const LAYOUT_KEY = "opsdeck.alerts.layout"; // how the reader arranged the board
const NAMES_MIN = 140;
const NAMES_STEP = 16; // what an arrow key moves the divider by
const STALE_MS = 60_000; // the backend keeps a reading this long
const LISTED = 8; // incidents of a policy listed before "show all"
const LOGS_SHOWN = 8; // log entries of an incident listed before "show all"
const LOGS_WAIT = 300; // ms an incident stays in the panel before its logs are read
const BUCKETS = 96; // stretches a project's own lane is cut into
const DENSE_FLOOR = 4; // incidents at once a full-height column stands for, at least
const NAMED = 3; // policies a stretch names in its tooltip
const MINUTE = 60_000;
const HOUR = 3_600_000;
const DAY = 24 * HOUR;

const WINDOWS = [
  { key: "24h", label: "24 h", words: "the last 24 hours", short: "24 h", ms: DAY },
  { key: "7d", label: "7 d", words: "the last 7 days", short: "7 d", ms: 7 * DAY },
  { key: "30d", label: "30 d", words: "the last 30 days", short: "30 d", ms: 30 * DAY },
];
// how bad the policy's author said it is; most policies say nothing
const SEVERITIES = {
  critical: { mark: "▲", word: "critical", rank: 0 },
  error: { mark: "▲", word: "error", rank: 1 },
  warning: { mark: "△", word: "warning", rank: 2 },
  none: { mark: "●", word: "", rank: 3 },
};
// what Google Cloud calls the things incidents fire on, in plainer words
const RESOURCES = {
  pubsub_subscription: "subscription",
  pubsub_topic: "topic",
  cloud_run_revision: "Cloud Run",
  cloud_run_job: "Cloud Run job",
  gae_app: "App Engine",
  cloud_function: "function",
  cloudsql_database: "Cloud SQL",
  cloud_tasks_queue: "task queue",
  cloud_scheduler_job: "scheduler job",
  gce_instance: "VM",
  gcs_bucket: "bucket",
  k8s_container: "container",
  k8s_pod: "pod",
  k8s_cluster: "cluster",
  uptime_url: "uptime check",
  https_lb_rule: "load balancer",
  bigquery_dataset: "dataset",
  redis_instance: "Redis",
};

let sources = [];
let windowKey = "7d";
let polling = true;
let every = 120;
let everyChoices = [120];
let poller = null;
let visible = false;
let rounds = 0;
let lastRefresh = 0;
let standing = [];
let mutedShown = false;
// the stretch of the window the reader zoomed into, {start, end} in ms; null
// is the whole window
let zoom = null;
let mutedListed = false; // the list of muted policies, above the board
// per source id: {overview, problem, loading}. The overview is of the window on
// screen (chooseWindow drops the others); a problem beside it means it is the
// last one that could be read
const projects = new Map();
// what was asked about an incident, by `source|incident`: {loading, report,
// problem, window}; `window` is the one the report counted over
const reports = new Map();
// what the logs say around an incident, by `source|incident`: {loading, logs,
// problem, at}; `at` is when it was read. Read when the incident is opened,
// once it stayed in the panel for LOGS_WAIT, so stepping through a list with
// ↑ ↓ costs no read per step
const evidence = new Map();
const logsAll = new Set(); // the `source|incident` listing every entry read
const logsOpen = new Set(); // `source|incident|entry` lines showing their body
let logsTimer = 0;
// the incident the side panel shows: {place, sourceId, policyId, incidentId}.
// `place` is the list it was opened from, "open" or "policy", which is the
// list ↑ and ↓ step through
let reading = null;
const policiesOpen = new Set(); // `source|policy` rows listing their incidents
const policiesAll = new Set(); // the ones listing every incident
const quietOpen = new Set(); // the projects listing the policies that did not fire
const drawn = new WeakMap(); // the HTML each section holds

const notifier = createNotifier({
  enabledKey: "opsdeck.alerts.notify",
  markPrefix: "opsdeck.alerts.notified.",
  tag: "opsdeck-alerts-",
});
const NOTIFY_ID = "incidents";

// ----- small helpers ---------------------------------------------------------

function stored(key, fallback) {
  try {
    const value = JSON.parse(localStorage.getItem(key));
    return value ?? fallback;
  } catch {
    return fallback;
  }
}

function store(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* not remembered */
  }
}

// A section is only drawn again when it changed: a refresh in the background
// must not close what is being read.
function setHtml(node, html) {
  if (drawn.get(node) === html) return;
  drawn.set(node, html);
  node.innerHTML = html;
}

const windowOf = (key) => WINDOWS.find((item) => item.key === key) || WINDOWS[1];
const currentWindow = () => windowOf(windowKey);
const plural = (count, one, many) => `${count.toLocaleString(LOCALE)} ${count === 1 ? one : many}`;
const severityOf = (value) => SEVERITIES[value] || SEVERITIES.none;
const clock = (date) =>
  date.toLocaleTimeString(LOCALE, { hourCycle: "h23", hour: "2-digit", minute: "2-digit" });
const day = (date) => date.toLocaleDateString(LOCALE, { month: "short", day: "numeric" });
const sameDay = (a, b) => a.toDateString() === b.toDateString();
// a day that may be years back: "Mar 10, 2026"
const dated = (date) =>
  date.toLocaleDateString(LOCALE, { year: "numeric", month: "short", day: "numeric" });
const stamp = (date) => (sameDay(date, new Date()) ? clock(date) : `${day(date)} ${clock(date)}`);

// "42 s", "17 min", "3 h 20 min", "15 h", "5 d 2 h", "190 d"
function span(ms) {
  const seconds = Math.max(0, Math.round(ms / 1000));
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 10) return minutes % 60 ? `${hours} h ${minutes % 60} min` : `${hours} h`;
  if (hours < 48) return `${hours} h`;
  const days = Math.floor(hours / 24);
  if (days < 14) return hours % 24 ? `${days} d ${hours % 24} h` : `${days} d`;
  return `${days} d`;
}

function project(sourceId) {
  if (!projects.has(sourceId)) projects.set(sourceId, {});
  return projects.get(sourceId);
}

const resourceWord = (kind) => RESOURCES[kind] || kind.replaceAll("_", " ");
// "subscription orders-push", "Cloud Run", or "" when the provider names nothing
const subjectWords = (incident) =>
  [resourceWord(incident.resource), incident.subject].filter(Boolean).join(" ");
const lasted = (incident, now = Date.now()) =>
  (incident.closed_at ? Date.parse(incident.closed_at) : now) - Date.parse(incident.opened_at);

// ----- muted policies ----------------------------------------------------------

const mutedKey = (sourceId, policyId) => `${sourceId}|${policyId}`;
const isMuted = (sourceId, policyId) => mutedKey(sourceId, policyId) in stored(MUTED_KEY, {});

function setMuted(sourceId, policyId, name, on) {
  const all = stored(MUTED_KEY, {});
  if (on) all[mutedKey(sourceId, policyId)] = name;
  else delete all[mutedKey(sourceId, policyId)];
  store(MUTED_KEY, all);
}

// Every policy muted in this browser, by project then name. A mute outlives
// the window its policy last fired in, and the project it was made for.
function mutedPolicies() {
  return Object.entries(stored(MUTED_KEY, {}))
    .map(([key, name]) => {
      const cut = key.indexOf("|");
      const sourceId = key.slice(0, cut);
      const policyId = key.slice(cut + 1);
      const source = sources.find((item) => item.id === sourceId);
      const overview = project(sourceId).overview;
      return {
        sourceId,
        policyId,
        source,
        // as it is called now, when the project's reading says
        name:
          overview?.roster?.find((brief) => brief.id === policyId)?.name ||
          name ||
          policyId.slice(policyId.lastIndexOf("/") + 1),
        fired: Boolean(overview?.activity.some((item) => item.policy_id === policyId)),
      };
    })
    .sort(
      (a, b) =>
        (a.source?.name || "\uffff").localeCompare(b.source?.name || "\uffff") ||
        a.name.localeCompare(b.name)
    );
}

function mutedListHtml(muted) {
  const rows = muted
    .map((item) => {
      const ids = `data-source="${escapeHtml(item.sourceId)}" data-policy="${escapeHtml(item.policyId)}"`;
      const name = item.fired
        ? `<button type="button" class="al-jump" data-act="jump-policy" ${ids} data-hint="Show its lane">${escapeHtml(item.name)}</button>`
        : `<span>${escapeHtml(item.name)}</span>`;
      return (
        `<li>${name}<span class="al-project">${escapeHtml(item.source?.name || "a project no longer read")}</span>` +
        `<button type="button" class="sh-more" data-act="unmute" ${ids} data-name="${escapeHtml(item.name)}">Unmute</button></li>`
      );
    })
    .join("");
  return (
    '<div class="al-muted-box">' +
    '<p class="al-dim">Muted in this browser: their incidents stay out of Open now, the badge and the notifications. Nothing changes in the projects.</p>' +
    `<ul>${rows}</ul>` +
    (muted.length > 1
      ? '<button type="button" class="sh-more" data-act="unmute-all">Unmute all</button>'
      : "") +
    "</div>"
  );
}

// ----- the board as the reader arranged it ---------------------------------------------

/* The board is the reader's to arrange, in this browser: `sections` are named
   groups of related projects, in their order, each with the ids of its
   projects; `order` is the order of the projects in no section and `policies`
   the order of a project's lanes, by project id. Whatever is not placed keeps
   the order it comes in: projects by name after the placed ones, policies as
   the backend ranks them, above the placed ones, since they are news. */
function layout() {
  const saved = stored(LAYOUT_KEY, {});
  const ids = (list) => (Array.isArray(list) ? list.filter((id) => typeof id === "string") : []);
  return {
    sections: (Array.isArray(saved.sections) ? saved.sections : [])
      .filter((section) => typeof section?.id === "string")
      .map((section) => ({
        id: section.id,
        name: typeof section.name === "string" ? section.name : "",
        folded: section.folded === true,
        sources: ids(section.sources),
      })),
    order: ids(saved.order),
    policies: Object.fromEntries(
      Object.entries(
        saved.policies && typeof saved.policies === "object" ? saved.policies : {}
      ).map(([sourceId, list]) => [sourceId, ids(list)])
    ),
  };
}

// A project removed from OpsDeck leaves the layout; one only turned off for
// the alerts keeps its place for when it is turned on again.
function saveLayout(next) {
  const known = new Set(getSources().map((source) => source.id));
  store(LAYOUT_KEY, {
    sections: next.sections.map((section) => ({
      ...section,
      sources: section.sources.filter((id) => known.has(id)),
    })),
    order: next.order.filter((id) => known.has(id)),
    policies: Object.fromEntries(
      Object.entries(next.policies).filter(([id, list]) => known.has(id) && list.length)
    ),
  });
}

// The board top to bottom: every section with the projects put in it, then,
// under `section: null`, the projects in none.
function arranged() {
  const { sections, order } = layout();
  const byId = new Map(sources.map((source) => [source.id, source]));
  const placed = new Set();
  const groups = sections.map((section) => {
    const found = section.sources.filter((id) => byId.has(id) && !placed.has(id));
    for (const id of found) placed.add(id);
    return { section, sources: found.map((id) => byId.get(id)) };
  });
  const rank = (source) => (order.includes(source.id) ? order.indexOf(source.id) : order.length);
  const loose = sources.filter((source) => !placed.has(source.id));
  return [...groups, { section: null, sources: loose.sort((a, b) => rank(a) - rank(b)) }];
}

// A project's lanes in the reader's order: the policies never placed first.
function arrangedActivity(sourceId, activity) {
  const placed = layout().policies[sourceId];
  if (!placed?.length) return activity;
  return [...activity].sort((a, b) => placed.indexOf(a.policy_id) - placed.indexOf(b.policy_id));
}

// `id` put before `beforeId` in a copy of `list`, or at its end.
function putBefore(list, id, beforeId) {
  const next = list.filter((item) => item !== id);
  const at = beforeId ? next.indexOf(beforeId) : -1;
  next.splice(at < 0 ? next.length : at, 0, id);
  return next;
}

// What comes after `id` in `list`, the one being moved not counted.
function afterOf(list, id, moving) {
  const rest = list.filter((item) => item !== moving);
  return rest[rest.indexOf(id) + 1] ?? null;
}

// A project into a section (null: none), before another project or last.
function placeProject(sourceId, sectionId, beforeId = null) {
  const next = layout();
  const loose = arranged()
    .at(-1)
    .sources.map((source) => source.id)
    .filter((id) => id !== sourceId);
  for (const section of next.sections) {
    section.sources = section.sources.filter((id) => id !== sourceId);
  }
  const target = next.sections.find((section) => section.id === sectionId);
  if (sectionId && !target) return;
  if (target) target.sources = putBefore(target.sources, sourceId, beforeId);
  next.order = target ? loose : putBefore(loose, sourceId, beforeId);
  saveLayout(next);
  renderAll();
}

// One place up or down, crossing into the next section at an end of its own.
function stepProject(sourceId, delta) {
  const groups = arranged();
  const at = groups.findIndex((group) => group.sources.some((source) => source.id === sourceId));
  if (at < 0) return;
  const ids = groups[at].sources.map((source) => source.id);
  const index = ids.indexOf(sourceId);
  const own = groups[at].section?.id ?? null;
  if (delta < 0 && index > 0) placeProject(sourceId, own, ids[index - 1]);
  else if (delta < 0 && at > 0) placeProject(sourceId, groups[at - 1].section.id);
  else if (delta > 0 && index < ids.length - 1) placeProject(sourceId, own, ids[index + 2] ?? null);
  else if (delta > 0 && at < groups.length - 1) {
    const below = groups[at + 1];
    placeProject(sourceId, below.section?.id ?? null, below.sources[0]?.id ?? null);
  }
}

function placePolicy(sourceId, policyId, beforeId = null) {
  const overview = project(sourceId).overview;
  if (!overview) return;
  const next = layout();
  const shown = arrangedActivity(sourceId, overview.activity).map((item) => item.policy_id);
  const moved = putBefore(shown, policyId, beforeId);
  // the ones placed earlier that did not fire in this window keep a place, after these
  const kept = (next.policies[sourceId] || []).filter((id) => !moved.includes(id));
  next.policies[sourceId] = [...moved, ...kept];
  saveLayout(next);
  renderAll();
}

function stepPolicy(sourceId, policyId, delta) {
  const overview = project(sourceId).overview;
  if (!overview) return;
  const ids = arrangedActivity(sourceId, overview.activity).map((item) => item.policy_id);
  const index = ids.indexOf(policyId);
  if (delta < 0 && index > 0) placePolicy(sourceId, policyId, ids[index - 1]);
  else if (delta > 0 && index >= 0 && index < ids.length - 1)
    placePolicy(sourceId, policyId, ids[index + 2] ?? null);
}

function resetPolicies(sourceId) {
  const next = layout();
  delete next.policies[sourceId];
  saveLayout(next);
  renderAll();
}

let renaming = null; // the id of the section whose name is being typed

function changeSections(change) {
  const next = layout();
  next.sections = change(next.sections, next) || next.sections;
  saveLayout(next);
  renderAll();
}

function startRename(sectionId) {
  renaming = sectionId;
  renderAll();
  const input = document.querySelector(".al-section-input");
  input?.focus();
  input?.select();
}

// A new section, its name asked for at once; `sourceId` is the project it
// was made for, if any.
function addSection(sourceId = null) {
  const id = `s${Date.now().toString(36)}`;
  changeSections((sections) => [
    ...sections.map((section) => ({
      ...section,
      sources: section.sources.filter((item) => item !== sourceId),
    })),
    { id, name: "", folded: false, sources: sourceId ? [sourceId] : [] },
  ]);
  startRename(id);
  document
    .querySelector(`.al-section[data-section="${CSS.escape(id)}"]`)
    ?.scrollIntoView({ block: "nearest" });
}

function endRename(name) {
  const id = renaming;
  if (!id) return;
  renaming = null;
  if (name === null) return renderAll(); // Esc: as it was
  changeSections((sections) =>
    sections.map((section) =>
      section.id === id ? { ...section, name: name.trim().slice(0, 60) } : section
    )
  );
}

// Its projects go back to the ones in no section, after them.
function removeSection(sectionId) {
  changeSections((sections, next) => {
    const gone = sections.find((section) => section.id === sectionId);
    const loose = arranged()
      .at(-1)
      .sources.map((source) => source.id);
    next.order = [...loose, ...(gone?.sources || [])];
    return sections.filter((section) => section.id !== sectionId);
  });
}

function placeSection(sectionId, beforeId = null) {
  changeSections((sections) => {
    const order = putBefore(
      sections.map((section) => section.id),
      sectionId,
      beforeId
    );
    return order.map((id) => sections.find((section) => section.id === id));
  });
}

function stepSection(sectionId, delta) {
  const ids = layout().sections.map((section) => section.id);
  const index = ids.indexOf(sectionId);
  if (delta < 0 && index > 0) placeSection(sectionId, ids[index - 1]);
  else if (delta > 0 && index >= 0 && index < ids.length - 1)
    placeSection(sectionId, ids[index + 2] ?? null);
}

function foldSection(sectionId) {
  changeSections((sections) =>
    sections.map((section) =>
      section.id === sectionId ? { ...section, folded: !section.folded } : section
    )
  );
}

const sectionName = (section) => section.name || "Unnamed section";

// The handle of a row: dragged, it moves the row; clicked, it offers the same
// moves as a menu, which is the way on a touch screen and with the keyboard.
function gripHtml(kind, ids, what) {
  const data = Object.entries(ids)
    .map(([name, value]) => ` data-${name}="${escapeHtml(value)}"`)
    .join("");
  return (
    `<span class="al-grip" role="button" tabindex="0" draggable="true" data-act="grip" data-drag="${kind}"${data} ` +
    `aria-label="Move ${escapeHtml(what)}" data-hint="Drag to move" data-hint-sub="Click for the other ways to move it; Alt + ↑ ↓ moves it too."></span>`
  );
}

function gripMenu(grip) {
  const { drag: kind, source: sourceId, policy: policyId, section: sectionId } = grip.dataset;
  const moves = [
    { value: "up", label: "↑ up" },
    { value: "down", label: "↓ down" },
  ];
  if (kind === "policy") {
    const custom = Boolean(layout().policies[sourceId]?.length);
    openChoiceMenu(grip, {
      label: "Move",
      choices: [...moves, ...(custom ? [{ value: "auto", label: "automatic order" }] : [])],
      choose: (value) => {
        if (value === "auto") resetPolicies(sourceId);
        else stepPolicy(sourceId, policyId, value === "up" ? -1 : 1);
      },
    });
  } else if (kind === "section") {
    openChoiceMenu(grip, {
      label: "Section",
      choices: [
        ...moves,
        { value: "rename", label: "rename" },
        { value: "remove", label: "remove" },
      ],
      choose: (value) => {
        if (value === "rename") startRename(sectionId);
        else if (value === "remove") removeSection(sectionId);
        else stepSection(sectionId, value === "up" ? -1 : 1);
      },
    });
  } else {
    const { sections } = layout();
    const own = sections.find((section) => section.sources.includes(sourceId))?.id ?? "";
    openChoiceMenu(grip, {
      label: "Move",
      current: sections.length ? `in:${own}` : null,
      choices: [
        ...moves,
        ...(sections.length ? [{ value: "in:", label: "no section" }] : []),
        ...sections.map((section) => ({ value: `in:${section.id}`, label: sectionName(section) })),
        { value: "new", label: "+ new section" },
      ],
      choose: (value) => {
        if (value === "new") addSection(sourceId);
        else if (value.startsWith("in:")) placeProject(sourceId, value.slice(3) || null);
        else stepProject(sourceId, value === "up" ? -1 : 1);
      },
    });
  }
}

// ----- what is open --------------------------------------------------------------

// Every open incident with its project, the most urgent first: from each
// project's own reading, or from the badge's while that one is on its way.
const openOf = (sourceId) =>
  project(sourceId).overview?.open ||
  standing.find((item) => item.source_id === sourceId)?.open ||
  [];

function openIncidents() {
  const found = [];
  for (const source of sources) {
    for (const incident of openOf(source.id)) found.push({ source, incident });
  }
  return found.sort(
    (a, b) =>
      severityOf(a.incident.severity).rank - severityOf(b.incident.severity).rank ||
      Date.parse(b.incident.opened_at) - Date.parse(a.incident.opened_at)
  );
}

const rowKey = (place, sourceId, incidentId) => `${place}|${sourceId}|${incidentId}`;
const reportKey = (sourceId, incidentId) => `${sourceId}|${incidentId}`;
const isReading = (sourceId, incidentId) =>
  reading?.sourceId === sourceId && reading.incidentId === incidentId;

// One incident as a line that opens the side panel on it. `place` is where it
// is listed: "open" (with its project and how long it has been open) or
// "policy" (under its policy in the timeline: when it opened and closed).
function incidentHtml(place, source, incident) {
  const key = rowKey(place, source.id, incident.id);
  const open = isReading(source.id, incident.id);
  const severity = severityOf(incident.severity);
  const opened = new Date(incident.opened_at);
  const subject = subjectWords(incident);
  const what =
    place === "open"
      ? `<span class="al-what"><b data-tip="${escapeHtml(incident.policy)}">${escapeHtml(incident.policy)}</b>` +
        `<span class="al-subject" data-tip="${escapeHtml(subject)}">${escapeHtml(subject || "the whole project")}</span></span>` +
        `<span class="al-project">${escapeHtml(source.name)}</span>`
      : `<span class="al-when">${escapeHtml(stamp(opened))}<i>→</i>${
          incident.closed_at
            ? escapeHtml(
                sameDay(opened, new Date(incident.closed_at))
                  ? clock(new Date(incident.closed_at))
                  : stamp(new Date(incident.closed_at))
              )
            : '<em class="al-still">still open</em>'
        }</span>` +
        `<span class="al-subject" data-tip="${escapeHtml(subject)}">${escapeHtml(subject)}</span>`;
  const age = incident.closed_at
    ? `<span class="al-age"><b>${span(lasted(incident))}</b></span>`
    : `<span class="al-age"><b>${span(lasted(incident))}</b>${
        place === "open" ? `<small>since ${escapeHtml(stamp(opened))}</small>` : ""
      }</span>`;
  return (
    `<li class="al-item sev-${escapeHtml(incident.severity)}${open ? " is-current" : ""}${incident.closed_at ? " is-closed" : ""}" data-row="${escapeHtml(key)}" ` +
    `data-source="${escapeHtml(source.id)}" data-incident="${escapeHtml(incident.id)}">` +
    '<div class="al-item-line">' +
    `<button type="button" class="al-item-main is-${place}" data-act="incident" data-place="${place}" ` +
    `data-source="${escapeHtml(source.id)}" data-policy="${escapeHtml(incident.policy_id)}" data-incident="${escapeHtml(incident.id)}" ` +
    `aria-expanded="${open}" aria-controls="alerts-drawer">` +
    `<span class="al-mark" aria-hidden="true">${severity.mark}</span>${what}${age}</button>` +
    (incident.url
      ? `<a class="al-ext" href="${escapeHtml(incident.url)}" target="_blank" rel="noopener" data-hint="Open the incident in the console" aria-label="Open the incident in the console">↗</a>`
      : "") +
    "</div>" +
    "</li>"
  );
}

// ----- the guide: a policy's documentation, written in Markdown ------------------

const link = (url, label) =>
  `<a href="${url}" target="_blank" rel="noopener">${label}<span aria-hidden="true"> ↗</span></a>`;

// Code spans, links and bold of one line. Everything is escaped first, and
// only http(s) addresses become links.
function inlineHtml(text) {
  const kept = [];
  const keep = (html) => `\uE000${kept.push(html) - 1}\uE001`;
  return escapeHtml(text)
    .replace(/`([^`]+)`/g, (_, code) => keep(`<code>${code}</code>`))
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => keep(link(url, label)))
    .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, (_, lead, url) => lead + keep(link(url, url)))
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/\uE000(\d+)\uE001/g, (_, index) => kept[Number(index)]);
}

// Paragraphs, headings and lists; anything fancier reads as plain text.
function guideHtml(text) {
  const blocks = [];
  let list = null;
  let paragraph = [];
  const flush = () => {
    if (paragraph.length) blocks.push(`<p>${paragraph.join("<br>")}</p>`);
    paragraph = [];
    if (list) blocks.push(`<${list.tag}>${list.items.join("")}</${list.tag}>`);
    list = null;
  };
  for (const raw of text.split("\n")) {
    const line = raw.trimEnd();
    const item = line.match(/^\s*(?:([-*])|(\d+)[.)])\s+(.*)$/);
    const heading = line.match(/^#{1,6}\s+(.*)$/);
    if (item) {
      const tag = item[1] ? "ul" : "ol";
      if (paragraph.length || (list && list.tag !== tag)) flush();
      list ||= { tag, items: [] };
      list.items.push(`<li>${inlineHtml(item[3])}</li>`);
    } else if (heading) {
      flush();
      blocks.push(`<h5>${inlineHtml(heading[1])}</h5>`);
    } else if (!line.trim()) {
      flush();
    } else if (list && /^\s{2,}\S/.test(line)) {
      // a wrapped list item continues on the next line
      list.items[list.items.length - 1] = list.items
        .at(-1)
        .replace(/<\/li>$/, ` ${inlineHtml(line.trim())}</li>`);
    } else {
      if (list) flush();
      paragraph.push(inlineHtml(line));
    }
  }
  flush();
  return blocks.join("");
}

// ----- one incident's detail ----------------------------------------------------

function factsHtml(facts) {
  return `<dl class="al-facts">${facts
    .filter(Boolean)
    .map(([name, html, wide]) => {
      const cls = wide ? ' class="is-wide"' : "";
      return `<dt${cls}>${escapeHtml(name)}</dt><dd${cls}>${html}</dd>`;
    })
    .join("")}</dl>`;
}

// what each kind of condition calls its rule, and when it fires
const RULE_NAMES = {
  threshold: "Filter",
  absence: "Filter",
  log: "Log query",
  query: "Query",
  other: "Rule",
};
const COMBINERS = {
  any: "any of its conditions is met",
  all: "all of its conditions are met",
  all_on_one: "all of its conditions are met on the same resource",
};
const SHOWN_CONDITIONS = 3;

const lasting = (seconds) => span(seconds * 1000);

function firesWhen(condition) {
  const held = condition.held_seconds;
  const forHow = held ? ` for ${lasting(held)}` : held === 0 ? ", at the first point" : "";
  if (condition.kind === "threshold") return `the value is ${condition.test}${forHow}`;
  if (condition.kind === "absence")
    return held ? `no data arrives for ${lasting(held)}` : "no data arrives";
  if (condition.kind === "log") return "a log entry matches the query";
  if (condition.kind === "query")
    return held ? `the query holds for ${lasting(held)}` : "the query holds";
  return "";
}

function conditionRows(condition) {
  const when = firesWhen(condition);
  const window = condition.window_seconds
    ? `${lasting(condition.window_seconds)}${condition.summary ? ` · ${condition.summary}` : ""}`
    : condition.summary;
  return [
    ["Condition", `<b>${escapeHtml(condition.name || "unnamed")}</b>`],
    condition.measure ? ["Measures", `<code>${escapeHtml(condition.measure)}</code>`] : null,
    when ? ["Fires when", escapeHtml(when)] : null,
    window
      ? [
          "Each point",
          `<span data-hint="How the measure is summed up" data-hint-sub="The stretch of time behind each point the rule judges, and how it is reduced: each series first, then the series together.">${escapeHtml(window)}</span>`,
        ]
      : null,
    condition.rule
      ? [
          RULE_NAMES[condition.kind] || "Rule",
          `<pre class="al-query">${escapeHtml(condition.rule)}</pre>`,
          true,
        ]
      : null,
  ];
}

// who wrote the policy and who touched it last: the people to ask about it
function authorRows(policy) {
  const who = (by, at) =>
    [
      by ? `<b>${escapeHtml(by)}</b>` : "",
      at ? `<span class="al-dim">${escapeHtml(dated(new Date(at)))}</span>` : "",
    ]
      .filter(Boolean)
      .join(" ");
  const created = who(policy.created_by, policy.created_at);
  const changed = who(policy.changed_by, policy.changed_at);
  // a policy never edited carries both records, moments apart: saying it twice is noise
  const apart = Math.abs(new Date(policy.changed_at) - new Date(policy.created_at));
  const edited =
    policy.changed_at &&
    (!policy.created_at || apart > 60_000 || policy.changed_by !== policy.created_by);
  return [
    created ? ["Created", created] : null,
    changed && edited ? ["Last changed", changed] : null,
  ];
}

/* The settings that decide when a policy speaks and when it goes quiet: the
   condition that fired (or every one, when that cannot be told), who hears of
   it, how often, and when an incident closes by itself. */
function setupHtml(policy, fired) {
  const conditions = fired ? [fired] : policy.conditions.slice(0, SHOWN_CONDITIONS);
  const others = policy.conditions.filter(
    (item) => !conditions.includes(item) && item.name !== fired?.name
  );
  const notifies = policy.notifies.length
    ? `<span class="al-labels is-inline">${policy.notifies.map((name) => `<span class="al-label"><b>${escapeHtml(name)}</b></span>`).join("")}</span>`
    : policy.channels
      ? escapeHtml(plural(policy.channels, "channel", "channels"))
      : '<b class="al-warn">nobody</b> <span class="al-dim">the policy has no notification channel</span>';
  const unset = '<span class="al-dim">not set: the provider default applies</span>';
  return factsHtml([
    !policy.enabled ? ["Policy", '<b class="al-warn">turned off</b>'] : null,
    policy.severity !== "none"
      ? [
          "Severity",
          `<span class="sev-${escapeHtml(policy.severity)} al-sev">${escapeHtml(SEVERITIES[policy.severity]?.word || policy.severity)}</span>`,
        ]
      : null,
    policy.conditions.length > 1
      ? ["Opens when", escapeHtml(COMBINERS[policy.combiner] || policy.combiner)]
      : null,
    ...conditions.flatMap(conditionRows),
    others.length
      ? [
          fired ? "Also watches" : "And",
          escapeHtml(
            fired
              ? others.map((item) => item.name || "unnamed").join(" · ")
              : `${plural(others.length, "more condition", "more conditions")}, in the console`
          ),
        ]
      : null,
    ["Notifies", notifies],
    policy.notify_limit_seconds
      ? ["At most", escapeHtml(`one notification every ${lasting(policy.notify_limit_seconds)}`)]
      : null,
    policy.repeat_seconds
      ? [
          "Repeats",
          escapeHtml(`every ${lasting(policy.repeat_seconds)} while the incident is open`),
        ]
      : null,
    [
      "Closes itself",
      `<span data-hint="When an open incident closes by itself" data-hint-sub="How long it waits with nothing new: no entry matching the query, or no data arriving. A rule that is met again before that keeps the incident open.">${
        policy.auto_close_seconds
          ? escapeHtml(`after ${lasting(policy.auto_close_seconds)} with nothing new`)
          : unset
      }</span>`,
    ],
    ...authorRows(policy),
  ]);
}

// ----- what the logs say around an incident -----------------------------------

const clockSeconds = (date) =>
  date.toLocaleTimeString(LOCALE, {
    hourCycle: "h23",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
// the severities as the four bands the logs color by (logs.js's lsev-*)
const LOG_BANDS = {
  EMERGENCY: "error",
  ALERT: "error",
  CRITICAL: "error",
  ERROR: "error",
  WARNING: "warning",
  NOTICE: "info",
  INFO: "info",
};
const logBand = (severity) => LOG_BANDS[severity] || "other";
const entryKey = (key, entry, index) => `${key}|${entry.insert_id || index}`;

// what a line already says of its entry, or says nothing to a reader
const LOG_SAID = new Set(["timestamp", "severity", "insertId", "receiveTimestamp", "logName"]);

const LOG_LAST = new Set(["resource", "labels"]);

// An entry's opened body: the record as the provider keeps it (the request,
// the labels and the trace are where a line's reason often is), without what
// its line already says; its payload alone when no record came.
function logBody(entry) {
  const record = Object.entries(entry.fields || {})
    .filter(([name]) => !LOG_SAID.has(name))
    // where it came from last: the request and the payload are what is read first
    .sort(([a], [b]) => LOG_LAST.has(a) - LOG_LAST.has(b));
  if (record.length) return JSON.stringify(Object.fromEntries(record), null, 2);
  return typeof entry.payload === "string"
    ? entry.payload
    : JSON.stringify(entry.payload ?? {}, null, 2);
}

// What the entries have to do with the incident, as a sentence's start.
function logsSay(incident, logs) {
  if (logs.relation === "matched") return "The entries this policy matches";
  if (logs.relation === "counted") return "The entries its metric counts";
  const subject = incident.subject || resourceWord(incident.resource) || "it";
  return `What <b>${escapeHtml(subject)}</b> logged, from a warning up`;
}

// A line between the entries logged before and after the incident opened or
// closed, so the list reads against it.
const logMark = (word, at) =>
  `<div class="al-log-mark"><span>${escapeHtml(`${word} ${stamp(new Date(at))}`)}</span></div>`;

function logLines(key, incident, logs, shown) {
  const opened = Date.parse(incident.opened_at);
  const closed = incident.closed_at ? Date.parse(incident.closed_at) : null;
  const whole = shown.length === logs.entries.length && !logs.capped;
  let lines = "";
  let previous = null;
  // newest first: a mark comes before the first entry older than it
  let marks = [
    closed === null ? null : { at: closed, word: "closed" },
    { at: opened, word: "opened" },
  ].filter(Boolean);
  shown.forEach((entry, index) => {
    const at = new Date(entry.timestamp);
    // above the first line only the opening is worth a mark: everything read came before it
    const passed = marks.filter((mark) => at.getTime() < mark.at);
    lines += passed
      .filter((mark) => index > 0 || mark.word === "opened")
      .map((mark) => logMark(mark.word, mark.at))
      .join("");
    marks = marks.filter((mark) => !passed.includes(mark));
    const id = entryKey(key, entry, index);
    const open = logsOpen.has(id);
    const time =
      previous && !sameDay(previous, at) ? `${day(at)} ${clockSeconds(at)}` : clockSeconds(at);
    previous = at;
    lines +=
      `<div class="al-log lsev-${logBand(entry.severity)}${open ? " is-open" : ""}">` +
      `<button type="button" class="al-log-line" data-act="log" data-entry="${escapeHtml(id)}" aria-expanded="${open}">` +
      `<span class="al-log-time">${escapeHtml(time)}</span>` +
      `<span class="al-log-sev">${escapeHtml(entry.severity || "DEFAULT")}</span>` +
      `<span class="al-log-text">${escapeHtml(entry.summary)}</span></button>` +
      (open ? `<pre class="al-log-body">${escapeHtml(logBody(entry))}</pre>` : "") +
      "</div>";
  });
  // everything read is on screen and all of it came after: it opened below
  if (whole && shown.length && marks.some((mark) => mark.word === "opened")) {
    lines += logMark("opened", opened);
  }
  return lines;
}

function logsHtml(source, incident) {
  const key = reportKey(source.id, incident.id);
  const entry = evidence.get(key);
  if (!entry || (entry.loading && !entry.logs)) {
    return '<div class="al-logs"><div class="skeleton sh-skel-line"></div><div class="skeleton sh-skel-line"></div><div class="skeleton sh-skel-line"></div></div>';
  }
  if (entry.problem && !entry.logs) {
    return `<div class="al-logs"><p class="sh-problem">${messageHtml(entry.problem)}</p></div>`;
  }
  const { logs } = entry;
  if (!logs.relation) {
    return (
      '<div class="al-logs"><p class="al-noguide">Nothing tells which log entries are about this incident: ' +
      `${escapeHtml(subjectWords(incident) || "what it fired on")} keeps no log of its own, and its policy reads none.</p></div>`
    );
  }
  const start = new Date(logs.start);
  const until = incident.closed_at ? stamp(new Date(logs.end)) : "now";
  const place = Object.values(logs.place).join(" · ");
  const say =
    `<p class="al-logs-say">${logsSay(incident, logs)}` +
    `<span class="al-logs-when" data-hint="${escapeHtml(`${stamp(start)} → ${until}`)}" ` +
    `data-hint-sub="From before it opened, since what made it fire came first.${incident.closed_at ? "" : " Read up to when this was asked."}">` +
    ` · ${escapeHtml(`${stamp(start)} → ${until}`)}</span>` +
    (place ? `<span class="al-logs-when"> · read in ${escapeHtml(place)}</span>` : "") +
    "</p>" +
    `<code class="al-logs-expr" data-hint="What was read" data-hint-sub="${escapeHtml(logs.shown)}">${escapeHtml(logs.shown)}</code>`;
  const all = logsAll.has(key);
  const shown = all ? logs.entries : logs.entries.slice(0, LOGS_SHOWN);
  const hidden = logs.entries.length - shown.length;
  let list;
  if (logs.problem) list = `<p class="sh-problem">${messageHtml(logs.problem)}</p>`;
  else if (!logs.entries.length) {
    list = `<p class="al-noguide">${
      logs.relation === "logged"
        ? "Nothing from a warning up in this stretch."
        : "No entry in this stretch."
    }</p>`;
  } else {
    list = `<div class="al-log-list">${logLines(key, incident, logs, shown)}</div>`;
  }
  const attrs = `data-source="${escapeHtml(source.id)}" data-incident="${escapeHtml(incident.id)}"`;
  const note = hidden
    ? `<button type="button" class="al-jump" data-act="logs-all" ${attrs}>+ ${hidden.toLocaleString(LOCALE)} more${logs.capped ? ", and older ones not read" : ""}</button>`
    : logs.capped
      ? `<span class="al-logs-note">the newest ${logs.entries.length.toLocaleString(LOCALE)}: there are older ones</span>`
      : "";
  const turnedOff = !logs.logs_source_id && !place;
  const foot =
    '<div class="al-logs-foot">' +
    `<span class="al-logs-left">${note}</span>` +
    (logs.logs_source_id
      ? `<button type="button" class="btn btn-ghost btn-sm" data-act="logs-open" ${attrs} data-hint="Open this stretch in the Logs tab" ` +
        'data-hint-sub="Every entry of it with the histogram, the deploys and the refinements.">Open in Logs →</button>'
      : "") +
    (logs.console_url
      ? `<a class="btn btn-ghost btn-sm" href="${escapeHtml(logs.console_url)}" target="_blank" rel="noopener">Logs Explorer ↗</a>`
      : "") +
    `<button type="button" class="btn btn-ghost btn-sm al-logs-again" data-act="logs-again" ${attrs} data-hint="Read the logs again"${entry.loading ? " disabled" : ""}>↻</button>` +
    "</div>" +
    (turnedOff
      ? '<p class="al-logs-note">The Logs tab does not read this project: turn Logs on for it to open this stretch there.</p>'
      : "");
  return `<div class="al-logs${entry.loading ? " is-loading" : ""}">${say}${list}${foot}</div>`;
}

async function loadLogs(sourceId, incidentId) {
  const key = reportKey(sourceId, incidentId);
  const entry = evidence.get(key) || {};
  if (entry.loading) return;
  evidence.set(key, { ...entry, loading: true });
  renderAll();
  try {
    const logs = await api.alertsIncidentLogs(sourceId, incidentId, windowKey);
    evidence.set(key, { logs, at: Date.now() });
  } catch (error) {
    // what was read before stays, with the reason it could not be read again
    evidence.set(key, entry.logs ? { ...entry, loading: false } : { problem: error.message });
    if (entry.logs) toast(error.message, "error");
  }
  renderAll();
}

// The logs of the incident in the panel, unless a fresh reading is kept: read
// once it stayed there for a moment.
function scheduleLogs(sourceId, incidentId) {
  clearTimeout(logsTimer);
  const entry = evidence.get(reportKey(sourceId, incidentId));
  if (entry?.loading || (entry?.logs && Date.now() - entry.at < STALE_MS)) return;
  logsTimer = setTimeout(() => {
    if (isReading(sourceId, incidentId)) loadLogs(sourceId, incidentId);
  }, LOGS_WAIT);
}

// Whether a reading of the logs stops short of the incident as it is now: it
// was made while the incident was open, which has closed since.
const logsBehind = (incident, logs) =>
  Boolean(incident?.closed_at) && Date.parse(logs.end) < Date.parse(incident.closed_at);

// The logs of the incident in the panel again, when it closed after they were
// read: the stretch they cover ends before its closing.
function rereadLogsBehind() {
  if (!reading) return;
  const { sourceId, incidentId } = reading;
  const logs = evidence.get(reportKey(sourceId, incidentId))?.logs;
  if (logs && logsBehind(listedIncident(sourceId, incidentId), logs))
    loadLogs(sourceId, incidentId);
}

// The stretch in the Logs tab, with the way back to this incident's panel
// (which leaving the tab closes). A reading the incident has outlived is made
// again first, so the stretch handed over reaches its closing.
async function openInLogs(sourceId, incidentId) {
  if (!reading) return;
  const { place, policyId } = reading;
  const kept = () => evidence.get(reportKey(sourceId, incidentId))?.logs;
  if (kept() && logsBehind(listedIncident(sourceId, incidentId), kept())) {
    await loadLogs(sourceId, incidentId);
  }
  const logs = kept();
  const incident = listedIncident(sourceId, incidentId);
  if (!logs || !incident) return;
  // still open, or closed past a reading that could not be made again: up to now
  const open = !incident.closed_at || logsBehind(incident, logs);
  const opened = openIncidentLogs({
    sourceId: logs.logs_source_id,
    title: `Incident · ${incident.policy}`,
    expression: logs.expression,
    bands: logs.bands,
    since: logs.start,
    until: open ? null : logs.end,
    back: () => {
      document.querySelector('.tab[data-view="alerts"]')?.click();
      openReading(place, sourceId, policyId, incidentId);
    },
  });
  if (!opened) toast("The Logs tab does not read this project: turn Logs on for it", "info", 5000);
}

// What the side panel says about an incident, top to bottom: the facts, what
// to do with it, what the logs say around it, what its policy says, how the
// policy is set.
function detailHtml(source, incidentId) {
  const entry = reports.get(reportKey(source.id, incidentId));
  if (!entry || (entry.loading && !entry.report)) {
    return '<div class="al-detail"><div class="skeleton sh-skel-line"></div><div class="skeleton sh-skel-line"></div></div>';
  }
  if (entry.problem && !entry.report) {
    return `<div class="al-detail"><p class="sh-problem">${messageHtml(entry.problem)}</p></div>`;
  }
  const { incident, policy, condition, guide, fired } = entry.report;
  const opened = new Date(incident.opened_at);
  const labels = Object.entries(incident.labels)
    .map(
      ([name, value]) =>
        `<span class="al-label">${escapeHtml(name)} <b>${escapeHtml(value)}</b></span>`
    )
    .join("");
  const muted = isMuted(source.id, incident.policy_id);
  const facts = factsHtml([
    ["Opened", escapeHtml(`${day(opened)} ${clock(opened)}`)],
    incident.closed_at
      ? [
          "Closed",
          escapeHtml(`${day(new Date(incident.closed_at))} ${clock(new Date(incident.closed_at))}`),
        ]
      : null,
    [incident.closed_at ? "Lasted" : "Open for", escapeHtml(span(lasted(incident)))],
    [
      "Fired on",
      `${escapeHtml(subjectWords(incident) || "the whole project")}${labels ? `<span class="al-labels">${labels}</span>` : ""}`,
    ],
    !policy && incident.measure
      ? ["Measures", `<code>${escapeHtml(incident.measure)}</code>`]
      : null,
    [
      "In this window",
      `<button type="button" class="al-jump" data-act="jump-policy" data-source="${escapeHtml(source.id)}" data-policy="${escapeHtml(incident.policy_id)}">` +
        // the window the count is of: while another one is being read, still the old
        `fired ${escapeHtml(plural(fired, "time", "times"))} in ${escapeHtml(windowOf(entry.window).words)}</button>`,
    ],
  ]);
  const setup = policy ? `<h4>How the policy is set</h4>${setupHtml(policy, condition)}` : "";
  const said = guide
    ? `<div class="al-guide">${guideHtml(guide)}</div>`
    : `<p class="al-noguide">${
        entry.report.policies_problem
          ? `The policy could not be read: ${messageHtml(entry.report.policies_problem)}`
          : policy
            ? "This policy has no documentation. What its author writes there (what it means, what to check first) shows here."
            : "The policy behind this incident no longer exists."
      }</p>`;
  const actions =
    '<div class="al-actions">' +
    (incident.url
      ? `<a class="btn btn-ghost btn-sm" href="${escapeHtml(incident.url)}" target="_blank" rel="noopener">Open the incident ↗</a>`
      : "") +
    (policy?.url
      ? `<a class="btn btn-ghost btn-sm" href="${escapeHtml(policy.url)}" target="_blank" rel="noopener">Open the policy ↗</a>`
      : "") +
    `<button type="button" class="btn btn-ghost btn-sm" data-act="${muted ? "unmute" : "mute"}" data-source="${escapeHtml(source.id)}" ` +
    `data-policy="${escapeHtml(incident.policy_id)}" data-name="${escapeHtml(incident.policy)}" ` +
    `data-hint="${muted ? "Count this policy again" : "Stop counting this policy"}" ` +
    `data-hint-sub="${
      muted
        ? "Its incidents come back to Open now, the badge and the notifications."
        : "Its incidents leave Open now, the badge and the notifications in this browser. Nothing changes in the project."
    }">${muted ? "Unmute this policy" : "Mute this policy"}</button>` +
    "</div>";
  return (
    `<div class="al-detail${entry.loading ? " is-loading" : ""}">` +
    `${facts}${actions}<h4>In the logs</h4>${logsHtml(source, incident)}` +
    `<h4>What the policy says</h4>${said}${setup}` +
    "</div>"
  );
}

// ----- the side panel -------------------------------------------------------------

// The incident as the lists have it: from its project's reading, or from the
// badge's while that one is on its way.
function listedIncident(sourceId, incidentId) {
  const overview = project(sourceId).overview;
  return (
    (overview ? incidentsOf(overview) : []).find((incident) => incident.id === incidentId) ||
    openOf(sourceId).find((incident) => incident.id === incidentId) ||
    reports.get(reportKey(sourceId, incidentId))?.report?.incident ||
    null
  );
}

// The list ↑ and ↓ step through: what is open (the muted apart from the
// others, as they are listed), or the incidents of the policy, newest first.
function neighbours() {
  if (!reading) return [];
  if (reading.place === "open") {
    const muted = isMuted(reading.sourceId, reading.policyId);
    return openIncidents()
      .filter(({ source, incident }) => isMuted(source.id, incident.policy_id) === muted)
      .map(({ source, incident }) => ({ sourceId: source.id, incident }));
  }
  const item = project(reading.sourceId).overview?.activity.find(
    (found) => found.policy_id === reading.policyId
  );
  return (item?.incidents || []).map((incident) => ({ sourceId: reading.sourceId, incident }));
}

const placeOf = (found) =>
  found.findIndex(
    (item) => item.sourceId === reading.sourceId && item.incident.id === reading.incidentId
  );

function renderDrawer() {
  const drawer = document.getElementById("alerts-drawer");
  if (!reading) return;
  const source = sources.find((item) => item.id === reading.sourceId);
  if (!source) return closeReading();
  const incident = listedIncident(reading.sourceId, reading.incidentId);
  const found = neighbours();
  const at = placeOf(found);
  const where =
    at < 0
      ? ""
      : ` · ${at + 1} of ${found.length.toLocaleString(LOCALE)} ${reading.place === "open" ? "open now" : "of this policy"}`;
  setHtml(
    document.getElementById("alerts-drawer-head"),
    `<span class="ctx-what"><b>${escapeHtml(source.name)}</b>${escapeHtml(where)}</span>`
  );
  setHtml(
    document.getElementById("alerts-drawer-title"),
    escapeHtml(incident?.policy || "Incident")
  );
  let meta = "";
  if (incident) {
    const severity = severityOf(incident.severity);
    const opened = new Date(incident.opened_at);
    const closed = incident.closed_at ? new Date(incident.closed_at) : null;
    meta =
      `<span class="sev-${escapeHtml(incident.severity)} al-sev">${severity.mark}${severity.word ? ` ${severity.word}` : ""}</span>` +
      `<span>${escapeHtml(subjectWords(incident) || "the whole project")}</span>` +
      (closed
        ? `<span>${escapeHtml(`${stamp(opened)} → ${sameDay(opened, closed) ? clock(closed) : stamp(closed)} · ${span(lasted(incident))}`)}</span>`
        : `<span class="sev-${escapeHtml(incident.severity)} al-sev">open for ${escapeHtml(span(lasted(incident)))}</span>`);
  }
  setHtml(document.getElementById("alerts-drawer-meta"), meta);
  setHtml(document.getElementById("alerts-drawer-body"), detailHtml(source, reading.incidentId));
  if (drawer.hidden) {
    drawer.hidden = false;
    requestAnimationFrame(() => drawer.classList.add("is-open"));
  }
}

function openReading(place, sourceId, policyId, incidentId) {
  const moved = !isReading(sourceId, incidentId);
  reading = { place, sourceId, policyId, incidentId };
  if (moved) document.getElementById("alerts-drawer-body").scrollTop = 0;
  if (isRead(sourceId, incidentId)) renderAll();
  else loadReport(sourceId, incidentId);
  scheduleLogs(sourceId, incidentId);
  // the line it was opened from, or the one it stepped to, stays in sight
  document
    .querySelector(`[data-row="${CSS.escape(rowKey(place, sourceId, incidentId))}"]`)
    ?.scrollIntoView({ block: "nearest" });
}

function closeReading() {
  const drawer = document.getElementById("alerts-drawer");
  if (!reading && drawer.hidden) return;
  reading = null;
  clearTimeout(logsTimer);
  drawer.classList.remove("is-open");
  drawer.hidden = true;
  renderAll();
}

function stepReading(delta) {
  const found = neighbours();
  const next = found[placeOf(found) + delta];
  // a reading that left its list has no neighbours: placeOf is -1, and +1 would be the first
  if (!next || placeOf(found) < 0) return;
  openReading(reading.place, next.sourceId, next.incident.policy_id, next.incident.id);
}

async function loadReport(sourceId, incidentId, quiet = false) {
  const key = reportKey(sourceId, incidentId);
  const entry = reports.get(key) || {};
  reports.set(key, { ...entry, loading: true });
  if (!quiet) renderAll();
  const asked = windowKey;
  try {
    const report = await api.alertsIncident(sourceId, incidentId, asked);
    if (asked !== windowKey) return;
    reports.set(key, { report, window: asked });
  } catch (error) {
    if (asked !== windowKey) return;
    // an incident that left the window keeps what was read about it in this
    // window; a count made over another one would be said of this one
    reports.set(
      key,
      entry.report && entry.window === asked
        ? { report: entry.report, window: asked }
        : { problem: error.message }
    );
  }
  renderAll();
}

// ----- "Open now" ----------------------------------------------------------------

function renderOpen() {
  const node = document.getElementById("alerts-open");
  if (!sources.length) return setHtml(node, "");
  const all = openIncidents();
  const active = all.filter(({ source, incident }) => !isMuted(source.id, incident.policy_id));
  const muted = all.filter(({ source, incident }) => isMuted(source.id, incident.policy_id));
  const unread = sources.filter((source) => {
    const state = project(source.id);
    return (
      !state.overview && !standing.some((item) => item.source_id === source.id && !item.problem)
    );
  });
  const reading = unread.some(
    (source) => project(source.id).loading || !project(source.id).problem
  );
  const failed = sources
    .map((source) => ({ source, problem: project(source.id).problem }))
    .filter((item) => item.problem);
  const projectsWith = new Set(active.map(({ source }) => source.id)).size;
  let body = "";
  if (active.length) {
    body = `<ul class="al-list">${active.map(({ source, incident }) => incidentHtml("open", source, incident)).join("")}</ul>`;
  } else if (reading && unread.length === sources.length) {
    body = '<div class="skeleton sh-skel-row"></div>';
  } else if (failed.length < sources.length) {
    const read = sources.length - failed.length;
    body =
      `<p class="sh-calm"><span class="sh-calm-mark">✓</span>Nothing is firing in ` +
      `${read === sources.length && read > 1 ? "any of the " : ""}${escapeHtml(plural(read, "project", "projects"))}.</p>`;
  }
  const problems = failed
    .map(
      ({ source, problem }) =>
        `<p class="sh-problem"><b>${escapeHtml(source.name)}</b> could not be read. ${messageHtml(problem)}</p>`
    )
    .join("");
  const quiet = muted.length
    ? `<button type="button" class="sh-more al-muted-toggle" data-act="muted" aria-expanded="${mutedShown}">` +
      `${mutedShown ? "▾" : "▸"} ${escapeHtml(plural(muted.length, "open incident", "open incidents"))} of muted policies</button>` +
      (mutedShown
        ? `<ul class="al-list is-muted">${muted.map(({ source, incident }) => incidentHtml("open", source, incident)).join("")}</ul>`
        : "")
    : "";
  const count = active.length
    ? `<span>${escapeHtml(String(active.length))} in ${escapeHtml(plural(projectsWith, "project", "projects"))}</span>`
    : "";
  setHtml(node, `<h2 class="sh-signals-title">Open now${count}</h2>${body}${problems}${quiet}`);
}

// ----- the timeline ---------------------------------------------------------------

// The stretch of time on screen: the one zoomed into, else the whole window,
// which ends when the projects were last read.
function frame() {
  if (zoom) return { ...zoom };
  const end = lastRefresh || Date.now();
  return { start: end - currentWindow().ms, end };
}

const pct = (at, { start, end }) =>
  Math.min(100, Math.max(0, ((at - start) / (end - start)) * 100));

// Where the lanes are ruled and what the rulers are called: every 3 hours of
// a day, every midnight of a week, every fifth midnight of a month.
function ticks(span) {
  if (zoom) return zoomTicks(span);
  const found = [];
  const at = new Date(span.start);
  if (windowKey === "24h") {
    at.setMinutes(0, 0, 0);
    at.setHours(at.getHours() + 1);
    for (; at.getTime() < span.end; at.setHours(at.getHours() + 1)) {
      if (at.getHours() % 3 === 0) found.push({ at: at.getTime(), label: clock(at) });
    }
    return found;
  }
  at.setHours(24, 0, 0, 0);
  const today = new Date(span.end).setHours(0, 0, 0, 0);
  for (; at.getTime() < span.end; at.setDate(at.getDate() + 1)) {
    const back = Math.round((today - at.getTime()) / DAY);
    const labeled = windowKey === "7d" || back % 5 === 0;
    const label =
      windowKey === "7d"
        ? at.toLocaleDateString(LOCALE, { weekday: "short", day: "numeric" })
        : day(at);
    found.push({ at: at.getTime(), label: labeled ? label : "" });
  }
  return found;
}

// The rulers of a stretch of any length: the widest step that leaves at most
// ten of them, counted from local midnight, a midnight named by its day.
const STEPS = [MINUTE, 5 * MINUTE, 15 * MINUTE, 30 * MINUTE, HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR];
const RULERS = 10;

function zoomTicks(span) {
  const length = span.end - span.start;
  const found = [];
  const at = new Date(span.start);
  const step = STEPS.find((item) => length / item <= RULERS);
  if (!step) {
    const days = Math.ceil(length / DAY / RULERS);
    at.setHours(24, 0, 0, 0);
    for (; at.getTime() < span.end; at.setDate(at.getDate() + days)) {
      found.push({ at: at.getTime(), label: day(at) });
    }
    return found;
  }
  at.setHours(0, 0, 0, 0);
  let next = at.getTime() + Math.ceil((span.start - at.getTime()) / step) * step;
  for (; next < span.end; next += step) {
    const mark = new Date(next);
    const midnight = mark.getHours() === 0 && mark.getMinutes() === 0;
    found.push({ at: next, label: midnight ? day(mark) : clock(mark) });
  }
  return found;
}

function barHtml(source, incident, span) {
  const opened = Date.parse(incident.opened_at);
  const closed = incident.closed_at ? Date.parse(incident.closed_at) : null;
  if ((closed !== null && closed < span.start) || opened >= span.end) return "";
  const left = pct(opened, span);
  const muted = isMuted(source.id, incident.policy_id);
  const place =
    closed === null
      ? `left:${left.toFixed(3)}%;right:0`
      : `left:min(${left.toFixed(3)}%, calc(100% - 3px));width:max(3px, ${(pct(closed, span) - left).toFixed(3)}%)`;
  const when =
    closed === null
      ? `open since ${stamp(new Date(opened))} · ${lastedWords(incident)}`
      : `${stamp(new Date(opened))} → ${sameDay(new Date(opened), new Date(closed)) ? clock(new Date(closed)) : stamp(new Date(closed))} · ${lastedWords(incident)}`;
  const named = subjectWords(incident) || incident.policy;
  return (
    `<i class="al-bar sev-${escapeHtml(incident.severity)}${closed === null ? " is-open" : ""}${muted ? " is-muted" : ""}${isReading(source.id, incident.id) ? " is-current" : ""}" ` +
    `style="${place}" data-act="bar" data-source="${escapeHtml(source.id)}" data-incident="${escapeHtml(incident.id)}" ` +
    `data-policy="${escapeHtml(incident.policy_id)}" data-hint="${escapeHtml(named)}" data-hint-sub="${escapeHtml(when)}"></i>`
  );
}

const lastedWords = (incident) => span(lasted(incident));
// span() under another name where a frame is called `span`
const spanWords = (ms) => span(ms);

/* A project's own lane sums its policies up. Drawn bar by bar, a month of a
   noisy policy is one solid band, so the lane is cut into BUCKETS stretches
   and each says how many incidents were open in it: the column's height, on
   one scale for every project, in the color of the worst of them. Muted
   policies are left out: they would bury the others. */
function densityOf(source, span) {
  const overview = project(source.id).overview;
  const buckets = Array.from({ length: BUCKETS }, () => null);
  if (!overview) return buckets;
  const width = (span.end - span.start) / BUCKETS;
  for (const incident of incidentsOf(overview)) {
    if (isMuted(source.id, incident.policy_id)) continue;
    const opened = Date.parse(incident.opened_at);
    const closed = incident.closed_at ? Date.parse(incident.closed_at) : span.end;
    if (closed < span.start || opened >= span.end) continue;
    const first = Math.max(0, Math.floor((opened - span.start) / width));
    const last = Math.min(BUCKETS - 1, Math.floor((closed - span.start) / width));
    for (let index = first; index <= last; index++) {
      buckets[index] ||= { incidents: [], policies: new Map(), severity: "none" };
      const bucket = buckets[index];
      bucket.incidents.push(incident);
      const policy = bucket.policies.get(incident.policy_id) || { name: incident.policy, count: 0 };
      policy.count++;
      bucket.policies.set(incident.policy_id, policy);
      if (severityOf(incident.severity).rank < severityOf(bucket.severity).rank)
        bucket.severity = incident.severity;
    }
  }
  return buckets;
}

// The columns of a density strip. `named` holds what a stretch names in its
// tooltip, the most frequent first; `attrs(bucket, first)` is what a column
// does when clicked, `first` being the key of the most frequent.
function columnsHtml(buckets, span, top, attrs) {
  const width = (span.end - span.start) / BUCKETS;
  return buckets
    .map((bucket, index) => {
      if (!bucket) return "";
      const count = bucket.incidents.length;
      const start = new Date(span.start + index * width);
      const end = new Date(span.start + (index + 1) * width);
      const ranked = [...bucket.policies.entries()].sort((a, b) => b[1].count - a[1].count);
      const named = ranked
        .slice(0, NAMED)
        .map(([, item]) => (item.count > 1 ? `${item.name} ×${item.count}` : item.name));
      if (ranked.length > NAMED) named.push(`+${ranked.length - NAMED} more`);
      const when = `${stamp(start)} → ${sameDay(start, end) ? clock(end) : stamp(end)}`;
      const height = 0.3 + (0.7 * (count - 1)) / (Math.max(top, DENSE_FLOOR) - 1);
      return (
        `<i class="al-dense sev-${escapeHtml(bucket.severity)}"${attrs(bucket, ranked[0][0])} ` +
        `style="left:${((index / BUCKETS) * 100).toFixed(3)}%;width:${(100 / BUCKETS).toFixed(3)}%;--h:${Math.min(1, height).toFixed(3)}" ` +
        `data-hint="${escapeHtml(`${plural(count, "incident", "incidents")} open`)}" data-hint-sub="${escapeHtml(`${when} · ${named.join(" · ")}`)}"></i>`
      );
    })
    .join("");
}

// The mark at a lane's right edge while something not muted is open there.
function liveHtml(open) {
  const worst = open.reduce(
    (found, incident) =>
      severityOf(incident.severity).rank < severityOf(found).rank ? incident.severity : found,
    "none"
  );
  // the lane's right edge is now only while the whole window is on screen
  return open.length && !zoom ? `<i class="al-live sev-${escapeHtml(worst)}"></i>` : "";
}

const activeOpen = (sourceId) =>
  openOf(sourceId).filter((incident) => !isMuted(sourceId, incident.policy_id));

function densityHtml(source, buckets, span, top) {
  // one incident opens by itself; several lead to the policy with the most
  const attrs = (bucket, policyId) =>
    ` data-act="dense" data-source="${escapeHtml(source.id)}" data-policy="${escapeHtml(policyId)}"` +
    (bucket.incidents.length === 1 ? ` data-incident="${escapeHtml(bucket.incidents[0].id)}"` : "");
  return columnsHtml(buckets, span, top, attrs) + liveHtml(activeOpen(source.id));
}

// A folded section sums its projects up as they sum their policies up: the
// same stretches, naming the projects.
function sectionDensityHtml(group, dense, span, top) {
  const buckets = Array.from({ length: BUCKETS }, () => null);
  for (const source of group.sources) {
    (dense.get(source.id) || []).forEach((bucket, index) => {
      if (!bucket) return;
      buckets[index] ||= { incidents: [], policies: new Map(), severity: "none" };
      const merged = buckets[index];
      merged.incidents.push(...bucket.incidents);
      merged.policies.set(source.id, { name: source.name, count: bucket.incidents.length });
      if (severityOf(bucket.severity).rank < severityOf(merged.severity).rank)
        merged.severity = bucket.severity;
    });
  }
  const attrs = () => ` data-act="section-fold" data-section="${escapeHtml(group.section.id)}"`;
  return (
    columnsHtml(buckets, span, top, attrs) +
    liveHtml(group.sources.flatMap((source) => activeOpen(source.id)))
  );
}

function incidentsOf(overview) {
  return overview.activity.flatMap((item) => item.incidents);
}

// How a policy is set, where that is worth a look: it would tell nobody, or
// it is turned off.
function setChips(brief) {
  if (!brief) return "";
  if (!brief.enabled)
    return '<span class="al-chip" data-hint="Turned off" data-hint-sub="It opens no incident until someone turns it on in the console.">turned off</span>';
  return brief.silent
    ? '<span class="al-chip is-silent" data-hint="No notification channel" data-hint-sub="An incident of it opens without telling anyone: it shows here and in the console only.">notifies nobody</span>'
    : "";
}

function policyHtml(source, item, span, brief) {
  const key = mutedKey(source.id, item.policy_id);
  const open = policiesOpen.has(key);
  const muted = isMuted(source.id, item.policy_id);
  const severity = severityOf(item.severity);
  const chips =
    (item.restless
      ? `<span class="al-chip is-restless" data-hint="Keeps firing" data-hint-sub="${escapeHtml(`${item.count} incidents in ${currentWindow().words}: its threshold sits where the measure usually is, or the trouble comes and goes.`)}">keeps firing</span>`
      : "") +
    setChips(brief) +
    (muted ? '<span class="al-chip">muted</span>' : "");
  const sum =
    `<b>${item.count.toLocaleString(LOCALE)}×</b>` +
    `<span data-hint="Time with an incident open" data-hint-sub="Within ${escapeHtml(currentWindow().words)}, every incident of this policy added up.">${escapeHtml(openWords(item.seconds_open * 1000))}</span>`;
  let body = "";
  if (open) {
    const all = policiesAll.has(key);
    const listed = all ? item.incidents : item.incidents.slice(0, LISTED);
    const more =
      item.incidents.length > listed.length
        ? `<button type="button" class="sh-more" data-act="more" data-source="${escapeHtml(source.id)}" data-policy="${escapeHtml(item.policy_id)}">Show all ${item.incidents.length}</button>`
        : "";
    body =
      '<div class="al-policy-body">' +
      `<ul class="al-list is-compact">${listed.map((incident) => incidentHtml("policy", source, incident)).join("")}</ul>` +
      `<div class="al-policy-acts">${more}` +
      `<button type="button" class="sh-more" data-act="${muted ? "unmute" : "mute"}" data-source="${escapeHtml(source.id)}" ` +
      `data-policy="${escapeHtml(item.policy_id)}" data-name="${escapeHtml(item.policy)}">${muted ? "Unmute this policy" : "Mute this policy"}</button></div>` +
      "</div>";
  }
  return (
    `<div class="al-policy sev-${escapeHtml(item.severity)}${open ? " is-open" : ""}${muted ? " is-muted" : ""}${brief?.silent ? " is-silent" : ""}" data-policy-row="${escapeHtml(key)}">` +
    '<div class="al-row">' +
    `<button type="button" class="al-name" data-act="policy" data-source="${escapeHtml(source.id)}" data-policy="${escapeHtml(item.policy_id)}" aria-expanded="${open}">` +
    `<span class="al-caret" aria-hidden="true"></span><span class="al-mark" aria-hidden="true">${item.open ? severity.mark : "·"}</span>` +
    `<span class="al-name-text" data-tip="${escapeHtml(item.policy)}">${escapeHtml(item.policy)}</span>${chips}</button>` +
    `<div class="al-lane">${item.incidents.map((incident) => barHtml(source, incident, span)).join("")}</div>` +
    `<div class="al-sum">${sum}</div>` +
    gripHtml("policy", { source: source.id, policy: item.policy_id }, item.policy) +
    "</div>" +
    body +
    "</div>"
  );
}

const openWords = (ms) => (ms < 60_000 && ms > 0 ? "< 1 min" : span(ms));

// The policies with no incident in the window: the ones that would tell
// nobody first, the ones turned off last.
function quietOf(overview) {
  const fired = new Set(overview.activity.map((item) => item.policy_id));
  const rank = (brief) => (brief.silent ? 0 : brief.enabled ? 1 : 2);
  return (overview.roster || [])
    .filter((brief) => !fired.has(brief.id))
    .sort((a, b) => rank(a) - rank(b));
}

// A policy that did not fire: a lane with nothing on it, and the way to it in
// the console.
function quietHtml(source, brief) {
  const name = `<span class="al-name-text" data-tip="${escapeHtml(brief.name)}">${escapeHtml(brief.name)}</span>`;
  return (
    `<div class="al-policy is-quiet sev-${escapeHtml(brief.severity)}${brief.silent ? " is-silent" : ""}${brief.enabled ? "" : " is-off"}" data-policy-row="${escapeHtml(mutedKey(source.id, brief.id))}">` +
    '<div class="al-row">' +
    `<div class="al-name"><span class="al-caret is-none" aria-hidden="true"></span><span class="al-mark" aria-hidden="true">·</span>${name}${setChips(brief)}` +
    (isMuted(source.id, brief.id) ? '<span class="al-chip">muted</span>' : "") +
    "</div>" +
    '<div class="al-lane"></div>' +
    `<div class="al-sum">${
      brief.url
        ? `<a href="${escapeHtml(brief.url)}" target="_blank" rel="noopener" data-hint="Open the policy in the console">${brief.enabled ? "quiet" : "off"} ↗</a>`
        : brief.enabled
          ? "quiet"
          : "off"
    }</div>` +
    "</div></div>"
  );
}

// What a project's policies are, in one line: how many watch it, the ones
// that would fire without telling anyone, and the way to the ones that did
// not fire, which have no lane until asked for.
function policiesNote(source, overview) {
  if (overview.policies_problem) {
    return `<p class="sh-quiet">Its policies could not be read, so the incidents come without their guides. ${messageHtml(overview.policies_problem)}</p>`;
  }
  const { total, disabled, silent } = overview.policies;
  if (!total) {
    return '<p class="sh-quiet">No alert policy is set up in this project, so nothing can fire here.</p>';
  }
  const quiet = quietOf(overview);
  const open = quietOpen.has(source.id);
  const id = escapeHtml(source.id);
  const parts = [
    `${plural(total - disabled, "policy watches", "policies watch")} this project`,
    silent
      ? `<button type="button" class="al-note-btn al-warn" data-act="silent" data-source="${id}" data-hint="${silent === 1 ? "A policy" : "Policies"} with no notification channel" data-hint-sub="An incident of ${silent === 1 ? "it" : "them"} opens without telling anyone: it shows here and in the console only. Click to see which.">${plural(silent, "notifies", "notify")} nobody</button>`
      : "",
    disabled ? `${plural(disabled, "is", "are")} turned off` : "",
    quiet.length
      ? `<button type="button" class="al-note-btn" data-act="quiet" data-source="${id}" aria-expanded="${open}">${open ? "▾" : "▸"} ${quiet.length.toLocaleString(LOCALE)} did not fire in ${escapeHtml(currentWindow().short)}</button>`
      : "",
  ].filter(Boolean);
  return (
    `<p class="al-policies">${parts.join(" · ")}</p>` +
    (open ? quiet.map((brief) => quietHtml(source, brief)).join("") : "")
  );
}

function folded(source) {
  const saved = stored(FOLDED_KEY, {})[source.id];
  if (typeof saved === "boolean") return saved;
  // by itself, a project opens while something not muted is firing in it
  return !openOf(source.id).some((incident) => !isMuted(source.id, incident.policy_id));
}

function projectHtml(source, span, density, top) {
  const state = project(source.id);
  const { overview } = state;
  const isFolded = folded(source);
  const incidents = overview ? incidentsOf(overview) : [];
  const active = overview
    ? overview.open.filter((incident) => !isMuted(source.id, incident.policy_id))
    : [];
  const worst = active.reduce(
    (found, incident) =>
      severityOf(incident.severity).rank < severityOf(found).rank ? incident.severity : found,
    "none"
  );
  const briefs = new Map((overview?.roster || []).map((brief) => [brief.id, brief]));
  // the last read failed: what shows is the reading before it
  const outdated = state.problem && overview ? clock(new Date(overview.end)) : "";
  let sum = "";
  if (state.problem && !overview) sum = '<b class="al-flag is-problem">unread</b>';
  else if (!overview) sum = '<span class="al-dim">reading…</span>';
  else {
    const mutedOpen = overview.open.length - active.length;
    const flag = active.length
      ? `<b class="al-flag sev-${escapeHtml(worst)}">${active.length} open</b>`
      : '<b class="al-flag is-calm">calm</b>';
    // the column holds two words: an outdated reading says so instead of its count
    sum = outdated
      ? `<b class="al-flag is-problem" data-hint="The last read failed" data-hint-sub="This is what was read at ${escapeHtml(outdated)}.">stale</b>${flag}`
      : `${flag}<span data-hint="${escapeHtml(plural(incidents.length, "incident", "incidents"))} in ${escapeHtml(currentWindow().words)}"` +
        ` data-hint-sub="${escapeHtml(mutedOpen ? `${plural(mutedOpen, "open incident", "open incidents")} of muted policies not counted as open.` : "Counting the ones that opened earlier and were still open.")}">` +
        `${incidents.length.toLocaleString(LOCALE)} in ${escapeHtml(currentWindow().short)}</span>`;
  }
  let body = "";
  if (!isFolded) {
    if (state.problem && !overview)
      body = `<p class="sh-problem">${messageHtml(state.problem)}</p>`;
    else if (!overview) body = '<div class="skeleton sh-skel-line"></div>';
    else {
      body =
        (outdated
          ? `<p class="sh-problem">The last read failed, so this is what was read at ${escapeHtml(outdated)}. ${messageHtml(state.problem)}</p>`
          : "") +
        (overview.activity.length
          ? arrangedActivity(source.id, overview.activity)
              .map((item) => policyHtml(source, item, span, briefs.get(item.policy_id)))
              .join("")
          : `<p class="sh-quiet">Nothing fired in ${escapeHtml(currentWindow().words)}.</p>`) +
        (overview.capped
          ? '<p class="sh-quiet">There were more incidents than one reading holds: the oldest of this window are missing.</p>'
          : "") +
        policiesNote(source, overview);
    }
  }
  return (
    `<section class="al-proj${isFolded ? " is-folded" : ""}${state.loading ? " is-loading" : ""}" data-source="${escapeHtml(source.id)}">` +
    '<div class="al-row al-proj-row">' +
    `<button type="button" class="al-name" data-act="fold" data-source="${escapeHtml(source.id)}" aria-expanded="${!isFolded}">` +
    `<span class="al-caret" aria-hidden="true"></span><b class="al-name-text" data-tip="${escapeHtml(source.name)}">${escapeHtml(source.name)}</b>` +
    `<span class="al-id" data-tip="${escapeHtml(source.config?.project || "")}">${escapeHtml(source.config?.project || "")}</span></button>` +
    `<div class="al-lane is-merged">${densityHtml(source, density, span, top)}</div>` +
    `<div class="al-sum">${sum}</div>` +
    gripHtml("project", { source: source.id }, source.name) +
    "</div>" +
    (isFolded ? "" : `<div class="al-proj-body">${body}</div>`) +
    "</section>"
  );
}

/* A group of the board: a section under its name, or the projects in none,
   which get a heading only when there are sections to tell them from. A
   folded section shows one lane for all its projects. */
function groupHtml(group, grouped, span, dense, top) {
  const { section } = group;
  const projects = group.sources
    .map((source) => projectHtml(source, span, dense.get(source.id), top))
    .join("");
  if (!section) {
    const head = grouped
      ? '<div class="al-row al-section-head"><div class="al-name is-plain">' +
        `<span class="al-section-name">Other projects</span><span class="al-id">in no section</span></div><div></div><div></div></div>`
      : "";
    return `<div class="al-section is-loose${group.sources.length ? "" : " is-empty"}" data-section="">${head}${projects}</div>`;
  }
  const id = escapeHtml(section.id);
  const open = group.sources.flatMap((source) => activeOpen(source.id));
  const worst = open.reduce(
    (found, incident) =>
      severityOf(incident.severity).rank < severityOf(found).rank ? incident.severity : found,
    "none"
  );
  const count = `<span class="al-id">${escapeHtml(plural(group.sources.length, "project", "projects"))}</span>`;
  const name =
    renaming === section.id
      ? `<div class="al-name is-plain"><input class="al-section-input" data-section="${id}" value="${escapeHtml(section.name)}" maxlength="60" placeholder="Name of the section" aria-label="Name of the section" spellcheck="false"></div>`
      : '<div class="al-section-title">' +
        `<button type="button" class="al-name" data-act="section-fold" data-section="${id}" aria-expanded="${!section.folded}">` +
        `<span class="al-caret" aria-hidden="true"></span><span class="al-section-name" data-tip="${escapeHtml(sectionName(section))}">${escapeHtml(sectionName(section))}</span>${count}</button>` +
        `<button type="button" class="al-section-edit" data-act="section-rename" data-section="${id}" aria-label="Rename the section" data-hint="Rename">✎</button>` +
        "</div>";
  const flag = !group.sources.length
    ? ""
    : open.length
      ? `<b class="al-flag sev-${escapeHtml(worst)}">${open.length} open</b>`
      : '<b class="al-flag is-calm">calm</b>';
  const body = section.folded
    ? ""
    : projects ||
      '<p class="al-section-empty">No project here yet: drag one in, or pick this section from a project\u2019s handle.</p>';
  return (
    `<div class="al-section${section.folded ? " is-folded" : ""}" data-section="${id}">` +
    '<div class="al-row al-section-head">' +
    name +
    `<div class="al-lane is-merged">${section.folded ? sectionDensityHtml(group, dense, span, top) : ""}</div>` +
    `<div class="al-sum">${flag}</div>` +
    gripHtml("section", { section: section.id }, sectionName(section)) +
    "</div>" +
    body +
    "</div>"
  );
}

function renderTimeline() {
  const node = document.getElementById("alerts-timeline");
  // a drawing replaces the board: not under a row being dragged, nor under a
  // name being typed
  if (dragging || (renaming && document.activeElement?.matches(".al-section-input"))) {
    stale = true;
    return;
  }
  stale = false;
  if (!sources.length) return setHtml(node, "");
  const groups = arranged();
  const span = frame();
  const marks = ticks(span);
  const dense = new Map(sources.map((source) => [source.id, densityOf(source, span)]));
  const top = Math.max(
    0,
    ...[...dense.values()].flatMap((buckets) =>
      buckets.map((bucket) => bucket?.incidents.length || 0)
    )
  );
  const ruled = marks
    .map(
      (mark) =>
        `linear-gradient(var(--al-rule), var(--al-rule)) ${pct(mark.at, span).toFixed(3)}% 0 / 1px 100% no-repeat`
    )
    .join(", ");
  const labels = marks
    .filter((mark) => mark.label && pct(mark.at, span) < 94)
    .map(
      (mark) =>
        `<span style="left:${pct(mark.at, span).toFixed(3)}%">${escapeHtml(mark.label)}</span>`
    )
    .join("");
  const muted = mutedPolicies();
  const listed = mutedListed && muted.length > 0;
  setHtml(
    node,
    '<div class="al-title-row">' +
      `<h2 class="sh-signals-title">Timeline<span>${escapeHtml(
        zoom
          ? `${stamp(new Date(span.start))} → ${stamp(new Date(span.end))}, ${spanWords(span.end - span.start)} of ${currentWindow().words}`
          : `${currentWindow().words}, every project on one clock`
      )}</span></h2>` +
      '<span class="al-title-acts">' +
      '<button type="button" class="sh-more" data-act="add-section" data-hint="Group related projects under a name" data-hint-sub="Every row has a handle on its left: drag it to move a section, a project or a policy.">+ Section</button>' +
      (zoom
        ? '<button type="button" class="sh-more" data-act="unzoom" data-hint="Show the whole window again" data-hint-sub="Esc or a double-click on the axis does the same.">⤢ Whole window</button>'
        : "") +
      (muted.length
        ? `<button type="button" class="sh-more" data-act="muted-list" aria-expanded="${listed}" data-hint="Policies muted in this browser" data-hint-sub="Also the ones that did not fire in this window.">` +
          `${listed ? "▾" : "▸"} ${escapeHtml(plural(muted.length, "muted policy", "muted policies"))}</button>`
        : "") +
      "</span></div>" +
      (listed ? mutedListHtml(muted) : "") +
      `<div class="al-board" style="--al-ticks:${ruled || "none"}">` +
      '<div class="al-row al-axis"><span class="al-axis-name">' +
      `<span class="al-axis-hint" aria-hidden="true">${zoom ? "double-click for the whole window" : "drag over the dates to zoom"} →</span>` +
      '<button type="button" class="al-divider" aria-label="Width of the names" data-hint="Drag to give the names more or less room" data-hint-sub="Double-click to set it back; ← and → move it too."></button></span>' +
      `<div class="al-axis-lane" aria-hidden="true">${labels}${zoom ? "" : '<span class="al-now">now</span>'}</div><span></span></div>` +
      groups.map((group) => groupHtml(group, groups.length > 1, span, dense, top)).join("") +
      "</div>"
  );
  placeCursor();
  placeBrush();
}

// ----- the time under the pointer -------------------------------------------------------

/* The lanes share one clock, so one hairline says what time the pointer is
   at in all of them: whether two incidents of different projects happened
   together is read off it. It is an element of its own, put back on the board
   after each drawing, since a drawing replaces the board. */
const cursor = document.createElement("div");
cursor.className = "al-cursor";
cursor.setAttribute("aria-hidden", "true");
cursor.append(document.createElement("span"));
let pointer = null; // where the pointer is over a lane's row, in the viewport

function placeCursor() {
  const board = document.querySelector("#alerts-timeline .al-board");
  const lane = board?.querySelector(".al-proj-row .al-lane")?.getBoundingClientRect();
  const box = board?.getBoundingClientRect();
  const inside =
    pointer &&
    !document.body.classList.contains("al-sizing") && // the divider is being dragged
    lane &&
    lane.width > 0 &&
    pointer.x >= lane.left &&
    pointer.x <= lane.right &&
    pointer.y >= box.top &&
    pointer.y <= box.bottom;
  if (!inside) return cursor.remove();
  const span = frame();
  const ratio = (pointer.x - lane.left) / lane.width;
  cursor.style.left = `${pointer.x - box.left - board.clientLeft}px`;
  cursor.classList.toggle("is-left", ratio > 0.86);
  cursor.firstChild.textContent = stamp(new Date(span.start + ratio * (span.end - span.start)));
  if (cursor.parentElement !== board) board.append(cursor);
}

// An incident shows in up to three places: its line under "Open now", its
// line under its policy and its bar. Pointing at one lights the others, so a
// line can be found on the clock and a bar among the lines.
function lightIncident(event) {
  const view = document.getElementById("view-alerts");
  for (const node of view.querySelectorAll(".is-lit")) node.classList.remove("is-lit");
  const from = event.type === "pointerover" ? event.target.closest?.("[data-incident]") : null;
  if (!from) return;
  const { source, incident } = from.dataset;
  for (const node of view.querySelectorAll(
    `.al-bar[data-incident="${CSS.escape(incident)}"], .al-item[data-incident="${CSS.escape(incident)}"]`
  )) {
    if (node.dataset.source === source) node.classList.add("is-lit");
  }
}

// ----- moving rows ------------------------------------------------------------------------

/* A row is dragged by its handle: a section among the sections, a project
   to a place among the projects of any section (or onto a section's heading,
   to its top), a policy among the lanes of its project. Nothing moves until
   the drop: a line shows where the row would land. */
let dragging = null; // {kind, sourceId, policyId, sectionId} while a handle is dragged
let dropAt = null; // {node, where}: before or after it, or into it
let stale = false; // a drawing was skipped while the board was held

const DROP_MARKS = ["is-drop-before", "is-drop-after", "is-drop-into"];
const boardNode = () => document.querySelector("#alerts-timeline .al-board");
const rowOf = (grip) => grip.closest(".al-policy, .al-proj, .al-section");

function markDrop(found) {
  dropAt?.node.classList.remove(...DROP_MARKS);
  dropAt = found;
  found?.node.classList.add(`is-drop-${found.where}`);
}

function dragStart(event) {
  const grip = event.target.closest?.(".al-grip");
  if (!grip) return;
  const { drag: kind, source: sourceId, policy: policyId, section: sectionId } = grip.dataset;
  dragging = { kind, sourceId, policyId, sectionId };
  const row = grip.closest(".al-row");
  const box = row.getBoundingClientRect();
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", "");
  event.dataTransfer.setDragImage(row, event.clientX - box.left, event.clientY - box.top);
  pointer = null;
  placeCursor();
  // after the browser took its picture of the row: changing it now would end the drag
  requestAnimationFrame(() => {
    if (!dragging) return;
    boardNode()?.classList.add("is-dragging", `is-dragging-${kind}`);
    rowOf(grip)?.classList.add("is-dragged");
  });
}

const half = (node, event) => {
  const box = node.getBoundingClientRect();
  return event.clientY < box.top + box.height / 2 ? "before" : "after";
};

// Where the row being dragged would land, from what is under the pointer.
function dropTarget(event) {
  const under = event.target;
  if (dragging.kind === "policy") {
    const row = under.closest?.(".al-policy:not(.is-quiet)");
    const own = row?.closest(".al-proj")?.dataset.source === dragging.sourceId;
    return own ? { node: row, where: half(row, event) } : null;
  }
  if (dragging.kind === "section") {
    const section = under.closest?.(".al-section:not(.is-loose)");
    return section ? { node: section, where: half(section, event) } : null;
  }
  const proj = under.closest?.(".al-proj");
  if (proj) return { node: proj, where: half(proj, event) };
  const head = under.closest?.(".al-section-head, .al-section-empty, .al-section.is-empty");
  return head ? { node: head, where: "into" } : null;
}

function dragOver(event) {
  if (!dragging) return;
  const found = dropTarget(event);
  if (found?.node !== dropAt?.node || found?.where !== dropAt?.where) markDrop(found);
  if (!found) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = "move";
}

function endDrag() {
  markDrop(null);
  dragging = null;
  const board = boardNode();
  board?.classList.remove(
    "is-dragging",
    "is-dragging-project",
    "is-dragging-policy",
    "is-dragging-section"
  );
  board?.querySelector(".is-dragged")?.classList.remove("is-dragged");
  if (stale) renderAll();
}

function dropRow(event) {
  if (!dragging || !dropAt) return;
  event.preventDefault();
  const moved = dragging;
  const { node, where } = dropAt;
  endDrag();
  if (moved.kind === "policy") {
    const target = node.dataset.policyRow.slice(moved.sourceId.length + 1);
    if (target === moved.policyId) return;
    const ids = arrangedActivity(moved.sourceId, project(moved.sourceId).overview?.activity || []);
    const order = ids.map((item) => item.policy_id);
    placePolicy(
      moved.sourceId,
      moved.policyId,
      where === "before" ? target : afterOf(order, target, moved.policyId)
    );
  } else if (moved.kind === "section") {
    const target = node.dataset.section;
    if (target === moved.sectionId) return;
    const order = layout().sections.map((section) => section.id);
    placeSection(
      moved.sectionId,
      where === "before" ? target : afterOf(order, target, moved.sectionId)
    );
  } else {
    const sectionId = node.closest(".al-section").dataset.section || null;
    const group = arranged().find((item) => (item.section?.id ?? null) === sectionId);
    const order = (group?.sources || []).map((source) => source.id);
    const target = node.dataset.source;
    if (target === moved.sourceId) return;
    let before = order.find((id) => id !== moved.sourceId) ?? null; // into: its top
    if (where === "before") before = target;
    else if (where === "after") before = afterOf(order, target, moved.sourceId);
    placeProject(moved.sourceId, sectionId, before);
  }
}

// Alt + ↑ ↓ on a handle moves its row; Enter or Space opens its menu.
function keyGrip(event) {
  const grip = event.target.closest?.(".al-grip");
  if (!grip) return;
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    return gripMenu(grip);
  }
  if (!event.altKey || (event.key !== "ArrowUp" && event.key !== "ArrowDown")) return;
  event.preventDefault();
  const delta = event.key === "ArrowUp" ? -1 : 1;
  const { drag: kind, source: sourceId, policy: policyId, section: sectionId } = grip.dataset;
  if (kind === "policy") stepPolicy(sourceId, policyId, delta);
  else if (kind === "section") stepSection(sectionId, delta);
  else stepProject(sourceId, delta);
  // the board was drawn again: back to the handle of the row that moved
  const same = [...document.querySelectorAll(`.al-grip[data-drag="${kind}"]`)].find(
    (node) =>
      node.dataset.source === sourceId &&
      node.dataset.policy === policyId &&
      node.dataset.section === sectionId
  );
  same?.focus();
}

function keySection(event) {
  if (!event.target.matches?.(".al-section-input")) return;
  if (event.key === "Enter") endRename(event.target.value);
  else if (event.key === "Escape") {
    event.stopPropagation(); // not the panel, not the zoom
    endRename(null);
  }
}

// ----- zooming into a stretch -----------------------------------------------------------

/* A window is the least that can be read from the backend, and a month of a
   policy that keeps firing is a row of 3 px bars. Dragging over the axis
   picks a stretch of the window, and every lane is drawn again over it: the
   incidents are all there already, so it costs no read. The counts beside
   the lanes stay the window's. */
const ZOOM_MIN = 5 * MINUTE;
const BRUSH_MIN = 6; // px: less than this was a click
const brush = document.createElement("div");
brush.className = "al-brush";
brush.setAttribute("aria-hidden", "true");
brush.append(document.createElement("span"));
let brushing = null; // {from, to} in the viewport, while the axis is dragged

const axisBox = () =>
  document.querySelector("#alerts-timeline .al-axis-lane")?.getBoundingClientRect();

function placeBrush() {
  const board = document.querySelector("#alerts-timeline .al-board");
  const lane = axisBox();
  if (!brushing || !board || !lane?.width) return brush.remove();
  const box = board.getBoundingClientRect();
  const left = Math.max(lane.left, Math.min(brushing.from, brushing.to));
  const right = Math.min(lane.right, Math.max(brushing.from, brushing.to));
  const span = frame();
  brush.style.left = `${left - box.left - board.clientLeft}px`;
  brush.style.width = `${Math.max(0, right - left)}px`;
  brush.firstChild.textContent = spanWords(((right - left) / lane.width) * (span.end - span.start));
  if (brush.parentElement !== board) board.append(brush);
}

function dragZoom(event) {
  if (!event.target.closest?.(".al-axis-lane") || event.button !== 0) return;
  event.preventDefault();
  brushing = { from: event.clientX, to: event.clientX };
  const move = (moved) => {
    brushing.to = moved.clientX;
    placeBrush();
  };
  const up = () => {
    document.removeEventListener("pointermove", move);
    document.removeEventListener("pointerup", up);
    const lane = axisBox();
    const { from, to } = brushing;
    brushing = null;
    placeBrush();
    if (!lane?.width || Math.abs(to - from) < BRUSH_MIN) return;
    const span = frame();
    const at = (x) =>
      span.start +
      ((Math.min(Math.max(x, lane.left), lane.right) - lane.left) / lane.width) *
        (span.end - span.start);
    let start = at(Math.min(from, to));
    let end = at(Math.max(from, to));
    if (end - start < ZOOM_MIN) {
      const middle = (start + end) / 2;
      start = middle - ZOOM_MIN / 2;
      end = middle + ZOOM_MIN / 2;
    }
    zoom = { start: Math.round(start), end: Math.round(end) };
    renderAll();
  };
  document.addEventListener("pointermove", move);
  document.addEventListener("pointerup", up);
}

function unzoom() {
  if (!zoom) return;
  zoom = null;
  renderAll();
}

// ----- the width of the names ---------------------------------------------------------

/* Policy names are long and the lanes want the room too: the divider between
   them is the reader's to place. The width is this browser's own, capped at
   60 % of the board so a narrow window still has lanes. */
function applyNames(width = stored(NAMES_KEY, null)) {
  const view = document.getElementById("view-alerts");
  if (typeof width === "number") view.style.setProperty("--al-name", `min(${width}px, 60%)`);
  else view.style.removeProperty("--al-name");
}

const namesWidth = () =>
  document.querySelector("#alerts-timeline .al-axis-name")?.getBoundingClientRect().width || 0;

function clampNames(width) {
  const board = document.querySelector("#alerts-timeline .al-board");
  return Math.round(Math.min(Math.max(width, NAMES_MIN), (board?.clientWidth || 1200) * 0.6));
}

function dragNames(event) {
  if (!event.target.closest?.(".al-divider") || event.button !== 0) return;
  event.preventDefault();
  const from = event.clientX;
  const start = namesWidth();
  let width = start;
  // on the document: a refresh may draw the board again under the pointer
  const move = (moved) => {
    width = clampNames(start + moved.clientX - from);
    applyNames(width);
  };
  const up = () => {
    document.removeEventListener("pointermove", move);
    document.removeEventListener("pointerup", up);
    document.body.classList.remove("al-sizing");
    if (width !== start) store(NAMES_KEY, width);
  };
  document.body.classList.add("al-sizing");
  document.addEventListener("pointermove", move);
  document.addEventListener("pointerup", up);
}

function resetNames() {
  store(NAMES_KEY, null);
  applyNames(null);
}

function keyNames(event) {
  if (!event.target.closest?.(".al-divider")) return;
  if (event.key === "Home") return resetNames();
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
  event.preventDefault();
  const width = clampNames(namesWidth() + (event.key === "ArrowLeft" ? -NAMES_STEP : NAMES_STEP));
  store(NAMES_KEY, width);
  applyNames(width);
}

// ----- the whole view ---------------------------------------------------------------

function renderSub() {
  const read = lastRefresh ? ` · read at ${clock(new Date(lastRefresh))}` : "";
  document.getElementById("alerts-sub").textContent = sources.length
    ? `What the alert policies of ${plural(sources.length, "project", "projects")} say${read}`
    : "";
}

function renderWindow() {
  document.getElementById("alerts-window").innerHTML = WINDOWS.map(
    (item) =>
      `<button type="button" data-window="${item.key}" aria-pressed="${item.key === windowKey}" data-hint="History of ${item.words}" data-hint-sub="What is open now shows whatever the window.">${item.label}</button>`
  ).join("");
}

function renderBell() {
  const button = document.getElementById("alerts-bell-btn");
  const on = notifier.setting(NOTIFY_ID) !== null;
  button.hidden = !notificationsSupported();
  button.classList.toggle("is-on", on);
  button.setAttribute("aria-pressed", String(on));
  button.innerHTML = `${bellIcon(13)} ${on ? "Incidents notify" : "Notify incidents"}`;
  button.dataset.hint = on ? "Desktop notifications are on" : "Notify on the desktop";
  button.dataset.hintSub = on
    ? "A new incident of any project is announced, also while this tab is in the background. Muted policies stay quiet. Click to turn off."
    : "Announces a new incident of any project, also while this tab is in the background. Muted policies stay quiet.";
}

function renderAll() {
  document.getElementById("alerts-empty").hidden = sources.length > 0;
  // projects there are, all of them with the alerts off: lead to the switch
  const off = sources.length === 0 && getSources().length > 0;
  document.getElementById("alerts-empty-title").textContent = off
    ? "The alerts are off for every project"
    : "No project to read yet";
  document.getElementById("alerts-empty-text").textContent = off
    ? "Turn Alerts on for a project to see what its alert policies say."
    : "Alerts shows what is firing in your projects right now and what fired lately, with what each policy says to do about it.";
  document.getElementById("alerts-empty-btn").textContent = off
    ? "Open the projects"
    : "Add a project";
  renderSub();
  renderOpen();
  renderTimeline();
  renderDrawer();
}

// ----- badge and notifications --------------------------------------------------------

const countedOpen = () =>
  standing.flatMap((item) =>
    item.open
      .filter((incident) => !isMuted(item.source_id, incident.policy_id))
      .map((incident) => ({ item, incident }))
  );

function renderBadge() {
  const badge = document.getElementById("alerts-tab-badge");
  const open = countedOpen();
  const serious = open.some(({ incident }) => severityOf(incident.severity).rank < 2);
  badge.hidden = open.length === 0;
  badge.textContent = String(open.length);
  badge.classList.toggle("is-warn", !serious);
  badge.title = open.length ? `${plural(open.length, "incident", "incidents")} open` : "";
  setBadgeCount("alerts", open.length);
}

const toldId = (sourceId, incident) => `${sourceId}|${incident.id}`;
const toldSource = (id) => id.slice(0, id.indexOf("|"));

/* An incident is announced once. The mark holds what was told, `ids`, and the
   projects read at least once, `sources`: the first reading of a project is
   its backlog, not news. `found` is a round of the badge; it answers with the
   incidents to announce and the mark to keep.
   - A project that could not be read keeps what was told of it, or one failed
     read would announce again what has been open for weeks.
   - Every open incident is marked, of muted policies too: unmuting one is not
     news either.
   - A project no longer listed is forgotten, with what was told of it. */
function announced(found, mark) {
  // a list of ids in the first versions: the projects it names were read
  const before = Array.isArray(mark) ? { ids: mark, sources: mark.map(toldSource) } : mark || {};
  const told = new Set(before.ids || []);
  const known = new Set(before.sources || []);
  const listed = new Set(found.map((item) => item.source_id));
  const read = new Set(found.filter((item) => !item.problem).map((item) => item.source_id));
  const open = found
    .filter((item) => read.has(item.source_id))
    .flatMap((item) => item.open.map((incident) => ({ item, incident })));
  return {
    fresh: open.filter(
      ({ item, incident }) =>
        known.has(item.source_id) && !told.has(toldId(item.source_id, incident))
    ),
    mark: {
      ids: [
        ...open.map(({ item, incident }) => toldId(item.source_id, incident)),
        ...[...told].filter((id) => listed.has(toldSource(id)) && !read.has(toldSource(id))),
      ],
      sources: [...listed].filter((id) => known.has(id) || read.has(id)),
    },
  };
}

function announce() {
  const { fresh: opened, mark } = announced(standing, notifier.mark(NOTIFY_ID));
  notifier.setMark(NOTIFY_ID, mark);
  const fresh = opened.filter(({ item, incident }) => !isMuted(item.source_id, incident.policy_id));
  const watching = visible && !document.hidden;
  if (!fresh.length || watching || notifier.setting(NOTIFY_ID) === null) return;
  const { item, incident } = fresh[0];
  const source = sources.find((candidate) => candidate.id === item.source_id);
  const more = fresh.length > 1 ? ` (+${fresh.length - 1} more)` : "";
  notifier.show(
    NOTIFY_ID,
    {
      title: `Alert: ${source?.name || "a project"}${more}`,
      body: [incident.policy, subjectWords(incident)].filter(Boolean).join(" — "),
      icon: "/icons/icon-192.png",
    },
    () => document.querySelector('.tab[data-view="alerts"]')?.click()
  );
}

async function refreshStanding() {
  if (!sources.length) {
    standing = [];
    renderBadge();
    return;
  }
  try {
    standing = await api.alertsStanding();
  } catch {
    return; // the badge keeps what it had; the view says why when opened
  }
  renderBadge();
  announce();
  if (visible) renderOpen();
}

// ----- reading ------------------------------------------------------------------------

async function refresh() {
  const round = ++rounds;
  lastRefresh = Date.now();
  for (const source of sources) project(source.id).loading = true;
  renderAll();
  await Promise.all(
    sources.map(async (source) => {
      const state = project(source.id);
      try {
        const overview = await api.alertsOverview(source.id, windowKey);
        if (round !== rounds) return;
        state.overview = overview;
        state.problem = "";
      } catch (error) {
        if (round !== rounds) return;
        state.problem = error.message;
      }
      state.loading = false;
      renderAll();
    })
  );
  if (round !== rounds) return;
  // what is shown about an incident may have moved on: it closed, it fired again
  if (reading) loadReport(reading.sourceId, reading.incidentId, true);
  rereadLogsBehind();
}

function round() {
  poller?.ran();
  refreshStanding();
  if (visible) refresh();
}

function pollState() {
  if (!sources.length) return null;
  if (!polling) return { paused: "Paused: live updates are off" };
  const notifying = notifier.setting(NOTIFY_ID) !== null;
  if (document.hidden && !notifying) return { paused: "Waiting for the page to be visible" };
  return { every: every * 1000 };
}

// ----- actions ------------------------------------------------------------------------

function flash(selector) {
  const node = document.querySelector(selector);
  if (!node) return;
  node.scrollIntoView({ block: "center", behavior: "smooth" });
  node.classList.add("is-flash");
}

// What is kept about an incident answers for the window it was read in only.
function isRead(sourceId, incidentId) {
  const entry = reports.get(reportKey(sourceId, incidentId));
  return Boolean(entry?.report) && entry.window === windowKey;
}

// A line opens the panel on its incident; the line being read closes it.
function toggleIncident(place, sourceId, policyId, incidentId) {
  if (isReading(sourceId, incidentId) && reading.place === place) closeReading();
  else openReading(place, sourceId, policyId, incidentId);
}

// A project's lanes in sight: the project unfolded, and its section too.
function unfold(sourceId) {
  store(FOLDED_KEY, { ...stored(FOLDED_KEY, {}), [sourceId]: false });
  const next = layout();
  const hiding = next.sections.find(
    (section) => section.folded && section.sources.includes(sourceId)
  );
  if (!hiding) return;
  hiding.folded = false;
  saveLayout(next);
}

// From a bar to its incident, in the panel: the bar says which one is being
// read, and ↑ ↓ step through the other incidents of its policy.
function showIncident(sourceId, policyId, incidentId) {
  if (isReading(sourceId, incidentId)) closeReading();
  else openReading("policy", sourceId, policyId, incidentId);
}

function showPolicy(sourceId, policyId) {
  unfold(sourceId);
  policiesOpen.add(mutedKey(sourceId, policyId));
  renderAll();
  flash(`[data-policy-row="${CSS.escape(mutedKey(sourceId, policyId))}"]`);
}

function onClick(event) {
  const target = event.target.closest("[data-act]");
  if (!target) return;
  const { act, source: sourceId, policy: policyId, incident: incidentId } = target.dataset;
  if (act === "incident") toggleIncident(target.dataset.place, sourceId, policyId, incidentId);
  else if (act === "bar") showIncident(sourceId, policyId, incidentId);
  else if (act === "grip") gripMenu(target);
  else if (act === "add-section") addSection();
  else if (act === "section-fold") foldSection(target.dataset.section);
  else if (act === "section-rename") startRename(target.dataset.section);
  else if (act === "dense") {
    if (incidentId) showIncident(sourceId, policyId, incidentId);
    else showPolicy(sourceId, policyId);
  } else if (act === "jump-policy") showPolicy(sourceId, policyId);
  else if (act === "fold") {
    const source = sources.find((item) => item.id === sourceId);
    if (!source) return;
    store(FOLDED_KEY, {
      ...stored(FOLDED_KEY, {}),
      [sourceId]: !folded(source),
    });
    renderAll();
  } else if (act === "policy") {
    const key = mutedKey(sourceId, policyId);
    if (policiesOpen.has(key)) policiesOpen.delete(key);
    else policiesOpen.add(key);
    renderAll();
  } else if (act === "quiet") {
    if (quietOpen.has(sourceId)) quietOpen.delete(sourceId);
    else quietOpen.add(sourceId);
    renderAll();
  } else if (act === "silent") {
    // the ones that would tell nobody: among the lanes, or among the quiet ones
    const row = `.al-proj[data-source="${CSS.escape(sourceId)}"] .al-policy.is-silent`;
    if (!document.querySelector(row)) quietOpen.add(sourceId);
    renderAll();
    for (const node of document.querySelectorAll(row)) node.classList.add("is-flash");
    document.querySelector(row)?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  } else if (act === "more") {
    policiesAll.add(mutedKey(sourceId, policyId));
    renderAll();
  } else if (act === "log") {
    const id = target.dataset.entry;
    if (logsOpen.has(id)) logsOpen.delete(id);
    else logsOpen.add(id);
    renderAll();
  } else if (act === "logs-all") {
    logsAll.add(reportKey(sourceId, incidentId));
    renderAll();
  } else if (act === "logs-open") openInLogs(sourceId, incidentId);
  else if (act === "logs-again") loadLogs(sourceId, incidentId);
  else if (act === "muted") {
    mutedShown = !mutedShown;
    renderAll();
  } else if (act === "unzoom") unzoom();
  else if (act === "muted-list") {
    mutedListed = !mutedListed;
    renderAll();
  } else if (act === "unmute-all") {
    store(MUTED_KEY, {});
    toast("Unmuted: every policy counts again");
    renderAll();
    renderBadge();
  } else if (act === "mute" || act === "unmute") {
    setMuted(sourceId, policyId, target.dataset.name || "", act === "mute");
    toast(
      act === "mute"
        ? "Muted here: its incidents no longer count as open"
        : "Unmuted: its incidents count again"
    );
    renderAll();
    renderBadge();
  }
}

function chooseWindow(key) {
  if (key === windowKey || !WINDOWS.some((item) => item.key === key)) return;
  windowKey = key;
  zoom = null; // a stretch of the other window
  store(WINDOW_KEY, key);
  renderWindow();
  // A reading is of its window: one of another is not drawn on this axis, nor
  // kept in case this one cannot be read.
  for (const state of projects.values()) {
    state.overview = null;
    state.problem = "";
  }
  // How often a policy fired is counted over the window. The incident in the
  // panel stays, dimmed, until refresh() reads it again; the others are asked
  // again when opened.
  const onScreen = reading ? reportKey(reading.sourceId, reading.incidentId) : "";
  for (const [reportId, entry] of reports) {
    if (reportId === onScreen && entry.report) reports.set(reportId, { ...entry, loading: true });
    else reports.delete(reportId);
  }
  poller?.ran();
  refresh();
}

async function toggleBell() {
  if (notifier.setting(NOTIFY_ID) !== null) {
    notifier.disable(NOTIFY_ID);
    toast("New incidents no longer notify");
  } else {
    // from now on: what is open at this moment is not news
    const { mark } = announced(standing, notifier.mark(NOTIFY_ID));
    const result = await notifier.enable(NOTIFY_ID, true, mark);
    if (result === "on") toast("A new incident will notify on the desktop", "success");
    else if (result === "blocked" || notificationsBlocked())
      toast(
        "The browser blocks notifications for this page; allow them in the site settings",
        "error"
      );
    else
      toast("This browser cannot show notifications here (it needs HTTPS or localhost)", "error");
  }
  renderBell();
  poller?.schedule();
}

// The projects the alerts read, from the list sources.js keeps.
function takeSources() {
  sources = sourcesFor("alerts");
  for (const id of [...projects.keys()]) {
    if (!sources.some((source) => source.id === id)) projects.delete(id);
  }
  renderAll();
  poller?.schedule();
}

export async function initAlerts() {
  const view = document.getElementById("view-alerts");
  const saved = stored(WINDOW_KEY, windowKey);
  if (WINDOWS.some((item) => item.key === saved)) windowKey = saved;
  renderWindow();
  renderBell();
  setupTooltips(view);
  view.addEventListener("click", onClick);
  view.addEventListener("animationend", (event) => event.target.classList.remove("is-flash"));
  view.addEventListener("pointerover", lightIncident);
  view.addEventListener("pointerleave", lightIncident);
  const drawer = document.getElementById("alerts-drawer");
  setupTooltips(drawer);
  drawer.addEventListener("click", onClick);
  document.getElementById("alerts-drawer-close").addEventListener("click", closeReading);
  document.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (document.querySelector(".modal-backdrop:not([hidden])")) return;
    if (event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    // Esc closes the panel first, then goes back to the whole window
    if (!reading) {
      if (event.key === "Escape" && visible) unzoom();
      return;
    }
    if (event.key === "Escape") closeReading();
    else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      stepReading(event.key === "ArrowDown" ? 1 : -1);
    }
  });
  const timeline = document.getElementById("alerts-timeline");
  timeline.addEventListener("pointermove", (event) => {
    // over the rows that have a lane: among the lines of a policy it would name nothing
    const onRow = event.pointerType !== "touch" && event.target.closest?.(".al-row");
    pointer = onRow ? { x: event.clientX, y: event.clientY } : null;
    placeCursor();
  });
  timeline.addEventListener("pointerleave", () => {
    pointer = null;
    placeCursor();
  });
  timeline.addEventListener("dragstart", dragStart);
  timeline.addEventListener("dragover", dragOver);
  timeline.addEventListener("drop", dropRow);
  timeline.addEventListener("dragend", endDrag);
  timeline.addEventListener("keydown", keyGrip);
  timeline.addEventListener("keydown", keySection);
  timeline.addEventListener("focusout", (event) => {
    if (event.target.matches?.(".al-section-input")) endRename(event.target.value);
  });
  applyNames();
  timeline.addEventListener("pointerdown", dragZoom);
  timeline.addEventListener("pointerdown", dragNames);
  timeline.addEventListener("keydown", keyNames);
  timeline.addEventListener("dblclick", (event) => {
    if (event.target.closest(".al-divider")) resetNames();
    else if (event.target.closest(".al-axis-lane")) unzoom();
  });
  // the side panel pushes the page aside: the lanes move under the pointer
  new ResizeObserver(placeCursor).observe(timeline);
  document.getElementById("alerts-window").addEventListener("click", (event) => {
    const button = event.target.closest("[data-window]");
    if (button) chooseWindow(button.dataset.window);
  });
  document.getElementById("alerts-refresh-btn").addEventListener("click", () => {
    poller?.ran();
    refreshStanding();
    refresh();
  });
  document.getElementById("alerts-bell-btn").addEventListener("click", toggleBell);
  document.getElementById("alerts-empty-btn").addEventListener("click", () => {
    if (getSources().length) openProjects();
    else openSourceModal();
  });

  document.addEventListener("view:change", (event) => {
    visible = event.detail === "alerts";
    if (!visible) closeReading();
    if (visible && sources.length && Date.now() - lastRefresh > STALE_MS) refresh();
  });
  // a project added, renamed, removed or turned off for the alerts
  document.addEventListener("sources:change", () => {
    const before = sources.map((source) => `${source.id}|${source.config?.project}`).join();
    takeSources();
    if (sources.map((source) => `${source.id}|${source.config?.project}`).join() === before) return;
    if (visible) refresh();
    if (polling) refreshStanding();
  });
  document.addEventListener("polling:change", (event) => {
    polling = event.detail;
    poller?.schedule();
    if (polling) refreshStanding();
  });

  poller = createPoller({
    line: document.getElementById("alerts-poll-line"),
    what: () => "Alerts: what is firing",
    state: pollState,
    run: round,
    menu: {
      choices: () => everyChoices,
      current: () => every,
      choose: async (seconds) => {
        try {
          every = (await api.saveSettings({ alerts_every: seconds })).alerts_every;
          poller.schedule();
        } catch (error) {
          toast(error.message, "error");
        }
      },
    },
  });
  try {
    const settings = await api.getSettings();
    polling = settings.polling !== false;
    every = settings.alerts_every;
    everyChoices = settings.every_choices.alerts_every;
  } catch {
    /* settings unavailable: stay live, at the default pace */
  }
  takeSources();
  if (polling) refreshStanding();
}
