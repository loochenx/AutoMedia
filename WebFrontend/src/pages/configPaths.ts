const tabs = new Set(["115", "player", "pansou", "telegram", "channels", "bot", "paths", "network", "resources", "retention"]);

export function legacyConfigPath(tab: string | null, fallback: string): string {
  return `/config?tab=${tabs.has(tab || "") ? tab : fallback}`;
}
