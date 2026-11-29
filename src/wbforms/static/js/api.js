export async function apiFetch(path, options = {}) {
  const token = localStorage.getItem("token");
  const headers = {
    "Content-Type": "application/json",
    ...(options.headers || {}),
  };
  if (token) headers.Authorization = `Bearer ${token}`;

  const resp = await fetch(path, { ...options, headers });

  if (resp.status === 401) {
    localStorage.removeItem("token");
    window.location.href = "/";
    return null;
  }
  if (resp.status === 204) return null;
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(text || `HTTP ${resp.status}`);
  }
  const data = await resp.json();
  // The item write endpoints report skipped sitelink changes (e.g. WMF-blocked
  // page check on FactGrid) via this header; attach them to the payload.
  const warnHeader = resp.headers.get("X-Sitelink-Warnings");
  if (warnHeader && data && typeof data === "object" && !Array.isArray(data)) {
    try {
      data.__sitelink_warnings = JSON.parse(warnHeader);
    } catch {
      /* ignore malformed header */
    }
  }
  return data;
}

export async function apiPost(path, body) {
  return apiFetch(path, { method: "POST", body: JSON.stringify(body) });
}

export async function apiPut(path, body) {
  return apiFetch(path, { method: "PUT", body: JSON.stringify(body) });
}

export async function apiDelete(path) {
  return apiFetch(path, { method: "DELETE" });
}
