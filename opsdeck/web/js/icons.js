// Line icons shared by the sidebars, drawn like the eye of watched filters:
// 24-unit box, 2-unit stroke in the text color, sized by the caller.

const svg = (size, body) =>
  `<svg viewBox="0 0 24 24" width="${size}" height="${size}" aria-hidden="true" fill="none" ` +
  `stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;

export const eyeIcon = (size = 13) =>
  svg(
    size,
    '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12Z"/>' +
      '<circle cx="12" cy="12" r="3" fill="currentColor" stroke="none"/>'
  );

// Checking what can be read of a project.
export const pulseIcon = (size = 13) =>
  svg(size, '<path d="M2.5 12h4.5l2.5-6.5 5 13 2.5-6.5h4.5"/>');

export const bellIcon = (size = 13) =>
  svg(
    size,
    '<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>'
  );

// How a service lets requests in (the Shield's doors).
export const globeIcon = (size = 13) =>
  svg(
    size,
    '<circle cx="12" cy="12" r="9"/><path d="M3 12h18"/>' +
      '<path d="M12 3c2.6 2.5 4 5.6 4 9s-1.4 6.5-4 9c-2.6-2.5-4-5.6-4-9s1.4-6.5 4-9Z"/>'
  );

export const keyIcon = (size = 13) =>
  svg(
    size,
    '<circle cx="8" cy="15.5" r="4.5"/><path d="m11.3 12.2 8.7-8.7"/><path d="m16 7.5 3 3"/>'
  );

export const personIcon = (size = 13) =>
  svg(size, '<circle cx="12" cy="8" r="4"/><path d="M4.5 21a7.5 7.5 0 0 1 15 0"/>');

export const gateIcon = (size = 13) =>
  svg(size, '<path d="M3 12h11"/><path d="m10.5 8 4 4-4 4"/><path d="M19.5 4v16"/>');

// A workload's own account (who reads the Shield's buckets).
export const serviceIcon = (size = 13) =>
  svg(
    size,
    '<rect x="4" y="4" width="16" height="7" rx="1.5"/><rect x="4" y="13" width="16" height="7" rx="1.5"/>' +
      '<path d="M8 7.5h.01"/><path d="M8 16.5h.01"/>'
  );
