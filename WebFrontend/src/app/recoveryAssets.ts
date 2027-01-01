// Production Vite replaces this stub with a reference to the *same* emitted
// route chunk. Tests/dev deliberately use the regular importer.
export const systemUpdatesAsset: string | null = null;

export function retryModuleUrl(asset: string, stem: string): string {
  // Only a build-provided same-origin hashed asset, not an error-derived URL.
  const url = new URL(asset);
  const prefix = "/assets/"+stem+"-";
  if (url.origin !== window.location.origin || url.username || url.password || url.search || url.hash ||
      !url.pathname.startsWith(prefix) || !/^[\w-]{8}\.js$/.test(url.pathname.slice(prefix.length))) throw new Error("页面资源版本无法确认");
  // Fresh per user-initiated retry, also across a manual document refresh.
  // This is a cache key, not a secret; works on LAN HTTP.
  const entropy = new Uint32Array(4);
  crypto.getRandomValues(entropy);
  url.searchParams.set("am_retry", Array.from(entropy, n=>n.toString(16).padStart(8,"0")).join(""));
  return url.href;
}
