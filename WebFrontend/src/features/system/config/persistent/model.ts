import { api } from "@/api";
import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";

import type { components } from "@/generated/api";
export type Schema = components["schemas"];
export type Field = Schema["SettingField"];
export type Scalar = Exclude<Field["value"], undefined>;
export type Snapshot = Pick<Schema["SettingsResponse"], "revision" | "effectiveRevision" | "fields" | "restartRequiredKeys" | "portableKeys">;
export type Changes = Schema["SettingsSave"]["changes"];
export const endpoint = "/api/v1/settings";
export const queryKey = ["settings"] as const;
// Recognize the documented old flat settings contract, including servers
// that expose only supported fields. An empty object is not a legacy response.
const legacyScalarTypes: Record<string, "text"|"boolean"|"integer"> = {
  tempDir:"text", targetDir:"text", localMediaRoot:"text", embyMediaRoot:"text",
  recycleDir:"text", redirectBaseURL:"text", playBaseURL:"text", httpProxy:"text",
  tmdbAPIBaseURL:"text", embyURL:"text", pansouAPIAddress:"text", tgChatId:"text",
  monitoredTgChannels:"text", resourcePrewarmScope:"text", organizeDedupeRule:"text",
  tmdbUseProxy:"boolean", tmdbAPIKeyConfigured:"boolean", pansouTokenConfigured:"boolean",
  telegramUserAPIConfigured:"boolean", tgBotTokenConfigured:"boolean", enableTgNotify:"boolean", enableTgIntake:"boolean",
  jobRetentionDays:"integer", taskEventRetentionDays:"integer", logBufferSize:"integer",
};
const nullableLegacyText = new Set(["tempDir","targetDir","localMediaRoot","embyMediaRoot","recycleDir","httpProxy","embyURL","pansouAPIAddress","tgChatId","monitoredTgChannels"]);
function flatSettings(value: Record<string,unknown>) {
  const known = Object.keys(legacyScalarTypes).filter(key=>Object.hasOwn(value,key));
  const valid = known.every(key=>{
    const field=value[key];
    switch (legacyScalarTypes[key]) {
      case "text": return typeof field === "string" || (field === null && nullableLegacyText.has(key));
      case "boolean": return typeof field === "boolean";
      case "integer": return Number.isSafeInteger(field);
    }
  }) && (!Object.hasOwn(value,"tmdbAPIBaseURLChoices") || Array.isArray(value.tmdbAPIBaseURLChoices) && value.tmdbAPIBaseURLChoices.every(v=>typeof v==="string"));
  return {valid, hasEvidence:known.length>0};
}
function settingsObject(value:unknown): value is Record<string,unknown> {
  return !!value && typeof value==="object" && !Array.isArray(value);
}
export function isLegacySettings(value:unknown): boolean {
  if (!settingsObject(value) || looksRevisioned(value)) return false;
  const flat=flatSettings(value);
  return flat.valid && flat.hasEvidence;
}
const revisionedClients = new WeakSet<QueryClient>();
// Every consumer of the shared cache uses this reader. Reject bad responses
// before replacing the previous snapshot; never silently downgrade an active
// client to legacy writes after it has observed revisioned settings.
export async function readSettings(client:QueryClient, signal: AbortSignal): Promise<Schema["SettingsResponse"]> {
  if (revisioned(client.getQueryData(queryKey))) revisionedClients.add(client);
  const value = await api<unknown>(endpoint, { signal });
  if (!settingsObject(value)) throw new Error("配置数据不完整");
  if (looksRevisioned(value)) revisionedClients.add(client);
  const flat = flatSettings(value);
  if (revisioned(value) && flat.valid) {
    revisionedClients.add(client);
    return value as Schema["SettingsResponse"];
  }
  if (revisionedClients.has(client) || !isLegacySettings(value)) throw new Error("配置数据不完整");
  return value as Schema["SettingsResponse"];
}
export const useSettingsQuery = () => {
  const client=useQueryClient();
  return useQuery({ queryKey, queryFn: ({ signal }) => readSettings(client,signal) });
};
export function revisioned(v: unknown): v is Snapshot {
  if (!v || typeof v !== "object") return false;
  const obj = v as Partial<Snapshot>;
  return Number.isSafeInteger(obj.revision) && Number.isSafeInteger(obj.effectiveRevision) && !!obj.fields && typeof obj.fields === "object" && !Array.isArray(obj.fields) && Array.isArray(obj.restartRequiredKeys) && obj.restartRequiredKeys.every(k => typeof k === "string")
    && Array.isArray(obj.portableKeys) && obj.portableKeys.every(k => typeof k === "string")
    && Object.values(obj.fields).every(f => f && ["unset", "cleared", "stored"].includes(f.state) && typeof f.source === "string" && typeof f.sensitive === "boolean" && typeof f.configured === "boolean" && typeof f.supported === "boolean" && typeof f.editable === "boolean" && typeof f.restartRequired === "boolean"
        && (f.value == null || ["boolean", "string", "number"].includes(typeof f.value)));
}
export function looksRevisioned(v: unknown) {
  return !!v && typeof v === "object" && ("fields" in v || "revision" in v || "effectiveRevision" in v || "restartRequiredKeys" in v || "portableKeys" in v);
}
export const sections = {
  "115": ["pan115DriveId", "pan115Cookie", "pan115UserAgent"],
  paths: ["tempDir", "targetDir", "recycleDir", "localMediaRoot", "embyMediaRoot", "redirectBaseURL", "playBaseURL"],
  network: ["httpProxy", "tmdbAPIKey", "tmdbAPIBaseURL", "tmdbUseProxy", "observeSubscriptionAiring", "embyURL", "embyAPIKey"],
  resources: ["resourcePrewarmScope", "organizeDedupeRule"],
  retention: ["jobRetentionDays", "taskEventRetentionDays", "logBufferSize"],
  pansou: ["pansouAPIAddress", "pansouToken"],
  telegram: ["telegramAPIId", "telegramAPIHash"],
  bot: ["tgChatId", "tgBotToken", "enableTgNotify", "enableTgIntake"],
} as const;
export type SectionID = keyof typeof sections;
export const titles: Record<SectionID, string> = { "115": "115 网盘", paths:"基础路径", network:"网络与代理", resources:"资源策略", retention:"数据保留", pansou:"PanSou", telegram:"API 凭据", bot:"入库通知 Bot" };
export const labels: Record<string,string> = {
  pan115DriveId:"115 账号标识",pan115Cookie:"登录凭据（Cookie）",pan115UserAgent:"客户端标识（User-Agent）",
  tempDir:"115 临时目录",targetDir:"115 媒体目录",recycleDir:"115 回收目录",localMediaRoot:"NAS 本地根目录",embyMediaRoot:"Emby 媒体根目录",redirectBaseURL:"重定向地址",playBaseURL:"播放地址",
  observeSubscriptionAiring:"定期核对订阅播出日期（不补集）",httpProxy:"HTTP 代理",tmdbAPIBaseURL:"TMDB 接口地址",tmdbAPIKey:"TMDB API Key",tmdbUseProxy:"TMDB 使用代理",embyURL:"Emby 服务地址",embyAPIKey:"Emby API Key",
  pansouAPIAddress:"PanSou 服务地址",pansouToken:"PanSou Token",telegramAPIId:"Telegram API ID",telegramAPIHash:"Telegram API Hash",
  enableTgNotify:"发送入库通知",enableTgIntake:"接收转发消息",tgChatId:"Chat ID",tgBotToken:"Bot Token",
  resourcePrewarmScope:"资源预热范围",organizeDedupeRule:"候选优选规则",jobRetentionDays:"作业记录保留期（天）",taskEventRetentionDays:"任务时间线保留期（天）",logBufferSize:"日志缓冲条数",
};
export const sourceLabels: Record<string,string> = {default:"默认值","legacy-env":"已从部署配置迁入","legacy-v7":"原有设置","user":"手动设置","import":"文件导入","v6-import":"旧版导入","cleared":"已清除"};
const options: Record<string, Record<string,string>> = {resourcePrewarmScope:{subscriptions:"订阅媒体",missing:"仅新缺集",disabled:"停用"},organizeDedupeRule:{quality:"画质优先",size:"文件大小优先"}};
export const editable = (key:string, f:Field|undefined) => !!f?.supported && !["pan115Cookie","pan115DriveId","pan115LoginApp","pan115UserAgent"].includes(key) && f.editable===true;
export const choices = (key: string) => options[key];
export function readable(key:string, value?:Scalar|null): string {
  if (value === null || value === undefined || value === "") return "未填写";
  if (typeof value === "boolean") return value ? "开启" : "关闭";
  return options[key]?.[String(value)] ?? String(value);
}
// Even a malformed server response must not surface values for known credentials.
export const privateKeys = new Set(["pan115DriveId","pan115Cookie","pan115UserAgent","telegramAPIId","telegramAPIHash","tgChatId","tgBotToken","pansouToken","tmdbAPIKey","embyAPIKey","httpProxy"]);
export const concealed = (key:string, field:Field) => field.sensitive || privateKeys.has(key);
export const isSection = (id:string): id is SectionID => Object.hasOwn(sections,id);
