// Thin wrapper around the backend HTTP API.

async function request(path, options = {}) {
  const response = await fetch(path, options);
  if (response.status === 204) return null;
  const isJson = (response.headers.get("content-type") || "").includes("json");
  const body = isJson ? await response.json() : null;
  if (!response.ok) {
    const detail = body?.detail ? body.detail : `HTTP ${response.status}`;
    const error = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    error.status = response.status;
    throw error;
  }
  return body;
}

function json(method, payload) {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  };
}

export const api = {
  health: () => request("/api/health"),
  version: () => request("/api/version"),

  listLinks: () => request("/api/links"),
  createLink: (data) => request("/api/links", json("POST", data)),
  updateLink: (id, data) => request(`/api/links/${id}`, json("PUT", data)),
  deleteLink: (id) => request(`/api/links/${id}`, { method: "DELETE" }),
  reorderLinks: (ids) => request("/api/links/order", json("PUT", { ids })),

  listFilters: () => request("/api/filters"),
  createFilter: (data) => request("/api/filters", json("POST", data)),
  updateFilter: (id, data) => request(`/api/filters/${id}`, json("PUT", data)),
  deleteFilter: (id) => request(`/api/filters/${id}`, { method: "DELETE" }),
  reorderFilters: (ids) => request("/api/filters/order", json("PUT", { ids })),
  watchFilter: (id, watch) => request(`/api/filters/${id}/watch`, json("PUT", { watch })),
  // seenAt: entries up to that instant were seen (default: up to now)
  markFilterSeen: (id, seenAt = null) =>
    request(`/api/filters/${id}/seen`, json("POST", { seen_at: seenAt })),
  logsUnseen: () => request("/api/filters/unseen"),

  listSources: () => request("/api/sources"),
  createSource: (data) => request("/api/sources", json("POST", data)),
  checkSource: (data) => request("/api/sources/check", json("POST", data)),
  updateSource: (id, data) => request(`/api/sources/${id}`, json("PUT", data)),
  deleteSource: (id) => request(`/api/sources/${id}`, { method: "DELETE" }),

  // range: {since, until, bands} for the new entries of a watched filter
  runFilter: (id, refinements = [], range = {}) =>
    request(`/api/filters/${id}/query`, json("POST", { refinements, ...range })),
  queryLogs: (data) => request("/api/logs/query", json("POST", data)),
  deploys: (data) => request("/api/deploys", json("POST", data)),

  // window: "1h", "6h", "24h" or "7d"
  shieldStanding: () => request("/api/shield/standing"),
  shieldOverview: (id, window) => request(`/api/shield/sources/${id}?window=${window}`),
  shieldChanges: (id) => request(`/api/shield/sources/${id}/changes`),
  shieldRefused: (id, window) => request(`/api/shield/sources/${id}/refused?window=${window}`),
  shieldDoors: (id, window) => request(`/api/shield/sources/${id}/doors?window=${window}`),
  shieldStores: (id) => request(`/api/shield/sources/${id}/stores`),
  shieldReaders: (id, window) => request(`/api/shield/sources/${id}/readers?window=${window}`),
  shieldAccept: (id, keys) =>
    request(`/api/shield/sources/${id}/exposure/accept`, json("POST", { keys })),
  shieldDirect: (id, window) => request(`/api/shield/sources/${id}/direct?window=${window}`),
  // stretch: {since, until} to read only that part of the window
  shieldBehind: (id, surface, measure, window, stretch = {}) =>
    request(
      `/api/shield/sources/${id}/behind?${new URLSearchParams({
        role: surface.role,
        platform: surface.platform,
        name: surface.name,
        scope: surface.scope || "",
        measure,
        window,
        ...stretch,
      })}`
    ),
  shieldAddress: (address, window) =>
    request(`/api/shield/addresses/${encodeURIComponent(address)}?window=${window}`),

  // window: "24h", "7d" or "30d"
  alertsStanding: () => request("/api/alerts/standing"),
  alertsOverview: (id, window) => request(`/api/alerts/sources/${id}?window=${window}`),
  alertsIncident: (id, incident, window) =>
    request(`/api/alerts/sources/${id}/incidents/${encodeURIComponent(incident)}?window=${window}`),
  alertsIncidentLogs: (id, incident, window) =>
    request(
      `/api/alerts/sources/${id}/incidents/${encodeURIComponent(incident)}/logs?window=${window}`
    ),

  listGithubFeeds: () => request("/api/github/feeds"),
  createGithubFeed: (data) => request("/api/github/feeds", json("POST", data)),
  updateGithubFeed: (id, data) => request(`/api/github/feeds/${id}`, json("PUT", data)),
  deleteGithubFeed: (id) => request(`/api/github/feeds/${id}`, { method: "DELETE" }),
  reorderGithubFeeds: (ids) => request("/api/github/feeds/order", json("PUT", { ids })),
  // keepalive lets the request outlive the page (marking seen on pagehide)
  markGithubSeen: (id, seenAt, keepalive = false) =>
    request(`/api/github/feeds/${id}/seen`, { ...json("POST", { seen_at: seenAt }), keepalive }),
  githubUnseen: () => request("/api/github/feeds/unseen"),
  githubToken: () => request("/api/github/token"),
  previewGithubFeed: (data) => request("/api/github/feeds/preview", json("POST", data)),
  runFeed: (id) => request(`/api/github/feeds/${id}/query`, { method: "POST" }),
  feedContributions: (id, data) =>
    request(`/api/github/feeds/${id}/contributions`, json("POST", data)),
  feedContributionDay: (id, data) =>
    request(`/api/github/feeds/${id}/contributions/day`, json("POST", data)),
  feedWip: (id, data) => request(`/api/github/feeds/${id}/wip`, json("POST", data)),
  githubEventContext: (subject) => request("/api/github/events/context", json("POST", subject)),
  queryGithub: (data) => request("/api/github/events/query", json("POST", data)),
  githubOrgRepos: (org) => request(`/api/github/orgs/${encodeURIComponent(org)}/repos`),

  checkBackup: (backup) => request("/api/backup/check", json("POST", backup)),
  restoreBackup: (backup) => request("/api/backup/restore", json("POST", backup)),
  exportShare: (data) => request("/api/share/export", json("POST", data)),
  checkShare: (bundle) => request("/api/share/check", json("POST", bundle)),
  importShare: (data) => request("/api/share/import", json("POST", data)),

  getSettings: () => request("/api/settings"),
  saveSettings: (data) => request("/api/settings", json("PUT", data)),

  uploadImage: (file) => {
    const form = new FormData();
    form.append("file", file);
    return request("/api/images", { method: "POST", body: form });
  },
};
