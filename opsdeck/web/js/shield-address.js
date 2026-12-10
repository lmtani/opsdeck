// The address panel of the Shield view: what one IP address did in every
// project over the window on screen. The refused lists only show what was
// turned away; here the answered requests come first, since those are what
// an attacker got. The backend sums the requests up and writes the command
// that would block the address; this module draws and copies, never runs.

import { api } from "./api.js";
import { setupTooltips, tooltipContent } from "./tooltip.js";
import { escapeHtml, messageHtml, toast } from "./ui.js";

const STACK = ["ok", "client_error", "server_error", "blocked"];
const OUTCOMES = { ok: "answered", client_error: "4xx", server_error: "5xx", blocked: "blocked" };
const SERVED = (status) => status >= 200 && status < 300;

const plural = (n, one, many = `${one}s`) => `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

// `view` is what the Shield view lends: its sources, the window on screen and
// the drawing helpers both share (see shield.js).
export function createAddressPanel(view) {
  const { count, clock, stamp, sparkHtml, tagChips, pairs, platformLabel, explorerUrl } = view;
  const drawer = document.getElementById("shield-drawer");
  const input = document.getElementById("shield-trace-input");
  const title = document.getElementById("shield-drawer-title");
  const meta = document.getElementById("shield-drawer-meta");
  const body = document.getElementById("shield-drawer-body");
  let address = "";
  let report = null;
  let seq = 0;

  const sourceOf = (id) => view.sources().find((source) => source.id === id);
  const isOpen = () => !drawer.hidden;

  // ----- one project -----------------------------------------------------------------

  function pathsHtml(paths, top, answered) {
    return paths
      .map((item) => {
        const exposed = answered && item.tags.length && item.statuses.some(([s]) => SERVED(s));
        // a redirect to the sign-in page is below 400 and hands nothing over
        const signIn = item.turned_away
          ? ` · ${item.turned_away >= item.count ? "all" : count(item.turned_away)} stopped at the sign-in`
          : "";
        const where = item.surfaces
          .slice(0, 2)
          .map((surface) => `${platformLabel(surface.platform)} ${surface.name}`)
          .join(", ");
        return (
          `<li class="sh-off${answered ? " is-answered" : ""}${exposed ? " is-exposed" : ""}">` +
          `<span class="sh-off-count">${count(item.count)}</span>` +
          `<span class="sh-bar"><i style="width:${((item.count / top) * 100).toFixed(1)}%"></i></span>` +
          '<span class="sh-off-body">' +
          `<span class="sh-off-head"><span class="sh-path" data-tip="${escapeHtml(item.path)}">${escapeHtml(item.path)}</span>${tagChips(item.tags)}</span>` +
          `<span class="sh-off-sub"><span class="sh-statuses">${pairs(item.statuses.slice(0, 4))}</span>` +
          `<span class="sh-dim">${signIn} · ${escapeHtml(where)} · last ${escapeHtml(stamp(new Date(item.last)))}</span></span>` +
          "</span></li>"
        );
      })
      .join("");
  }

  function listHtml(label, paths, distinct, answered) {
    if (!paths.length) return "";
    const top = Math.max(...paths.map((item) => item.count));
    const shown =
      distinct > paths.length
        ? `${paths.length} of ${plural(distinct, "path")}`
        : plural(distinct, "path");
    return (
      `<h4>${label} <span>${shown}</span></h4>` +
      `<ul class="sh-off-list">${pathsHtml(paths, top, answered)}</ul>`
    );
  }

  function blockingHtml(found) {
    const trail = found.trail;
    // a rule in a policy only stops what goes through that policy
    const around = trail.direct
      ? `<p class="sh-verdict is-watch"><b>${plural(trail.direct, "request")} came by a service's own address</b>, ` +
        "which no protection policy sees: a deny rule does not stop those. The service's row in the project shows who reaches it that way.</p>"
      : "";
    if (!found.commands.length) {
      return (
        "<h4>Blocking it</h4>" +
        around +
        '<p class="sh-quiet">No protection policy judged these requests, so this project has no rule list to add the address to.</p>'
      );
    }
    const blocks = found.commands
      .map(({ policy, command }) => {
        const verdict = trail.policies.find((item) => item.name === policy);
        let did = "";
        if (verdict) {
          did =
            verdict.denied === verdict.judged
              ? `already denied all ${count(verdict.judged)}`
              : `denied ${count(verdict.denied)} of ${count(verdict.judged)}`;
          // a rule in preview only logs: what it matched went through
          if (verdict.previewed) {
            did += ` · a rule in preview would have denied ${count(verdict.previewed)} more`;
          }
        }
        return (
          `<p class="sh-policy"><b>${escapeHtml(policy)}</b> <span class="sh-dim">${did}</span></p>` +
          `<button type="button" class="sh-command" data-copy="${escapeHtml(command)}" data-hint="Copy the command" data-hint-sub="OpsDeck never runs it.">` +
          // one flag per line on screen; what is copied stays one line
          `<code>${escapeHtml(command).replaceAll(" --", "\n  --")}</code><span aria-hidden="true">⧉</span></button>`
        );
      })
      .join("");
    return (
      "<h4>Blocking it</h4>" +
      around +
      blocks +
      '<p class="sh-quiet">Replace <code>PRIORITY</code> with a free rule number before running it: lower numbers run first, so it has to come before any rule that allows this address.</p>'
    );
  }

  function trailHtml(found) {
    const source = sourceOf(found.source_id);
    const trail = found.trail;
    const name = source?.name || "a removed source";
    const span = `${stamp(new Date(trail.first))}–${clock(new Date(trail.last))}`;
    const reach = trail.capped
      ? `<p class="sh-quiet">Only its newest ${count(trail.total)} requests were read, back to ${escapeHtml(stamp(new Date(trail.first)))}; it sent more before that.</p>`
      : "";
    const stats = STACK.map((measure) => {
      const value = trail.outcomes[measure] || 0;
      return `<span class="sh-stat${value ? "" : " is-zero"}"><i class="sh-dot sh-${measure}"></i>${count(value)} <small>${OUTCOMES[measure]}</small></span>`;
    }).join("");
    const reached = trail.surfaces
      .slice(0, 4)
      .map(
        ([surface, times]) =>
          `${escapeHtml(platformLabel(surface.platform))} ${escapeHtml(surface.name)} ×${count(times)}`
      )
      .join(" · ");
    const agents = trail.agents
      .map(([agent, times]) => `${escapeHtml(agent)} ×${count(times)}`)
      .join(" · ");
    const literal = `"${address.replaceAll('"', "")}"`;
    const url = source
      ? explorerUrl(
          source,
          `httpRequest.remoteIp=${literal} OR protoPayload.ip=${literal}`,
          trail.start,
          trail.end
        )
      : "";
    return (
      `<section class="sh-trail" data-source="${escapeHtml(found.source_id)}">` +
      `<h3 class="sh-trail-name">${escapeHtml(name)}<span>${plural(trail.total, "request")} · ${escapeHtml(span)}</span>` +
      `${url ? `<a class="sh-out" href="${escapeHtml(url)}" target="_blank" rel="noopener" data-hint="Its requests in the Logs Explorer">logs ↗</a>` : ""}</h3>` +
      reach +
      sparkHtml(trail, STACK, { tall: true }) +
      `<div class="sh-axis"><span>${escapeHtml(stamp(new Date(trail.start)))}</span><span>${escapeHtml(clock(new Date(trail.end)))}</span></div>` +
      `<p class="sh-trail-stats">${stats}</p>` +
      '<dl class="sh-facts">' +
      `<dt>Reached</dt><dd>${reached}</dd>` +
      `${agents ? `<dt>Sent as</dt><dd>${agents}</dd>` : ""}` +
      "</dl>" +
      listHtml("Answered", trail.answered, trail.answered_paths, true) +
      listHtml("Refused", trail.refused, trail.refused_paths, false) +
      blockingHtml(found) +
      "</section>"
    );
  }

  // ----- the whole report ------------------------------------------------------------

  // The one sentence the panel is opened for: did it get anything?
  function verdictHtml(seen) {
    const sum = (pick) => seen.reduce((total, found) => total + pick(found.trail), 0);
    const total = sum((trail) => trail.total);
    const answered = sum((trail) => trail.outcomes.ok || 0);
    const exposed = sum((trail) => trail.exposed);
    const cut = seen.some((found) => found.trail.capped) ? " read" : "";
    if (exposed) {
      return (
        `<p class="sh-verdict is-alert"><b>${plural(exposed, "path")} scanners ask for ${exposed === 1 ? "was" : "were"} served.</b> ` +
        `${exposed === 1 ? "It is" : "They are"} first under Answered: check what came back, since some apps answer 200 to any path.</p>`
      );
    }
    const turned = sum((trail) => trail.turned_away || 0);
    const passed = sum((trail) => trail.passed ?? trail.outcomes.ok ?? 0);
    const signIn = turned
      ? ` A sign-in in front answered ${turned >= total ? "all" : count(turned)} of them instead of a service.`
      : "";
    if (passed) {
      return (
        `<p class="sh-verdict"><b>${count(passed)} of its ${plural(total, "request")}${cut} were answered by a service</b>, ` +
        `none on a path scanners ask for.${signIn}</p>`
      );
    }
    if (answered) {
      // below 400, yet every one of those was the sign-in page
      return (
        `<p class="sh-verdict is-calm"><b>Nothing got past the sign-in:</b> of its ${plural(total, "request")}${cut}, ` +
        `${count(turned)} were answered by the sign-in in front, sent to sign in or refused, and no service answered any.</p>`
      );
    }
    return `<p class="sh-verdict is-calm"><b>Nothing was answered:</b> all ${plural(total, "request")}${cut} were refused or blocked.${signIn}</p>`;
  }

  function render() {
    const window = view.window();
    title.textContent = address || "Follow an address";
    if (!address) {
      meta.textContent = "";
      body.innerHTML =
        '<p class="sh-quiet">Type an IP address to see every request it sent to your projects ' +
        `in ${escapeHtml(window.words)}: what was answered, what was refused and how to block it.</p>`;
      return;
    }
    if (!report) {
      meta.textContent = `reading ${window.words}…`;
      body.innerHTML = '<div class="skeleton sh-skel-row"></div>'.repeat(3);
      return;
    }
    if (report.problem) {
      meta.textContent = window.words;
      body.innerHTML = `<p class="sh-problem">${messageHtml(report.problem)}</p>`;
      return;
    }
    const seen = report.sources
      .filter((found) => found.trail?.total)
      .sort((a, b) => b.trail.total - a.trail.total);
    const quiet = report.sources.filter((found) => found.trail && !found.trail.total);
    const failed = report.sources.filter((found) => found.problem);
    const where = seen.map((found) => found.trail).find((trail) => trail.network || trail.country);
    meta.textContent = [where?.network, where?.country, window.words].filter(Boolean).join(" · ");
    const names = (items) =>
      items
        .map((found) => escapeHtml(sourceOf(found.source_id)?.name || "a removed source"))
        .join(", ");
    body.innerHTML =
      (seen.length
        ? verdictHtml(seen) + seen.map(trailHtml).join("")
        : `<p class="sh-verdict is-calm"><b>Not seen in ${escapeHtml(window.words)}.</b> No project's request log holds a request from this address.</p>`) +
      (seen.length && quiet.length
        ? `<p class="sh-quiet sh-unseen">Not seen in ${names(quiet)}.</p>`
        : "") +
      failed
        .map(
          (found) =>
            `<p class="sh-problem"><b>${names([found])}</b>: ${messageHtml(found.problem)}</p>`
        )
        .join("");
    wire(seen);
  }

  // Every column's tooltip: its time and how the requests in it ended.
  function wire(seen) {
    for (const found of seen) {
      const section = body.querySelector(`[data-source="${CSS.escape(found.source_id)}"]`);
      const trail = found.trail;
      // a capped reading starts at its oldest request: before it nothing was read,
      // which is not the same as nothing sent
      const unread = trail.capped
        ? Math.floor(
            (new Date(trail.first) - new Date(trail.start)) / (trail.bucket_seconds * 1000)
          )
        : 0;
      for (const column of section.querySelectorAll(".sh-col")) {
        const index = Number(column.dataset.i);
        column.classList.toggle("is-unread", index < unread);
        tooltipContent.set(column, () => {
          const start = new Date(
            new Date(trail.start).getTime() + index * trail.bucket_seconds * 1000
          );
          const end = new Date(start.getTime() + trail.bucket_seconds * 1000);
          const lines = STACK.filter((measure) => trail.series[measure][index] > 0)
            .map(
              (measure) =>
                `<div class="gh-tooltip-sub"><i class="sh-dot sh-${measure}"></i>${count(trail.series[measure][index])} ${OUTCOMES[measure]}</div>`
            )
            .join("");
          return (
            `<div class="gh-tooltip-main">${escapeHtml(stamp(start))}–${escapeHtml(clock(end))}</div>` +
            (lines ||
              `<div class="gh-tooltip-sub">${index < unread ? "not read" : "nothing"}</div>`)
          );
        });
      }
    }
  }

  // ----- reading ---------------------------------------------------------------------

  async function load() {
    const mine = ++seq;
    report = null;
    render();
    let answer;
    try {
      answer = await api.shieldAddress(address, view.window().key);
    } catch (error) {
      answer = { problem: error.message };
    }
    if (mine !== seq) return;
    report = answer;
    render();
  }

  function open(value = "") {
    address = value.trim();
    input.value = address;
    drawer.hidden = false;
    requestAnimationFrame(() => drawer.classList.add("is-open"));
    body.scrollTop = 0;
    if (address) load();
    else {
      seq++;
      report = null;
      render();
      setTimeout(() => input.focus(), 60);
    }
  }

  function close() {
    if (!isOpen()) return;
    seq++;
    drawer.classList.remove("is-open");
    drawer.hidden = true;
  }

  document.getElementById("shield-trace-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (input.value.trim()) open(input.value);
  });
  document.getElementById("shield-drawer-close").addEventListener("click", close);
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !isOpen()) return;
    if (document.querySelector(".modal-backdrop:not([hidden])")) return;
    close();
  });
  body.addEventListener("click", async (event) => {
    const copy = event.target.closest("[data-copy]");
    if (!copy) return;
    try {
      await navigator.clipboard.writeText(copy.dataset.copy);
      toast("Command copied: set its PRIORITY before running it", "success");
    } catch {
      toast("Could not copy: select the command instead", "error");
    }
  });
  setupTooltips(drawer);

  return {
    open,
    close,
    isOpen,
    // the window on screen changed: what was read says nothing about the new one
    windowChanged: () => {
      if (!isOpen()) return;
      if (address) load();
      else render();
    },
  };
}
