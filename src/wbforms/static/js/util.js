// Shared small helpers for the static frontend.

// True when a dump value looks like a web link (starts with http:// or
// https://) and can be rendered as an anchor opening in a new tab.
export function isHttpUrl(v) {
  return typeof v === "string" && /^https?:\/\//i.test(v.trim());
}
