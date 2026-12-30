const tabs = new Set(["115", "player", "pansou", "sources", "telegram", "channels", "bot", "paths", "network", "resources", "retention", "account", "backup"]);

export function legacyConfigTab(tab: string | null, fallback: string) {
  return tab && tabs.has(tab) ? tab : fallback;
}

// Only an operation ID travels with this route, never a caller-supplied return URL.
export function maintenanceOrigin(params: URLSearchParams): string | null {
  const id = params.get("operation");
  return params.get("return") === "maintenance" && id && /^[a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+){1,5}$/.test(id) && id.length <= 100 ? id : null;
}

export function configTabUrl(tab: string, origin: string | null) {
  const params = new URLSearchParams();
  if (origin) { params.set("return", "maintenance"); params.set("operation", origin); }
  const query = params.toString();
  return `/system/config/${encodeURIComponent(tab)}${query ? `?${query}` : ""}`;
}
