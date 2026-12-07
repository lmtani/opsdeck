// Shield view: what faces the internet in each log source's project, drawn
// outside-in (protection, gateways, services, databases), with what stands
// out against the usual, the changes to access and defenses, and who is
// being refused. The backend decides what a signal is; this module draws.

import { api } from "./api.js";
import { setBadgeCount } from "./badge.js";
import { bellIcon, gateIcon, globeIcon, keyIcon, personIcon } from "./icons.js";
import { createNotifier, notificationsBlocked, notificationsSupported } from "./notifications.js";
import { createPoller } from "./poller.js";
import { createAddressPanel } from "./shield-address.js";
import { setupTooltips, tooltipContent } from "./tooltip.js";
import { escapeHtml, LOCALE, messageHtml, toast } from "./ui.js";

const WINDOW_KEY = "opsdeck.shield.window";
const FOLDED_KEY = "opsdeck.shield.folded";
const STALE_MS = 60_000; // the backend keeps a reading this long
const CHANGES_SHOWN = 8;

const WINDOWS = [
  { key: "1h", label: "1 h", words: "the last hour", same: "the same hour", explorer: "PT1H" },
  {
    key: "6h",
    label: "6 h",
    words: "the last 6 hours",
    same: "the same 6 hours",
    explorer: "PT6H",
  },
  { key: "24h", label: "24 h", words: "the last 24 hours", same: "the same day", explorer: "P1D" },
  { key: "7d", label: "7 d", words: "the last 7 days", same: "the week", explorer: "P7D" },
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
let polling = true;
let every = 300;
let everyChoices = [300];
let poller = null;
let visible = false;
let rounds = 0;
let lastRefresh = 0;
let standing = [];
let addressPanel = null;
// per source id: {overview, problem, loading, changes, changesProblem,
// changesAll, refused, refusedProblem, refusedLoading, open: Set of surface keys}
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
  const reach = REACH[door.reach] ? ` ${REACH[door.reach]}` : "";
  return (
    `<span class="sh-door${face.exposed ? " is-exposed" : ""}" data-hint="${face.title}" ` +
    `data-hint-sub="${escapeHtml(face.text + reach)}">${face.icon(12)}${face.word}</span>`
  );
}

// The opened row says it in full.
function doorHtml(state, surface) {
  if (surface.role !== "service") return "";
  const door = doorOf(state, surface);
  let body;
  if (door) {
    const face = doorFace(door);
    const reach = REACH[door.reach] || "";
    body = face
      ? `<p class="sh-door-line${face.exposed ? " is-exposed" : ""}">${face.icon(14)}<b>${face.title}</b></p>` +
        `<p class="sh-note">${escapeHtml(face.text)} ${reach}</p>`
      : `<p class="sh-note">Could not read it: ${messageHtml(door.detail)} ${reach}</p>`;
  } else if (state.doorsProblem) {
    body = `<p class="sh-note">Could not read it: ${messageHtml(state.doorsProblem)}</p>`;
  } else {
    return "";
  }
  return `<div class="sh-door-card"><h4>Who gets in</h4>${body}</div>`;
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
  const watch = direct.answered > 0 && !guarded(door) && hasProtection(state.overview);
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
function directVerdict(state, direct, door) {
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
    hasProtection(state.overview) && !fenced(door)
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

function rowHtml(traffic, index, state, signals) {
  const { surface } = traffic;
  const key = surfaceKey(surface);
  const open = state.open.has(key);
  const level = signals.find((signal) => surfaceKey(signal.surface) === key)?.level || "";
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
    `${surface.role === "service" ? doorChip(state, surface) : ""}${directChip(state, surface)}</span></span>` +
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
  const verdict = directVerdict(state, direct, doorOf(state, surface));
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
    `<div class="sh-charts">${charts}</div>` +
    `<div class="sh-detail-side">${measuresHtml(traffic)}` +
    `<p class="sh-note">Usually is the median of ${escapeHtml(window.same)} over the previous ${seasons}. ` +
    `Each chart has its own scale.</p>${doorHtml(state, traffic.surface)}</div>` +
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
  return ROLES.map(({ role, label }) => {
    const rows = overview.surfaces
      .map((traffic, index) => ({ traffic, index }))
      .filter(({ traffic }) => traffic.surface.role === role)
      .sort((a, b) => weight(b.traffic) - weight(a.traffic));
    if (!rows.length && !(role === "protection" && hasFront)) return "";
    let body = rows.length
      ? rows.map(({ traffic, index }) => rowHtml(traffic, index, state, overview.signals)).join("")
      : '<p class="sh-gap">No protection policy reported traffic for this project: nothing here ' +
        "blocks a request before it reaches the services.</p>";
    if (role === "protection" && rows.length) body += aroundHtml(state);
    return (
      `<div class="sh-layer" data-role="${role}"><h3 class="sh-layer-name">${label}` +
      `${rows.length ? `<span>${rows.length}</span>` : ""}</h3><div class="sh-rows">${body}</div></div>`
    );
  }).join("");
}

// Under the policies: what never met them. A service that asks for an
// identity answered callers it knows, which is not a way around a policy.
function aroundHtml(state) {
  if (state.directProblem) {
    return `<p class="sh-gap">Could not read what reaches the services directly: ${messageHtml(state.directProblem)}</p>`;
  }
  if (!state.direct) return "";
  const jump = (service) =>
    `<button type="button" class="sh-jump" data-act="jump" data-key="${escapeHtml(surfaceKey(service.surface))}">${escapeHtml(service.surface.name)}</button>`;
  const answering = state.direct.services.filter((service) => service.answered > 0);
  const open = answering.filter((service) => !guarded(doorOf(state, service.surface)));
  const window = escapeHtml(currentWindow().words);
  if (open.length) {
    const answered = open.reduce((sum, service) => sum + service.answered, 0);
    return (
      `<p class="sh-gap is-watch"><b>${count(answered)} requests went around the protection</b> in ${window}: ` +
      `sent to the own address of ${open.map(jump).join(", ")}, they were answered without meeting a load balancer.</p>`
    );
  }
  const parts = [];
  if (!state.direct.capped) {
    // only a whole reading can say "nothing", and only of the services whose logs it read
    const services = state.overview.surfaces.map((traffic) => traffic.surface);
    const mine = services.some((surface) => surface.role === "service" && surface.scope)
      ? "the own address of a service of this project"
      : "a service's own address";
    parts.push(
      answering.length
        ? `Nothing unidentified went around these policies in ${window}: ${answering.map(jump).join(", ")} ` +
            `answered at ${answering.length === 1 ? "its" : "their"} own address, but only after asking who was calling.`
        : `Nothing went around these policies in ${window}: no request from outside was answered at ${mine}.`
    );
  }
  // a door left open is a way around whether or not somebody used it
  const exposed = state.overview.surfaces
    .map((traffic) => ({ surface: traffic.surface }))
    .filter(({ surface }) => {
      const door = doorOf(state, surface);
      return surface.role === "service" && door?.access === "open" && door.reach === "anywhere";
    });
  if (exposed.length) {
    const one = exposed.length === 1;
    parts.push(
      `${exposed.map(jump).join(", ")} can be reached around them${parts.length ? ", though" : ""}: ` +
        `${one ? "it answers at its" : "they answer at their"} own address, where the platform asks nobody who is calling.`
    );
  }
  return parts.length ? `<p class="sh-gap">${parts.join(" ")}</p>` : "";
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

function explorerUrl(source, expression) {
  if (source.kind !== "gcp") return "";
  return (
    "https://console.cloud.google.com/logs/query" +
    `;query=${encodeURIComponent(expression)}` +
    `;timeRange=${currentWindow().explorer}` +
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
        `(httpRequest.remoteIp=${literal} OR protoPayload.ip=${literal}) AND httpRequest.status>=400`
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
        `${where ? `<span class="sh-dim">${escapeHtml(where)}</span>` : ""}${tagChips(offender.tags)}` +
        `${offender.blocked ? `<span class="sh-dim">${count(offender.blocked)} blocked</span>` : ""}` +
        `${url ? `<a class="sh-out" href="${escapeHtml(url)}" target="_blank" rel="noopener" data-hint="Its refused requests in the Logs Explorer">logs ↗</a>` : ""}</span>` +
        `<span class="sh-off-sub">${pairs(offender.statuses.slice(0, 4))} · ${paths}</span>` +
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
  const signals = state.overview?.signals || [];
  const worst = signals[0]?.level || "";
  const summary = state.overview ? projectSummary(state.overview) : "";
  let body;
  if (state.overview) {
    const empty = !state.overview.surfaces.length;
    body =
      (state.problem ? `<p class="sh-problem">${messageHtml(state.problem)}</p>` : "") +
      (empty
        ? '<p class="sh-quiet">Nothing in this project reported traffic lately: no service, load balancer, protection policy or database was found.</p>'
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
    `${worst ? `<span class="sh-flag is-${worst}">${LEVEL_MARK[worst]} ${signals.length} standing out</span>` : ""}` +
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

function renderSignals() {
  const node = document.getElementById("shield-signals");
  const read = sources.map((source) => project(source.id)).filter((state) => state.overview);
  if (!read.length) {
    node.innerHTML = "";
    return;
  }
  const found = sources.flatMap((source) =>
    (project(source.id).overview?.signals || []).map((signal) => ({ signal, source }))
  );
  const rank = { alert: 0, watch: 1 };
  found.sort((a, b) => rank[a.signal.level] - rank[b.signal.level]);
  if (!found.length) {
    node.innerHTML =
      `<p class="sh-calm"><span class="sh-calm-mark">✓</span>Nothing stands out in ${escapeHtml(currentWindow().words)}: ` +
      "every surface is within what it usually sees.</p>";
    return;
  }
  node.innerHTML =
    `<h2 class="sh-signals-title">Standing out<span>${found.length}</span></h2><ul class="sh-signal-list">` +
    found
      .map(
        ({ signal, source }) =>
          `<li><button type="button" class="sh-signal is-${signal.level}" data-source="${escapeHtml(source.id)}" data-key="${escapeHtml(surfaceKey(signal.surface))}">` +
          `<span class="sh-level" aria-label="${signal.level}">${LEVEL_MARK[signal.level]}</span>` +
          `<span class="sh-signal-times">${escapeHtml(times(signal.observed, signal.usual))}</span>` +
          `<span class="sh-signal-what">${escapeHtml(signalText(signal))}` +
          `<span class="sh-signal-peak">highest lately ${count(signal.peak)}</span></span>` +
          `<span class="sh-signal-where">${escapeHtml(source.name)} › ${escapeHtml(surfaceWords(signal.surface))}</span>` +
          "</button></li>"
      )
      .join("") +
    "</ul>";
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
    const doors = await api.shieldDoors(source.id, asked);
    if (round !== rounds || asked !== windowKey) return;
    state.doors = doors;
    state.doorsProblem = "";
  } catch (error) {
    if (round !== rounds) return;
    state.doorsProblem = error.message;
  }
  renderProject(source);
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
  badge.title = alerts
    ? `${alerts} alert${alerts === 1 ? "" : "s"} in the last hour`
    : `${watches} surface${watches === 1 ? "" : "s"} above the usual in the last hour`;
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
  const told = new Set(notifier.mark(NOTIFY_ID) || []);
  const fresh = current.filter((alert) => !told.has(alert.id));
  notifier.setMark(
    NOTIFY_ID,
    current.map((alert) => alert.id)
  );
  const watching = visible && !document.hidden;
  if (!fresh.length || watching || notifier.setting(NOTIFY_ID) === null) return;
  const { signal, item } = fresh[0];
  const source = sources.find((candidate) => candidate.id === item.source_id);
  const more = fresh.length > 1 ? ` (+${fresh.length - 1} more)` : "";
  notifier.show(
    NOTIFY_ID,
    {
      title: `Shield: ${source?.name || "a project"}${more}`,
      body: `${platformLabel(signal.surface.platform)} ${signal.surface.name}: ${signalText(signal)}`,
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
  project(sourceId).open.add(key);
  renderProject(source);
  const row = document.querySelector(
    `.sh-project[data-source="${CSS.escape(sourceId)}"] .sh-row[data-key="${CSS.escape(key)}"]`
  );
  if (!row) return;
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  row.scrollIntoView({ block: "center", behavior: calm ? "auto" : "smooth" });
  row.classList.add("is-flash");
  row.querySelector(".sh-row-main").focus({ preventScroll: true });
}

function toggleRow(row) {
  const section = row.closest(".sh-project");
  const source = sources.find((item) => item.id === section.dataset.source);
  const state = project(source.id);
  const key = row.dataset.key;
  if (state.open.has(key)) state.open.delete(key);
  else state.open.add(key);
  renderProject(source);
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
  if (act === "jump") {
    focusSurface(source.id, event.target.closest("[data-key]").dataset.key);
    return;
  }
  if (act === "follow") {
    addressPanel.open(event.target.closest("[data-address]").dataset.address);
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
    state.refused = null;
    state.refusedProblem = "";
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

async function loadSources() {
  try {
    sources = await api.listSources();
  } catch (error) {
    toast(`Could not load the log sources: ${error.message}`, "error");
    return;
  }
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
  renderBell();
  setupTooltips(view);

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
  document.getElementById("shield-empty-btn").addEventListener("click", () => {
    document.querySelector('.tab[data-view="logs"]')?.click();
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
  document.getElementById("shield-signals").addEventListener("click", (event) => {
    const button = event.target.closest(".sh-signal");
    if (button) focusSurface(button.dataset.source, button.dataset.key);
  });

  document.addEventListener("view:change", (event) => {
    visible = event.detail === "shield";
    if (!visible) addressPanel.close();
    if (visible && sources.length && Date.now() - lastRefresh > STALE_MS) refresh();
  });
  // a source added, renamed or removed in the Logs tab
  document.addEventListener("logs:sources", async () => {
    await loadSources();
    if (visible) refresh();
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
  await loadSources();
  if (polling) refreshStanding();
}
