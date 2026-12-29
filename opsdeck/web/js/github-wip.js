// The "wip" mode of the GitHub tab: unmerged work per person. Every open pull
// request (drafts included) and every pushed branch that never had one and
// got a commit in the period sits on one time axis: a line from when the work
// started to now, solid up to its last commit and hatched after it (the idle
// time), with a tick per commit. The server says where each item stands
// (`stage`, `stage_since`) and whose move it is (`waits_on_reviewers`); this
// module only groups, filters and draws. Clicking a row opens what it says in
// place; a pull request's full text opens in the context panel.

import { api } from "./api.js";
import { escapeHtml, LOCALE } from "./ui.js";

const STAGES = {
  review: "awaiting review",
  changes: "changes requested",
  approved: "approved, not merged",
  draft: "draft",
  branch: "branch with no PR",
};
const STAGE_ORDER = Object.keys(STAGES);
const RANGES = [14, 28, 56];
const RANGE_KEY = "opsdeck.github.range";
const SORT_KEY = "opsdeck.github.wip.sort";
const SORTS = [
  ["load", "most in flight"],
  ["idle", "most idle"],
  ["oldest", "oldest"],
  ["name", "name"],
];
const DAY = 86_400_000;
const IDLE_DAYS = 7; // no commit for this long: idle
const WAIT_DAYS = 2; // waiting on reviewers for longer than this stands out
const SHOWN = 4; // items per person before "+N more"
const REPOS_SHOWN = 8;
const CHECK_LABELS = { passing: "passing", failing: "failing", pending: "running" };
const BRANCH_ICON =
  '<svg class="gh-wip-branch" viewBox="0 0 16 16" aria-hidden="true"><circle cx="4" cy="3" r="1.6"/><circle cx="4" cy="13" r="1.6"/><circle cx="12" cy="5" r="1.6"/><path d="M4 4.6v6.8M12 6.6c0 3-8 2.2-8 4.8"/></svg>';

function storageGet(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function storageSet(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* private mode: the preference just isn't remembered */
  }
}

const plural = (count, singular, pluralForm = `${singular}s`) =>
  `${count} ${count === 1 ? singular : pluralForm}`;
const shortRepo = (full) => full.split("/").slice(1).join("/") || full;
const safeUrl = (url) => (String(url || "").startsWith("https://github.com/") ? url : "");
const dateText = (ms) =>
  new Date(ms).toLocaleDateString(LOCALE, { day: "2-digit", month: "short" });
const median = (values) => {
  const sorted = [...values].sort((a, b) => a - b);
  return sorted.length ? sorted[Math.floor(sorted.length / 2)] : 0;
};

// "3 h", "12 d": how long ago, in the unit that reads best
function span(ms) {
  if (ms < 3_600_000) return "< 1 h";
  if (ms < DAY) return `${Math.floor(ms / 3_600_000)} h`;
  return `${Math.floor(ms / DAY)} d`;
}

const codeOf = (item) =>
  item.kind === "pull" ? `${shortRepo(item.repo)}#${item.number}` : shortRepo(item.repo);
const keyOf = (item) =>
  item.kind === "pull" ? `${item.repo}#${item.number}` : `${item.repo}@${item.branch}`;

/** What the context panel (github-context.js) opens for a pull request. */
export function wipEvent(item) {
  return {
    id: `wip:${keyOf(item)}`,
    kind: "pr",
    actor: item.author,
    actor_avatar: item.avatar,
    summary: `#${item.number} · ${STAGES[item.stage]}`,
    title: item.title,
    repo: item.repo,
    created_at: item.started_at,
    state: item.stage === "draft" ? "draft" : "open",
    url: item.url,
    subject: { type: "pull", repo: item.repo, number: item.number },
  };
}

/**
 * @param {object} deps
 * @param {HTMLElement} deps.container where the view renders
 * @param {WeakMap} deps.tooltips element -> rich tooltip builder (tooltip.js)
 * @param {(url: string) => string} deps.avatarUrl sizes an avatar URL
 * @param {(refinements: object[]) => void} deps.onTimeline opens the timeline refined
 * @param {(item: object) => void} deps.onContext opens a pull request in the context panel
 * @param {() => void} deps.onLoaded called after each render (meta line refresh)
 * @param {(busy: boolean) => void} deps.onBusy a read started or ended
 */
export function createWipView({
  container,
  tooltips,
  avatarUrl,
  onTimeline,
  onContext,
  onLoaded,
  onBusy,
}) {
  let feed = null;
  let data = null; // last response for (feed, days), items prepared by prepare()
  let error = null;
  let loading = false;
  let seq = 0;
  let elapsedTimer = null;
  let current = null; // the context panel's event id
  const savedRange = Number(storageGet(RANGE_KEY));
  let days = RANGES.includes(savedRange) ? savedRange : 28;
  const savedSort = storageGet(SORT_KEY);
  let sort = SORTS.some(([value]) => value === savedSort) ? savedSort : "load";
  let state = freshState();

  function freshState() {
    return {
      stages: new Set(),
      repos: new Set(),
      idleOnly: false,
      selected: null, // the key of the item opened in place
      open: new Set(), // people whose every item is listed
      reposOpen: false,
    };
  }

  const filtering = () => state.stages.size || state.repos.size || state.idleOnly;
  const passes = (item, ignore) =>
    (ignore === "stage" || !state.stages.size || state.stages.has(item.stage)) &&
    (ignore === "repo" || !state.repos.size || state.repos.has(item.repo)) &&
    (ignore === "idle" || !state.idleOnly || item.idle >= IDLE_DAYS * DAY);

  function prepare(result) {
    const now = Date.now();
    const items = result.items.map((item) => {
      const started = Date.parse(item.started_at);
      const last = Date.parse(item.last_commit_at);
      return {
        ...item,
        key: keyOf(item),
        started,
        last,
        idle: Math.max(0, now - last),
        age: Math.max(0, now - started),
        waiting: Math.max(0, now - Date.parse(item.stage_since)),
        commitTimes: item.commits.map((at) => Date.parse(at)),
      };
    });
    return { ...result, items, byKey: new Map(items.map((item) => [item.key, item])) };
  }

  async function load({ quiet = false } = {}) {
    if (!feed) return;
    const mine = ++seq;
    loading = true;
    onBusy?.(true);
    const started = Date.now();
    clearInterval(elapsedTimer);
    elapsedTimer = setInterval(() => {
      const label = container.querySelector("[data-elapsed]");
      if (label) label.textContent = `${Math.round((Date.now() - started) / 1000)} s`;
    }, 1000);
    if (!quiet || !data) {
      data = null;
      error = null;
      render();
    }
    try {
      const result = await api.feedWip(feed.id, { days });
      if (mine !== seq) return;
      data = prepare(result);
      error = null;
      if (state.selected && !data.byKey.has(state.selected)) state.selected = null;
    } catch (failure) {
      if (mine !== seq) return;
      error = failure;
    } finally {
      if (mine === seq) {
        loading = false;
        clearInterval(elapsedTimer);
        onBusy?.(false);
        render();
      }
    }
  }

  // Drop the data (and a read in flight) without rendering: the next open reads again.
  function forget() {
    data = null;
    seq++;
    if (loading) {
      loading = false;
      clearInterval(elapsedTimer);
      onBusy?.(false);
    }
  }

  // ----- people ----------------------------------------------------------

  function peopleOf(visible) {
    const people = new Map();
    const person = (login) => {
      const id = login.toLowerCase();
      if (!people.has(id)) people.set(id, { login, avatar: "", mine: [], shown: [], queue: [] });
      return people.get(id);
    };
    for (const item of data.items) {
      const who = person(item.author);
      who.mine.push(item);
      who.avatar ||= item.avatar;
      if (item.stage !== "review") continue;
      for (const login of item.requested) {
        if (!login.includes("/")) person(login).queue.push(item); // a team is nobody in particular
      }
    }
    for (const item of visible) person(item.author).shown.push(item);
    const kept = [...people.values()].filter(
      (who) => who.shown.length || (!filtering() && who.queue.length)
    );
    for (const who of kept) {
      who.shown.sort((a, b) => b.idle - a.idle || b.age - a.age);
      who.idleCount = who.mine.filter((item) => item.idle >= IDLE_DAYS * DAY).length;
      who.maxIdle = Math.max(0, ...who.mine.map((item) => item.idle));
      who.oldest = Math.max(0, ...who.mine.map((item) => item.age));
    }
    const byName = (a, b) => a.login.localeCompare(b.login);
    const order = {
      load: (a, b) => b.mine.length - a.mine.length || b.queue.length - a.queue.length,
      idle: (a, b) => b.idleCount - a.idleCount || b.maxIdle - a.maxIdle,
      oldest: (a, b) => b.oldest - a.oldest,
      name: () => 0,
    }[sort];
    return kept.sort((a, b) => order(a, b) || byName(a, b));
  }

  // ----- rendering -------------------------------------------------------

  function render() {
    if (!feed) return;
    if (!data) {
      container.innerHTML = error
        ? `<div class="error-box"><strong>Could not read the work in progress</strong>${escapeHtml(error.message)}</div>`
        : skeletonHtml();
      onLoaded?.();
      return;
    }
    const visible = data.items.filter((item) => passes(item));
    const people = peopleOf(visible);
    const weeks = days / 7;
    container.innerHTML = `
      <p class="gh-cg-source">Open pull requests, drafts included, and pushed branches that never had one
        and got a commit in the last ${plural(weeks, "week")}. Branches that open pull requests merge into
        (such as a develop branch) are left out. Each line runs from when the work started to now: solid
        up to its last commit, hatched while it sits idle.</p>
      ${warningsHtml()}
      <div class="gh-cg-summary">${summaryHtml()}</div>
      ${stageBarHtml()}
      <div class="gh-cg-toolbar">
        <div class="gh-cg-group"><span class="gh-cg-label">stage</span>${stageChipsHtml()}</div>
        <div class="gh-cg-group"><span class="gh-cg-label">repo</span>${repoChipsHtml()}</div>
        <div class="gh-cg-group">
          <span class="gh-cg-label">show</span>
          <button type="button" class="gh-kind-chip gh-wip-idle-chip${state.idleOnly ? " is-active" : ""}"
            data-idle aria-pressed="${state.idleOnly}">
            <span>idle ${IDLE_DAYS} d or more</span><b>${data.items.filter((item) => passes(item, "idle") && item.idle >= IDLE_DAYS * DAY).length}</b>
          </button>
        </div>
        <div class="gh-cg-group">
          <span class="gh-cg-label">sort</span>
          <div class="gh-seg" role="group" aria-label="Sort people">
            ${SORTS.map(
              ([value, label]) =>
                `<button type="button" data-sort="${value}" aria-pressed="${sort === value}">${label}</button>`
            ).join("")}
          </div>
        </div>
      </div>
      <div class="gh-wip-list" style="--weeks:${weeks}">
        ${axisHtml(weeks)}
        ${people.length ? people.map(personHtml).join("") : emptyHtml()}
      </div>
      ${legendHtml()}`;
    attachTooltips();
    markCurrent(current);
    onLoaded?.();
  }

  function skeletonHtml() {
    const rows = Array.from(
      { length: 6 },
      (_, row) => `
        <div class="gh-wip-person gh-wip-skel-person">
          <span class="gh-skel gh-wip-skel-who" style="--w:${55 + ((row * 37) % 40)}%"></span>
          <div>${Array.from(
            { length: 1 + ((row * 5) % 3) },
            (_, line) =>
              `<span class="gh-skel gh-wip-skel-line" style="--l:${10 + ((row * 23 + line * 31) % 50)}%"></span>`
          ).join("")}</div>
        </div>`
    ).join("");
    return `
      <p class="gh-cg-loading" role="status">
        Reading open pull requests and the branches pushed in the last ${plural(days / 7, "week")}
        <b data-elapsed>0 s</b>
      </p>
      <div class="gh-wip-list">${rows}</div>`;
  }

  function warningsHtml() {
    const warnings = data.warnings || [];
    if (!warnings.length) return "";
    return `<div class="gh-warnings">${warnings.map((warning) => `<div>⚠ ${escapeHtml(warning)}</div>`).join("")}</div>`;
  }

  function summaryHtml() {
    const items = data.items;
    if (!items.length) return "";
    const waiting = items.filter((item) => item.waits_on_reviewers);
    const long = waiting.filter((item) => item.waiting > WAIT_DAYS * DAY).length;
    const idle = items.filter((item) => item.idle >= IDLE_DAYS * DAY).length;
    const flagged = items.filter((item) => item.conflicting || item.checks === "failing").length;
    const parts = [
      `<span><b>${items.length}</b> in flight</span>`,
      `<span><b>${items.length - waiting.length}</b> with their authors</span>`,
      `<span class="wst-review"><b>${waiting.length}</b> waiting on reviewers${long ? `, <b>${long}</b> for more than ${WAIT_DAYS} d` : ""}</span>`,
    ];
    if (idle) parts.push(`<span class="is-idle"><b>${idle}</b> idle ${IDLE_DAYS} d or more</span>`);
    if (flagged)
      parts.push(`<span class="is-flag"><b>${flagged}</b> with conflicts or failing checks</span>`);
    parts.push(`<span>median age <b>${span(median(items.map((item) => item.age)))}</b></span>`);
    return parts.join("");
  }

  function stageBarHtml() {
    const total = data.items.length;
    if (!total) return "";
    return `<div class="gh-wip-bar" aria-hidden="true">${STAGE_ORDER.map((stage) => {
      const count = data.items.filter((item) => item.stage === stage).length;
      if (!count) return "";
      const dim = state.stages.size && !state.stages.has(stage) ? " is-dim" : "";
      return `<i class="wst-${stage}${dim}" style="flex:${count}" data-tooltip data-stage-bar="${stage}"></i>`;
    }).join("")}</div>`;
  }

  function stageChipsHtml() {
    const counts = new Map(STAGE_ORDER.map((stage) => [stage, 0]));
    for (const item of data.items)
      if (passes(item, "stage")) counts.set(item.stage, counts.get(item.stage) + 1);
    return STAGE_ORDER.filter((stage) => counts.get(stage) || state.stages.has(stage))
      .map(
        (stage) => `
          <button type="button" class="gh-kind-chip wst-${stage}${state.stages.has(stage) ? " is-active" : ""}"
            data-stage="${stage}" aria-pressed="${state.stages.has(stage)}">
            <i class="gh-wip-swatch" aria-hidden="true"></i><span>${escapeHtml(STAGES[stage])}</span><b>${counts.get(stage)}</b>
          </button>`
      )
      .join("");
  }

  function repoChipsHtml() {
    const counts = new Map();
    for (const item of data.items) {
      if (passes(item, "repo")) counts.set(item.repo, (counts.get(item.repo) || 0) + 1);
    }
    for (const repo of state.repos) if (!counts.has(repo)) counts.set(repo, 0);
    const sorted = [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    const shown = state.reposOpen
      ? sorted
      : sorted.filter(([repo], index) => index < REPOS_SHOWN || state.repos.has(repo));
    const hidden = sorted.length - shown.length;
    return (
      shown
        .map(
          ([repo, count]) => `
          <button type="button" class="gh-kind-chip gh-cg-repo${state.repos.has(repo) ? " is-active" : ""}"
            data-repo="${escapeHtml(repo)}" aria-pressed="${state.repos.has(repo)}">
            <span>${escapeHtml(shortRepo(repo))}</span><b>${count}</b>
          </button>`
        )
        .join("") +
      (hidden || state.reposOpen
        ? `<button type="button" class="gh-people-more" data-repos-more>${state.reposOpen ? "less" : `+${hidden}`}</button>`
        : "")
    );
  }

  // where an instant sits on the axis, in % from its start (days ago) to now
  const place = (ms, now) => Math.max(0, Math.min(100, 100 - ((now - ms) / (days * DAY)) * 100));

  function axisHtml(weeks) {
    const now = Date.now();
    const ticks = [];
    for (let week = weeks; week >= 0; week--) {
      const shift = week === 0 ? "is-end" : week === weeks ? "is-start" : "";
      ticks.push(
        `<span class="${shift}" style="left:${place(now - week * 7 * DAY, now)}%">${week === 0 ? "now" : `${week} w`}</span>`
      );
    }
    return `
      <div class="gh-wip-person gh-wip-axis" aria-hidden="true">
        <span></span>
        <div class="gh-wip-line">
          <span>work</span>
          <span class="gh-wip-ticks">${ticks.join("")}</span>
          <span class="gh-wip-status">last commit</span>
        </div>
      </div>`;
  }

  function personHtml(who) {
    const viewer = (data.viewer || "").toLowerCase();
    const avatar = who.avatar
      ? `<img class="gh-person-avatar" src="${escapeHtml(avatarUrl(who.avatar))}" alt="" loading="lazy" />`
      : `<span class="gh-person-avatar">${escapeHtml(who.login.slice(0, 1).toUpperCase())}</span>`;
    const waiting = who.mine.filter((item) => item.waits_on_reviewers).length;
    const mix = STAGE_ORDER.map((stage) => {
      const count = who.mine.filter((item) => item.stage === stage).length;
      return count ? `<i class="wst-${stage}" style="flex:${count}"></i>` : "";
    }).join("");
    const queueWait = Math.max(0, ...who.queue.map((item) => item.waiting));
    // an item opened past the first ones (stepping through the panel) keeps the list open
    const selectedAt = who.shown.findIndex((item) => item.key === state.selected);
    const listAll = state.open.has(who.login) || selectedAt >= SHOWN;
    const rows = listAll ? who.shown : who.shown.slice(0, SHOWN);
    const extra = who.shown.length - SHOWN;
    const filtered = who.shown.length < who.mine.length;
    return `
      <section class="gh-wip-person${who.login.toLowerCase() === viewer ? " is-you" : ""}" data-login="${escapeHtml(who.login)}">
        <div class="gh-wip-who">
          <div class="gh-wip-name">${avatar}<b>${escapeHtml(who.login)}</b></div>
          <div class="gh-wip-load"><b>${who.mine.length}</b> in flight${filtered ? ` · ${who.shown.length} shown` : ""}</div>
          ${who.mine.length ? `<div class="gh-wip-mix" aria-hidden="true">${mix}</div>` : ""}
          ${who.mine.length ? `<div class="gh-wip-turn-sum">${who.mine.length - waiting} with them · ${waiting} waiting on review</div>` : ""}
          ${
            who.queue.length
              ? `<div class="gh-wip-queue${queueWait > WAIT_DAYS * DAY ? " is-late" : ""}">asked to review ${who.queue.length} · oldest ${span(queueWait)}</div>`
              : ""
          }
          <button type="button" class="gh-wip-person-link" data-person-timeline>timeline →</button>
        </div>
        <div class="gh-wip-items">
          ${rows.map(rowHtml).join("") || '<p class="gh-wip-none">Nothing in flight of their own.</p>'}
          ${
            extra > 0 && selectedAt < SHOWN
              ? `<button type="button" class="gh-wip-more" data-more>${state.open.has(who.login) ? "show fewer" : `+ ${plural(extra, "more item", "more items")}`}</button>`
              : ""
          }
        </div>
      </section>`;
  }

  function rowHtml(item) {
    const now = Date.now();
    const start = Math.min(place(item.started, now), 99.4);
    const last = place(item.last, now);
    const working = item.idle < days * DAY ? Math.max(last - start, 0.6) : 0;
    const ticks = item.commitTimes
      .filter((at) => now - at <= days * DAY)
      .map((at) => `<i class="gh-wip-tick" style="left:${place(at, now)}%"></i>`)
      .join("");
    const clipped =
      item.age > days * DAY ? `<span class="gh-wip-clip">← ${span(item.age)}</span>` : "";
    const idle = item.idle >= IDLE_DAYS * DAY;
    const flag =
      item.conflicting || item.checks === "failing"
        ? `<i class="gh-wip-flag" title="${item.conflicting ? "conflicts with its base" : "checks failing"}"></i>`
        : "";
    const selected = state.selected === item.key;
    const name = item.kind === "pull" ? item.title || item.branch : item.branch;
    const event = item.kind === "pull" ? ` data-event="${escapeHtml(`wip:${item.key}`)}"` : "";
    return `
      <button type="button" class="gh-wip-row gh-wip-line wst-${item.stage}${selected ? " is-selected" : ""}"
        data-key="${escapeHtml(item.key)}"${event} aria-expanded="${selected}">
        <span class="gh-wip-label">
          <span class="gh-wip-code">${escapeHtml(codeOf(item))}</span>
          ${item.kind === "branch" ? BRANCH_ICON : ""}
          <span class="gh-wip-title">${escapeHtml(name)}</span>
        </span>
        <span class="gh-wip-lane" data-tooltip>
          <i class="gh-wip-idle" style="left:${last}%;width:${100 - last}%"></i>
          <i class="gh-wip-work" style="left:${start}%;width:${working}%"></i>
          ${ticks}${clipped}
        </span>
        <span class="gh-wip-status${idle ? " is-idle" : ""}">${flag}${idle ? `${span(item.idle)} idle` : `${span(item.idle)} ago`}</span>
      </button>
      ${selected ? detailHtml(item) : ""}`;
  }

  // whose move it is, in a sentence
  function turnHtml(item) {
    const who = `<b>${escapeHtml(item.author)}</b>`;
    const since = span(item.waiting);
    const verdicts = (state) =>
      item.reviews
        .filter((review) => review.state === state)
        .map((review) => escapeHtml(review.login))
        .join(", ");
    switch (item.stage) {
      case "review": {
        const asked = item.requested.map(escapeHtml).join(", ");
        return `Waiting on ${asked ? `<b>${asked}</b>` : "a review"} for ${since}.`;
      }
      case "changes":
        return `Back with ${who}: ${verdicts("changes_requested") || "a reviewer"} asked for changes ${since} ago.`;
      case "approved":
        return `With ${who}: approved by ${verdicts("approved") || "the reviewers"} ${since} ago, not merged yet.`;
      case "draft":
        return `With ${who}: still a draft, nobody is asked to review it.`;
      default:
        return `With ${who}: ${plural(item.ahead, "commit")} ahead of ${escapeHtml(item.base)}, no pull request yet.`;
    }
  }

  function detailHtml(item) {
    const pull = item.kind === "pull";
    const url = safeUrl(item.url);
    const facts = [
      ["started", `${dateText(item.started)} · ${span(item.age)} ago`],
      ["last commit", `${dateText(item.last)} · ${span(item.idle)} ago`],
    ];
    if (pull) {
      facts.push(["commits", String(item.commit_count)]);
      facts.push([
        "size",
        `+${item.additions} −${item.deletions} in ${plural(item.files, "file")}`,
      ]);
      facts.push(["branch", `${item.branch} → ${item.base}`]);
      if (item.checks) facts.push(["checks", CHECK_LABELS[item.checks]]);
      const verdicts = item.reviews.map(
        (review) =>
          `${review.login} ${review.state === "approved" ? "approved" : "asked for changes"}`
      );
      if (verdicts.length) facts.push(["reviews", verdicts.join(" · ")]);
    } else {
      facts.push(["branch", item.branch]);
      facts.push([`against ${item.base}`, `${item.ahead} ahead · ${item.behind} behind`]);
    }
    const flags = [];
    if (item.conflicting)
      flags.push(`It conflicts with ${escapeHtml(item.base)}: it needs a rebase or a merge first.`);
    if (item.checks === "failing") flags.push("Its checks are failing.");
    return `
      <div class="gh-wip-detail wst-${item.stage}">
        <div class="gh-wip-detail-head">
          <span class="gh-wip-stage">${escapeHtml(STAGES[item.stage])}</span>
          <span class="gh-wip-detail-what">${escapeHtml(item.repo)}${pull ? ` #${item.number}` : ""}</span>
        </div>
        <p class="gh-wip-turn">${turnHtml(item)}</p>
        ${flags.map((flag) => `<p class="gh-wip-warn">${flag}</p>`).join("")}
        <dl class="gh-wip-facts">${facts
          .map(([label, value]) => `<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd>`)
          .join("")}</dl>
        <div class="gh-wip-actions">
          ${pull ? '<button type="button" class="btn btn-ghost btn-sm" data-act="context">Full context</button>' : ""}
          ${url ? `<a class="btn btn-ghost btn-sm" href="${escapeHtml(url)}" target="_blank" rel="noopener">${pull ? "GitHub ↗" : "Compare or open a PR ↗"}</a>` : ""}
          <button type="button" class="btn btn-ghost btn-sm" data-act="timeline">In the timeline</button>
        </div>
      </div>`;
  }

  function emptyHtml() {
    if (filtering())
      return '<div class="empty empty-sm"><p>Nothing in flight matches these filters.</p></div>';
    return `<div class="empty empty-sm"><p>Nothing in flight: no open pull request, and no branch
      without one got a commit in the last ${plural(days / 7, "week")}.</p></div>`;
  }

  function legendHtml() {
    return `
      <div class="gh-cg-legend gh-wip-legend">
        <span><i class="gh-wip-key wst-review"></i>worked on</span>
        <span><i class="gh-wip-key is-idle wst-review"></i>idle since the last commit</span>
        <span><i class="gh-wip-key is-ticked wst-review"></i>a commit</span>
        <span><i class="gh-wip-key wst-draft"></i>draft</span>
        <span><i class="gh-wip-key wst-branch"></i>branch with no PR</span>
        <span><i class="gh-wip-flag"></i>conflicts or failing checks</span>
        <span>click a row to see whose move it is</span>
      </div>`;
  }

  function attachTooltips() {
    container.querySelectorAll(".gh-wip-row").forEach((row) => {
      const item = data.byKey.get(row.dataset.key);
      if (item) tooltips.set(row.querySelector(".gh-wip-lane"), () => laneTooltip(item));
    });
    container.querySelectorAll("[data-stage-bar]").forEach((bar) => {
      const stage = bar.dataset.stageBar;
      const count = data.items.filter((item) => item.stage === stage).length;
      tooltips.set(
        bar,
        () =>
          `<div class="gh-tooltip-main">${plural(count, "item")} · ${escapeHtml(STAGES[stage])}</div>`
      );
    });
  }

  function laneTooltip(item) {
    const name = item.kind === "pull" ? `#${item.number} ${item.title}` : item.branch;
    const commits = item.kind === "pull" ? item.commit_count : item.ahead;
    return `
      <div class="gh-tooltip-main">${escapeHtml(shortRepo(item.repo))} ${escapeHtml(name)}</div>
      <div class="gh-tooltip-sub">${escapeHtml(STAGES[item.stage])} · ${plural(commits, "commit")}</div>
      <div class="gh-tooltip-sub">started ${escapeHtml(dateText(item.started))}, last commit
        ${escapeHtml(dateText(item.last))} (${escapeHtml(span(item.idle))} ago)</div>`;
  }

  function markCurrent(id) {
    current = id;
    container.querySelectorAll(".gh-wip-row[data-event]").forEach((row) => {
      row.classList.toggle("is-current", row.dataset.event === id);
    });
  }

  function select(key) {
    state.selected = state.selected === key ? null : key;
    render();
    container
      .querySelector(`.gh-wip-row[data-key="${CSS.escape(key)}"]`)
      ?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  function toggle(set, value) {
    if (set.has(value)) set.delete(value);
    else set.add(value);
    render();
  }

  container.addEventListener("click", (event) => {
    if (!data) return;
    const target = event.target;
    const row = target.closest(".gh-wip-row");
    if (row) return select(row.dataset.key);
    const stage = target.closest("[data-stage]");
    if (stage) return toggle(state.stages, stage.dataset.stage);
    const repo = target.closest("[data-repo]");
    if (repo) return toggle(state.repos, repo.dataset.repo);
    if (target.closest("[data-repos-more]")) {
      state.reposOpen = !state.reposOpen;
      return render();
    }
    if (target.closest("[data-idle]")) {
      state.idleOnly = !state.idleOnly;
      return render();
    }
    const sortButton = target.closest("[data-sort]");
    if (sortButton) {
      sort = sortButton.dataset.sort;
      storageSet(SORT_KEY, sort);
      return render();
    }
    const person = target.closest(".gh-wip-person")?.dataset.login;
    if (target.closest("[data-more]") && person) return toggle(state.open, person);
    if (target.closest("[data-person-timeline]") && person) {
      return onTimeline([{ field: "actor", value: person }]);
    }
    const action = target.closest("[data-act]")?.dataset.act;
    const item = state.selected && data.byKey.get(state.selected);
    if (!action || !item) return;
    if (action === "context") onContext(item);
    if (action === "timeline") {
      onTimeline([
        { field: "actor", value: item.author },
        { field: "repo", value: item.repo },
      ]);
    }
  });

  container.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.selected) {
      state.selected = null;
      render();
    }
  });

  return {
    /** Show a feed's work in progress (state resets when the feed changes). */
    open(nextFeed) {
      const changed = feed?.id !== nextFeed.id;
      feed = nextFeed;
      if (changed) {
        state = freshState();
        data = null;
        error = null;
      }
      if (changed || (!data && !loading)) load();
      else render();
    },
    refresh: () => load({ quiet: true }),
    close() {
      feed = null;
      forget();
    },
    get days() {
      return days;
    },
    /** Change the period; `reload` false (the view is hidden) just forgets the data. */
    setDays(next, { reload = true } = {}) {
      if (!RANGES.includes(next) || next === days) return;
      days = next;
      storageSet(RANGE_KEY, String(next));
      if (reload) load();
      else forget();
    },
    get busy() {
      return loading;
    },
    meta() {
      if (!data) return null;
      const pulls = data.items.filter((item) => item.kind === "pull").length;
      return {
        summary: `${data.items.length} in flight: ${plural(pulls, "pull request")}, ${plural(data.items.length - pulls, "branch", "branches")} without one`,
        fetched_at: data.fetched_at,
        rate_remaining: data.rate_remaining,
        rate_limit: data.rate_limit,
      };
    },
    /** The context panel shows this event (null: closed). */
    markCurrent,
    /** The pull request before (-1) or after (+1) the one the panel shows, among the rows on screen; opened in place. */
    neighbour(id, delta) {
      const rows = [...container.querySelectorAll(".gh-wip-row[data-event]")];
      const next = rows[rows.findIndex((row) => row.dataset.event === id) + delta];
      const item = next && data?.byKey.get(next.dataset.key);
      if (!item) return null;
      state.selected = item.key;
      render();
      container
        .querySelector(`.gh-wip-row[data-key="${CSS.escape(item.key)}"]`)
        ?.scrollIntoView({ block: "nearest", behavior: "smooth" });
      return item;
    },
  };
}
