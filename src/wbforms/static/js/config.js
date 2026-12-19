import { apiFetch } from "./api.js";

// Public runtime configuration (/api/config), shared by all components.
// The promise is cached so the whole SPA triggers a single fetch: app.js
// stores the result in its reactive state, other components (e.g.
// ItemSearchInput) read individual flags from it.
let _configPromise = null;

export function getConfig() {
  if (!_configPromise) {
    _configPromise = apiFetch("/api/config");
  }
  return _configPromise;
}
