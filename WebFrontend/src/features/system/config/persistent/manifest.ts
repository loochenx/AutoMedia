import { concealed, type Schema, type Snapshot } from "./model";

export const manifestFormat = "automedia.settings.v1";
export type Manifest = Schema["PortableSettingsManifest"];
export type Omission = NonNullable<Manifest["omissions"]>[number];
const formatHint = "请选择 AutoMedia 导出的 JSON 配置文件。";

// Intersect server capability with the client's known portable schema: a future or
// malformed response must never turn credentials or service addresses into an export.
const roots=new Set(["tempDir","targetDir","recycleDir","localMediaRoot","embyMediaRoot"]);
const knownPortable=new Set([...roots,"logBufferSize","tmdbUseProxy","tmdbAPIBaseURL","playBaseURL"]);
export function portable(k: string, snapshot: Snapshot) {
  return knownPortable.has(k) && Object.hasOwn(snapshot.fields, k) && snapshot.fields[k].supported && Array.isArray(snapshot.portableKeys) && snapshot.portableKeys.includes(k) && !concealed(k, snapshot.fields[k]);
}
export function portableValue(k:string, val:unknown): val is string|number|boolean {
  if(k==="tmdbAPIBaseURL")return val==="https://api.themoviedb.org/3" || val==="https://api.tmdb.org/3";
  if(k==="playBaseURL")return val==="/proxy/play";
  if(k==="logBufferSize")return typeof val==="number" && Number.isSafeInteger(val) && val>=100 && val<=50000;
  if(k==="tmdbUseProxy")return typeof val==="boolean";
  if(roots.has(k) && typeof val==="string" && val.length<=65536 && val===val.trim() && val.startsWith("/") && !val.includes("\\") && !Array.from(val).some(c=>{const n=c.codePointAt(0)!;return n<32 || (n>=127 && n<=159);})) {
    return val.slice(1).split("/").every(part => part!=="" && part!=="." && part!=="..");
  }
  return false;
}
function object(v: unknown): v is Record<string, unknown> {
  return !!v && typeof v === "object" && !Array.isArray(v);
}
export function checkManifest(v: unknown, snapshot: Snapshot): asserts v is Manifest {
  if (!object(v) || v.format !== manifestFormat || !object(v.settings) || Object.keys(v).some(k => !["format","settings","omissions"].includes(k))) throw new Error(formatHint);
  if (v.omissions!==undefined && (!Array.isArray(v.omissions) || v.omissions.some(o => !object(o) || typeof o.key!=="string" || !Object.hasOwn(snapshot.fields,o.key) || typeof o.configured!=="boolean" || !["private","unsupported","not_portable","cleared"].includes(String(o.reason)) || Object.keys(o).some(k=>!["key","configured","reason"].includes(k))))) throw new Error(formatHint);
  const omissionKeys=Array.isArray(v.omissions)?v.omissions.map(o=>o.key as string):[];
  if(new Set(omissionKeys).size!==omissionKeys.length || omissionKeys.some(k=>Object.hasOwn(v.settings as object,k)))throw new Error(formatHint);
  if (Object.entries(v.settings).some(([k, val]) => !portable(k, snapshot) || !portableValue(k,val))) {
    throw new Error("文件含不可导入的设置或凭据，未提交。请使用脱敏导出文件。");
  }
}
export function parseUniqueJSON(text: string): unknown {
  let parsed: unknown;
  try { parsed = JSON.parse(text); } catch { throw new Error(formatHint); }
  // JSON.parse discards earlier duplicates. Don't upload their raw bytes even if the
  // surviving setting is portable. Tokenize only after standard JSON syntax validation.
  const objects: Set<string>[] = [];
  const tokens = text.match(/"(?:\\.|[^"\\])*"|[{}[\]:]/g) ?? [];
  for (let index = 0; index < tokens.length; index++) {
    const token = tokens[index];
    if (token === "{") objects.push(new Set());
    else if (token === "}") objects.pop();
    else if (token.startsWith('"') && tokens[index + 1] === ":") {
      const key: string = JSON.parse(token), obj = objects.at(-1);
      if (obj?.has(key)) throw new Error("配置文件含重复字段，未提交。");
      obj?.add(key);
    }
  }
  return parsed;
}
export function parseManifest(text: string, snapshot: Snapshot): Manifest {
  const parsed=parseUniqueJSON(text);
  checkManifest(parsed, snapshot);
  return parsed;
}
