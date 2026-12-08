// The map of a project's ways in, the same reading as the list drawn as
// paths: every line leaves the "Internet" rail on the left, so a line is a
// way a stranger can knock. Through a load balancer it goes on to the policy
// that judges it (or straight past that column when none does) and to the
// service behind; a service that also answers at its own address gets a line
// of its own under its row, which meets no balancer and no policy; a
// database gets one when networks on the internet may connect to it.
//
// The layout is the module's own and deterministic: three columns, one row
// per thing that answers, a balancer and a policy on the row of the first
// service they lead to. Nothing moves between refreshes unless the project
// did. Nodes are HTML over one SVG of lines, both placed from the same
// numbers, so nothing is measured in the page.

import { escapeHtml } from "./ui.js";

const ROW = 52;
const NODE = 38;
const HEAD = 28;
const RAIL = 5; // x of the rail
const MIN_WIDTH = 760;
const GUTTER = ROW / 2; // under a row's middle: where an own-address line runs, clear of every node
const HOOK = 22; // how far into a service's node its own-address line comes up

// what a line means; the legend spells the three out
const STYLE = {
  plain: "is-plain", // a way in
  bare: "is-bare", // nothing judges it, or it goes around what would
  asked: "is-asked", // an identity is asked first
};

const curve = (x1, y1, x2, y2) => {
  const middle = ((x1 + x2) / 2).toFixed(1);
  return `C ${middle} ${y1}, ${middle} ${y2}, ${x2} ${y2}`;
};
// a line's width from how much it carried: 30,000 requests read heavier than 30
const heft = (requests) =>
  (1.25 + Math.min(3.25, Math.log10(1 + (requests || 0)) * 0.75)).toFixed(2);

export function createShieldMap({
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
}) {
  const fits = (width) => width >= MIN_WIDTH;

  // Who sits where. Rows are handed out in the order the ways in are read:
  // each balancer's services, policy by policy, then what no route leads to.
  function layout(state) {
    const { overview } = state;
    const routes = state.routes || [];
    const traffics = new Map(
      overview.surfaces.map((traffic, index) => [surfaceKey(traffic.surface), { traffic, index }])
    );
    const nodes = new Map();
    const taken = new Set(); // "column|row"
    let rows = 0;
    const place = (node, column, row) => {
      const free = row !== undefined && !taken.has(`${column}|${row}`);
      node.column = column;
      node.row = free ? row : rows++;
      taken.add(`${column}|${node.row}`);
      return node;
    };
    const node = (surface, extra = {}) => {
      const key = surfaceKey(surface);
      if (!nodes.has(key)) {
        nodes.set(key, { key, surface, ways: [], ...traffics.get(key), ...extra });
      }
      return nodes.get(key);
    };
    const weight = (surface) => traffics.get(surfaceKey(surface))?.traffic.requests || 0;
    const shown = (role) =>
      overview.surfaces
        .map((traffic) => traffic.surface)
        .filter((surface) => surface.role === role)
        .sort((a, b) => weight(b) - weight(a));
    const gatewayOf = (route) => ({
      role: "gateway",
      platform: "load_balancer",
      name: route.gateway,
      scope: route.scope || "",
    });

    const ways = [];
    const way = (fields) => {
      const made = { id: `w${ways.length}`, ...fields };
      ways.push(made);
      for (const part of made.through) part.ways.push(made.id);
      return made;
    };

    // the balancers the project shows, then the ones only the routes name
    const gateways = [...shown("gateway")];
    for (const route of routes) {
      const surface = gatewayOf(route);
      if (!gateways.some((known) => surfaceKey(known) === surfaceKey(surface))) {
        gateways.push(surface);
      }
    }
    const unrouted = [];
    const bare = new Set(); // the rows of the policies' column a line without a policy crosses
    for (const surface of gateways) {
      const mine = routes
        .filter((route) => route.gateway === surface.name && (route.scope || "") === surface.scope)
        .sort(
          (a, b) =>
            Number(!a.policy) - Number(!b.policy) ||
            a.policy.localeCompare(b.policy) ||
            a.name.localeCompare(b.name)
        );
      if (!mine.length) {
        unrouted.push(surface);
        continue;
      }
      const gateway = node(surface);
      for (const route of mine) {
        // backends that lead to nothing the shield draws share one end per policy
        const target = route.service
          ? node(route.service)
          : node(
              {
                role: "elsewhere",
                platform: "",
                name: `${gateway.key}|${route.policy}`,
                scope: "",
              },
              { backends: [] }
            );
        if (target.row === undefined) place(target, "service", rows++);
        target.backends?.push(route.name);
        if (gateway.row === undefined) place(gateway, "gateway", target.row);
        let policy = null;
        // where the line crosses the policies' column: at its policy, or, with
        // none, on a row of that column nothing else stands on
        let pass = target.row;
        if (!route.policy) {
          if (taken.has(`policy|${pass}`) && !bare.has(`${pass}`)) pass = rows++;
          taken.add(`policy|${pass}`);
          bare.add(`${pass}`);
        }
        if (route.policy) {
          policy = node({
            role: "protection",
            platform: "cloud_armor",
            name: route.policy,
            scope: route.scope || "",
          });
          if (policy.row === undefined) place(policy, "policy", target.row);
        }
        way({
          kind: "route",
          route,
          gateway,
          policy,
          target,
          pass: policy ? policy.row : pass,
          through: policy ? [gateway, policy, target] : [gateway, target],
        });
      }
    }
    for (const surface of unrouted) place(node(surface), "gateway", rows++);
    for (const surface of shown("protection")) {
      const policy = node(surface);
      if (policy.row === undefined) place(policy, "policy", rows++);
    }
    for (const surface of shown("service")) {
      const service = node(surface);
      if (service.row === undefined) place(service, "service", rows++);
    }
    const databases = shown("database").map((surface) => node(surface));
    const split = databases.length ? rows : null; // the row the databases start on
    for (const database of databases) place(database, "service", rows++);

    // the lines that leave the rail
    for (const item of nodes.values()) {
      const { surface } = item;
      if (surface.role === "gateway") {
        way({ kind: "front", target: item, through: [item] });
      } else if (surface.role === "service") {
        const door = doorOf(state, surface);
        const direct = directOf(state, surface);
        const used = Boolean(direct?.outside || direct?.callers?.length);
        // an address of its own that takes requests: the door says so, or the logs show it
        if (door?.reach === "anywhere" || (!door?.reach && used)) {
          way({ kind: "own", target: item, door, direct, through: [item] });
        }
      } else if (surface.role === "database") {
        const door = doorOf(state, surface);
        if (door && ["anywhere", "listed", "gateway"].includes(door.reach)) {
          way({ kind: "database", target: item, door, through: [item] });
        }
      }
    }
    // A balancer's own line is part of every route through it, so pointing at
    // one way in lights it all the way back to the rail.
    for (const front of ways.filter((item) => item.kind === "front")) {
      const led = ways.filter((item) => item.kind === "route" && item.gateway === front.target);
      front.member = [front.id, ...led.map((item) => item.id)];
    }
    return { nodes: [...nodes.values()], ways, rows, split };
  }

  function columns(width) {
    const usable = width - RAIL;
    const gateway = Math.round(usable * 0.2);
    const policy = Math.round(usable * 0.25);
    const service = Math.round(usable * 0.3);
    const gap = Math.floor((usable - gateway - policy - service) / 3);
    const x = { gateway: RAIL + gap };
    x.policy = x.gateway + gateway + gap;
    x.service = width - service;
    return { x, width: { gateway, policy, service } };
  }

  // A line as an SVG path and what its tooltip says. `around` is a way past
  // a policy that judges the service's other ways in.
  function wayHtml(state, way, grid, y) {
    const { x, width } = grid;
    const at = y(way.target.row);
    const member = (way.member || [way.id]).join(" ");
    const protection = hasProtection(state.overview);
    let d = "";
    let style = STYLE.plain;
    let stroke = 1.5;
    let title = "";
    let sub = "";
    let tag = "";
    let mark = "";
    let level = "";
    if (way.kind === "front") {
      d = `M ${RAIL} ${at} H ${x.gateway}`;
      stroke = heft(way.target.traffic?.requests);
      title = `To ${way.target.surface.name}`;
      sub = way.target.traffic
        ? `${count(way.target.traffic.requests)} requests reached this load balancer.`
        : "A load balancer the routes name; it reported no traffic in this window.";
    } else if (way.kind === "route") {
      const { route, gateway, policy, target } = way;
      const from = y(gateway.row);
      const middle = y(way.pass);
      d =
        `M ${x.gateway + width.gateway} ${from} ${curve(x.gateway + width.gateway, from, x.policy, middle)} ` +
        `H ${x.policy + width.policy} ${curve(x.policy + width.policy, middle, x.service, at)}`;
      if (!policy) {
        style = protection ? STYLE.bare : `${STYLE.bare} is-calm`;
        tag = `<span class="sh-map-tag${protection ? " is-bare" : ""}" data-ways="${member}" style="left:${x.policy + width.policy / 2}px;top:${middle}px">no policy</span>`;
      }
      if (route.sign_in) {
        mark = `<circle class="sh-way-signin" data-ways="${member}" cx="${x.service - 7}" cy="${at}" r="4"></circle>`;
      }
      const hosts = route.hosts.length ? route.hosts.join(", ") : "any other host";
      title = `${route.gateway} › ${route.name}`;
      sub =
        `${hosts}. ${policy ? `Judged by ${route.policy}` : "No protection policy judges it"}; ` +
        `${route.sign_in ? `people sign in at ${route.sign_in}` : "no sign-in is asked"}.`;
      // one incident, one line: both ends stand out
      if (gateway.traffic && target.traffic) {
        const flagged = (item) =>
          state.overview.signals.find((signal) => surfaceKey(signal.surface) === item.key)?.level;
        if (flagged(gateway) && flagged(target)) level = flagged(target);
      }
    } else if (way.kind === "own") {
      const { door, direct, target } = way;
      const routed = target.ways.some((id) => id !== way.id);
      const covered = state.routes?.some(
        (route) => route.policy && route.service && surfaceKey(route.service) === target.key
      );
      const outside = direct?.outside || 0;
      if (guarded(door)) style = STYLE.asked;
      else if (covered) style = outside && direct.answered ? `${STYLE.bare} is-used` : STYLE.bare;
      // dots of any weight read as beads: only a line that asks nothing grows with its use
      if (!guarded(door)) stroke = heft(outside);
      if (routed) {
        const under = at + GUTTER;
        const hook = x.service + HOOK;
        d = `M ${RAIL} ${under} H ${hook - 6} q 6 0 6 -6 V ${at + NODE / 2}`;
        if (outside) tag = tagHtml(member, `${count(outside)} direct`, style, RAIL + 14, under);
      } else {
        d = `M ${RAIL} ${at} H ${x.service}`;
        if (outside) tag = tagHtml(member, `${count(outside)} direct`, style, RAIL + 14, at);
      }
      title = `${target.surface.name} at its own address`;
      const asks = guarded(door)
        ? "The platform asks who is calling before the application runs."
        : "Nobody is asked who they are before the application runs.";
      const around =
        covered && !guarded(door) ? " It is a way around the policy on its other ways in." : "";
      const seen = outside
        ? ` ${count(outside)} requests from outside came this way, ${count(direct.answered)} answered.`
        : " No request from outside came this way in this window.";
      sub = `No load balancer or protection policy sees these requests. ${asks}${around}${seen}`;
    } else {
      const { door, target } = way;
      d = `M ${RAIL} ${at} H ${x.service}`;
      title = `Networks that reach ${target.surface.name}`;
      sub = door.detail ? `${door.detail[0].toUpperCase()}${door.detail.slice(1)}.` : "";
      if (door.reach === "anywhere") {
        style = `${STYLE.bare} is-used`;
        stroke = 2.5;
        tag = tagHtml(member, "any address", style, RAIL + 14, at);
      } else if (door.reach === "gateway") {
        style = STYLE.asked;
      } else {
        style = `${STYLE.plain} is-faint`; // its node already says how many networks
      }
    }
    const lines =
      `<path class="sh-way ${style}${level ? ` is-${level}` : ""}" data-ways="${member}" d="${d}" style="stroke-width:${stroke}"></path>` +
      mark +
      // a wide, unseen twin: a 1.5 px line is too thin to point at
      `<path class="sh-way-hit" data-ways="${member}" d="${d}" data-hint="${escapeHtml(title)}" data-hint-sub="${escapeHtml(sub)}"></path>`;
    return { lines, tag };
  }

  const tagHtml = (member, text, style, left, top) =>
    `<span class="sh-map-tag is-left${style.includes("is-bare") ? " is-bare" : ""}" data-ways="${member}" style="left:${left}px;top:${top}px">${escapeHtml(text)}</span>`;

  function nodeHtml(state, item, grid, y) {
    const { surface, traffic } = item;
    const left = grid.x[item.column];
    const width = grid.width[item.column];
    const place = `left:${left}px;top:${y(item.row) - NODE / 2}px;width:${width}px`;
    const ways = item.ways.join(" ");
    if (surface.role === "elsewhere") {
      const many = item.backends.length;
      return (
        `<span class="sh-node is-ghost" style="${place}" data-ways="${ways}" data-hint="Not a service the shield draws" ` +
        `data-hint-sub="${escapeHtml(item.backends.join(", "))}: a backend that picks its service from the URL, a bucket-like group or instances.">` +
        `<span class="sh-node-top"><span class="sh-node-name">${many === 1 ? escapeHtml(item.backends[0]) : `${many} backends`}</span></span>` +
        '<span class="sh-node-sub"><span>leads elsewhere</span></span></span>'
      );
    }
    const scope = surface.scope
      ? ` <span class="sh-scope">${escapeHtml(surface.scope)}</span>`
      : "";
    const name = `<span class="sh-node-name" data-tip="${escapeHtml(surface.name)}">${escapeHtml(surface.name)}</span>`;
    if (!traffic) {
      return (
        `<span class="sh-node is-ghost" style="${place}" data-ways="${ways}" data-hint="No traffic in this window" ` +
        'data-hint-sub="The load balancers name it, but it reported nothing lately, so it has no row.">' +
        `<span class="sh-node-top">${name}</span>` +
        `<span class="sh-node-sub"><span>${escapeHtml(platformLabel(surface.platform))}${scope}</span></span></span>`
      );
    }
    const level =
      state.overview.signals.find((signal) => surfaceKey(signal.surface) === item.key)?.level ||
      shiftLevel(state, surface);
    let number = `${count(traffic.requests)} req`;
    if (surface.role === "protection") number = `${count(traffic.totals.blocked || 0)} blocked`;
    if (surface.role === "database") number = `peak ${count(traffic.totals.connections || 0)} conn`;
    const door =
      surface.role === "service" || surface.role === "database" ? doorChip(state, surface) : "";
    const open = state.open.has(item.key);
    return (
      `<button type="button" class="sh-node is-${surface.role}${level ? ` is-${level}` : ""}${open ? " is-open" : ""}" style="${place}" ` +
      `data-act="node" data-key="${escapeHtml(item.key)}" data-ways="${ways}" aria-pressed="${open}">` +
      `<span class="sh-node-top">${name}${flagHtml(traffic, state.overview.signals)}</span>` +
      `<span class="sh-node-sub"><span>${escapeHtml(platformLabel(surface.platform))}${scope}</span>${door}${shiftChip(state, surface)}` +
      `<span class="sh-node-num">${number}</span></span></button>`
    );
  }

  function html(state, width) {
    const found = layout(state);
    if (!found.nodes.length) return "";
    const grid = columns(width);
    const gap = found.split === null ? 0 : HEAD; // room for the databases' heading
    const y = (row) =>
      HEAD + row * ROW + ROW / 2 + (found.split !== null && row >= found.split ? gap : 0);
    const height = HEAD + found.rows * ROW + gap + 6;
    const drawn = found.ways.map((way) => wayHtml(state, way, grid, y));
    const policies = found.nodes.some((item) => item.surface.role === "protection");
    const heads = [
      ["Internet", 0],
      ["Load balancers", grid.x.gateway],
      [policies ? "Policies" : "Policies · none", grid.x.policy],
      ["Services", grid.x.service],
    ]
      .map(
        ([label, left]) => `<span class="sh-map-head" style="left:${left}px;top:0">${label}</span>`
      )
      .join("");
    const databases =
      found.split === null
        ? ""
        : `<span class="sh-map-head" style="left:${grid.x.service}px;top:${HEAD + found.split * ROW + 4}px">Databases</span>`;
    const reading = state.routes
      ? ""
      : '<p class="sh-note sh-pending">reading the ways in through the load balancers…</p>';
    const unread = Object.entries(state.routesUnread || {})
      .map(
        ([place, why]) =>
          `<p class="sh-note">The load balancers of ${escapeHtml(place || "this project")} could not be read: ${escapeHtml(why)}</p>`
      )
      .join("");
    const lone = found.nodes.some(
      (item) =>
        item.surface.role === "gateway" &&
        item.traffic &&
        item.ways.length === 1 &&
        routesRead(state, item.surface)
    );
    return (
      `<div class="sh-map" style="height:${height}px" role="group" aria-label="Ways in">` +
      `<svg class="sh-map-lines" width="${width}" height="${height}" aria-hidden="true">` +
      `<line class="sh-rail" x1="${RAIL}" y1="${HEAD - 4}" x2="${RAIL}" y2="${height}"></line>` +
      `${drawn.map((item) => item.lines).join("")}</svg>` +
      `${heads}${databases}${drawn.map((item) => item.tag).join("")}` +
      `${found.nodes.map((item) => nodeHtml(state, item, grid, y)).join("")}</div>` +
      '<p class="sh-map-legend">' +
      '<span><i class="sh-way-key is-plain"></i>a way in</span>' +
      '<span><i class="sh-way-key is-bare"></i>nothing judges it, or it goes around what would</span>' +
      '<span><i class="sh-way-key is-asked"></i>an identity is asked first</span>' +
      '<span><i class="sh-way-key is-signin"></i>sign-in on the way</span>' +
      "<span>a line from the left edge is a way a stranger can knock</span></p>" +
      `${reading}${unread}` +
      `${lone ? '<p class="sh-note">A load balancer with no line onward leads to no backend that could be read: it only redirects, or the platform runs it itself (a domain mapped straight to a service).</p>' : ""}`
    );
  }

  // Pointing at a node or a line lights the ways it takes part in and dims
  // the rest; class toggles only, on whatever map the pointer is in.
  function wire(container) {
    const light = (target) => {
      const map = target?.closest(".sh-map");
      for (const other of container.querySelectorAll(".sh-map.has-focus")) {
        if (other === map) continue;
        other.classList.remove("has-focus");
      }
      if (!map) return;
      const said = target.closest("[data-ways]")?.dataset.ways || "";
      const ways = new Set(said.split(" ").filter(Boolean));
      map.classList.toggle("has-focus", ways.size > 0);
      for (const element of map.querySelectorAll("[data-ways]")) {
        const lit = element.dataset.ways.split(" ").some((id) => ways.has(id));
        element.classList.toggle("is-lit", lit);
      }
    };
    container.addEventListener("mouseover", (event) => light(event.target));
    container.addEventListener("focusin", (event) => light(event.target));
    container.addEventListener("mouseleave", () => light(null));
    container.addEventListener("focusout", () => light(null));
  }

  return { fits, html, wire };
}
