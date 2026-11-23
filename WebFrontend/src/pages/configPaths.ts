const tabs = new Set(["115", "player", "pansou", "telegram", "channels", "bot", "paths", "network", "resources", "retention"]);

export function legacyConfigTab(tab: string | null, fallback: string) {
  return tab && tabs.has(tab) ? tab : fallback;
}
