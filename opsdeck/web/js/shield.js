// Shield view: what faces the internet in each project (sources.js), drawn
// outside-in (protection, gateways, services, databases), with what stands
// out against the usual, the changes to access and defenses, who is being
// refused and who reads the files of its buckets. The backend decides what a
// signal is; this module draws, and shield-incidents.js draws the top of the
// view: what is happening now and what waits for a decision.

import { api } from "./api.js";
import { setBadgeCount } from "./badge.js";
import { bellIcon, gateIcon, globeIcon, keyIcon, personIcon, serviceIcon } from "./icons.js";
import { createNotifier, notificationsBlocked, notificationsSupported } from "./notifications.js";
import { createPoller } from "./poller.js";
import { createAddressPanel } from "./shield-address.js";
import { createIncidents } from "./shield-incidents.js";
import { createShieldMap } from "./shield-map.js";
import {
  getSources,
  openProjects,
  openSourceModal,
  setFeature,
  sourceById,
  sourcesFor,
} from "./sources.js";
import { setupTooltips, tooltipContent } from "./tooltip.js";
import { escapeHtml, LOCALE, messageHtml, toast } from "./ui.js";

const WINDOW_KEY = "opsdeck.shield.window";
const FOLDED_KEY = "opsdeck.shield.folded";
const MODE_KEY = "opsdeck.shield.mode";
const MODES = [
  {
    key: "list",
    label: "list",
    hint: "Each surface as a row",
    sub: "Its traffic over the window, bucket by bucket.",
  },
  {
    key: "map",
    label: "map",
    hint: "The ways in as a map",
    sub: "From the internet through the load balancers and policies to each service, plus what skips them.",
  },
];
const STALE_MS = 60_000; // the backend keeps a reading this long
const CHANGES_SHOWN = 8;
const STORES_SHOWN = 8; // buckets listed before "show all": the open ones and the largest come first
const READERS_SHOWN = 8; // readers listed before "show all": the ones worth a look come first

const WINDOWS = [
  { key: "1h", label: "1 h", words: "the last hour", same: "the same hour" },
  { key: "6h", label: "6 h", words: "the last 6 hours", same: "the same 6 hours" },
  { key: "24h", label: "24 h", words: "the last 24 hours", same: "the same day" },
  { key: "7d", label: "7 d", words: "the last 7 days", same: "the week" },
];
// outside-in: reading down a project follows a request from the internet to the data
const ROLES = [
  { role: "protection", label: "Protection" },
  { role: "gateway", label: "Gateways" },
  { role: "service", label: "Services" },
  { role: "database", label: "Databases" },
];
const PLATFORMS = {
  cloud_armor: "Cloud Armor",
  load_balancer: "Load balancer",
  cloud_run: "Cloud Run",
  app_engine: "App Engine",
  cloud_sql: "Cloud SQL",
  cloud_storage: "Cloud Storage",
};
// measures in stacking order, the bottom one first
const REQUEST_STACK = ["ok", "client_error", "server_error", "blocked"];
const REFUSED_STACK = ["client_error", "server_error", "blocked"];
const MEASURES = {
  ok: "answered",
  client_error: "4xx",
  server_error: "5xx",
  blocked: "blocked",
  connections: "open connections",
  refused: "failed connections",
};
const SIGNALS = {
  client_errors: "4xx responses",
  server_errors: "5xx responses",
  blocked: "blocked requests",
  traffic: "requests",
  refused: "failed connections",
  connections: "open connections",
};
const LEVEL_MARK = { alert: "▲", watch: "△", info: "·" };
// the measure a signal is about, which is what to look into; "" = every request
const SIGNAL_MEASURE = {
  client_errors: "client_error",
  server_errors: "server_error",
  blocked: "blocked",
  traffic: "",
};
const BEHIND_LABEL = {
  client_error: "4xx",
  server_error: "5xx",
  blocked: "blocked",
  "": "all requests",
};
const DEPLOYED = new Set(["cloud_run", "app_engine"]); // the platforms whose deploys can be read
const NEAR_MS = 30 * 60_000; // a deploy this long before something started is the first suspect
const CHANGES_NEAR = 3;
// The signals of a project whose requests are read unasked, so that the top of
// the view says what is behind each: one read of the logs apiece, over the
// stretch that stands out.
const VERDICTS_MAX = 4;
const TAGS = {
  secrets: "Asked for files that hold secrets: .env, .git, keys, backups",
  wordpress: "Asked for WordPress paths",
  php: "Asked for PHP files",
  admin: "Asked for admin panels and consoles",
  traversal: "Tried to climb out of the web root",
  injection: "Carried an injection attempt",
};

let sources = [];
let windowKey = "6h";
let mode = "list";
let shieldMap = null;
let mapWidth = 0; // what the maps on screen were drawn for
let polling = true;
let every = 300;
let everyChoices = [300];
let poller = null;
let visible = false;
let rounds = 0;
let lastRefresh = 0;
let standing = [];
let addressPanel = null;
let incidents = null;
// per source id: {overview, problem, loading, changes, changesProblem,
// changesAll, refused, refusedProblem, refusedLoading, open: Set of surface keys,
// behind: Map of surface key -> {measure, loading, problem, untold, report},
// verdicts: Map of signal key -> {loading, problem, untold, report, rival},
// deploys: Map of surface key -> {window, items, problem}}
const projects = new Map();

const notifier = createNotifier({
  enabledKey: "opsdeck.shield.notify",
  markPrefix: "opsdeck.shield.notified.",
  tag: "opsdeck-shield-",
});
const NOTIFY_ID = "alerts";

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

const currentWindow = () => WINDOWS.find((item) => item.key === windowKey) || WINDOWS[1];
// Two projects of one metrics scope may share a service name, so a surface
// living elsewhere (`scope`) is another one.
const surfaceKey = (surface) =>
  `${surface.role}|${surface.platform}|${surface.name}${surface.scope ? `|${surface.scope}` : ""}`;
const platformLabel = (platform) => PLATFORMS[platform] || platform.replaceAll("_", " ");
const surfaceWords = (surface) =>
  `${platformLabel(surface.platform)} ${surface.name}${surface.scope ? ` (${surface.scope})` : ""}`;

function count(value) {
  const rounded = Math.round(value);
  if (rounded >= 1_000_000) return `${(rounded / 1_000_000).toFixed(1)}M`;
  return rounded.toLocaleString(LOCALE);
}

function percent(part, whole) {
  if (!whole) return "";
  const share = (part / whole) * 100;
  return `${share >= 10 ? share.toFixed(0) : share.toFixed(1)} %`;
}

const clock = (date) =>
  date.toLocaleTimeString(LOCALE, { hourCycle: "h23", hour: "2-digit", minute: "2-digit" });
const day = (date) => date.toLocaleDateString(LOCALE, { month: "short", day: "numeric" });
const sameDay = (a, b) => a.toDateString() === b.toDateString();
const stamp = (date) => (sameDay(date, new Date()) ? clock(date) : `${day(date)} ${clock(date)}`);

// "15×", "3.2×", or "new" when there is usually none
function times(observed, usual) {
  if (usual < 1) return "new";
  const ratio = observed / usual;
  return `${ratio >= 10 ? ratio.toFixed(0) : ratio.toFixed(1)}×`;
}

function project(sourceId) {
  if (!projects.has(sourceId)) projects.set(sourceId, { open: new Set() });
  return projects.get(sourceId);
}

// ----- the charts ---------------------------------------------------------------

// One column per bucket, the measures stacked on one scale; a column with
// anything in it shows at least a sliver, so a lone 5xx among thousands of
// answered requests is still there. `marks` flags columns with a dot above
// (failed connections over a database's open connections: another unit, so
// never stacked on the same axis).
function sparkHtml(traffic, measures, { marks = null, tall = false } = {}) {
  const series = measures.map((measure) => traffic.series[measure] || []);
  const length = Math.max(0, ...series.map((values) => values.length));
  const totals = Array.from({ length }, (_, i) =>
    series.reduce((sum, values) => sum + (values[i] || 0), 0)
  );
  const peak = Math.max(0, ...totals);
  const flagged = marks ? traffic.series[marks] || [] : [];
  const columns = totals
    .map((_, i) => {
      const segments = measures
        .map((measure, index) => {
          const value = series[index][i] || 0;
          if (!value || !peak) return "";
          return `<i class="sh-seg sh-${measure}" style="height:${((value / peak) * 100).toFixed(2)}%"></i>`;
        })
        .join("");
      const mark = flagged[i] > 0 ? '<b class="sh-mark"></b>' : "";
      return `<span class="sh-col" data-tooltip data-i="${i}">${segments}${mark}</span>`;
    })
    .join("");
  return (
    `<span class="sh-spark${tall ? " is-tall" : ""}" style="--n:${length}" data-measures="${measures.join(",")}"` +
    `${marks ? ` data-marks="${marks}"` : ""}>${columns}</span>`
  );
}

function bucketSpan(overview, index) {
  const start = new Date(
    new Date(overview.start).getTime() + index * overview.bucket_seconds * 1000
  );
  const end = new Date(start.getTime() + overview.bucket_seconds * 1000);
  const from = sameDay(start, new Date()) ? clock(start) : `${day(start)} ${clock(start)}`;
  return `${from}–${clock(end)}`;
}

function measureLabel(measure, surface) {
  if (measure === "ok" && surface.role === "protection") return "let through";
  return MEASURES[measure] || measure;
}

// Every column's tooltip: its time and what each measure came to.
function wireSparks(node, overview) {
  for (const spark of node.querySelectorAll(".sh-spark")) {
    const row = spark.closest("[data-surface]");
    const traffic = overview.surfaces[Number(row.dataset.surface)];
    const measures = spark.dataset.measures.split(",");
    if (spark.dataset.marks) measures.push(spark.dataset.marks);
    for (const column of spark.children) {
      const index = Number(column.dataset.i);
      tooltipContent.set(column, () => {
        const lines = measures
          .map((measure) => [measure, traffic.series[measure]?.[index] || 0])
          .filter(([, value]) => value > 0)
          .map(
            ([measure, value]) =>
              `<div class="gh-tooltip-sub"><i class="sh-dot sh-${measure}"></i>${count(value)} ` +
              `${escapeHtml(measureLabel(measure, traffic.surface))}</div>`
          )
          .join("");
        return (
          `<div class="gh-tooltip-main">${escapeHtml(bucketSpan(overview, index))}</div>` +
          (lines || '<div class="gh-tooltip-sub">nothing</div>')
        );
      });
    }
  }
}

// ----- one surface: its row and, opened, its detail ---------------------------------

function statsHtml(traffic) {
  const { surface, totals } = traffic;
  const cell = (value, unit, measure = "") =>
    `<span class="sh-stat${value ? "" : " is-zero"}">` +
    `${measure ? `<i class="sh-dot sh-${measure}"></i>` : ""}${count(value)} <small>${unit}</small></span>`;
  if (surface.role === "database") {
    return (
      cell(totals.connections || 0, "peak conn") +
      ("refused" in totals ? cell(totals.refused, "failed", "refused") : "<span></span>") +
      "<span></span>"
    );
  }
  if (surface.role === "protection") {
    return (
      cell(traffic.requests, "req") +
      cell(totals.blocked || 0, "blocked", "blocked") +
      "<span></span>"
    );
  }
  return (
    cell(traffic.requests, "req") +
    cell(totals.client_error || 0, "4xx", "client_error") +
    cell(totals.server_error || 0, "5xx", "server_error")
  );
}

function signalText(signal) {
  const usual = signal.usual < 1 ? "usually none" : `usually ${count(signal.usual)}`;
  return `${count(signal.observed)} ${SIGNALS[signal.kind] || signal.kind}, ${usual}`;
}

function flagHtml(traffic, signals) {
  const mine = signals.filter(
    (signal) => surfaceKey(signal.surface) === surfaceKey(traffic.surface)
  );
  if (mine.length) {
    const top = mine[0];
    const sub = mine.map(signalText).join(" · ");
    return (
      `<span class="sh-flag is-${top.level}" data-hint="${escapeHtml(SIGNALS[top.kind])}: ${escapeHtml(times(top.observed, top.usual))} the usual" ` +
      `data-hint-sub="${escapeHtml(sub)}">${LEVEL_MARK[top.level]} ${escapeHtml(times(top.observed, top.usual))}</span>`
    );
  }
  const known = Object.values(traffic.usual).some((value) => value !== null);
  if (known) return '<span class="sh-flag"></span>';
  return (
    '<span class="sh-flag is-new" data-hint="Too recent to compare" ' +
    'data-hint-sub="It has too little history to say what is usual, so nothing is flagged yet">new</span>'
  );
}

// How a service lets requests in (state.doors); null while unread.
function doorOf(state, surface) {
  const key = surfaceKey(surface);
  return state.doors?.find((door) => surfaceKey(door.surface) === key) || null;
}

// Strangers are turned away before the application runs, whichever way they
// come (the backend's rule: the platform asks, or only a gateway that asks
// reaches the service).
const guarded = (door) => Boolean(door?.guarded);
const fenced = (door) => door?.reach === "gateway" || door?.reach === "internal";

const REACH = {
  anywhere: "It takes requests from anywhere, its own address included.",
  gateway: "It takes requests only through a load balancer or from inside the project.",
  internal: "It takes requests only from inside the project.",
};

// A door in one icon and one word: what a stranger meets first. `exposed`
// is the one worth a look, since some way to it asks nothing. A sign-in at
// the load balancer only covers a service that takes requests through it alone.
// The words are plain text: whoever puts them in the page escapes them.
function doorFace(door) {
  if (door.surface.role === "database") return databaseFace(door);
  const detail = door.detail || "the platform";
  const front = door.gateway === "sign_in" ? door.gateway_detail || "a sign-in page" : "";
  if (door.access === "sign_in") {
    return {
      icon: personIcon,
      word: "sign-in",
      title: "Behind a sign-in",
      text: `People sign in at ${detail} before reaching it.`,
    };
  }
  if (door.access === "identity") {
    return {
      icon: keyIcon,
      word: "identity",
      title: "Asks for an identity",
      text:
        `Only callers allowed by ${detail} get an answer; anyone else is refused before the application runs.` +
        (front ? ` Through the load balancer, people sign in at ${front} as well.` : ""),
    };
  }
  if (door.access !== "open") return null;
  const nobody = `nobody is asked who they are before the application runs${door.detail ? ` (${detail})` : ""}`;
  if (front && fenced(door)) {
    return {
      icon: personIcon,
      word: "sign-in",
      title: "Behind a sign-in",
      text: `People sign in at ${front} on the load balancer before reaching it.`,
    };
  }
  if (front) {
    return {
      icon: personIcon,
      word: "sign-in at balancer",
      title: "Sign-in at the load balancer only",
      text:
        `People sign in at ${front} on the load balancer, but at the service's own address ${nobody}: ` +
        "there the application itself decides who gets in.",
      exposed: true,
    };
  }
  const unread =
    door.gateway === null && door.gateway_detail
      ? ` Whether a load balancer in front asks for a sign-in could not be read: ${door.gateway_detail}`
      : "";
  const text = `${nobody[0].toUpperCase()}${nobody.slice(1)}; the application itself decides who gets in.${unread}`;
  if (door.reach === "internal") {
    return { icon: gateIcon, word: "internal only", title: "Closed to the internet", text };
  }
  if (door.reach === "gateway") {
    return { icon: gateIcon, word: "balancer only", title: "Open through the load balancer", text };
  }
  return { icon: globeIcon, word: "open", title: "Open to anyone", text, exposed: true };
}

// A database's door is the networks that may connect; a user and a password
// are asked of everyone, so only an address open to the whole internet is
// worth the warning color.
function databaseFace(door) {
  const said = door.detail ? ` ${door.detail[0].toUpperCase()}${door.detail.slice(1)}.` : "";
  const user = " Every connection still needs a database user.";
  if (door.reach === "internal") {
    return {
      icon: gateIcon,
      word: "private network",
      title: "Private network only",
      text: `No address on the internet reaches it.${said}${user}`,
    };
  }
  if (door.reach === "gateway") {
    return {
      icon: keyIcon,
      word: "connectors only",
      title: "Only through the platform's connectors",
      text: `No network may connect to it directly.${said}${user}`,
    };
  }
  if (door.reach === "listed") {
    const listed = /^(\d+) /.exec(door.detail)?.[1];
    return {
      icon: gateIcon,
      word: listed ? `${listed} network${listed === "1" ? "" : "s"}` : "listed networks",
      title: "Open to the listed networks",
      text: `It has a public address, and only the networks on its list may connect.${said}${user}`,
    };
  }
  if (door.reach === "anywhere") {
    return {
      icon: globeIcon,
      word: "open to the internet",
      title: "Open to any address",
      text: `Any address on the internet may try to connect: only its users and passwords stand in the way.${said}`,
      exposed: true,
      watch: true,
    };
  }
  return null;
}

// The settings that weaken a door, as a count on the row.
function cautionChip(door) {
  if (!door?.cautions?.length) return "";
  return (
    `<span class="sh-scope" data-hint="Worth a look" data-hint-sub="${escapeHtml(door.cautions.join(" "))}">` +
    `${door.cautions.length} to review</span>`
  );
}

function doorChip(state, surface) {
  const door = doorOf(state, surface);
  if (!door) return "";
  const face = doorFace(door);
  if (!face) {
    return (
      '<span class="sh-door is-unknown" data-hint="Could not read how it lets requests in" ' +
      `data-hint-sub="${escapeHtml(door.detail)}">?</span>`
    );
  }
  const reach = surface.role === "service" && REACH[door.reach] ? ` ${REACH[door.reach]}` : "";
  return (
    `<span class="sh-door${face.exposed ? " is-exposed" : ""}${face.watch ? " is-watch" : ""}" data-hint="${face.title}" ` +
    `data-hint-sub="${escapeHtml(face.text + reach)}">${face.icon(12)}${escapeHtml(face.word)}</span>` +
    cautionChip(door)
  );
}

// The opened row says it in full.
function doorHtml(state, surface) {
  if (surface.role !== "service" && surface.role !== "database") return "";
  const door = doorOf(state, surface);
  let body;
  if (door) {
    const face = doorFace(door);
    const reach = (surface.role === "service" && REACH[door.reach]) || "";
    body = face
      ? `<p class="sh-door-line${face.exposed ? " is-exposed" : ""}">${face.icon(14)}<b>${face.title}</b></p>` +
        `<p class="sh-note">${escapeHtml(face.text)} ${reach}</p>`
      : `<p class="sh-note">Could not read it: ${messageHtml(door.detail)} ${reach}</p>`;
  } else if (state.doorsProblem) {
    body = `<p class="sh-note">Could not read it: ${messageHtml(state.doorsProblem)}</p>`;
  } else {
    return "";
  }
  const ways = waysHtml(state, surface);
  const cautions = (door?.cautions || [])
    .map((caution) => `<li>${escapeHtml(caution)}</li>`)
    .join("");
  return (
    `<div class="sh-door-card"><h4>Who gets in</h4>${body}` +
    `${ways ? `<h5>Through the load balancer</h5>${ways}` : ""}` +
    `${cautions ? `<h5>Worth a look</h5><ul class="sh-cautions">${cautions}</ul>` : ""}</div>`
  );
}

// ----- how the protection policies are set up (state.policies) -------------------------

// A policy's rules as the backend read them; null while unread.
function policyOf(state, surface) {
  const key = surfaceKey(surface);
  return state.policies?.find((policy) => surfaceKey(policy.surface) === key) || null;
}

const PREVIEW_RULES = 4; // rules named per policy among what the preview rules matched

// A rule that turns requests away, or would if it were enforced.
const stops = (rule) => rule.action === "deny" || rule.action === "limit";

// On the row: the rules that only log, or how much else is worth a look.
function policyChip(state, surface) {
  if (surface.role !== "protection") return "";
  const policy = policyOf(state, surface);
  if (!policy || policy.problem || !policy.cautions.length) return "";
  const asleep = policy.rules.filter((rule) => stops(rule) && rule.preview).length;
  return (
    `<span class="sh-direct is-watch" data-hint="${asleep ? "Rules that only log" : "Worth a look"}" ` +
    `data-hint-sub="${escapeHtml(policy.cautions.join(" "))}">` +
    `${asleep ? `${count(asleep)} in preview` : `${policy.cautions.length} to review`}</span>`
  );
}

function ruleHtml(rule) {
  const preview = rule.preview
    ? '<span class="sh-rule-preview" data-hint="In preview" data-hint-sub="It is evaluated and logged, never enforced: ' +
      'a request it matches goes on to the next rule.">preview</span>'
    : "";
  return (
    `<li class="sh-rule is-${escapeHtml(rule.action)}${rule.preview ? " is-preview" : ""}">` +
    `<span class="sh-rule-name">${escapeHtml(rule.name)}</span>` +
    `<span class="sh-rule-act">${escapeHtml(rule.action)}</span>` +
    `<span class="sh-rule-what"><span class="sh-rule-match" data-tip="${escapeHtml(rule.match)}">${escapeHtml(rule.match)}</span>` +
    `${rule.detail ? `<span class="sh-dim" data-tip="${escapeHtml(rule.detail)}">${escapeHtml(rule.detail)}</span>` : ""}</span>` +
    `${preview}</li>`
  );
}

// The opened row of a policy: the rules it tries, in order, and which of
// them only log. The traffic alone cannot tell a policy that blocks nothing
// because nothing bad came from one whose rules are all in preview.
function policyHtml(state, surface) {
  if (surface.role !== "protection") return "";
  const policy = policyOf(state, surface);
  if (!policy) return "";
  if (policy.problem) {
    return `<div class="sh-door-card"><h4>What it enforces</h4><p class="sh-note">Could not read its rules: ${messageHtml(policy.problem)}</p></div>`;
  }
  const enforced = policy.rules.filter((rule) => stops(rule) && !rule.preview).length;
  const asleep = policy.rules.filter((rule) => stops(rule) && rule.preview).length;
  const lead =
    `${enforced ? plural(enforced, "rule denies or limits", "rules deny or limit") : "No rule denies or limits"} requests now` +
    `${asleep ? `; <b>${plural(asleep, "more is", "more are")} in preview</b> and only ${asleep === 1 ? "logs" : "log"} what ${asleep === 1 ? "it" : "they"} would stop` : ""}.`;
  const cautions = policy.cautions.map((caution) => `<li>${escapeHtml(caution)}</li>`).join("");
  // the ones that only log come first: they are what the traffic cannot show
  const trial = policy.rules.filter((rule) => rule.preview);
  const live = policy.rules.filter((rule) => !rule.preview);
  return (
    `<div class="sh-door-card"><h4>What it enforces</h4><p class="sh-note">${lead} ` +
    "Rules are tried from the lowest number up, and the first enforced one that matches decides.</p>" +
    `${trial.length ? `<h5>In preview <span>${trial.length}</span></h5><ul class="sh-rules">${trial.map(ruleHtml).join("")}</ul>` : ""}` +
    `${live.length ? `<h5>Enforced <span>${live.length}</span></h5><ul class="sh-rules is-capped">${live.map(ruleHtml).join("")}</ul>` : ""}` +
    `${cautions ? `<h5>Worth a look</h5><ul class="sh-cautions">${cautions}</ul>` : ""}</div>`
  );
}

// ----- the ways in through the gateways (state.routes) ---------------------------------

const sameScope = (route, surface) => (route.scope || "") === (surface.scope || "");

// Whether the routes of the surface's place were read: only then does "no
// route" mean there is none.
const routesRead = (state, surface) =>
  Boolean(state.routes) && !((surface.scope || "") in (state.routesUnread || {}));

// The routes a surface takes part in: to a service, through a gateway or
// judged by a protection policy.
function routesFor(state, surface) {
  const routes = state.routes || [];
  if (surface.role === "service") {
    const key = surfaceKey(surface);
    return routes.filter((route) => route.service && surfaceKey(route.service) === key);
  }
  if (surface.role === "gateway") {
    return routes.filter((route) => route.gateway === surface.name && sameScope(route, surface));
  }
  if (surface.role === "protection") {
    return routes.filter((route) => route.policy === surface.name && sameScope(route, surface));
  }
  return [];
}

// Whether a protection policy stands on a way to the service: what there is
// to go around. Without the routes, a policy anywhere in the project counts.
function behindPolicy(state, surface) {
  if (!routesRead(state, surface)) return hasProtection(state.overview);
  return routesFor(state, surface).some((route) => route.policy);
}

// A name on a route: a button to its row when the project shows one.
function routeName(state, role, platform, name, scope) {
  const surface = { role, platform, name, scope: scope || "" };
  const key = surfaceKey(surface);
  const shown = state.overview.surfaces.some((traffic) => surfaceKey(traffic.surface) === key);
  return shown
    ? `<button type="button" class="sh-jump" data-act="jump" data-key="${escapeHtml(key)}">${escapeHtml(name)}</button>`
    : `<span class="sh-way-name">${escapeHtml(name)}</span>`;
}

// One route as a line, leaving out the part the reader is already on.
function wayHtml(state, route, from) {
  const hosts = route.hosts.length
    ? `${escapeHtml(route.hosts[0])}${route.hosts.length > 1 ? ` <span class="sh-dim" data-hint="${escapeHtml(route.hosts.slice(1).join(", "))}">+${route.hosts.length - 1}</span>` : ""}`
    : '<span class="sh-dim">any other host</span>';
  const parts = [];
  if (from !== "gateway") {
    parts.push(
      `through ${routeName(state, "gateway", "load_balancer", route.gateway, route.scope)}`
    );
  }
  if (from !== "service") {
    parts.push(
      route.service
        ? `to ${routeName(state, "service", route.service.platform, route.service.name, route.service.scope)}`
        : `to <span class="sh-way-name">${escapeHtml(route.name)}</span>`
    );
  }
  if (from !== "protection") {
    parts.push(
      route.policy
        ? `judged by ${routeName(state, "protection", "cloud_armor", route.policy, route.scope)}`
        : '<span class="sh-way-bare">no protection policy</span>'
    );
  }
  parts.push(route.sign_in ? `sign-in at ${escapeHtml(route.sign_in)}` : "no sign-in");
  return (
    `<li class="sh-way"><span class="sh-way-host">${hosts}</span>` +
    `<span class="sh-way-chain">${parts.join(" · ")}</span></li>`
  );
}

function waysHtml(state, surface) {
  const routes = routesFor(state, surface);
  return routes.length
    ? `<ul class="sh-ways">${routes.map((route) => wayHtml(state, route, surface.role)).join("")}</ul>`
    : "";
}

// The opened row of a gateway or a policy: where it leads, what it covers.
function routesHtml(state, surface) {
  if (surface.role !== "gateway" && surface.role !== "protection") return "";
  if (!state.routes) return "";
  const title = surface.role === "gateway" ? "Where it leads" : "What it covers";
  let body = waysHtml(state, surface);
  if (!body) {
    const why = state.routesUnread?.[surface.scope || ""];
    if (why) {
      body = `<p class="sh-note">Could not read the load balancers: ${messageHtml(why)}</p>`;
    } else if (surface.role === "gateway") {
      body =
        '<p class="sh-note">No backend of a load balancer by this name was found: the platform runs this one ' +
        "itself (a domain mapped straight to a service, for instance), so no policy or sign-in can be put on it.</p>";
    } else {
      body =
        '<p class="sh-note">No way in through a load balancer is judged by it now. The requests it reports ' +
        "came by a route that was changed since, or it is attached somewhere this reading does not follow.</p>";
    }
  }
  return `<div class="sh-door-card"><h4>${title}</h4>${body}</div>`;
}

// What the routes add to a row's line: how much a policy covers, and the
// ways in that no policy judges.
function routeChip(state, surface) {
  if (!routesRead(state, surface)) return "";
  const routes = routesFor(state, surface);
  if (surface.role === "protection") {
    return `<span class="sh-scope">${routes.length ? `${routes.length} way${routes.length === 1 ? "" : "s"} in` : "covers nothing now"}</span>`;
  }
  const bare = routes.filter((route) => !route.policy);
  if (!bare.length) return "";
  const names = bare.map((route) => route.name).join(", ");
  const all = bare.length === routes.length;
  return (
    `<span class="sh-direct${hasProtection(state.overview) ? " is-watch" : ""}" ` +
    `data-hint="${all ? "No protection policy on the way in" : `${bare.length} of its ${routes.length} ways in have no protection policy`}" ` +
    `data-hint-sub="Requests through ${escapeHtml(names)} are judged by no Cloud Armor policy.">` +
    `${all ? "no policy" : `${bare.length} without policy`}</span>`
  );
}

// What reached a surface by its own address, past the gateways (state.direct).
function directOf(state, surface) {
  const key = surfaceKey(surface);
  return state.direct?.services.find((service) => surfaceKey(service.surface) === key) || null;
}

// Going around only matters where there is a policy to go around.
const hasProtection = (overview) =>
  overview.surfaces.some((traffic) => traffic.surface.role === "protection");

// A guarded service answering at its own address is doing its job, so its
// chip stays calm; one that asks nobody anything is the way around a policy.
function directChip(state, surface) {
  const direct = directOf(state, surface);
  if (!direct?.outside) return "";
  const door = doorOf(state, surface);
  const watch = direct.answered > 0 && !guarded(door) && behindPolicy(state, surface);
  let answered = `${count(direct.answered)} of them were answered.`;
  if (!direct.answered) {
    answered = "All of them were refused: the service turns strangers away by itself.";
  } else if (door?.access === "identity") {
    answered = `${count(direct.answered)} of them were answered: it asks for an identity first, so those were callers it allows.`;
  } else if (door?.access === "sign_in") {
    answered = `${count(direct.answered)} of them were answered: it sits behind a sign-in, so those were people signed in or sent to the sign-in page.`;
  }
  return (
    `<span class="sh-direct${watch ? " is-watch" : ""}" data-hint="${count(direct.outside)} requests came by its own address" ` +
    `data-hint-sub="They never met a load balancer or a protection policy. ${answered} Open the row to see who sent them.">` +
    `${count(direct.outside)}${state.direct.capped ? "+" : ""} direct</span>`
  );
}

// What the answers at a service's own address mean, given its door.
function directVerdict(state, surface, direct, door) {
  if (!direct.outside) return "Only the platform's own callers used it.";
  if (!direct.answered) {
    return `All ${count(direct.outside)} from outside were refused: the service turns strangers away by itself.`;
  }
  const lead = `<b>${count(direct.answered)} of the ${count(direct.outside)} from outside were answered</b>`;
  if (door?.access === "identity") {
    return `${lead}: the service asks for an identity first (${escapeHtml(door.detail)}), so those came from callers it allows.`;
  }
  if (door?.access === "sign_in") {
    return (
      `${lead}: the service sits behind a sign-in (${escapeHtml(door.detail)}), so those were people signed in ` +
      "or strangers sent to the sign-in page."
    );
  }
  if (guarded(door)) {
    return `${lead}, though today it takes requests only through the load balancer, which asks for a sign-in: they came from inside the project or before that was set.`;
  }
  const close =
    behindPolicy(state, surface) && !fenced(door)
      ? " Letting the service take requests only from the load balancer closes this way in."
      : "";
  if (door?.access === "open" && door.gateway === "sign_in") {
    return (
      `${lead}: people sign in at the load balancer (${escapeHtml(door.gateway_detail)}), but these requests did not go ` +
      `through it, so whether those callers belong was the application's own call.${close}`
    );
  }
  if (door?.access === "open") {
    return `${lead}, and nobody is asked who they are before the application runs: whether those callers belong is the application's own call.${close}`;
  }
  return `${lead}; the logs do not say whether they carried credentials.${close}`;
}

// ----- what lets more in than the user accepted (state.exposure) -----------------------

const ASKS = { identity: "an identity", sign_in: "a sign-in" };
const TAKES = {
  anywhere: "from anywhere",
  gateway: "only through a load balancer",
  internal: "only from inside the project",
};
const CONNECTS = {
  anywhere: "open to any address on the internet",
  listed: "open to the networks on its list",
  gateway: "reached through the connectors only",
  internal: "on the private network only",
};

function entranceWords(entrance) {
  if (entrance.kind === "reader") return readerName(entrance.name);
  return entrance.surface
    ? surfaceWords(entrance.surface)
    : `${entrance.gateway} › ${entrance.name}`;
}

// One fact that changed, in words. Plain text: whoever puts it in the page escapes it.
function driftWords(change, drift) {
  const { fact, shift, before, after, items } = drift;
  const database = change.entrance.surface?.role === "database";
  const listed = items.join(", ");
  if (fact === "access" && change.entrance.surface?.role === "storage") {
    return shift === "opened" ? "now readable by anyone" : "no longer readable by anyone";
  }
  if (fact === "access") {
    if (shift === "opened") return `now lets anyone in (it asked for ${ASKS[before] || before})`;
    if (shift === "closed") return `now asks for ${ASKS[after] || after} (it let anyone in)`;
    return `now asks for ${ASKS[after] || after} instead of ${ASKS[before] || before}`;
  }
  if (fact === "reach") {
    const words = database ? CONNECTS : TAKES;
    const now = words[after] || after;
    const was = words[before] || before;
    return database ? `now ${now} (it was ${was})` : `now takes requests ${now} (it was ${was})`;
  }
  if (fact === "gateway") {
    return shift === "opened"
      ? "its load balancer no longer asks for a sign-in"
      : "its load balancer now asks for a sign-in";
  }
  if (fact === "networks") {
    return `${plural(items.length, "network", "networks")} ${shift === "opened" ? "added" : "removed"}: ${listed}`;
  }
  if (fact === "enforced") {
    const rules = `${items.length === 1 ? "rule" : "rules"} ${listed}`;
    return shift === "opened"
      ? `${rules} no longer ${items.length === 1 ? "denies or limits" : "deny or limit"} anything: put in preview, removed or turned into an allow`
      : `${rules} now ${items.length === 1 ? "denies or limits" : "deny or limit"} requests`;
  }
  if (fact === "cautions") {
    return shift === "opened" ? items.join(" ") : `no longer so: ${items.join(" ")}`;
  }
  if (fact === "keys") {
    return `now signs in with ${plural(items.length, "key", "keys")} it did not use before: ${listed}`;
  }
  if (fact === "kind") return `now reads as ${READER_KINDS[after]?.word || after}`;
  if (fact === "policy") {
    if (shift === "opened") return `no policy judges it anymore (it was ${before})`;
    if (shift === "closed") return `${after} now judges it`;
    return `${after} now judges it instead of ${before}`;
  }
  if (fact === "sign_in") {
    if (shift === "opened") return `no longer asks for a sign-in (it was ${before})`;
    if (shift === "closed") return `now asks for a sign-in (${after})`;
    return `now asks for ${after} instead of ${before}`;
  }
  if (fact === "service") {
    return `now leads to ${after || "something the shield draws no row for"} (it led to ${before || "none"})`;
  }
  return `${fact}: ${after || listed}`;
}

// A change in sentences, the openings first.
function changeWords(change) {
  const { entrance, facts } = change;
  const storage = entrance.surface?.role === "storage";
  if (change.gone) return [storage ? "this bucket is gone" : "this way in is gone"];
  if (change.appeared && entrance.kind === "reader") {
    if (facts.kind === "anonymous") return ["files were read by someone who did not sign in"];
    const keys = facts.keys?.length ? `, with ${plural(facts.keys.length, "key", "keys")}` : "";
    return [`a new reader of the files (${READER_KINDS[facts.kind]?.word || facts.kind}${keys})`];
  }
  if (change.appeared && entrance.kind === "door") {
    const open = facts.access === "open";
    if (storage) return [open ? "a new bucket, readable by anyone" : "a new bucket"];
    return [open ? "a new way in, open to anyone" : "a new way in"];
  }
  if (change.appeared) {
    const { policy, sign_in: signIn, service } = change.facts;
    let guard = "no policy judges it and it asks for no sign-in";
    if (policy && signIn) guard = `${policy} judges it and it asks for a sign-in`;
    else if (policy) guard = `${policy} judges it`;
    else if (signIn) guard = "it asks for a sign-in, and no policy judges it";
    return [`a new way in${service ? ` to ${service}` : ""}: ${guard}`];
  }
  const order = { opened: 0, changed: 1, closed: 2 };
  return [...change.drifts]
    .sort((a, b) => order[a.shift] - order[b.shift])
    .map((drift) => driftWords(change, drift));
}

// The key of the row a change belongs to, "" when this window shows none:
// a door's own surface, a route's load balancer, a reader's line.
function changeRow(state, change) {
  const { entrance } = change;
  if (entrance.kind === "reader") {
    return readersOf(state).some((reader) => reader.name === entrance.name) ? change.key : "";
  }
  if (entrance.surface?.role === "storage") {
    const key = surfaceKey(entrance.surface);
    return storesOf(state).some((item) => surfaceKey(item.door.surface) === key) ? key : "";
  }
  const surfaces = (state.overview?.surfaces || []).map((traffic) => traffic.surface);
  const found = entrance.surface
    ? surfaces.find((surface) => surfaceKey(surface) === surfaceKey(entrance.surface))
    : surfaces.find(
        (surface) =>
          surface.role === "gateway" &&
          surface.name === entrance.gateway &&
          (surface.scope || "") === entrance.scope
      );
  return found ? surfaceKey(found) : "";
}

// The changes waiting on a surface's row, the most urgent first.
function shiftsOf(state, surface) {
  const key = surfaceKey(surface);
  return (state.exposure || []).filter((change) => changeRow(state, change) === key);
}
const openings = (state) => (state.exposure || []).filter((change) => change.level !== "info");
// What an opening is, in the word "Standing out" shows for it.
function shiftWord(change) {
  if (change.entrance.kind !== "reader") return "opened";
  return change.appeared ? "new reader" : "new key";
}
const shiftLevel = (state, surface) =>
  shiftsOf(state, surface).find((change) => change.level !== "info")?.level || "";

// On the row and on the map's node: something here lets more in than accepted.
function shiftChip(state, surface) {
  const mine = shiftsOf(state, surface).filter((change) => change.level !== "info");
  if (!mine.length) return "";
  const told = mine.map((change) =>
    change.entrance.surface
      ? changeWords(change).join("; ")
      : `${change.entrance.name}: ${changeWords(change).join("; ")}`
  );
  return (
    `<span class="sh-shift-chip is-${mine[0].level}" data-hint="It lets more in than you accepted" ` +
    `data-hint-sub="${escapeHtml(told.join(" · "))}">${LEVEL_MARK[mine[0].level]} opened</span>`
  );
}

const ACCEPT_HINT =
  'data-hint="Take it as the new normal" data-hint-sub="It stops standing out, and a later change is compared with what it lets in now."';

function shiftLine(state, change, { named = true } = {}) {
  const row = changeRow(state, change);
  const words = entranceWords(change.entrance);
  const name = row
    ? `<button type="button" class="sh-jump" data-act="jump" data-key="${escapeHtml(row)}">${escapeHtml(words)}</button>`
    : `<span class="sh-shift-name">${escapeHtml(words)}</span>`;
  const scope = change.entrance.scope
    ? ` <span class="sh-scope">${escapeHtml(change.entrance.scope)}</span>`
    : "";
  return (
    `<li class="sh-shift is-${change.level}${named ? "" : " is-bare"}">` +
    `<span class="sh-level" aria-label="${change.level}">${LEVEL_MARK[change.level]}</span>` +
    `${named ? `<span class="sh-shift-who">${name}${scope}</span>` : ""}` +
    `<span class="sh-shift-what">${changeWords(change)
      .map((sentence) => `<span>${escapeHtml(sentence)}</span>`)
      .join("")}</span>` +
    `<time data-hint="When OpsDeck noticed it" data-hint-sub="The changes to access and defenses below may say who did it.">noticed ${escapeHtml(stamp(new Date(change.noticed_at)))}</time>` +
    `<button type="button" class="sh-accept" data-act="accept" data-change="${escapeHtml(change.key)}" ${ACCEPT_HINT}${state.accepting ? " disabled" : ""}>Accept</button>` +
    "</li>"
  );
}

// The changes that let nothing more in than before.
const settling = (state) => (state.exposure || []).filter((change) => change.level === "info");

// At the top of a project: what moved without letting more in, whichever
// window found it. What lets more in waits at the top of the view, where it
// is decided (shield-incidents.js), and on its own row.
function exposureHtml(state) {
  const changes = settling(state);
  if (!changes.length) return "";
  return (
    '<section class="sh-expo">' +
    `<h3 class="sh-expo-title">Changed since you accepted it<span>${changes.length}</span>` +
    `${changes.length > 1 ? `<button type="button" class="sh-accept" data-act="accept-all" ${ACCEPT_HINT}${state.accepting ? " disabled" : ""}>Accept all</button>` : ""}</h3>` +
    '<p class="sh-note">Nothing here lets more in than before: these only tell you what moved, and settle by themselves in a week.</p>' +
    // with openings waiting, the top of the view says why an accept failed
    `${state.acceptProblem && !openings(state).length ? `<p class="sh-problem">${messageHtml(state.acceptProblem)}</p>` : ""}` +
    `<ul class="sh-shift-list">${changes.map((change) => shiftLine(state, change)).join("")}</ul>` +
    "</section>"
  );
}

// In an opened row: what changed on this surface.
function shiftHtml(state, surface) {
  const mine = shiftsOf(state, surface);
  if (!mine.length) return "";
  const worst = mine[0].level;
  return (
    `<div class="sh-expo is-inline${worst === "info" ? "" : ` is-${worst}`}">` +
    `<h4>${worst === "info" ? "Changed since you accepted it" : "Lets more in than you accepted"}</h4>` +
    `<ul class="sh-shift-list">${mine
      .map((change) => shiftLine(state, change, { named: !change.entrance.surface }))
      .join("")}</ul></div>`
  );
}

function rowHtml(traffic, index, state, signals) {
  const { surface } = traffic;
  const key = surfaceKey(surface);
  const open = state.open.has(key);
  const level =
    signals.find((signal) => surfaceKey(signal.surface) === key)?.level ||
    shiftLevel(state, surface);
  const spark =
    surface.role === "database"
      ? sparkHtml(traffic, ["connections"], {
          marks: "refused" in traffic.series ? "refused" : null,
        })
      : sparkHtml(traffic, REQUEST_STACK);
  return (
    `<div class="sh-row${open ? " is-open" : ""}${level ? ` is-${level}` : ""}" data-surface="${index}" data-key="${escapeHtml(key)}">` +
    `<div class="sh-row-main" role="button" tabindex="0" aria-expanded="${open}">` +
    `<span class="sh-name"><span class="sh-surface" data-tip="${escapeHtml(surface.name)}">${escapeHtml(surface.name)}</span>` +
    `<span class="sh-platform"><span class="sh-where">${escapeHtml(platformLabel(surface.platform))}` +
    `${surface.scope ? ` <span class="sh-scope" data-hint="It lives in another project" data-hint-sub="This project's metrics scope also reports ${escapeHtml(surface.scope)}.">${escapeHtml(surface.scope)}</span>` : ""}</span>` +
    `${surface.role === "service" || surface.role === "database" ? doorChip(state, surface) : ""}${routeChip(state, surface)}${policyChip(state, surface)}${directChip(state, surface)}${shiftChip(state, surface)}</span></span>` +
    spark +
    `<span class="sh-stats">${statsHtml(traffic)}</span>` +
    flagHtml(traffic, signals) +
    "</div>" +
    (open ? detailHtml(traffic, state) : "") +
    "</div>"
  );
}

function axisHtml(overview) {
  const start = new Date(overview.start);
  const end = new Date(overview.end);
  const middle = new Date((start.getTime() + end.getTime()) / 2);
  const label = overview.window === "7d" ? day : clock;
  return `<div class="sh-axis"><span>${label(start)}</span><span>${label(middle)}</span><span>${label(end)}</span></div>`;
}

function chartHtml(title, traffic, measures, overview, options = {}) {
  const series = measures.map((measure) => traffic.series[measure] || []);
  const length = Math.max(0, ...series.map((values) => values.length));
  let peak = 0;
  for (let i = 0; i < length; i++) {
    peak = Math.max(
      peak,
      series.reduce((sum, values) => sum + (values[i] || 0), 0)
    );
  }
  const minutes = Math.round(overview.bucket_seconds / 60);
  const per = minutes >= 60 ? `${minutes / 60} h` : `${minutes} min`;
  return (
    `<figure class="sh-chart"><figcaption>${escapeHtml(title)}` +
    `<span>${peak ? `highest ${count(peak)} per ${per}` : "none"}</span></figcaption>` +
    sparkHtml(traffic, measures, { ...options, tall: true }) +
    axisHtml(overview) +
    "</figure>"
  );
}

// "this window" against "usually", one line per measure the surface has
function measuresHtml(traffic) {
  const order = ["ok", "client_error", "server_error", "blocked", "connections", "refused"];
  const rows = order
    .filter((measure) => measure in traffic.totals)
    .map((measure) => {
      const total = traffic.totals[measure];
      const usual = traffic.usual[measure];
      const share =
        measure in { ok: 1, client_error: 1, server_error: 1, blocked: 1 }
          ? percent(total, traffic.requests)
          : "";
      const versus =
        usual === null || usual === undefined
          ? '<span class="sh-dim">no history yet</span>'
          : `${count(usual)}${total >= 1 && usual >= 1 ? ` <span class="sh-dim">(now ${times(total, usual)})</span>` : ""}`;
      return (
        `<tr><th scope="row"><i class="sh-dot sh-${measure}"></i>${escapeHtml(measureLabel(measure, traffic.surface))}</th>` +
        `<td>${count(total)}</td><td class="sh-dim">${share}</td><td>${versus}</td></tr>`
      );
    })
    .join("");
  return (
    '<table class="sh-measures"><thead><tr><th scope="col"></th><th scope="col">this window</th>' +
    `<th scope="col"></th><th scope="col">usually</th></tr></thead><tbody>${rows}</tbody></table>`
  );
}

// Who reached a service at its own address, and how it answered them.
function directHtml(state, surface) {
  const direct = directOf(state, surface);
  if (!direct) return "";
  const atLeast = state.direct.callers_capped ? "+" : "";
  const callers = direct.callers
    .map(([name, times]) => `${escapeHtml(name)} ×${count(times)}${atLeast}`)
    .join(" · ");
  const verdict = directVerdict(state, surface, direct, doorOf(state, surface));
  const top = direct.senders[0]?.count || 1;
  const senders = direct.senders
    .map((sender) => {
      const paths =
        sender.distinct_paths > 1
          ? `${sender.distinct_paths} different paths, most often ${escapeHtml(sender.paths[0][0])}`
          : escapeHtml(sender.paths[0]?.[0] || "");
      return (
        '<li class="sh-off">' +
        `<span class="sh-off-count">${count(sender.count)}</span>` +
        `<span class="sh-bar"><i style="width:${((sender.count / top) * 100).toFixed(1)}%"></i></span>` +
        '<span class="sh-off-body">' +
        `<span class="sh-off-head"><button type="button" class="sh-ip sh-follow" data-act="follow" data-address="${escapeHtml(sender.ip)}" ` +
        `data-hint="Follow this address" data-hint-sub="Every request it sent to your projects.">${escapeHtml(sender.ip)}</button>${tagChips(sender.tags)}</span>` +
        `<span class="sh-off-sub">${pairs(sender.statuses.slice(0, 4))} · ${paths}</span>` +
        `<span class="sh-off-sub sh-dim">${escapeHtml(stamp(new Date(sender.first)))}–${escapeHtml(clock(new Date(sender.last)))}` +
        `${sender.user_agent ? ` · ${escapeHtml(sender.user_agent)}` : ""}</span>` +
        "</span></li>"
      );
    })
    .join("");
  const more = direct.distinct_senders - direct.senders.length;
  const reach = state.direct.capped
    ? ` Only the project's newest ${count(state.direct.outside)} such requests from outside were read, back to ${escapeHtml(stamp(new Date(state.direct.since)))}.`
    : "";
  return (
    '<div class="sh-around">' +
    `<h4>Reached at its own address <span>${count(direct.outside)} from outside in ${escapeHtml(currentWindow().words)}</span></h4>` +
    '<p class="sh-note">Sent to the address the platform gives the service, not to a domain behind a load balancer: ' +
    `no gateway or protection policy saw them. ${verdict}${reach}</p>` +
    `${callers ? `<p class="sh-callers"><span class="sh-dim">Platform callers, by what they say they are:</span> ${callers}</p>` : ""}` +
    `${senders ? `<ul class="sh-off-list">${senders}</ul>` : ""}` +
    `${more > 0 ? `<p class="sh-dim sh-more-note">and ${count(more)} more address${more === 1 ? "" : "es"}</p>` : ""}` +
    "</div>"
  );
}

// ----- what is behind a measure: what to read next when one stands out ---------------

function sourceOf(state) {
  return sources.find((source) => source.id === state.overview.source_id);
}

const bucketTime = (overview, index) =>
  new Date(new Date(overview.start).getTime() + index * overview.bucket_seconds * 1000);

// "since 19:03, still going" or "19:03–19:40"; "" when the backend could not tell
function sinceText(signal, overview) {
  if (signal.since === null || signal.since === undefined) return "";
  const from = bucketTime(overview, signal.since);
  if (signal.ongoing) {
    return signal.since === 0 ? "all through the window" : `since ${stamp(from)}, still going`;
  }
  const to = bucketTime(overview, signal.until + 1);
  const ended = sameDay(from, to) ? clock(to) : stamp(to);
  return signal.since === 0 ? `until ${ended}` : `${stamp(from)}–${ended}`;
}

// A link the backend built into the provider's console; anything but https is left out.
const safeUrl = (url) => (/^https:\/\//.test(url || "") ? url : "");

const signalsOf = (state, surface) =>
  state.overview.signals.filter((signal) => surfaceKey(signal.surface) === surfaceKey(surface));
const signalFor = (state, surface, measure) =>
  signalsOf(state, surface).find((signal) => SIGNAL_MEASURE[signal.kind] === measure);
const behindCount = (traffic, measure) =>
  measure ? traffic.totals[measure] || 0 : traffic.requests;
const plural = (number, one, many) => `${count(number)} ${number === 1 ? one : many}`;
const followButton = (address) =>
  `<button type="button" class="sh-ip sh-follow" data-act="follow" data-address="${escapeHtml(address)}" ` +
  `data-hint="Follow this address" data-hint-sub="Every request it sent to your projects.">${escapeHtml(address)}</button>`;

// The measure to read first when a row is opened: the one its most urgent
// signal is about. undefined = nothing stands out, so nothing is read unasked.
function flaggedMeasure(state, surface) {
  if (surface.role === "database" || surface.scope) return undefined;
  const signal = signalsOf(state, surface).find((item) => item.kind in SIGNAL_MEASURE);
  return signal ? SIGNAL_MEASURE[signal.kind] : undefined;
}

// "all" or the count, for a part of some requests.
const allOr = (part, whole) => (part >= whole ? "all" : count(part));

// What became of the requests the scanners sent, which is what matters about
// a scan. The top senders say whether a sign-in stopped them all.
function scannedSay(found) {
  if (found.scanned_passed) {
    return (
      `<b>${count(found.scanned_passed)} of the scanning requests were answered by the service itself</b>: ` +
      "follow the address to see what came back."
    );
  }
  const scanners = found.senders.filter((sender) => sender.scanner);
  const stopped =
    scanners.length === found.scanners &&
    scanners.every((sender) => sender.turned_away === sender.count);
  return stopped
    ? "<b>None of it reached the service:</b> the sign-in in front answered every one of those requests."
    : "<b>None of it was answered by the service:</b> those requests were refused, blocked or sent to the sign-in.";
}

// The scanners by address, the top ones as buttons to follow.
function scannersWho(found) {
  const named = found.senders
    .filter((sender) => sender.scanner)
    .slice(0, 2)
    .map((sender) => followButton(sender.ip));
  const unnamed = found.scanners - named.length;
  if (!named.length) return plural(found.scanners, "address", "addresses");
  return `${named.join(" and ")}${unnamed > 0 ? ` and ${plural(unnamed, "more address", "more addresses")}` : ""}`;
}

// The one sentence a defender needs first: who is behind it, and so what to do.
function behindVerdict(report) {
  const found = report.breakdown;
  const measure = report.measure || "";
  if (!found.total) {
    return (
      "<b>The logs hold none of them.</b> The numbers above come from metrics: request logging " +
      "may be off, sampled or excluded for this surface."
    );
  }
  const them = found.capped ? `the newest ${count(found.total)}` : "them";
  const share = (part) => (part >= found.total ? "All" : percent(part, found.total));
  const top = found.asked[0];
  let where = "";
  if (found.distinct_asked === 1) where = ", all to one path";
  else if (top.count >= found.total * 0.8) where = ", mostly to one path";
  const senders = plural(found.distinct_senders, "address", "addresses");
  if (found.pattern === "callers") {
    const names = found.callers.map(([name]) => escapeHtml(name)).join(", ");
    const calls =
      `${share(found.total - found.outside)} of ${them} are calls from ` +
      '<span class="sh-said" data-hint="Told by the user agent" data-hint-sub="A stranger could send the same one. ' +
      `A service that only lets identities in rules that out.">${names}</span>${where}.`;
    if (measure === "server_error") {
      return (
        `<b>A job of your own is failing: this is not an attack.</b> ${calls} The platform calls again ` +
        "when a call fails, so they keep coming until the job works or its retries run out. " +
        "Next: the service's logs for that path."
      );
    }
    if (measure === "client_error") {
      return (
        `<b>A job of your own is being refused: this is not an attack.</b> ${calls} ` +
        "Next: check where the job points and the identity it calls with."
      );
    }
    if (measure === "blocked") {
      return `<b>The policy is blocking the project's own machinery.</b> ${calls} Next: the rule that matched them.`;
    }
    return `<b>Mostly the project's own machinery.</b> ${calls} A job runs more often, or keeps being retried.`;
  }
  if (found.pattern === "one_sender") {
    const sender = found.senders[0];
    const why = {
      server_error:
        " Either it found a request that breaks the service, or it is the only client of something that broke.",
      client_error: " A scanner, or a client stuck asking again.",
      blocked: " The policy is turning it away.",
    };
    if (sender.scanner) {
      return (
        `<b>One address is behind it, and it is scanning.</b> ${followButton(sender.ip)} sent ` +
        `${share(sender.count).toLowerCase()} of ${them}, most of it asking for what scanners look for. ${scannedSay(found)}`
      );
    }
    return (
      `<b>One address is behind it.</b> ${followButton(sender.ip)} sent ${share(sender.count).toLowerCase()} of ${them}${where}.` +
      `${why[measure] || ""} Follow it to see everything it did and what was answered.`
    );
  }
  const tags = found.tags.map(([tag]) => escapeHtml(tag)).join(", ");
  if (found.pattern === "scan") {
    return (
      `<b>A scan.</b> Many of ${them} ask for what scanners look for (${tags}), from ${senders}. ` +
      (found.scanners
        ? scannedSay(found)
        : "What matters is whether anything was answered: follow the top addresses to see.")
    );
  }
  if (found.pattern === "scanners") {
    // each sender was judged by itself, so the people using the service do not hide the scan
    const others = found.distinct_senders - found.scanners;
    return (
      `<b>Part of it is a scan.</b> ${scannersWho(found)} sent ${share(found.scanned).toLowerCase()} of ${them}, ` +
      `asking for what scanners look for (${tags}). ${scannedSay(found)} ` +
      `The rest comes from ${plural(others, "other address", "other addresses")} and looks like ordinary use.`
    );
  }
  // too small a part to be the story, but worth a line: nobody else would name it
  const aside = found.scanners
    ? ` Among them, ${scannersWho(found)} ${found.scanners === 1 ? "is" : "are"} scanning ` +
      `(${share(found.scanned).toLowerCase()} of ${them}). ${scannedSay(found)}`
    : "";
  if (measure === "server_error") {
    return (
      `<b>It fails for everyone: an outage, not an attack.</b> ${senders} and none stands out${where}. ` +
      `Next: what changed just before it started, then the service's logs.${aside}`
    );
  }
  if (measure === "client_error") {
    return (
      `<b>No single sender is behind it.</b> ${senders} and none stands out${where}. The top path says more: ` +
      `a sign-in under guessing, a link that broke, or a client asking for something that is gone.${aside}`
    );
  }
  if (measure === "blocked") {
    return (
      `<b>Many senders, all turned away.</b> ${senders} and none stands out${where}: a campaign, ` +
      `or a rule that catches real visitors. The top paths tell which.${aside}`
    );
  }
  return (
    `<b>More of everything, from many senders.</b> ${senders} and none sends most of it${where}: a campaign, ` +
    `a crawl or real demand. The top paths tell which.${aside}`
  );
}

// How many of some requests a sign-in in front answered instead of the service.
function turnedAway(item) {
  if (!item.turned_away) return "";
  return (
    ' · <span class="sh-said" data-hint="Answered by the sign-in, not by the service" ' +
    'data-hint-sub="Sent to the sign-in page, or refused by it: the service never saw these requests.">' +
    `${allOr(item.turned_away, item.count)} stopped at the sign-in</span>`
  );
}

// What the rules in preview would have denied: they only log, so these went
// through. Told policy by policy, the policy left unnamed on its own row.
function previewedHtml(state, found, surface) {
  if (!found.previewed?.length) return "";
  const total = found.previewed.reduce((sum, item) => sum + item.count, 0);
  const byPolicy = new Map();
  for (const item of found.previewed) {
    byPolicy.set(item.policy, [...(byPolicy.get(item.policy) || []), item]);
  }
  const told = [...byPolicy].map(([policy, items]) => {
    const rules = items
      .slice(0, PREVIEW_RULES)
      .map(
        (item) => `<span class="sh-way-name">${escapeHtml(item.rule)}</span> ×${count(item.count)}`
      );
    const more = items.length - rules.length;
    if (more > 0) rules.push(`${count(more)} more`);
    const own = surface.role === "protection" && surface.name === policy;
    return (
      `${items.length === 1 ? "rule" : "rules"} ${rules.join(", ")}` +
      `${own ? "" : ` of ${routeName(state, "protection", "cloud_armor", policy, "")}`}`
    );
  });
  return (
    `<p class="sh-note sh-previewed"><b>A rule in preview would have denied ${allOr(total, found.total)} of them</b>: ` +
    `${told.join("; ")}. A rule in preview only logs, so they went on to the next rule.</p>`
  );
}

function askedHtml(found, measure) {
  const top = found.asked[0]?.count || 1;
  const rows = found.asked
    .map(
      (asked) =>
        '<li class="sh-off">' +
        `<span class="sh-off-count">${count(asked.count)}</span>` +
        `<span class="sh-bar${measure ? ` sh-${measure}` : ""}"><i style="width:${((asked.count / top) * 100).toFixed(1)}%"></i></span>` +
        '<span class="sh-off-body">' +
        `<span class="sh-off-head"><span class="sh-path" data-tip="${escapeHtml(asked.path)}"><span class="sh-method">${escapeHtml(asked.method)}</span> ${escapeHtml(asked.path)}</span>${tagChips(asked.tags)}</span>` +
        `<span class="sh-off-sub">${pairs(asked.statuses.slice(0, 4))}${turnedAway(asked)} · ${plural(asked.ips, "address", "addresses")}</span>` +
        "</span></li>"
    )
    .join("");
  const more = found.distinct_asked - found.asked.length;
  return (
    `<div><h5>What was asked for <span>${plural(found.distinct_asked, "path", "paths")}</span></h5>` +
    `<ul class="sh-off-list">${rows}</ul>` +
    `${more > 0 ? `<p class="sh-dim sh-more-note">and ${count(more)} more</p>` : ""}</div>`
  );
}

function sendersHtml(found, source) {
  const atLeast = found.capped ? "+" : "";
  const callers = found.callers
    .map(([name, times]) => `${escapeHtml(name)} ×${count(times)}${atLeast}`)
    .join(" · ");
  const more = found.distinct_senders - found.senders.length;
  const outside = found.outside
    ? `${plural(found.distinct_senders, "address", "addresses")} from outside`
    : "nobody from outside";
  return (
    `<div><h5>Who sent them <span>${outside}</span></h5>` +
    `${callers ? `<p class="sh-callers"><span class="sh-dim">Platform callers, by what they say they are:</span> ${callers}</p>` : ""}` +
    `${found.senders.length ? `<ul class="sh-off-list">${offendersHtml({ offenders: found.senders, start: found.start, end: found.end }, source)}</ul>` : ""}` +
    `${more > 0 ? `<p class="sh-dim sh-more-note">and ${count(more)} more</p>` : ""}</div>`
  );
}

// How long before `started` a deploy finished, when that makes it the first
// suspect; null otherwise.
function nearBefore(deploy, started, overview) {
  if (!started) return null;
  const before = started.getTime() - new Date(deploy.at).getTime();
  return before <= NEAR_MS && before > -overview.bucket_seconds * 1000 ? before : null;
}

// The deploy to suspect when a signal began, among the ones read
// (state.deploys): the closest before it, else the closest within the bucket it
// began in, since a bucket does not say when. One without traffic changed
// nothing for anyone. null when none is near or the stretch began before the window.
function nearDeploy(state, surface, signal) {
  if (!signal.since) return null;
  const started = bucketTime(state.overview, signal.since);
  const items = state.deploys?.get(surfaceKey(surface))?.items || [];
  return (
    items
      .filter((deploy) => deploy.live)
      .map((deploy) => ({ deploy, before: nearBefore(deploy, started, state.overview) }))
      .filter((item) => item.before !== null)
      .sort(
        (a, b) =>
          Number(a.before < 0) - Number(b.before < 0) || Math.abs(a.before) - Math.abs(b.before)
      )[0] || null
  );
}

function deployLine(deploy, started, overview) {
  const at = new Date(deploy.at);
  const before = nearBefore(deploy, started, overview);
  const near = before !== null;
  const minutes = Math.round((before || 0) / 60_000);
  let what = `Deployed ${escapeHtml(deploy.revision || "a new revision")}`;
  if (deploy.kind === "traffic") {
    const shares = deploy.traffic
      .map((share) => `${share.percent} % to ${escapeHtml(share.target || "the latest")}`)
      .join(", ");
    what = `Traffic moved${shares ? `: ${shares}` : ""}`;
  } else if (!deploy.live) {
    what += ' <span class="sh-dim">(no traffic yet)</span>';
  }
  return (
    `<li class="sh-change${near ? " is-near" : ""}"><span class="sh-level">◆</span><time>${escapeHtml(stamp(at))}</time>` +
    `<span class="sh-change-what">${what}${deploy.failed ? ' <em class="sh-failed">failed</em>' : ""}` +
    `${near ? ` <b class="sh-near">${minutes > 0 ? `${minutes} min before it started` : "as it started"}</b>` : ""}` +
    `${deploy.actor ? `<span class="sh-change-on">by ${escapeHtml(deploy.actor)}</span>` : ""}</span></li>`
  );
}

// What changed in the window: the surface's deploys and the project's changes
// to access and defenses, the first suspects when something starts at once.
function changedHtml(state, traffic, signal, measure) {
  const { surface } = traffic;
  const { overview } = state;
  const started = signal?.since ? bucketTime(overview, signal.since) : null;
  const lines = [];
  const none = [];
  let pending = "";
  if (DEPLOYED.has(surface.platform)) {
    const deploys = state.deploys?.get(surfaceKey(surface));
    if (deploys?.items) {
      if (deploys.items.length) {
        lines.push(...deploys.items.map((deploy) => deployLine(deploy, started, overview)));
      } else {
        none.push(`no deploy of ${escapeHtml(surface.name)}`);
      }
    } else if (deploys?.problem) {
      pending = `<p class="sh-note">Its deploys could not be read: ${escapeHtml(deploys.problem)}</p>`;
    } else {
      pending = '<p class="sh-note sh-pending">looking for deploys…</p>';
    }
  }
  const since = new Date(overview.start);
  const changes = foldChanges(
    (state.changes?.changes || []).filter((change) => new Date(change.at) >= since)
  );
  for (const change of changes.slice(0, CHANGES_NEAR)) {
    lines.push(
      `<li class="sh-change is-${change.level}"><span class="sh-level" aria-label="${change.level}">${LEVEL_MARK[change.level]}</span>` +
        `<time>${escapeHtml(stamp(new Date(change.at)))}</time>` +
        `<span class="sh-change-what">${escapeHtml(change.summary)}${change.times > 1 ? ` <b>×${change.times}</b>` : ""}` +
        `<span class="sh-change-on">${escapeHtml(change.target)}</span></span></li>`
    );
  }
  if (state.changes && !changes.length) none.push("no change to access or defenses");
  const rest = changes.length - CHANGES_NEAR;
  let quiet = "";
  if (none.length && !pending) {
    const words = none.join(", ");
    const release =
      !lines.length && measure === "server_error" && DEPLOYED.has(surface.platform)
        ? " So it is not a release: look at what the service depends on and at what it is being sent."
        : "";
    quiet = `<p class="sh-note">${words.charAt(0).toUpperCase()}${words.slice(1)} in ${escapeHtml(currentWindow().words)}.${release}</p>`;
  }
  return (
    `<div><h5>What changed <span>${escapeHtml(currentWindow().words)}</span></h5>` +
    `${lines.length ? `<ul class="sh-change-list">${lines.join("")}</ul>` : ""}` +
    `${rest > 0 ? `<p class="sh-dim sh-more-note">and ${count(rest)} more among the changes below</p>` : ""}` +
    `${pending}${quiet}</div>`
  );
}

// The services that reported the same measure over the stretch a signal
// stands out in (the whole window when it could not be told), the most first:
// where to look when the surface's own requests cannot be read.
function sameStretch(state, signal, measure = SIGNAL_MEASURE[signal.kind]) {
  const measures = measure ? [measure] : REQUEST_STACK;
  const told = signal.since !== null && signal.since !== undefined;
  const from = told ? signal.since : 0;
  const to = told && !signal.ongoing ? signal.until + 1 : undefined;
  return state.overview.surfaces
    .filter((traffic) => traffic.surface.role === "service" && !traffic.surface.scope)
    .map((traffic) => ({
      surface: traffic.surface,
      count: measures.reduce(
        (sum, name) =>
          sum + (traffic.series[name] || []).slice(from, to).reduce((a, b) => a + b, 0),
        0
      ),
    }))
    .filter((item) => item.count > 0)
    .sort((a, b) => b.count - a.count);
}

// A surface the logs cannot tell apart (the balancer the platform runs has no
// name there): not a failure, so it is told as it is, with where to look.
function untoldHtml(state, traffic, signal, measure, why) {
  const { surface } = traffic;
  const whole = { surface, kind: "", since: null };
  const same = sameStretch(state, signal || whole, measure).slice(0, 5);
  const unit = measure ? BEHIND_LABEL[measure] : "requests";
  const when =
    signal && sinceText(signal, state.overview) ? "the same stretch" : currentWindow().words;
  const list = same.length
    ? `<p class="sh-behind-say">The services behind it log them. In ${escapeHtml(when)}:</p>` +
      `<ul class="sh-same">${same
        .map(
          (item) =>
            `<li><button type="button" class="sh-jump" data-act="jump" data-key="${escapeHtml(surfaceKey(item.surface))}">${escapeHtml(item.surface.name)}</button>` +
            `<span class="sh-dim">${escapeHtml(platformLabel(item.surface.platform))}</span>` +
            `<b>${count(item.count)}</b> ${escapeHtml(unit)}</li>`
        )
        .join("")}</ul>` +
      '<p class="sh-note">Open one to see what was asked for and by whom.</p>'
    : `<p class="sh-behind-say">No service of this project reported any in ${escapeHtml(when)}.</p>`;
  return `<p class="sh-note sh-untold">${messageHtml(why)}</p>${list}`;
}

function behindHtml(traffic, state) {
  const { surface } = traffic;
  if (surface.role === "database") return "";
  if (surface.scope) {
    // a project of the list that the Shield is off for: adding it again would only repeat it
    const known = getSources().find((item) => Object.values(item.config).includes(surface.scope));
    if (known) {
      return (
        '<div class="sh-behind is-idle"><p class="sh-note">Its requests are logged in ' +
        `${escapeHtml(known.name)}, a project the Shield is off for. ` +
        `<button type="button" class="sh-jump" data-act="shield-on" data-project="${escapeHtml(known.id)}">Turn it on</button>` +
        " to see what is behind them.</p></div>"
      );
    }
    return (
      '<div class="sh-behind is-idle"><p class="sh-note">Its requests are logged in ' +
      `${escapeHtml(surface.scope)}, which is not a project here. ` +
      `<button type="button" class="sh-jump" data-act="add-project" data-place="${escapeHtml(surface.scope)}">Add it</button>` +
      " to see what is behind them.</p></div>"
    );
  }
  const entry = state.behind?.get(surfaceKey(surface));
  const chosen = entry?.measure;
  const choices = (
    surface.role === "protection" ? ["blocked", ""] : ["client_error", "server_error", ""]
  )
    .filter((measure) => behindCount(traffic, measure) > 0 || measure === chosen)
    .map((measure) => {
      const signal = signalFor(state, surface, measure);
      return (
        `<button type="button" class="sh-pick${measure === chosen ? " is-on" : ""}" data-act="behind" data-measure="${measure}" aria-pressed="${measure === chosen}">` +
        `${measure ? `<i class="sh-dot sh-${measure}"></i>` : ""}${escapeHtml(BEHIND_LABEL[measure])} <b>${count(behindCount(traffic, measure))}</b>` +
        `${signal ? ` <span class="sh-level is-${signal.level}" aria-label="${signal.level}">${LEVEL_MARK[signal.level]}</span>` : ""}</button>`
      );
    })
    .join("");
  if (!choices) return "";
  const url = safeUrl(entry?.report?.logs_url);
  const head =
    '<div class="sh-behind-head"><h4>Look into</h4>' +
    `<span class="sh-picks" role="group" aria-label="Which requests">${choices}</span>` +
    `${url ? `<a class="sh-out" href="${escapeHtml(url)}" target="_blank" rel="noopener" data-hint="These requests in the Logs Explorer">logs ↗</a>` : ""}</div>`;
  if (!entry) return `<div class="sh-behind is-idle">${head}</div>`;
  const signal = signalFor(state, surface, chosen);
  const usual = signal ? signal.usual : chosen ? traffic.usual[chosen] : null;
  const since = signal ? sinceText(signal, state.overview) : "";
  const stretchUrl = since ? safeUrl(signal.logs_url) : "";
  const stretch = stretchUrl
    ? `<a class="sh-stretch" href="${escapeHtml(stretchUrl)}" target="_blank" rel="noopener" ` +
      'data-hint="This stretch in the Logs Explorer" data-hint-sub="Only the requests of the stretch that stands out">' +
      `${escapeHtml(since)} ↗</a>`
    : `<b>${escapeHtml(since)}</b>`;
  const when =
    `<p class="sh-behind-when"><b>${count(behindCount(traffic, chosen))}</b> ${escapeHtml(chosen ? BEHIND_LABEL[chosen] : "requests")} in ${escapeHtml(currentWindow().words)}` +
    `${usual === null || usual === undefined ? "" : `, usually ${usual < 1 ? "none" : count(usual)}`}` +
    `${since ? ` · ${stretch}` : ""}</p>`;
  let body;
  if (entry.untold) {
    body = untoldHtml(state, traffic, signal, chosen, entry.untold);
  } else if (entry.problem) {
    body = `<p class="sh-problem">${messageHtml(entry.problem)}</p>`;
  } else if (!entry.report) {
    body = '<div class="skeleton sh-skel-line"></div><div class="skeleton sh-skel-line"></div>';
  } else {
    const found = entry.report.breakdown;
    const reach = found.capped
      ? `<p class="sh-note">Only the newest ${count(found.total)} were read, back to ${escapeHtml(stamp(new Date(found.since)))}: the counts below are of those.</p>`
      : "";
    const signIn = found.turned_away
      ? `<p class="sh-note">A sign-in in front answered ${allOr(found.turned_away, found.total)} of them instead of the service ` +
        "(sent to the sign-in page, or refused by it): those count as requests, and the service never saw them.</p>"
      : "";
    body =
      `<p class="sh-behind-say">${behindVerdict(entry.report)}</p>${signIn}${previewedHtml(state, found, surface)}${reach}` +
      '<div class="sh-behind-cols">' +
      `${found.total ? askedHtml(found, chosen) + sendersHtml(found, sourceOf(state)) : ""}` +
      `${changedHtml(state, traffic, signal, chosen)}</div>`;
  }
  return (
    `<div class="sh-behind${signal ? ` is-${signal.level}` : ""}${entry.loading ? " is-loading" : ""}">` +
    `${head}${when}${body}</div>`
  );
}

// ----- how each measure was judged ---------------------------------------------------

// What a judgement came to, as the head of its line; a flagged one shows its level.
const VERDICT_WORD = {
  new: "no history yet",
  few: "too few to tell",
  usual: "within the usual",
  seen: "reached before",
};
const JUDGED_ORDER = [
  "client_errors",
  "server_errors",
  "blocked",
  "traffic",
  "refused",
  "connections",
];
const KIND_MEASURE = {
  client_errors: "client_error",
  server_errors: "server_error",
  blocked: "blocked",
  traffic: "ok",
  refused: "refused",
  connections: "connections",
};

// The earlier season `ago` seasons back: its day, with the weekday when the
// seasons are a day apart (a weekly pattern shows), or its week.
function seasonLabel(overview, ago) {
  const back = ago * overview.season_seconds * 1000;
  const start = new Date(new Date(overview.start).getTime() - back);
  if (Math.round(overview.season_seconds / 86_400) === 7) {
    const end = new Date(new Date(overview.end).getTime() - back);
    return start.getMonth() === end.getMonth()
      ? `${day(start)}–${end.getDate()}`
      : `${day(start)}–${day(end)}`;
  }
  return start.toLocaleDateString(LOCALE, { weekday: "short", month: "short", day: "numeric" });
}

const judgedKey = (surface, kind) => `${surfaceKey(surface)}|${kind}`;

// Open by default when it stands out or was held back by an earlier season:
// those are the ones that raise the question.
function judgedOpen(state, surface, judgement) {
  const shown = judgement.verdict === "flagged" || judgement.verdict === "seen";
  return shown !== Boolean(state.judgedFlip?.has(judgedKey(surface, judgement.kind)));
}

// Why the measure stands out or stays quiet, in one or two sentences.
function judgedWhy(judgement, overview) {
  const { verdict, history, ages } = judgement;
  if (verdict === "new") {
    return history.length
      ? `Not judged: only ${history.length} earlier ${history.length === 1 ? "season" : "seasons"} to compare with.`
      : "Not judged: nothing earlier to compare with.";
  }
  const label = (ago) => (ago ? seasonLabel(overview, ago) : "an earlier season");
  let why;
  if (verdict === "flagged") {
    why =
      judgement.level === "alert"
        ? `Past ${count(judgement.alert_at)}, where an alert starts.`
        : `Past ${count(judgement.watch_at)}, where watching starts; an alert takes ${count(judgement.alert_at)}.`;
  } else if (verdict === "few") {
    why = `Too few to be news: it takes ${count(judgement.watch_at)} in this window.`;
  } else if (verdict === "usual") {
    why = `Within what these hours usually see (${count(judgement.usual)}): it would take ${count(judgement.watch_at)}.`;
  } else {
    why =
      `${label(judgement.reference_ago)} reached ${count(judgement.reference)} at these hours, ` +
      `so this is not new: it would take ${count(judgement.watch_at)}.`;
  }
  // a season higher than now that was set aside is what the old reading
  // would have stopped at: say why it does not count
  const aside =
    verdict === "flagged" || verdict === "seen"
      ? judgement.set_aside
          .map((ago) => [ago, history[ages.indexOf(ago)]])
          .filter(([, value]) => value !== undefined && value >= judgement.observed)
          .map(([ago, value]) => `${label(ago)} (${count(value)})`)
      : [];
  if (aside.length) {
    why +=
      ` ${aside.join(", ")} went higher once: read as ${aside.length === 1 ? "an incident" : "incidents"}, ` +
      "not as the usual.";
  }
  return why;
}

// This window and each earlier season on one scale, with a dashed line where
// watching starts.
function judgedBars(judgement, overview) {
  const { history, ages } = judgement;
  const top = Math.max(judgement.observed, ...history, judgement.watch_at || 0) || 1;
  const width = (value) => `${((value / top) * 100).toFixed(2)}%`;
  const bar = (label, value, classes, tag) =>
    `<li class="${classes}"><span class="sh-judge-when">${escapeHtml(label)}</span>` +
    `<span class="sh-judge-track"><i style="width:${width(value)}"></i></span>` +
    `<b>${count(value)}</b><small>${tag}</small></li>`;
  const now = bar(
    "this window",
    judgement.observed,
    `is-now${judgement.level ? ` is-${judgement.level}` : ""}`,
    judgement.level ? LEVEL_MARK[judgement.level] : ""
  );
  const seasons = history
    .map((value, index) => {
      const ago = ages.length === history.length ? ages[index] : null;
      const reference = ago !== null && ago === judgement.reference_ago;
      const aside = ago !== null && judgement.set_aside.includes(ago);
      const classes = reference ? "is-reference" : aside ? "is-aside" : "";
      const tag = reference ? "reference" : aside ? "once only" : "";
      return bar(ago !== null ? seasonLabel(overview, ago) : "earlier", value, classes, tag);
    })
    .join("");
  const watch = judgement.watch_at;
  if (watch === null || watch === undefined) {
    return `<div class="sh-judge-chart"><ul class="sh-judge-bars">${now}${seasons}</ul></div>`;
  }
  return (
    `<div class="sh-judge-chart"><ul class="sh-judge-bars">${now}${seasons}</ul>` +
    `<span class="sh-judge-mark" style="--at-share:${(watch / top).toFixed(4)}" aria-hidden="true"></span></div>` +
    `<p class="sh-judge-legend">dashed line: watch from ${count(watch)}, alert from ${count(judgement.alert_at)}</p>`
  );
}

// How every kind of signal the surface has was judged: the open ones show
// their seasons against this window.
function judgedHtml(traffic, state) {
  const judged = [...(traffic.judged || [])].sort(
    (a, b) => JUDGED_ORDER.indexOf(a.kind) - JUDGED_ORDER.indexOf(b.kind)
  );
  if (!judged.length) return "";
  const { overview } = state;
  const lines = judged
    .map((judgement) => {
      const open = judgedOpen(state, traffic.surface, judgement);
      const verdict =
        judgement.verdict === "flagged"
          ? `<span class="sh-level is-${judgement.level}">${LEVEL_MARK[judgement.level]} ${escapeHtml(judgement.level)}</span>`
          : `<span class="sh-dim">${VERDICT_WORD[judgement.verdict] || escapeHtml(judgement.verdict)}</span>`;
      const body = open
        ? `<div class="sh-judge-body"><p class="sh-note">${escapeHtml(judgedWhy(judgement, overview))}</p>` +
          `${judgement.history.length ? judgedBars(judgement, overview) : ""}</div>`
        : "";
      return (
        `<li class="sh-judge sh-${KIND_MEASURE[judgement.kind] || "ok"}${open ? " is-open" : ""}">` +
        `<button type="button" class="sh-judge-head" data-act="judge" data-kind="${escapeHtml(judgement.kind)}" ` +
        `aria-expanded="${open}"><span>${escapeHtml(SIGNALS[judgement.kind] || judgement.kind)}</span>${verdict}</button>` +
        `${body}</li>`
      );
    })
    .join("");
  return `<div class="sh-door-card sh-judged"><h4>How it was judged</h4><ul class="sh-judge-list">${lines}</ul></div>`;
}

function detailHtml(traffic, state) {
  const { overview } = state;
  const database = traffic.surface.role === "database";
  const charts = database
    ? chartHtml("Open connections", traffic, ["connections"], overview) +
      ("refused" in traffic.series
        ? chartHtml("Failed connection attempts", traffic, ["refused"], overview)
        : "")
    : chartHtml("All requests", traffic, REQUEST_STACK, overview) +
      chartHtml("Refused only", traffic, REFUSED_STACK, overview);
  const window = currentWindow();
  const seasons = Math.round(overview.season_seconds / 86_400) === 7 ? "4 weeks" : "7 days";
  return (
    '<div class="sh-detail">' +
    shiftHtml(state, traffic.surface) +
    behindHtml(traffic, state) +
    `<div class="sh-charts">${charts}</div>` +
    `<div class="sh-detail-side">${measuresHtml(traffic)}` +
    `<p class="sh-note">Usually is the median of ${escapeHtml(window.same)} over the previous ${seasons}. ` +
    `Each chart has its own scale.</p>${judgedHtml(traffic, state)}` +
    `${doorHtml(state, traffic.surface)}${policyHtml(state, traffic.surface)}${routesHtml(state, traffic.surface)}</div>` +
    directHtml(state, traffic.surface) +
    "</div>"
  );
}

// ----- one project -------------------------------------------------------------------

// The services are the layer every request reaches once: a request that came
// through a gateway is counted by the gateway too.
function projectSummary(overview) {
  const services = overview.surfaces.filter((traffic) => traffic.surface.role === "service");
  const counted = services.length
    ? services
    : overview.surfaces.filter((traffic) => traffic.surface.role === "gateway");
  const requests = counted.reduce((sum, traffic) => sum + traffic.requests, 0);
  const refused = counted.reduce(
    (sum, traffic) => sum + (traffic.totals.client_error || 0) + (traffic.totals.server_error || 0),
    0
  );
  const blocked = overview.surfaces
    .filter((traffic) => traffic.surface.role === "protection")
    .reduce((sum, traffic) => sum + (traffic.totals.blocked || 0), 0);
  const parts = [];
  if (counted.length) parts.push(`${count(requests)} requests`);
  if (requests) parts.push(`${percent(refused, requests)} answered 4xx or 5xx`);
  if (blocked) parts.push(`${count(blocked)} blocked`);
  return parts.join(" · ");
}

function layersHtml(state) {
  const { overview } = state;
  const hasFront = overview.surfaces.some((traffic) =>
    ["service", "gateway"].includes(traffic.surface.role)
  );
  return (
    ROLES.map(({ role, label }) => {
      const rows = overview.surfaces
        .map((traffic, index) => ({ traffic, index }))
        .filter(({ traffic }) => traffic.surface.role === role)
        .sort((a, b) => weight(b.traffic) - weight(a.traffic));
      if (!rows.length && !(role === "protection" && hasFront)) return "";
      let body = rows.length
        ? rows
            .map(({ traffic, index }) => rowHtml(traffic, index, state, overview.signals))
            .join("")
        : '<p class="sh-gap">No protection policy reported traffic for this project: nothing here ' +
          "blocks a request before it reaches the services.</p>";
      if (role === "protection" && rows.length) body += aroundHtml(state);
      if (role === "database" && rows.length) body += databasesHtml(state);
      return (
        `<div class="sh-layer" data-role="${role}"><h3 class="sh-layer-name">${label}` +
        `${rows.length ? `<span>${rows.length}</span>` : ""}</h3><div class="sh-rows">${body}</div></div>`
      );
    }).join("") + storageHtml(state)
  );
}

// ----- where files are kept (state.stores) ---------------------------------------------

const storesOf = (state) => state.stores?.stores || [];

function bytesText(bytes) {
  const units = ["B", "kB", "MB", "GB", "TB", "PB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit += 1;
  }
  const digits = value < 10 && unit > 0 ? 1 : 0;
  return `${value.toLocaleString(LOCALE, { maximumFractionDigits: digits, minimumFractionDigits: digits })} ${units[unit]}`;
}

// A bucket's door in one icon and one word. Plain text: its callers escape it.
function storeFace(door) {
  const said = door.detail ? `${door.detail[0].toUpperCase()}${door.detail.slice(1)}.` : "";
  if (door.access === "open") {
    return {
      icon: globeIcon,
      word: "public",
      title: "Readable by anyone",
      text: `${said} Anyone on the internet who knows or guesses a name may read the files.`,
      exposed: true,
      watch: true,
    };
  }
  if (door.access) {
    return {
      icon: keyIcon,
      word: "private",
      title: "Members only",
      text:
        `${said} The files are reached through the Storage API from anywhere, ` +
        "by whoever holds one of those accounts or a key of it.",
    };
  }
  return null;
}

function storeChip(door) {
  const face = storeFace(door);
  if (!face) {
    return (
      '<span class="sh-door is-unknown" data-hint="Could not read who may read it" ' +
      `data-hint-sub="${escapeHtml(door.detail)}">?</span>`
    );
  }
  return (
    `<span class="sh-door${face.exposed ? " is-exposed" : ""}${face.watch ? " is-watch" : ""}" data-hint="${face.title}" ` +
    `data-hint-sub="${escapeHtml(face.text)}">${face.icon(12)}${escapeHtml(face.word)}</span>`
  );
}

// The buckets listed before "show all": the first ones, plus any that changed or is open.
function storesShown(state) {
  const all = storesOf(state);
  if (state.storesAll) return all;
  return all.filter(
    (item, index) =>
      index < STORES_SHOWN ||
      shiftsOf(state, item.door.surface).length ||
      state.storeOpen?.has(surfaceKey(item.door.surface))
  );
}

function storeHtml(state, item) {
  const { door } = item;
  const key = surfaceKey(door.surface);
  const open = Boolean(state.storeOpen?.has(key));
  const face = storeFace(door);
  const level = shiftLevel(state, door.surface) || (door.access === "open" ? "watch" : "");
  const place = sources.find((source) => projects.get(source.id) === state)?.config?.project || "";
  const link = `https://console.cloud.google.com/storage/browser/${encodeURIComponent(door.surface.name)};tab=permissions?project=${encodeURIComponent(place)}`;
  const cautions = door.cautions.map((caution) => `<li>${escapeHtml(caution)}</li>`).join("");
  const detail = open
    ? '<div class="sh-store-detail">' +
      (face
        ? `<p class="sh-door-line${face.exposed ? " is-exposed" : ""}">${face.icon(14)}<b>${face.title}</b></p>` +
          `<p class="sh-note">${escapeHtml(face.text)}</p>`
        : `<p class="sh-note">Could not read who may read it: ${messageHtml(door.detail)}</p>`) +
      `${cautions ? `<h5>Worth a look</h5><ul class="sh-cautions">${cautions}</ul>` : ""}` +
      `<a class="sh-store-link" href="${escapeHtml(link)}" target="_blank" rel="noopener">permissions in the console ↗</a>` +
      shiftHtml(state, door.surface) +
      "</div>"
    : "";
  return (
    `<div class="sh-store${open ? " is-open" : ""}${level ? ` is-${level}` : ""}" data-key="${escapeHtml(key)}">` +
    `<button type="button" class="sh-store-main" data-act="store" aria-expanded="${open}">` +
    `<span class="sh-store-name" data-tip="${escapeHtml(door.surface.name)}">${escapeHtml(door.surface.name)}</span>` +
    `<span class="sh-store-where">${escapeHtml(item.location)}</span>` +
    `<span class="sh-store-size">${item.size === null ? "" : escapeHtml(bytesText(item.size))}</span>` +
    `<span class="sh-store-chips">${storeChip(door)}${cautionChip(door)}${shiftChip(state, door.surface)}</span>` +
    "</button>" +
    detail +
    "</div>"
  );
}

// What the buckets come to, the public ones named.
function storesSaid(state) {
  const all = storesOf(state);
  const lines = [];
  const open = all.filter((item) => item.door.access === "open");
  if (open.length) {
    const names = open.map((item) => escapeHtml(item.door.surface.name)).join(", ");
    lines.push(
      `<p class="sh-gap is-watch"><b>${plural(open.length, "bucket is", "buckets are")} readable by anyone</b>: ${names}. ` +
        "Whoever knows or guesses a file's name may download it, and the downloads are billed to the project.</p>"
    );
  }
  const unread = all.filter((item) => !item.door.access).length;
  if (unread) {
    lines.push(
      `<p class="sh-gap">Who may read ${plural(unread, "bucket", "buckets")} could not be read; open one to see why.</p>`
    );
  }
  const counted = new Map();
  for (const item of all) {
    for (const caution of item.door.cautions) counted.set(caution, (counted.get(caution) || 0) + 1);
  }
  if (counted.size) {
    const rows = [...counted]
      .sort((a, b) => b[1] - a[1])
      .map(([caution, times]) => `<li><b>${count(times)}</b>${escapeHtml(caution)}</li>`)
      .join("");
    lines.push(
      `<div class="sh-gap"><span>Worth a look across the buckets</span><ul class="sh-store-cautions">${rows}</ul></div>`
    );
  }
  return lines.join("");
}

// ----- who reads the files (state.readers) ---------------------------------------------

const readersOf = (state) => state.readers?.readers || [];
const readerKey = (name) => `reader|||${name}`; // the backend's key of its baseline
const readerName = (name) => name || "nobody signed in";
const READER_KINDS = {
  person: { icon: personIcon, word: "person", title: "Someone's own account" },
  service: {
    icon: serviceIcon,
    word: "service",
    title: "A workload's account",
    text: "A service account: a job, a function or a machine reading as itself.",
  },
  federated: {
    icon: keyIcon,
    word: "federated",
    title: "An identity from outside Google Cloud",
    text: "Let in through workload or workforce identity federation.",
  },
  anonymous: {
    icon: globeIcon,
    word: "anyone",
    title: "Nobody signed in",
    text: "A file that answers someone who did not sign in can be read by anyone who knows its name.",
  },
};

// The changes waiting on one reader, the most urgent first.
const readerShifts = (state, name) =>
  (state.exposure || []).filter(
    (change) => change.entrance.kind === "reader" && change.entrance.name === name
  );

// The readers listed before "show all": the first ones, plus any that is new or open.
function readersShown(state) {
  const all = readersOf(state);
  if (state.readersAll) return all;
  return all.filter(
    (reader, index) =>
      index < READERS_SHOWN ||
      readerShifts(state, reader.name).length ||
      state.readerOpen?.has(readerKey(reader.name))
  );
}

const STORES_NAMED = 2;
function storesWords(reader) {
  const names = reader.stores.slice(0, STORES_NAMED).map(([name]) => name);
  const more = reader.stores.length - names.length;
  return `${names.join(", ")}${more > 0 ? ` +${more}` : ""}`;
}

function readerChips(state, reader) {
  const chips = [];
  const place = sources.find((source) => projects.get(source.id) === state)?.config?.project || "";
  if (reader.home && reader.home !== place) {
    chips.push(
      `<span class="sh-door is-exposed" data-hint="An account of another project" ` +
        `data-hint-sub="${escapeHtml(`It belongs to ${reader.home}: a workload there reads these files, with whatever that project's people can make it do.`)}">from ${escapeHtml(reader.home)}</span>`
    );
  }
  const reads = reader.answered
    ? `${plural(reader.answered, "read", "reads")}${reader.stores.length ? ` in ${storesWords(reader)}` : ""}`
    : "nothing read";
  chips.push(`<span>${escapeHtml(reads)}</span>`);
  if (reader.keys.length) {
    chips.push(
      '<span class="sh-door is-exposed" data-hint="Signs in with a key" ' +
        `data-hint-sub="${escapeHtml(`A key is a password that does not expire: whoever holds a copy reads as this account, from anywhere. ${plural(reader.keys.length, "key", "keys")}: ${reader.keys.join(", ")}.`)}">` +
        `${keyIcon(12)}${reader.keys.length > 1 ? `${reader.keys.length} keys` : "key"}</span>`
    );
  }
  if (reader.refused) {
    chips.push(
      `<span class="sh-door" data-hint="Refused" data-hint-sub="Reads the bucket refused: no permission, or no such file.">${escapeHtml(plural(reader.refused, "refused", "refused"))}</span>`
    );
  }
  const mine = readerShifts(state, reader.name).filter((change) => change.level !== "info");
  if (mine.length) {
    chips.push(
      `<span class="sh-shift-chip is-${mine[0].level}" data-hint="Not among the readers you accepted" ` +
        `data-hint-sub="${escapeHtml(mine.map((change) => changeWords(change).join("; ")).join(" · "))}">` +
        `${LEVEL_MARK[mine[0].level]} ${shiftWord(mine[0])}</span>`
    );
  }
  return chips.join("");
}

const pairsText = (items) => items.map(([name, times]) => `${name} ${count(times)}`).join(" · ");

function readerDetail(state, reader) {
  const kind = READER_KINDS[reader.kind] || {
    icon: personIcon,
    word: reader.kind,
    title: reader.kind,
  };
  const span =
    reader.first === reader.last
      ? `at ${stamp(new Date(reader.last))}`
      : `between ${stamp(new Date(reader.first))} and ${stamp(new Date(reader.last))}`;
  const did = reader.answered
    ? `Read ${plural(reader.items, "file", "files")} (${plural(reader.answered, "read", "reads")}) ${span}.`
    : `Read nothing ${span}.`;
  const refused = reader.refused
    ? ` ${plural(reader.refused, "read was", "reads were")} refused.`
    : "";
  const lines = [];
  if (reader.stores.length) lines.push(["Buckets", pairsText(reader.stores)]);
  if (reader.folders.length) lines.push(["Folders read most", pairsText(reader.folders)]);
  if (reader.addresses.length) {
    const more = reader.distinct_addresses - reader.addresses.length;
    lines.push([
      "From",
      `${pairsText(reader.addresses)}${more > 0 ? ` and ${plural(more, "more address", "more addresses")}` : ""}`,
    ]);
  }
  if (reader.agents.length) lines.push(["With", pairsText(reader.agents)]);
  if (reader.keys.length) lines.push(["Keys", reader.keys.join(", ")]);
  const mine = readerShifts(state, reader.name);
  return (
    '<div class="sh-store-detail">' +
    `<p class="sh-door-line${reader.kind === "anonymous" ? " is-exposed" : ""}">${kind.icon(14)}<b>${escapeHtml(kind.title)}</b></p>` +
    `${kind.text ? `<p class="sh-note">${escapeHtml(kind.text)}</p>` : ""}` +
    `<p class="sh-note">${escapeHtml(did + refused)}</p>` +
    (lines.length
      ? `<dl class="sh-reader-facts">${lines.map(([term, text]) => `<dt>${escapeHtml(term)}</dt><dd>${escapeHtml(text)}</dd>`).join("")}</dl>`
      : "") +
    (mine.length
      ? `<div class="sh-expo is-inline${mine[0].level === "info" ? "" : ` is-${mine[0].level}`}"><h4>Not among the readers you accepted</h4>` +
        `<ul class="sh-shift-list">${mine.map((change) => shiftLine(state, change, { named: false })).join("")}</ul></div>`
      : "") +
    "</div>"
  );
}

function readerHtml(state, reader) {
  const key = readerKey(reader.name);
  const open = Boolean(state.readerOpen?.has(key));
  const kind = READER_KINDS[reader.kind] || {
    icon: personIcon,
    word: reader.kind,
    title: reader.kind,
  };
  const exposed = reader.kind === "anonymous" && reader.answered > 0;
  const level =
    readerShifts(state, reader.name).find((change) => change.level !== "info")?.level ||
    (exposed ? "watch" : "");
  return (
    `<div class="sh-store sh-reader${open ? " is-open" : ""}${level ? ` is-${level}` : ""}" data-key="${escapeHtml(key)}">` +
    `<button type="button" class="sh-store-main" data-act="reader" aria-expanded="${open}">` +
    `<span class="sh-store-name${reader.name ? "" : ` is-nobody${exposed ? " is-exposed" : ""}`}" data-tip="${escapeHtml(readerName(reader.name))}">${escapeHtml(readerName(reader.name))}</span>` +
    `<span class="sh-door${exposed ? " is-watch" : ""}" data-hint="${escapeHtml(kind.title)}"${kind.text ? ` data-hint-sub="${escapeHtml(kind.text)}"` : ""}>${kind.icon(12)}${escapeHtml(kind.word)}</span>` +
    `<span class="sh-store-size" data-hint="Last read">${escapeHtml(stamp(new Date(reader.last)))}</span>` +
    `<span class="sh-store-chips">${readerChips(state, reader)}</span>` +
    "</button>" +
    (open ? readerDetail(state, reader) : "") +
    "</div>"
  );
}

// Why the readers list is what it is: not logged, cut short, or some accounts left out.
function readersSaid(found) {
  const lines = [];
  const anonymous = found.readers.find((reader) => reader.kind === "anonymous" && reader.answered);
  if (anonymous) {
    lines.push(
      `<p class="sh-gap is-watch"><b>${plural(anonymous.answered, "file was", "files were")} read by someone who did not sign in</b>` +
        `${anonymous.stores.length ? ` in ${escapeHtml(anonymous.stores.map(([name]) => name).join(", "))}` : ""}. ` +
        "Whoever knows those names may read them again.</p>"
    );
  }
  if (found.log.exempted.length) {
    lines.push(
      `<p class="sh-gap">Reads by ${escapeHtml(found.log.exempted.join(", "))} are never logged: ` +
        "the project's audit settings exempt them, so they are not on this list.</p>"
    );
  }
  return lines.join("");
}

// Under the buckets: who read their files over the window, and who is new.
function readersHtml(state) {
  const found = state.readers;
  let body;
  if (!found && state.readersProblem) {
    body = `<p class="sh-problem">${messageHtml(state.readersProblem)}</p>`;
  } else if (!found) {
    body =
      '<p class="sh-store-sum is-reading" data-hint="Reading who read the files" ' +
      'data-hint-sub="The first reading of a project also meets everyone who read over the last week, so that they are not news: it can take a minute.">Reading who read the files…</p>';
  } else if (found.problem) {
    body = `<p class="sh-problem">${messageHtml(found.problem)}</p>`;
  } else if (found.log.logged === false) {
    body =
      `<p class="sh-gap">${escapeHtml(found.log.detail)} ` +
      `<a class="sh-store-link" href="${escapeHtml(found.log.url)}" target="_blank" rel="noopener">audit settings in the console ↗</a></p>`;
  } else if (found.log.logged === null && !found.readers.length) {
    body = `<p class="sh-gap">${messageHtml(found.log.detail)}</p>`;
  } else if (!found.readers.length) {
    body =
      `<p class="sh-store-sum">Nobody read a file in ${escapeHtml(currentWindow().words)}.</p>` +
      readersSaid(found);
  } else {
    const all = readersOf(state);
    const shown = readersShown(state);
    const accounts = all.filter((reader) => reader.answered).length;
    const cut =
      found.capped && found.since
        ? ` · only the newest, back to ${stamp(new Date(found.since))}`
        : "";
    body =
      `<p class="sh-store-sum" data-hint="Who read the buckets' files" data-hint-sub="Each read is one file read or one folder listed, as the Data Access audit log tells it. The accounts no one accepted yet are read apart, so a busy job does not hide them.">` +
      `${plural(accounts, "reader", "readers")} · ${plural(found.answered, "read", "reads")} in ${escapeHtml(currentWindow().words)}${escapeHtml(cut)}</p>` +
      readersSaid(found) +
      `<div class="sh-store-list">${shown.map((reader) => readerHtml(state, reader)).join("")}</div>` +
      (all.length > READERS_SHOWN
        ? `<button type="button" class="sh-more" data-act="readers-all">${state.readersAll ? "Show fewer" : `Show all ${all.length}`}</button>`
        : "");
  }
  const total = readersOf(state).filter((reader) => reader.answered).length;
  return (
    '<div class="sh-layer" data-role="readers"><h3 class="sh-layer-name">Readers' +
    `${total ? `<span>${total}</span>` : ""}</h3><div class="sh-rows">${body}</div></div>`
  );
}

// Under the databases: every bucket of the project, whatever its traffic, and who reads them.
function storageHtml(state) {
  return bucketsHtml(state) + readersHtml(state);
}

function bucketsHtml(state) {
  let body;
  if (state.stores?.problem || (!state.stores && state.storesProblem)) {
    body = `<p class="sh-problem">${messageHtml(state.stores?.problem || state.storesProblem)}</p>`;
  } else if (!state.stores) {
    return "";
  } else if (!storesOf(state).length) {
    return "";
  } else {
    const all = storesOf(state);
    const shown = storesShown(state);
    const open = all.filter((item) => item.door.access === "open").length;
    const sized = all.filter((item) => item.size !== null);
    const total = sized.reduce((sum, item) => sum + item.size, 0);
    const head =
      `<p class="sh-store-sum">${plural(all.length, "bucket", "buckets")}` +
      `${sized.length ? ` · ${escapeHtml(bytesText(total))}` : ""}` +
      `${open ? "" : " · none readable by anyone"}</p>`;
    body =
      head +
      storesSaid(state) +
      `<div class="sh-store-list">${shown.map((item) => storeHtml(state, item)).join("")}</div>` +
      (all.length > STORES_SHOWN
        ? `<button type="button" class="sh-more" data-act="stores-all">${state.storesAll ? "Show fewer" : `Show all ${all.length}`}</button>`
        : "");
  }
  const total = storesOf(state).length;
  return (
    '<div class="sh-layer" data-role="storage"><h3 class="sh-layer-name">Storage' +
    `${total ? `<span>${total}</span>` : ""}</h3><div class="sh-rows">${body}</div></div>`
  );
}

// The room a project's body gives a map; 0 while the view is not on screen.
function mapRoom() {
  const width = document.getElementById("shield-projects").clientWidth;
  return width ? width - 38 : 0; // the project's border and padding
}
const mapShown = () => mode === "map" && shieldMap.fits(mapRoom());

// The map, what the list says under its layers, and the rows opened from it.
function mapViewHtml(state) {
  const { overview } = state;
  mapWidth = mapRoom();
  const has = (role) => overview.surfaces.some((traffic) => traffic.surface.role === role);
  let notes = "";
  if (has("protection")) notes += aroundHtml(state);
  else if (has("service") || has("gateway")) {
    notes +=
      '<p class="sh-gap">No protection policy reported traffic for this project: nothing here ' +
      "blocks a request before it reaches the services.</p>";
  }
  if (has("database")) notes += databasesHtml(state);
  const opened = overview.surfaces
    .map((traffic, index) => ({ traffic, index }))
    .filter(({ traffic }) => state.open.has(surfaceKey(traffic.surface)))
    .map(({ traffic, index }) => rowHtml(traffic, index, state, overview.signals))
    .join("");
  const storage = storageHtml(state);
  return (
    shieldMap.html(state, mapWidth) +
    notes +
    `${storage ? `<div class="sh-layers is-storage">${storage}</div>` : ""}` +
    `${opened ? `<div class="sh-rows sh-map-rows">${opened}</div>` : ""}`
  );
}

// Under the databases: the ones any address may try, and how many have a
// setting worth a look.
function databasesHtml(state) {
  const doors = (state.doors || []).filter((door) => door.surface.role === "database");
  const lines = [];
  const open = doors.filter((door) => door.reach === "anywhere");
  if (open.length) {
    const names = open
      .map((door) =>
        routeName(state, "database", door.surface.platform, door.surface.name, door.surface.scope)
      )
      .join(", ");
    lines.push(
      `<p class="sh-gap is-watch"><b>${open.length} database${open.length === 1 ? " is" : "s are"} open to any address ` +
        `on the internet</b>: ${names}. Only users and passwords stand in the way.</p>`
    );
  }
  const review = doors.filter((door) => door.cautions.length);
  if (review.length) {
    lines.push(
      `<p class="sh-gap">${review.length} of ${doors.length} database${doors.length === 1 ? "" : "s"} ` +
        `${review.length === 1 ? "has" : "have"} settings worth a look; open a row to see them.</p>`
    );
  }
  return lines.join("");
}

// Under the policies: the ways in that none of them judges, and what never
// met them. Going around a policy takes a service that has one on its way in
// and answers strangers at its own address; one that asks for an identity
// answered callers it knows, which is not a way around.
function aroundHtml(state) {
  const lines = [];
  const bare = (state.routes || []).filter((route) => !route.policy);
  if (bare.length) {
    const names = bare.map((route) =>
      route.service
        ? routeName(
            state,
            "service",
            route.service.platform,
            route.service.name,
            route.service.scope
          )
        : routeName(state, "gateway", "load_balancer", route.gateway, route.scope)
    );
    lines.push(
      `<p class="sh-gap is-watch"><b>${bare.length} way${bare.length === 1 ? "" : "s"} in through the load balancers ` +
        `${bare.length === 1 ? "has" : "have"} no protection policy</b>: ${[...new Set(names)].join(", ")}.</p>`
    );
  }
  if (state.directProblem) {
    lines.push(
      `<p class="sh-gap">Could not read what reaches the services directly: ${messageHtml(state.directProblem)}</p>`
    );
  }
  if (!state.direct) return lines.join("");
  const jump = (service) =>
    `<button type="button" class="sh-jump" data-act="jump" data-key="${escapeHtml(surfaceKey(service.surface))}">${escapeHtml(service.surface.name)}</button>`;
  const answering = state.direct.services.filter((service) => service.answered > 0);
  const known = answering.filter((service) => guarded(doorOf(state, service.surface)));
  const around = answering.filter(
    (service) => !guarded(doorOf(state, service.surface)) && behindPolicy(state, service.surface)
  );
  const window = escapeHtml(currentWindow().words);
  if (around.length) {
    const answered = around.reduce((sum, service) => sum + service.answered, 0);
    lines.push(
      `<p class="sh-gap is-watch"><b>${count(answered)} requests went around the protection</b> in ${window}: ` +
        `sent to the own address of ${around.map(jump).join(", ")}, they were answered without meeting a load balancer.</p>`
    );
    return lines.join("");
  }
  const parts = [];
  if (!state.direct.capped) {
    // only a whole reading can say "nothing", and only of the services whose logs it read
    const elsewhere = state.overview.surfaces.some(
      (traffic) => traffic.surface.role === "service" && traffic.surface.scope
    );
    parts.push(
      known.length
        ? `Nothing unidentified went around these policies in ${window}: ${known.map(jump).join(", ")} ` +
            `answered at ${known.length === 1 ? "its" : "their"} own address, but only after asking who was calling.`
        : `Nothing went around these policies in ${window}: no request from outside was answered at the own ` +
            `address of a service they cover${elsewhere ? " in this project" : ""}.`
    );
  }
  // a door left open is a way around whether or not somebody used it
  const exposed = state.overview.surfaces
    .map((traffic) => ({ surface: traffic.surface }))
    .filter(({ surface }) => {
      const door = doorOf(state, surface);
      return (
        surface.role === "service" &&
        door?.access === "open" &&
        door.reach === "anywhere" &&
        behindPolicy(state, surface)
      );
    });
  if (exposed.length) {
    const one = exposed.length === 1;
    parts.push(
      `${exposed.map(jump).join(", ")} can be reached around them${parts.length ? ", though" : ""}: ` +
        `${one ? "it answers at its" : "they answer at their"} own address, where the platform asks nobody who is calling.`
    );
  }
  if (parts.length) lines.push(`<p class="sh-gap">${parts.join(" ")}</p>`);
  return lines.join("");
}

const weight = (traffic) =>
  traffic.surface.role === "database" ? traffic.totals.connections || 0 : traffic.requests;

// Repeats on one day (a deploy that sets the same policy each time, a batch
// of rule edits) read as one line with a count.
function foldChanges(changes) {
  const folded = new Map();
  for (const change of changes) {
    const key = [
      new Date(change.at).toDateString(),
      change.summary,
      change.target,
      change.actor,
      change.failed,
    ].join("|");
    const kept = folded.get(key);
    if (kept) kept.times += 1;
    else folded.set(key, { ...change, times: 1 });
  }
  return [...folded.values()];
}

function changesHtml(state) {
  let body;
  if (state.changesProblem) {
    body = `<p class="sh-problem">${messageHtml(state.changesProblem)}</p>`;
  } else if (!state.changes) {
    body = '<div class="skeleton sh-skel-line"></div><div class="skeleton sh-skel-line"></div>';
  } else {
    const folded = foldChanges(state.changes.changes);
    const shown = state.changesAll ? folded : folded.slice(0, CHANGES_SHOWN);
    body = folded.length
      ? `<ul class="sh-change-list">${shown
          .map(
            (change) =>
              `<li class="sh-change is-${change.level}"><span class="sh-level" aria-label="${change.level}">${LEVEL_MARK[change.level]}</span>` +
              `<time>${escapeHtml(stamp(new Date(change.at)))}</time>` +
              `<span class="sh-change-what">${escapeHtml(change.summary)}` +
              `${change.times > 1 ? ` <b>×${change.times}</b>` : ""}` +
              `${change.failed ? ' <em class="sh-failed">failed</em>' : ""}` +
              `<span class="sh-change-on">${escapeHtml(change.target)}` +
              `${change.actor ? ` · by ${escapeHtml(change.actor)}` : ""}</span></span></li>`
          )
          .join("")}</ul>` +
        (folded.length > CHANGES_SHOWN
          ? `<button type="button" class="sh-more" data-act="changes-all">${state.changesAll ? "Show fewer" : `Show all ${folded.length}`}</button>`
          : "")
      : '<p class="sh-quiet">Nobody changed access, keys, firewalls or policies in the last 7 days.</p>';
  }
  return (
    '<section class="sh-extra sh-changes"><h3 class="sh-extra-title">Changes to access and defenses' +
    `<span>last 7 days</span></h3>${body}</section>`
  );
}

// The console reads `;query=…;timeRange=…` as matrix parameters, where a bare ( or ) ends the
// value: the query would be dropped and the console falls back to another project. So encode
// what encodeURIComponent leaves alone too.
const explorerPart = (text) =>
  encodeURIComponent(text).replace(
    /[!'()*]/g,
    (char) => `%${char.charCodeAt(0).toString(16).toUpperCase()}`
  );

// The Logs Explorer showing `expression` over [start, end), the span that was read, so the
// link shows the same entries however late it is opened. No span, no link: a row is never
// left half drawn for want of one.
function explorerUrl(source, expression, start, end) {
  const from = new Date(start);
  const to = new Date(end);
  if (source.kind !== "gcp" || Number.isNaN(from.getTime()) || Number.isNaN(to.getTime()))
    return "";
  const range = `${from.toISOString()}/${to.toISOString()}`;
  return (
    "https://console.cloud.google.com/logs/query" +
    `;query=${explorerPart(expression)}` +
    `;timeRange=${explorerPart(range)}` +
    `?project=${encodeURIComponent(source.config.project)}`
  );
}

const pairs = (items) =>
  items.map(([value, times]) => `${escapeHtml(value)} ×${times}`).join(" · ");
const tagChips = (tags) =>
  tags
    .map(
      (tag) =>
        `<span class="sh-tag" data-hint="${escapeHtml(TAGS[tag] || tag)}">${escapeHtml(tag)}</span>`
    )
    .join("");

function offendersHtml(digest, source) {
  const top = digest.offenders[0]?.count || 1;
  return digest.offenders
    .map((offender) => {
      const where = [offender.country, offender.network].filter(Boolean).join(" · ");
      const literal = `"${offender.ip.replaceAll('"', "")}"`;
      const url = explorerUrl(
        source,
        `(httpRequest.remoteIp=${literal} OR protoPayload.ip=${literal}) AND httpRequest.status>=400`,
        digest.start,
        digest.end
      );
      const paths =
        offender.distinct_paths > 1
          ? `${offender.distinct_paths} different paths, most often ${escapeHtml(offender.paths[0][0])}`
          : escapeHtml(offender.paths[0]?.[0] || "");
      return (
        '<li class="sh-off">' +
        `<span class="sh-off-count">${count(offender.count)}</span>` +
        `<span class="sh-bar"><i style="width:${((offender.count / top) * 100).toFixed(1)}%"></i></span>` +
        '<span class="sh-off-body">' +
        `<span class="sh-off-head"><button type="button" class="sh-ip sh-follow" data-act="follow" data-address="${escapeHtml(offender.ip)}" ` +
        `data-hint="Follow this address" data-hint-sub="Every request it sent to your projects, the answered ones included.">${escapeHtml(offender.ip)}</button>` +
        `${where ? `<span class="sh-dim">${escapeHtml(where)}</span>` : ""}` +
        `${offender.scanner ? `<span class="sh-tag is-scanner" data-hint="A scanner" data-hint-sub="${count(offender.tagged)} of its ${count(offender.count)} requests ask for what scanners look for.">scanner</span>` : ""}` +
        `${tagChips(offender.tags)}` +
        `${offender.blocked ? `<span class="sh-dim">${count(offender.blocked)} blocked</span>` : ""}` +
        `${offender.previewed ? `<span class="sh-dim sh-said" data-hint="A rule in preview would have denied them" data-hint-sub="It only logs, so they went through.">${allOr(offender.previewed, offender.count)} matched a preview rule</span>` : ""}` +
        `${url ? `<a class="sh-out" href="${escapeHtml(url)}" target="_blank" rel="noopener" data-hint="Its refused requests in the Logs Explorer">logs ↗</a>` : ""}</span>` +
        `<span class="sh-off-sub">${pairs(offender.statuses.slice(0, 4))}${turnedAway(offender)} · ${paths}</span>` +
        `<span class="sh-off-sub sh-dim">${escapeHtml(stamp(new Date(offender.first)))}–${escapeHtml(clock(new Date(offender.last)))}` +
        `${offender.user_agent ? ` · ${escapeHtml(offender.user_agent)}` : ""}</span>` +
        "</span></li>"
      );
    })
    .join("");
}

function targetsHtml(digest) {
  const top = digest.targets[0]?.count || 1;
  return digest.targets
    .map(
      (target) =>
        '<li class="sh-off">' +
        `<span class="sh-off-count">${count(target.count)}</span>` +
        `<span class="sh-bar"><i style="width:${((target.count / top) * 100).toFixed(1)}%"></i></span>` +
        '<span class="sh-off-body">' +
        `<span class="sh-off-head"><span class="sh-path" data-tip="${escapeHtml(target.path)}">${escapeHtml(target.path)}</span>${tagChips(target.tags)}</span>` +
        `<span class="sh-off-sub">${pairs(target.statuses.slice(0, 4))} · ` +
        `${target.ips === 1 ? "1 address" : `${target.ips} addresses`}</span>` +
        "</span></li>"
    )
    .join("");
}

function loginsHtml(digest) {
  if (!digest.login_total) return "";
  const rows = digest.logins
    .map(
      (login) =>
        `<li><b>${count(login.count)}</b> ${escapeHtml(login.user || "(no user)")}` +
        `${login.host ? ` from ${escapeHtml(login.host)}` : ""} <span class="sh-dim">on ${escapeHtml(login.database)} · last ${escapeHtml(stamp(new Date(login.last)))}</span></li>`
    )
    .join("");
  return (
    `<div class="sh-logins"><h4>Refused database logins <span>${count(digest.login_total)}</span></h4>` +
    `<ul>${rows}</ul></div>`
  );
}

function refusedHtml(state, source) {
  const window = currentWindow();
  let body;
  if (state.refusedLoading) {
    body = '<div class="skeleton sh-skel-line"></div><div class="skeleton sh-skel-line"></div>';
  } else if (state.refusedProblem) {
    body = `<p class="sh-problem">${messageHtml(state.refusedProblem)}</p>`;
  } else if (!state.refused) {
    body =
      `<p class="sh-quiet">Reads the newest requests answered 4xx or 5xx in ${escapeHtml(window.words)} ` +
      "and sums up which addresses sent them and what they asked for.</p>" +
      '<button type="button" class="btn btn-ghost btn-sm" data-act="refused">See who is refused</button>';
  } else {
    const digest = state.refused;
    if (!digest.total && !digest.login_total) {
      body = `<p class="sh-quiet">No request was answered 4xx or 5xx in ${escapeHtml(window.words)}.</p>`;
    } else {
      const reach = digest.capped
        ? `the newest ${count(digest.total)}, back to ${escapeHtml(stamp(new Date(digest.since)))}; older ones were not read`
        : `all of ${escapeHtml(window.words)}`;
      const tags = digest.tags
        .map(
          ([tag, times]) =>
            `<span class="sh-tag" data-hint="${escapeHtml(TAGS[tag] || tag)}">${escapeHtml(tag)} ×${times}</span>`
        )
        .join("");
      body =
        `<p class="sh-reach"><b>${count(digest.total)}</b> refused requests <span class="sh-dim">(${reach})</span></p>` +
        `<p class="sh-mix">${pairs(digest.statuses.slice(0, 6))}${tags ? ` ${tags}` : ""}</p>` +
        '<div class="sh-refused-cols">' +
        `<div><h4>Addresses <span>${digest.offenders.length} most refused</span></h4><ul class="sh-off-list">${offendersHtml(digest, source)}</ul></div>` +
        `<div><h4>Paths <span>${digest.targets.length} most asked for</span></h4><ul class="sh-off-list">${targetsHtml(digest)}</ul></div>` +
        "</div>" +
        loginsHtml(digest) +
        '<button type="button" class="sh-more" data-act="refused">Read again</button>';
    }
  }
  return `<section class="sh-extra sh-who"><h3 class="sh-extra-title">Who is refused<span>${escapeHtml(window.words)}</span></h3>${body}</section>`;
}

function skeletonHtml() {
  const row = '<div class="skeleton sh-skel-row"></div>';
  return `<div class="sh-layers">${row.repeat(4)}</div>`;
}

function projectHtml(source) {
  const state = project(source.id);
  const folded = stored(FOLDED_KEY, []).includes(source.id);
  const place = source.config?.project || "";
  // the two lanes of the top of the view, counted apart here too
  const signals = state.overview?.signals || [];
  const waiting = openings(state);
  const worst = (items) =>
    items.some((item) => item.level === "alert") ? "alert" : items[0]?.level || "";
  const summary = state.overview ? projectSummary(state.overview) : "";
  let body;
  if (state.overview) {
    const empty = !state.overview.surfaces.length;
    body =
      (state.problem ? `<p class="sh-problem">${messageHtml(state.problem)}</p>` : "") +
      exposureHtml(state) +
      (empty
        ? '<p class="sh-quiet">Nothing in this project reported traffic lately: no service, load balancer, protection policy or database was found.</p>' +
          (storageHtml(state)
            ? `<div class="sh-layers is-storage">${storageHtml(state)}</div>`
            : "")
        : mapShown()
          ? mapViewHtml(state)
          : `<div class="sh-layers">${layersHtml(state)}</div>`) +
      `<div class="sh-extras">${changesHtml(state)}${refusedHtml(state, source)}</div>`;
  } else if (state.problem) {
    body = `<p class="sh-problem">${messageHtml(state.problem)}</p>`;
  } else {
    body = skeletonHtml();
  }
  return (
    `<section class="sh-project${folded ? " is-folded" : ""}${state.loading ? " is-loading" : ""}" data-source="${escapeHtml(source.id)}">` +
    '<header class="sh-project-head">' +
    `<button type="button" class="sh-fold" data-act="fold" aria-expanded="${!folded}" aria-label="${folded ? "Show" : "Hide"} ${escapeHtml(source.name)}"></button>` +
    `<h2 class="sh-project-name">${escapeHtml(source.name)}</h2>` +
    `${place && place !== source.name ? `<span class="sh-project-id">${escapeHtml(place)}</span>` : ""}` +
    `${signals.length ? `<span class="sh-flag is-${worst(signals)}">${LEVEL_MARK[worst(signals)]} ${signals.length} standing out</span>` : ""}` +
    `${waiting.length ? `<span class="sh-flag is-${worst(waiting)}">${LEVEL_MARK[worst(waiting)]} ${waiting.length} to decide</span>` : ""}` +
    `<span class="sh-project-sum">${escapeHtml(summary)}</span>` +
    "</header>" +
    `<div class="sh-project-body">${body}</div>` +
    "</section>"
  );
}

function renderProject(source) {
  const container = document.getElementById("shield-projects");
  const holder = document.createElement("div");
  holder.innerHTML = projectHtml(source);
  const node = holder.firstElementChild;
  const old = container.querySelector(`[data-source="${CSS.escape(source.id)}"]`);
  if (old) old.replaceWith(node);
  else container.appendChild(node);
  const state = project(source.id);
  if (state.overview) wireSparks(node, state.overview);
}

// ----- the top of the view ---------------------------------------------------------

// What stands out and what waits for a decision (shield-incidents.js).
function renderSignals() {
  incidents?.render(document.getElementById("shield-signals"));
}

function renderHead() {
  const sub = document.getElementById("shield-sub");
  const read = sources.map((source) => project(source.id).overview).filter(Boolean);
  const legend = document.getElementById("shield-legend");
  legend.hidden = !read.length;
  if (!read.length) {
    sub.textContent = sources.length ? "reading…" : "";
    return;
  }
  const surfaces = read.reduce((sum, overview) => sum + overview.surfaces.length, 0);
  const end = new Date(Math.max(...read.map((overview) => new Date(overview.end).getTime())));
  const window = currentWindow();
  const seasons = window.key === "7d" ? "4 weeks" : "7 days";
  sub.textContent =
    `${sources.length} project${sources.length === 1 ? "" : "s"} · ${surfaces} surfaces · up to ${clock(end)} · ` +
    `compared with ${window.same} of the previous ${seasons}`;
  legend.innerHTML =
    ["ok", "client_error", "server_error", "blocked", "connections"]
      .map(
        (measure) =>
          `<span class="sh-key"><i class="sh-dot sh-${measure}"></i>${escapeHtml(MEASURES[measure])}</span>`
      )
      .join("") +
    '<span class="sh-key"><b class="sh-mark is-key"></b>failed connections</span>' +
    '<span class="sh-key sh-dim">each row on its own scale</span>';
}

function renderMode() {
  document.getElementById("shield-mode").innerHTML = MODES.map(
    (item) =>
      `<button type="button" data-mode="${item.key}" aria-pressed="${item.key === mode}" ` +
      `data-hint="${item.hint}" data-hint-sub="${item.sub}">${item.label}</button>`
  ).join("");
}

function chooseMode(key) {
  if (key === mode || !MODES.some((item) => item.key === key)) return;
  mode = key;
  store(MODE_KEY, key);
  renderMode();
  for (const source of sources) renderProject(source);
}

function renderWindow() {
  document.getElementById("shield-window").innerHTML = WINDOWS.map(
    (item) =>
      `<button type="button" data-window="${item.key}" aria-pressed="${item.key === windowKey}">${item.label}</button>`
  ).join("");
}

function renderBell() {
  const button = document.getElementById("shield-bell-btn");
  const on = notifier.setting(NOTIFY_ID) !== null;
  button.hidden = !notificationsSupported();
  button.classList.toggle("is-on", on);
  button.setAttribute("aria-pressed", String(on));
  button.innerHTML = `${bellIcon(13)} ${on ? "Alerts notify" : "Notify alerts"}`;
  button.dataset.hint = on ? "Desktop notifications are on" : "Notify on the desktop";
  button.dataset.hintSub = on
    ? "A new alert in the last hour is announced, also while this tab is in the background. Click to turn off."
    : "Announces a new alert in the last hour of any project, also while this tab is in the background.";
}

function renderAll() {
  document.getElementById("shield-empty").hidden = sources.length > 0;
  // projects there are, all of them with the Shield off: lead to the switch
  const muted = sources.length === 0 && getSources().length > 0;
  document.getElementById("shield-empty-title").textContent = muted
    ? "The Shield is off for every project"
    : "Nothing to watch yet";
  document.getElementById("shield-empty-text").textContent = muted
    ? "Turn Shield on for a project to watch what it exposes to the internet and who gets in."
    : "The Shield watches what your projects expose to the internet and who gets in.";
  document.getElementById("shield-empty-btn").textContent = muted
    ? "Open projects"
    : "Add a project";
  document.querySelector("#view-shield .view-actions").hidden = sources.length === 0;
  const container = document.getElementById("shield-projects");
  const wanted = new Set(sources.map((source) => source.id));
  for (const node of [...container.children]) {
    if (!wanted.has(node.dataset.source)) node.remove();
  }
  for (const source of sources) renderProject(source);
  // the sources are listed by name: keep the blocks in that order
  for (const source of sources) {
    container.appendChild(container.querySelector(`[data-source="${CSS.escape(source.id)}"]`));
  }
  renderHead();
  renderSignals();
}

// ----- reading ------------------------------------------------------------------------

async function loadOverview(source, round) {
  const state = project(source.id);
  state.loading = true;
  renderProject(source);
  try {
    const overview = await api.shieldOverview(source.id, windowKey);
    if (round !== rounds) return;
    state.overview = overview;
    state.problem = "";
  } catch (error) {
    if (round !== rounds) return;
    state.problem = error.message; // an earlier reading stays on screen under it
  }
  state.loading = false;
  renderProject(source);
  renderHead();
  renderSignals();
  if (round === rounds && !state.problem) {
    refreshBehind(source);
    loadVerdicts(source);
  }
}

// What one surface was asked for and by whom, for the measure picked. A
// reading already on screen stays there while the next one is on its way.
async function loadBehind(source, traffic, measure) {
  const state = project(source.id);
  const key = surfaceKey(traffic.surface);
  const asked = windowKey;
  state.behind ??= new Map();
  const before = state.behind.get(key);
  const entry = {
    measure,
    loading: true,
    problem: "",
    untold: "",
    report: before?.measure === measure ? before.report : null,
  };
  state.behind.set(key, entry);
  renderProject(source);
  loadDeploys(source, traffic);
  try {
    const report = await api.shieldBehind(source.id, traffic.surface, measure, asked);
    if (state.behind.get(key) !== entry || asked !== windowKey) return;
    entry.report = report;
  } catch (error) {
    if (state.behind.get(key) !== entry) return;
    entry.report = null;
    // a 422 is the backend saying the logs cannot tell this surface apart
    if (error.status === 422) entry.untold = error.message;
    else entry.problem = error.message;
  }
  entry.loading = false;
  renderProject(source);
}

const verdictKey = (signal) => `${surfaceKey(signal.surface)}|${signal.kind}`;

// The order of the top of the view, for {signal, overview}: alerts first, then
// what is still going, then what began last.
function byUrgency(a, b) {
  const rank = { alert: 0, watch: 1 };
  const began = ({ signal, overview }) =>
    signal.since === null || signal.since === undefined
      ? 0
      : bucketTime(overview, signal.since).getTime();
  return (
    rank[a.signal.level] - rank[b.signal.level] ||
    Number(b.signal.ongoing) - Number(a.signal.ongoing) ||
    began(b) - began(a)
  );
}

// The stretch a signal stands out in, as `/behind` takes it: the newest
// requests of the whole window may all have come after it. {} when unknown.
function stretchOf(signal, overview) {
  if (signal.since === null || signal.since === undefined) return {};
  return {
    since: bucketTime(overview, signal.since).toISOString(),
    until: signal.ongoing ? overview.end : bucketTime(overview, signal.until + 1).toISOString(),
  };
}

// What is behind the signals of a project, read unasked for the top of the
// view: the first `VERDICTS_MAX` it shows whose requests can be read. A reading
// already there stays on screen while the next one is on its way.
function loadVerdicts(source) {
  const state = project(source.id);
  const kept = state.verdicts || new Map();
  state.verdicts = new Map();
  const wanted = state.overview.signals
    .filter(
      (signal) =>
        signal.kind in SIGNAL_MEASURE && signal.surface.role !== "database" && !signal.surface.scope
    )
    .map((signal) => ({ signal, overview: state.overview }))
    .sort(byUrgency)
    .slice(0, VERDICTS_MAX)
    .map((item) => item.signal);
  for (const signal of wanted) loadVerdict(source, signal, kept.get(verdictKey(signal)));
  if (wanted.length) renderSignals();
}

async function loadVerdict(source, signal, before) {
  const state = project(source.id);
  const key = verdictKey(signal);
  const asked = windowKey;
  const measure = SIGNAL_MEASURE[signal.kind];
  const stretch = stretchOf(signal, state.overview);
  const entry = { ...before, loading: true, problem: "" };
  state.verdicts.set(key, entry);
  const current = () => state.verdicts?.get(key) === entry && asked === windowKey;
  const deploysOf = (surface) => {
    const traffic = state.overview.surfaces.find(
      (item) => surfaceKey(item.surface) === surfaceKey(surface)
    );
    if (traffic) loadDeploys(source, traffic);
  };
  try {
    entry.report = await api.shieldBehind(source.id, signal.surface, measure, asked, stretch);
    entry.untold = "";
    entry.rival = null;
    if (current()) deploysOf(signal.surface);
  } catch (error) {
    entry.report = null;
    if (error.status === 422) {
      // its own requests cannot be read: the busiest service of the stretch is read instead
      entry.untold = error.message;
      const rival = sameStretch(state, signal)[0]?.surface;
      if (current()) renderSignals();
      try {
        entry.rival = rival
          ? await api.shieldBehind(source.id, rival, measure, asked, stretch)
          : null;
        if (rival && current()) deploysOf(rival);
      } catch {
        entry.rival = null; // the services are still named: their rows say why
      }
    } else {
      entry.problem = error.message;
    }
  }
  entry.loading = false;
  if (current()) renderSignals();
}

// The deploys of one service over the window, read once per window: the
// logs view's own reading, asked for what the shield calls the same thing.
async function loadDeploys(source, traffic) {
  const { surface } = traffic;
  if (!DEPLOYED.has(surface.platform)) return;
  const state = project(source.id);
  const key = surfaceKey(surface);
  state.deploys ??= new Map();
  const asked = windowKey;
  const kept = state.deploys.get(key);
  if (kept?.window === asked && Date.now() - kept.at < STALE_MS) return;
  const entry = {
    window: asked,
    at: Date.now(),
    items: kept?.window === asked ? kept.items : null,
  };
  state.deploys.set(key, entry);
  try {
    entry.items = await api.deploys({
      source_id: source.id,
      targets: [{ platform: surface.platform, name: surface.name }],
      start: state.overview.start,
      end: new Date().toISOString(),
    });
  } catch (error) {
    entry.items = null;
    entry.problem = error.message;
  }
  if (state.deploys.get(key) !== entry) return;
  renderProject(source);
  renderSignals(); // an incident names the deploy that came just before it
}

// After a refresh: the open rows that are being looked into are read again,
// and an open row that began to stand out is looked into unasked.
function refreshBehind(source) {
  const state = project(source.id);
  for (const traffic of state.overview.surfaces) {
    const key = surfaceKey(traffic.surface);
    if (!state.open.has(key)) continue;
    const measure = state.behind?.get(key)?.measure ?? flaggedMeasure(state, traffic.surface);
    if (measure !== undefined) loadBehind(source, traffic, measure);
  }
}

// Opening a row that stands out reads what is behind it right away.
function lookIntoOpened(source, key) {
  const state = project(source.id);
  const traffic = state.overview?.surfaces.find((item) => surfaceKey(item.surface) === key);
  if (!traffic || state.behind?.has(key)) return;
  const measure = flaggedMeasure(state, traffic.surface);
  if (measure !== undefined) loadBehind(source, traffic, measure);
}

async function loadChanges(source, round) {
  const state = project(source.id);
  try {
    const changes = await api.shieldChanges(source.id);
    if (round !== rounds) return;
    state.changes = changes;
    state.changesProblem = "";
  } catch (error) {
    if (round !== rounds) return;
    state.changesProblem = error.message;
  }
  renderProject(source);
}

// What reaches the services by their own address; read with every refresh,
// since a row's chip and the note under the policies depend on it.
async function loadDirect(source, round) {
  const state = project(source.id);
  const asked = windowKey;
  try {
    const digest = await api.shieldDirect(source.id, asked);
    if (round !== rounds || asked !== windowKey) return;
    state.direct = digest;
    state.directProblem = "";
  } catch (error) {
    if (round !== rounds) return;
    state.direct = null;
    state.directProblem = error.message;
  }
  renderProject(source);
}

// How each service lets requests in: it changes rarely and the backend keeps
// it for minutes, so asking with every refresh costs nothing.
async function loadDoors(source, round) {
  const state = project(source.id);
  const asked = windowKey;
  try {
    const entrances = await api.shieldDoors(source.id, asked);
    if (round !== rounds || asked !== windowKey) return;
    state.doors = entrances.doors;
    state.routes = entrances.routes;
    state.routesUnread = entrances.unread;
    state.policies = entrances.policies || [];
    state.exposure = entrances.changes;
    state.doorsProblem = "";
  } catch (error) {
    if (round !== rounds) return;
    state.doorsProblem = error.message;
  }
  renderProject(source);
  renderSignals();
}

// Takes what the named doors and routes let in now as accepted.
async function acceptChanges(source, keys) {
  const state = project(source.id);
  if (!keys.length || state.accepting) return;
  state.accepting = true;
  state.acceptProblem = "";
  renderProject(source);
  renderSignals();
  try {
    state.exposure = (await api.shieldAccept(source.id, keys)).changes;
  } catch (error) {
    state.acceptProblem = error.message;
  }
  state.accepting = false;
  renderProject(source);
  renderSignals();
  refreshStanding();
}

async function loadStores(source, round) {
  const state = project(source.id);
  try {
    const stores = await api.shieldStores(source.id);
    if (round !== rounds) return;
    state.stores = stores;
    state.storesProblem = "";
  } catch (error) {
    if (round !== rounds) return;
    state.storesProblem = error.message; // a list already on screen stays under it
  }
  renderProject(source);
}

// Who read the buckets over the window; the answer also carries the changes
// still waiting, its new readers among them.
async function loadReaders(source, round) {
  const state = project(source.id);
  const asked = windowKey;
  try {
    const found = await api.shieldReaders(source.id, asked);
    if (round !== rounds || asked !== windowKey) return;
    state.readers = found;
    state.exposure = found.changes;
    state.readersProblem = "";
  } catch (error) {
    if (round !== rounds) return;
    state.readers = null;
    state.readersProblem = error.message;
  }
  renderProject(source);
  renderSignals();
}

async function loadRefused(source) {
  const state = project(source.id);
  const asked = windowKey;
  state.refusedLoading = true;
  renderProject(source);
  try {
    const digest = await api.shieldRefused(source.id, asked);
    if (asked !== windowKey) return;
    state.refused = digest;
    state.refusedProblem = "";
  } catch (error) {
    state.refused = null;
    state.refusedProblem = error.message;
  } finally {
    state.refusedLoading = false;
    renderProject(source);
  }
}

// Every project on screen, each drawn as soon as its own answer arrives.
async function refresh() {
  const round = ++rounds;
  lastRefresh = Date.now();
  setBusy(true);
  await Promise.all(
    sources.flatMap((source) => [
      loadOverview(source, round),
      loadChanges(source, round),
      loadDirect(source, round),
      loadDoors(source, round),
      loadStores(source, round),
      loadReaders(source, round),
    ])
  );
  if (round === rounds) setBusy(false);
}

function setBusy(busy) {
  const button = document.getElementById("shield-refresh-btn");
  button.classList.toggle("is-busy", busy);
  button.disabled = busy;
}

// ----- the last hour, for the tab badge and the notifications ---------------------------

function renderBadge() {
  const badge = document.getElementById("shield-tab-badge");
  const alerts = standing.reduce((sum, item) => sum + item.alerts, 0);
  const watches = standing.reduce((sum, item) => sum + item.watches, 0);
  const total = alerts + watches;
  badge.hidden = total === 0;
  badge.textContent = String(alerts || watches);
  badge.classList.toggle("is-warn", alerts === 0);
  const opened = standing.reduce((sum, item) => sum + item.exposure.length, 0);
  const more = opened ? `${plural(opened, "opening", "openings")} you have not accepted` : "";
  const above = total - opened;
  const traffic = above
    ? `${plural(above, "surface", "surfaces")} above the usual in the last hour`
    : "";
  badge.title = [more, traffic].filter(Boolean).join(", ");
  setBadgeCount("shield", alerts);
}

// An alert is announced once: the mark holds the alerts already told, and an
// alert that went away and came back is told again.
function announceAlerts() {
  const current = standing.flatMap((item) =>
    item.signals
      .filter((signal) => signal.level === "alert")
      .map((signal) => ({
        id: `${item.source_id}|${surfaceKey(signal.surface)}|${signal.kind}`,
        signal,
        item,
      }))
  );
  // an opening is told once per time it was noticed
  for (const item of standing) {
    for (const change of item.exposure.filter((found) => found.level === "alert")) {
      current.push({
        id: `${item.source_id}|exposure|${change.key}|${change.noticed_at}`,
        change,
        item,
      });
    }
  }
  const told = new Set(notifier.mark(NOTIFY_ID) || []);
  const fresh = current.filter((alert) => !told.has(alert.id));
  notifier.setMark(
    NOTIFY_ID,
    current.map((alert) => alert.id)
  );
  const watching = visible && !document.hidden;
  if (!fresh.length || watching || notifier.setting(NOTIFY_ID) === null) return;
  const { signal, change, item } = fresh[0];
  const source = sources.find((candidate) => candidate.id === item.source_id);
  const more = fresh.length > 1 ? ` (+${fresh.length - 1} more)` : "";
  const body = change
    ? `${entranceWords(change.entrance)}: ${changeWords(change).join("; ")}`
    : `${platformLabel(signal.surface.platform)} ${signal.surface.name}: ${signalText(signal)}`;
  notifier.show(
    NOTIFY_ID,
    {
      title: `Shield: ${source?.name || "a project"}${more}`,
      body,
      icon: "/icons/icon-192.png",
    },
    () => document.querySelector('.tab[data-view="shield"]')?.click()
  );
}

async function refreshStanding() {
  if (!sources.length) {
    standing = [];
    renderBadge();
    return;
  }
  try {
    standing = await api.shieldStanding();
  } catch {
    return; // the badge keeps what it had; the view says why when opened
  }
  renderBadge();
  announceAlerts();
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

function focusSurface(sourceId, key) {
  const source = sources.find((item) => item.id === sourceId);
  if (!source) return;
  const folded = stored(FOLDED_KEY, []).filter((id) => id !== sourceId);
  store(FOLDED_KEY, folded);
  if (key.startsWith("storage|")) {
    focusStore(source, key);
    return;
  }
  if (key.startsWith("reader|")) {
    focusReader(source, key);
    return;
  }
  project(sourceId).open.add(key);
  renderProject(source);
  lookIntoOpened(source, key);
  const row = document.querySelector(
    `.sh-project[data-source="${CSS.escape(sourceId)}"] .sh-row[data-key="${CSS.escape(key)}"]`
  );
  if (!row) return;
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  row.scrollIntoView({ block: "center", behavior: calm ? "auto" : "smooth" });
  row.classList.add("is-flash");
  row.querySelector(".sh-row-main").focus({ preventScroll: true });
}

// A bucket has no row: its line in the storage layer opens instead.
function focusStore(source, key) {
  const state = project(source.id);
  state.storeOpen ??= new Set();
  state.storeOpen.add(key);
  renderProject(source);
  const line = document.querySelector(
    `.sh-project[data-source="${CSS.escape(source.id)}"] .sh-store[data-key="${CSS.escape(key)}"]`
  );
  if (!line) return;
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  line.scrollIntoView({ block: "center", behavior: calm ? "auto" : "smooth" });
  line.classList.add("is-flash");
  line.querySelector(".sh-store-main").focus({ preventScroll: true });
}

// A reader has no row either: its line among the readers opens.
function focusReader(source, key) {
  const state = project(source.id);
  state.readerOpen ??= new Set();
  state.readerOpen.add(key);
  renderProject(source);
  const line = document.querySelector(
    `.sh-project[data-source="${CSS.escape(source.id)}"] .sh-reader[data-key="${CSS.escape(key)}"]`
  );
  if (!line) return;
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  line.scrollIntoView({ block: "center", behavior: calm ? "auto" : "smooth" });
  line.classList.add("is-flash");
  line.querySelector(".sh-store-main").focus({ preventScroll: true });
}

function toggleRow(row) {
  const section = row.closest(".sh-project");
  const source = sources.find((item) => item.id === section.dataset.source);
  const state = project(source.id);
  const key = row.dataset.key;
  if (state.open.has(key)) state.open.delete(key);
  else state.open.add(key);
  renderProject(source);
  if (state.open.has(key)) lookIntoOpened(source, key);
  document
    .querySelector(
      `.sh-project[data-source="${CSS.escape(source.id)}"] .sh-row[data-key="${CSS.escape(key)}"] .sh-row-main`
    )
    ?.focus({ preventScroll: true });
}

function onProjectsClick(event) {
  const section = event.target.closest(".sh-project");
  if (!section || event.target.closest("a")) return;
  const source = sources.find((item) => item.id === section.dataset.source);
  if (!source) return;
  const act = event.target.closest("[data-act]")?.dataset.act;
  if (act === "add-project") {
    openSourceModal(null, { project: event.target.closest("[data-place]").dataset.place });
    return;
  }
  if (act === "shield-on") {
    const known = sourceById(event.target.closest("[data-project]").dataset.project);
    if (known) setFeature(known, "shield", true); // the view follows `sources:change`
    return;
  }
  if (act === "fold") {
    const folded = new Set(stored(FOLDED_KEY, []));
    if (folded.has(source.id)) folded.delete(source.id);
    else folded.add(source.id);
    store(FOLDED_KEY, [...folded]);
    renderProject(source);
    return;
  }
  if (act === "changes-all") {
    const state = project(source.id);
    state.changesAll = !state.changesAll;
    renderProject(source);
    return;
  }
  if (act === "refused") {
    loadRefused(source);
    return;
  }
  if (act === "store") {
    const state = project(source.id);
    const { key } = event.target.closest("[data-key]").dataset;
    state.storeOpen ??= new Set();
    if (state.storeOpen.has(key)) state.storeOpen.delete(key);
    else state.storeOpen.add(key);
    renderProject(source);
    document
      .querySelector(
        `.sh-project[data-source="${CSS.escape(source.id)}"] .sh-store[data-key="${CSS.escape(key)}"] .sh-store-main`
      )
      ?.focus({ preventScroll: true });
    return;
  }
  if (act === "stores-all") {
    const state = project(source.id);
    state.storesAll = !state.storesAll;
    renderProject(source);
    return;
  }
  if (act === "reader") {
    const state = project(source.id);
    const { key } = event.target.closest("[data-key]").dataset;
    state.readerOpen ??= new Set();
    if (state.readerOpen.has(key)) state.readerOpen.delete(key);
    else state.readerOpen.add(key);
    renderProject(source);
    document
      .querySelector(
        `.sh-project[data-source="${CSS.escape(source.id)}"] .sh-reader[data-key="${CSS.escape(key)}"] .sh-store-main`
      )
      ?.focus({ preventScroll: true });
    return;
  }
  if (act === "readers-all") {
    const state = project(source.id);
    state.readersAll = !state.readersAll;
    renderProject(source);
    return;
  }
  if (act === "accept") {
    acceptChanges(source, [event.target.closest("[data-change]").dataset.change]);
    return;
  }
  if (act === "accept-all") {
    acceptChanges(
      source,
      settling(project(source.id)).map((change) => change.key)
    );
    return;
  }
  if (act === "jump") {
    focusSurface(source.id, event.target.closest("[data-key]").dataset.key);
    return;
  }
  if (act === "follow") {
    addressPanel.open(event.target.closest("[data-address]").dataset.address);
    return;
  }
  if (act === "node") {
    // a node of the map opens its row under the map, or closes it
    const state = project(source.id);
    const { key } = event.target.closest("[data-key]").dataset;
    if (state.open.has(key)) {
      state.open.delete(key);
      renderProject(source);
    } else {
      focusSurface(source.id, key);
    }
    return;
  }
  if (act === "judge") {
    const state = project(source.id);
    const row = event.target.closest(".sh-row");
    const traffic = state.overview.surfaces[Number(row.dataset.surface)];
    const { kind } = event.target.closest("[data-kind]").dataset;
    const key = judgedKey(traffic.surface, kind);
    state.judgedFlip ??= new Set();
    if (state.judgedFlip.has(key)) state.judgedFlip.delete(key);
    else state.judgedFlip.add(key);
    renderProject(source);
    document
      .querySelector(
        `.sh-project[data-source="${CSS.escape(source.id)}"] .sh-row[data-key="${CSS.escape(row.dataset.key)}"] [data-act="judge"][data-kind="${CSS.escape(kind)}"]`
      )
      ?.focus({ preventScroll: true });
    return;
  }
  if (act === "behind") {
    const row = event.target.closest(".sh-row");
    const traffic = project(source.id).overview.surfaces[Number(row.dataset.surface)];
    const { measure } = event.target.closest("[data-measure]").dataset;
    loadBehind(source, traffic, measure);
    document // the project was drawn again: the button clicked is gone
      .querySelector(
        `.sh-project[data-source="${CSS.escape(source.id)}"] .sh-row[data-key="${CSS.escape(row.dataset.key)}"] [data-measure="${measure}"]`
      )
      ?.focus({ preventScroll: true });
    return;
  }
  const main = event.target.closest(".sh-row-main");
  if (main) toggleRow(main.closest(".sh-row"));
}

function chooseWindow(key) {
  if (key === windowKey || !WINDOWS.some((item) => item.key === key)) return;
  windowKey = key;
  store(WINDOW_KEY, key);
  renderWindow();
  // what was read for the other window says nothing about this one
  for (const source of sources) {
    const state = project(source.id);
    const again = Boolean(state.refused);
    state.direct = null;
    state.readers = null;
    state.refused = null;
    state.refusedProblem = "";
    state.verdicts = null;
    // the measures picked stay picked; their readings are of the other window
    for (const entry of state.behind?.values() || []) entry.report = null;
    if (again) loadRefused(source);
  }
  poller?.ran();
  refresh();
  addressPanel.windowChanged();
}

async function toggleBell() {
  if (notifier.setting(NOTIFY_ID) !== null) {
    notifier.disable(NOTIFY_ID);
    toast("Shield alerts no longer notify");
  } else {
    const told = standing.flatMap((item) =>
      item.signals
        .filter((signal) => signal.level === "alert")
        .map((signal) => `${item.source_id}|${surfaceKey(signal.surface)}|${signal.kind}`)
    );
    const result = await notifier.enable(NOTIFY_ID, true, told);
    if (result === "on") toast("A new shield alert will notify on the desktop", "success");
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

// The projects the Shield watches, from the list sources.js keeps.
function takeSources() {
  sources = sourcesFor("shield");
  for (const id of [...projects.keys()]) {
    if (!sources.some((source) => source.id === id)) projects.delete(id);
  }
  renderAll();
  poller?.schedule();
}

export async function initShield() {
  const view = document.getElementById("view-shield");
  const saved = stored(WINDOW_KEY, windowKey);
  if (WINDOWS.some((item) => item.key === saved)) windowKey = saved;
  renderWindow();
  if (MODES.some((item) => item.key === stored(MODE_KEY, mode))) mode = stored(MODE_KEY, mode);
  shieldMap = createShieldMap({
    surfaceKey,
    platformLabel,
    count,
    doorOf,
    doorChip,
    flagHtml,
    guarded,
    directOf,
    routesRead,
    hasProtection,
    shiftChip,
    shiftLevel,
  });
  renderMode();
  renderBell();
  setupTooltips(view);
  shieldMap.wire(document.getElementById("shield-projects"));
  document.getElementById("shield-mode").addEventListener("click", (event) => {
    const button = event.target.closest("[data-mode]");
    if (button) chooseMode(button.dataset.mode);
  });
  // a map is drawn for one width: draw it again when the room changes
  let resized = 0;
  window.addEventListener("resize", () => {
    clearTimeout(resized);
    resized = setTimeout(() => {
      if (visible && mode === "map" && mapRoom() !== mapWidth) renderAll();
    }, 150);
  });

  document.getElementById("shield-window").addEventListener("click", (event) => {
    const button = event.target.closest("[data-window]");
    if (button) chooseWindow(button.dataset.window);
  });
  document.getElementById("shield-refresh-btn").addEventListener("click", () => {
    poller?.ran();
    refreshStanding();
    refresh();
  });
  document.getElementById("shield-bell-btn").addEventListener("click", toggleBell);
  addressPanel = createAddressPanel({
    sources: () => sources,
    window: currentWindow,
    count,
    clock,
    stamp,
    sparkHtml,
    tagChips,
    pairs,
    platformLabel,
    explorerUrl,
  });
  document.getElementById("shield-trace-btn").addEventListener("click", () => addressPanel.open());
  incidents = createIncidents({
    sources: () => sources,
    project,
    window: currentWindow,
    count,
    plural,
    stamp,
    times,
    surfaceKey,
    surfaceWords,
    sinceText,
    bucketTime,
    safeUrl,
    behindVerdict,
    verdictKey,
    byUrgency,
    sameStretch,
    nearDeploy,
    readersOf,
    storesWords,
    openings,
    shiftWord,
    changeRow,
    changeWords,
    entranceWords,
    focusSurface,
    accept: (sourceId, keys) => {
      const source = sources.find((item) => item.id === sourceId);
      if (source) acceptChanges(source, keys);
    },
    follow: (address) => addressPanel.open(address),
    LEVEL_MARK,
    SIGNALS,
    SIGNAL_MEASURE,
    BEHIND_LABEL,
    KIND_MEASURE,
    REQUEST_STACK,
    READER_KINDS,
    ACCEPT_HINT,
  });
  document.getElementById("shield-empty-btn").addEventListener("click", () => {
    if (getSources().length) openProjects();
    else openSourceModal();
  });
  const list = document.getElementById("shield-projects");
  list.addEventListener("click", onProjectsClick);
  list.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const main = event.target.closest(".sh-row-main");
    if (!main || event.target !== main) return;
    event.preventDefault();
    toggleRow(main.closest(".sh-row"));
  });
  list.addEventListener("animationend", (event) => event.target.classList.remove("is-flash"));
  incidents.wire(document.getElementById("shield-signals"));

  document.addEventListener("view:change", (event) => {
    visible = event.detail === "shield";
    if (!visible) addressPanel.close();
    // drawn while the view was hidden, the maps had no room to measure
    if (visible && mode === "map" && mapRoom() !== mapWidth) renderAll();
    if (visible && sources.length && Date.now() - lastRefresh > STALE_MS) refresh();
  });
  // a project added, renamed, removed or turned off for the Shield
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
    line: document.getElementById("shield-poll-line"),
    what: () => "Shield: traffic against the usual",
    state: pollState,
    run: round,
    menu: {
      choices: () => everyChoices,
      current: () => every,
      choose: async (seconds) => {
        try {
          every = (await api.saveSettings({ shield_every: seconds })).shield_every;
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
    every = settings.shield_every;
    everyChoices = settings.every_choices.shield_every;
  } catch {
    /* settings unavailable: stay live, at the default pace */
  }
  takeSources();
  if (polling) refreshStanding();
}
