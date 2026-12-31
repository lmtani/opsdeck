// The top of the Shield view, in two lanes, because they ask different things
// of the reader. "Happening now" holds what stands out in the traffic: each
// incident says how far above the usual it is, since when, and what is behind
// it, read unasked (see `loadVerdicts` in shield.js), so the list is read
// without opening a row. "Waiting for your decision" holds what lets more in
// than was accepted, grouped by what it is and accepted in place.

import { escapeHtml, messageHtml } from "./ui.js";

const GROUPS = [
  { word: "opened", title: "Lets more in than you accepted" },
  { word: "new key", title: "Readers signing in with a new key" },
  { word: "new reader", title: "New readers of the files" },
];
const RANK = { alert: 0, watch: 1 };
const SAME_SHOWN = 3; // services named beside a surface whose own requests cannot be read

// `view` is what the Shield view lends: its projects and the wording and
// drawing helpers both share (see shield.js).
export function createIncidents(view) {
  const {
    count,
    plural,
    stamp,
    times,
    surfaceKey,
    surfaceWords,
    sinceText,
    safeUrl,
    behindVerdict,
    LEVEL_MARK,
    SIGNALS,
    BEHIND_LABEL,
    KIND_MEASURE,
    REQUEST_STACK,
  } = view;

  const trafficOf = (state, surface) =>
    state.overview.surfaces.find((item) => surfaceKey(item.surface) === surfaceKey(surface));

  const jump = (surface) =>
    `<button type="button" class="sh-jump" data-act="jump" data-key="${escapeHtml(surfaceKey(surface))}">${escapeHtml(surface.name)}</button>`;

  // ----- happening now ---------------------------------------------------------------

  // The measure over the window, the stretch that stands out lit and the rest
  // dimmed: when it began and whether it is over, at a glance.
  function sparkHtml(state, signal) {
    const traffic = trafficOf(state, signal.surface);
    if (!traffic) return "";
    const measure = KIND_MEASURE[signal.kind];
    const series = (signal.kind === "traffic" ? REQUEST_STACK : [measure]).map(
      (name) => traffic.series[name] || []
    );
    const length = Math.max(0, ...series.map((values) => values.length));
    const totals = Array.from({ length }, (_, i) =>
      series.reduce((sum, values) => sum + (values[i] || 0), 0)
    );
    const peak = Math.max(0, ...totals);
    if (!peak) return "";
    const told = signal.since !== null && signal.since !== undefined;
    const last = signal.ongoing ? length - 1 : signal.until;
    const columns = totals
      .map((value, i) => {
        const hot = !told || (i >= signal.since && i <= last);
        const height = value ? Math.max(8, (value / peak) * 100).toFixed(1) : 0;
        return `<i${hot ? ' class="is-hot"' : ""} style="height:${height}%"></i>`;
      })
      .join("");
    const tint = signal.kind === "traffic" ? "" : ` sh-${measure}`;
    return (
      `<span class="sh-inc-spark${tint}" style="--n:${length}" ` +
      `data-hint="${escapeHtml(`${SIGNALS[signal.kind] || signal.kind} over ${view.window().words}`)}" ` +
      `data-hint-sub="${told ? "The lit stretch is what stands out." : "Every bucket of the window."}">${columns}</span>`
    );
  }

  // A deploy just before it began is the first suspect: said on the incident.
  function deployHtml(state, surface, signal, named) {
    const near = view.nearDeploy(state, surface, signal);
    if (!near) return "";
    const minutes = Math.round(near.before / 60_000);
    const what = near.deploy.kind === "traffic" ? "traffic moved" : "deployed";
    const revision =
      near.deploy.kind !== "traffic" && near.deploy.revision
        ? ` ${escapeHtml(near.deploy.revision)}`
        : "";
    return (
      `<p class="sh-inc-near"><span aria-hidden="true">◆</span> ${named ? `${escapeHtml(surface.name)} ` : ""}` +
      `${named ? what : what.charAt(0).toUpperCase() + what.slice(1)}${revision} ` +
      `<b>${minutes > 0 ? `${minutes} min before it started` : "as it started"}</b>` +
      `${near.deploy.failed ? ' <em class="sh-failed">failed</em>' : ""}</p>`
    );
  }

  // The verdict of a reading, saying so when it does not reach the whole
  // stretch: older requests of it may tell another story.
  function verdictHtml(report, entry, name = "") {
    const found = report.breakdown;
    const of = name ? `<span class="sh-inc-of">${escapeHtml(name)}</span> ` : "";
    const reach =
      found.capped && found.since
        ? `<p class="sh-inc-say is-quiet">Told from the newest ${count(found.total)} only, back to ${escapeHtml(stamp(new Date(found.since)))}.</p>`
        : "";
    return `<p class="sh-inc-say${entry.loading ? " is-stale" : ""}">${of}${behindVerdict(report)}</p>${reach}`;
  }

  // A surface whose own requests cannot be read (a balancer the platform
  // runs has no name in the logs): the services that saw the same over that
  // stretch are where to look, and the busiest one's requests are read instead.
  function untoldHtml(state, signal, entry) {
    const same = view.sameStretch(state, signal);
    const measure = view.SIGNAL_MEASURE[signal.kind];
    const unit = measure ? BEHIND_LABEL[measure] : "requests";
    const when = signal.since === null || signal.since === undefined ? "window" : "stretch";
    const named = same
      .slice(0, SAME_SHOWN)
      .map((item) => `${jump(item.surface)} ${count(item.count)} ${escapeHtml(unit)}`)
      .join(" · ");
    const lead =
      "<b>Its own requests cannot be told apart in the logs:</b> the services behind it log them. ";
    if (!same.length) {
      return `<p class="sh-inc-say">${lead}No service of this project reported any in that ${when}.</p>`;
    }
    let behind = "";
    if (entry.rival) {
      // the service that was read, which a refresh may have put behind another
      const { surface } = entry.rival;
      behind =
        verdictHtml(entry.rival, entry, surface.name) + deployHtml(state, surface, signal, true);
    } else if (entry.loading) {
      behind = '<div class="skeleton sh-skel-line"></div>';
    }
    return `<p class="sh-inc-say">${lead}In the same ${when}: ${named}.</p>${behind}`;
  }

  // What is behind an incident, in the words the opened row uses.
  function sayHtml(state, signal) {
    const { surface } = signal;
    if (surface.role === "database") return "";
    if (surface.scope) {
      return `<p class="sh-inc-say is-quiet">Its requests are logged in ${escapeHtml(surface.scope)}: open it to see how to read them.</p>`;
    }
    const entry = state.verdicts?.get(view.verdictKey(signal));
    if (!entry) return "";
    if (entry.untold) return untoldHtml(state, signal, entry);
    if (entry.report) {
      return verdictHtml(entry.report, entry) + deployHtml(state, surface, signal, false);
    }
    if (entry.loading) return '<div class="skeleton sh-skel-line"></div>';
    if (entry.problem) {
      return `<p class="sh-inc-say is-quiet">What is behind it could not be read: ${messageHtml(entry.problem)}</p>`;
    }
    return "";
  }

  function incidentHtml({ signal, source, state }) {
    const { overview } = state;
    const usual = signal.usual < 1 ? "usually none" : `usually ${count(signal.usual)}`;
    const since = sinceText(signal, overview);
    const url = safeUrl(signal.logs_url);
    const logs = url
      ? `<a class="sh-inc-logs" data-act="logs" href="${escapeHtml(url)}" target="_blank" rel="noopener" ` +
        'data-hint="Open the evidence in the Logs Explorer" ' +
        `data-hint-sub="${escapeHtml(`What it logged, ${since || view.window().words}`)}">logs ↗</a>`
      : "";
    return (
      `<li class="sh-inc is-${signal.level}" data-source="${escapeHtml(source.id)}" data-item="${escapeHtml(view.verdictKey(signal))}">` +
      `<button type="button" class="sh-inc-head" data-act="open" data-key="${escapeHtml(surfaceKey(signal.surface))}" ` +
      'data-hint="Open its row" data-hint-sub="The charts, how it was judged, who gets in and everything that was asked for.">' +
      `<span class="sh-level" aria-label="${signal.level}">${LEVEL_MARK[signal.level]}</span>` +
      `<span class="sh-signal-times">${escapeHtml(times(signal.observed, signal.usual))}</span>` +
      `<span class="sh-inc-what"><b>${count(signal.observed)} ${escapeHtml(SIGNALS[signal.kind] || signal.kind)}</b>, ${usual}` +
      `${since ? `<span class="sh-signal-peak${signal.ongoing ? " is-going" : ""}">${escapeHtml(since)}</span>` : ""}</span>` +
      `<span class="sh-signal-where">${escapeHtml(source.name)} › ${escapeHtml(surfaceWords(signal.surface))}</span>` +
      "</button>" +
      '<div class="sh-inc-body">' +
      `<div class="sh-inc-told">${sayHtml(state, signal)}</div>` +
      `<div class="sh-inc-side">${sparkHtml(state, signal)}${logs}</div>` +
      "</div></li>"
    );
  }

  // In the order `loadVerdicts` picks what to read, so the first cards are the explained ones.
  function incidents() {
    const found = view.sources().flatMap((source) => {
      const state = view.project(source.id);
      const { overview } = state;
      return (overview?.signals || []).map((signal) => ({ signal, overview, source, state }));
    });
    return found.sort(view.byUrgency);
  }

  // ----- waiting for a decision ----------------------------------------------------------

  // What helps to decide about a reader: how much it read and where, and
  // whether its account belongs to another project.
  function readerWords(state, source, change) {
    const reader = view.readersOf(state).find((item) => item.name === change.entrance.name);
    const kind = view.READER_KINDS[change.facts?.kind]?.word || change.facts?.kind || "";
    const keys = change.facts?.keys?.length
      ? ` with ${plural(change.facts.keys.length, "key", "keys")}`
      : "";
    const words = [];
    if (change.appeared) words.push(`${kind}${keys}`);
    else words.push(...view.changeWords(change));
    if (!reader) {
      // a capped reading holds the newest reads only: it cannot say there were none
      const found = state.readers;
      if (found?.capped) words.push(`none among the newest ${count(found.total)} reads`);
      else if (found) words.push(`no reads in ${view.window().words}`);
      return words;
    }
    words.push(
      reader.answered
        ? `${plural(reader.answered, "read", "reads")}${reader.stores.length ? ` in ${view.storesWords(reader)}` : ""}`
        : "nothing read"
    );
    if (reader.home && reader.home !== source.config?.project) {
      words.push(`an account of ${reader.home}`);
    }
    return words;
  }

  function askHtml({ change, source, state }) {
    const row = view.changeRow(state, change);
    const name = view.entranceWords(change.entrance);
    const who = row
      ? `<button type="button" class="sh-jump" data-act="jump" data-key="${escapeHtml(row)}">${escapeHtml(name)}</button>`
      : `<span>${escapeHtml(name)}</span>`;
    const words =
      change.entrance.kind === "reader"
        ? readerWords(state, source, change)
        : [...view.changeWords(change)];
    // two places may name a route alike; a surface's own words already say its place
    const { scope, surface } = change.entrance;
    if (scope && !surface) words.push(`in ${scope}`);
    return (
      `<li class="sh-ask is-${change.level}" data-source="${escapeHtml(source.id)}" data-item="${escapeHtml(change.key)}">` +
      `<span class="sh-level" aria-label="${change.level}">${LEVEL_MARK[change.level]}</span>` +
      `<span class="sh-ask-who">${who}</span>` +
      `<span class="sh-ask-what">${words.map((item) => `<span>${escapeHtml(item)}</span>`).join("")}</span>` +
      `<span class="sh-ask-where">${escapeHtml(source.name)}</span>` +
      `<time data-hint="When OpsDeck noticed it" data-hint-sub="The changes to access and defenses of its project may say who did it.">${escapeHtml(stamp(new Date(change.noticed_at)))}</time>` +
      `<button type="button" class="sh-accept" data-act="accept" data-change="${escapeHtml(change.key)}" ${view.ACCEPT_HINT}${state.accepting ? ' aria-disabled="true"' : ""}>Accept</button>` +
      "</li>"
    );
  }

  function asks() {
    return view.sources().flatMap((source) => {
      const state = view.project(source.id);
      return view.openings(state).map((change) => ({ change, source, state }));
    });
  }

  function asksHtml(found) {
    const groups = GROUPS.map((group) => ({
      ...group,
      items: found
        .filter(({ change }) => view.shiftWord(change) === group.word)
        .sort(
          (a, b) =>
            RANK[a.change.level] - RANK[b.change.level] ||
            new Date(b.change.noticed_at) - new Date(a.change.noticed_at)
        ),
    }))
      .filter((group) => group.items.length)
      .sort((a, b) => RANK[a.items[0].change.level] - RANK[b.items[0].change.level]);
    const busy = found.some(({ state }) => state.accepting);
    const problems = view
      .sources()
      .map((source) => view.project(source.id).acceptProblem)
      .filter(Boolean)
      .map((problem) => `<p class="sh-problem">${messageHtml(problem)}</p>`)
      .join("");
    return (
      `<h2 class="sh-signals-title">Waiting for your decision<span>${found.length}</span></h2>` +
      '<p class="sh-lane-note">Compared with what you last accepted. If you meant it, accept it and it becomes the new normal; if not, close it.</p>' +
      problems +
      groups
        .map(
          (group) =>
            `<section class="sh-ask-group is-${group.items[0].change.level}">` +
            `<h3 class="sh-ask-title">${group.title}<span>${group.items.length}</span>` +
            `${group.items.length > 1 ? `<button type="button" class="sh-accept" data-act="accept-group" data-group="${group.word}" ${view.ACCEPT_HINT}${busy ? ' aria-disabled="true"' : ""}>Accept all ${group.items.length}</button>` : ""}</h3>` +
            `<ul class="sh-ask-list">${group.items.map(askHtml).join("")}</ul>` +
            "</section>"
        )
        .join("")
    );
  }

  // ----- the two lanes ---------------------------------------------------------------------

  let drawn = null; // what is on screen: the same answer is not drawn again

  // What a control is, whatever drawing it belongs to: the card or line it is
  // in and what it does there.
  const controlKey = (item) => {
    const { act, key, change, group, address } = item.dataset;
    const at = item.closest("[data-item]")?.dataset.item;
    const source = item.closest("[data-source]")?.dataset.source;
    return JSON.stringify([source, at, act, key, change, group, address]);
  };

  // Draws `html` unless it is there already, keeping the keyboard where it
  // was: on the same control or, when an accepted line went, on the Accept
  // that took its place (the last one left when it was the last).
  function draw(node, html) {
    if (html === drawn) return;
    drawn = html;
    const held = node.contains(document.activeElement) ? document.activeElement : null;
    const act = held?.dataset.act;
    const wanted = act && controlKey(held);
    // never onto "Accept all": a second Enter must not accept the rest
    const accepts = () => [...node.querySelectorAll('[data-act="accept"]')];
    const before = act === "accept" ? accepts().map(controlKey) : [];
    node.innerHTML = html;
    if (!act) return;
    const drawnNow = new Map(
      [...node.querySelectorAll("[data-act]")].map((item) => [controlKey(item), item])
    );
    let next = drawnNow.get(wanted);
    if (!next && act === "accept") {
      const at = before.indexOf(wanted);
      const nearest = [...before.slice(at + 1), ...before.slice(0, at).reverse()];
      next = drawnNow.get(nearest.find((key) => drawnNow.has(key)));
    }
    next?.focus({ preventScroll: true });
  }

  function render(node) {
    const read = view.sources().some((source) => view.project(source.id).overview);
    if (!read) {
      draw(node, "");
      return;
    }
    const now = incidents();
    const waiting = asks();
    if (!now.length && !waiting.length) {
      draw(
        node,
        `<p class="sh-calm"><span class="sh-calm-mark">✓</span>Nothing stands out in ${escapeHtml(view.window().words)}: ` +
          "every surface is within what it usually sees, and nothing lets more in than you accepted.</p>"
      );
      return;
    }
    const happening = now.length
      ? `<h2 class="sh-signals-title">Happening now<span>${now.length}</span></h2>` +
        `<ul class="sh-inc-list">${now.map(incidentHtml).join("")}</ul>`
      : `<p class="sh-calm"><span class="sh-calm-mark">✓</span>Nothing stands out in the traffic of ${escapeHtml(view.window().words)}: ` +
        "every surface is within what it usually sees.</p>";
    draw(
      node,
      `<div class="sh-lane">${happening}</div>` +
        (waiting.length ? `<div class="sh-lane">${asksHtml(waiting)}</div>` : "")
    );
  }

  function wire(node) {
    node.addEventListener("click", (event) => {
      if (event.target.closest("a")) return;
      const target = event.target.closest("[data-act]");
      const sourceId = event.target.closest("[data-source]")?.dataset.source;
      if (!target) return;
      const { act } = target.dataset;
      // not `disabled`, which would drop the keyboard's focus while an accept runs
      if (target.getAttribute("aria-disabled") === "true") return;
      if (act === "follow") {
        view.follow(target.dataset.address);
      } else if (act === "open" || act === "jump") {
        view.focusSurface(sourceId, target.dataset.key);
      } else if (act === "accept") {
        view.accept(sourceId, [target.dataset.change]);
      } else if (act === "accept-group") {
        // one call per project: each keeps its own baselines
        const keys = new Map();
        for (const { change, source } of asks()) {
          if (view.shiftWord(change) !== target.dataset.group) continue;
          keys.set(source.id, [...(keys.get(source.id) || []), change.key]);
        }
        for (const [id, mine] of keys) view.accept(id, mine);
      }
    });
  }

  return { render, wire };
}
