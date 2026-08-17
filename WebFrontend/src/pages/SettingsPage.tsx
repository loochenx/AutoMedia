import { useQuery } from "@tanstack/react-query";
import { FolderOpen, Save } from "lucide-react";
import { type FormEvent, useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, patch } from "../api";
import { CloudFolderPicker } from "../components/CloudFolderPicker";
import { ActionNotice, ErrorState, Loading, PageHeader } from "../components/UI";
import { useActionFeedback } from "../hooks";

const tabs = [["paths","基础路径"],["network","网络与代理"],["resources","资源策略"],["security","安全状态"]] as const;
const editableSettings = [
  "tempDir", "targetDir", "localMediaRoot", "redirectBaseURL",
  "pansouAPIAddress", "httpProxy", "strmMode", "resourcePrewarmScope",
];

export function SettingsPage({ embedded = false }: { embedded?: boolean }) {
  const [params, setParams] = useSearchParams();
  const requestedTab = params.get("tab");
  const active = tabs.some(([id]) => id === requestedTab) ? requestedTab! : "paths";
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<any>("/api/v1/settings") });
  const drives = useQuery({ queryKey: ["drives"], queryFn: () => api<any[]>("/api/v1/drives") });
  const [form, setForm] = useState<Record<string, any>>({});
  const [picking, setPicking] = useState<"tempDir" | "targetDir" | null>(null);
  const original = useRef<Record<string, any>>({});
  const action = useActionFeedback();
  useEffect(() => {
    if (!settings.data) return;
    setForm(settings.data);
    original.current = settings.data;
  }, [settings.data]);
  const set = (key: string, value: any) => setForm((current) => ({ ...current, [key]: value }));
  const changes = Object.fromEntries(
    editableSettings
      .filter((key) => form[key] !== original.current[key])
      .map((key) => [key, form[key]]),
  );
  const default115 = drives.data?.find((item) => item.kind === "pan115" && item.isDefault) || drives.data?.find((item) => item.kind === "pan115");
  const canChoose115Folder = Boolean(default115?.cookieConfigured);
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!Object.keys(changes).length) return;
    const result = await action.run(
      () => patch<any>("/api/v1/settings", changes),
      "设置已保存并已重新加载运行配置",
    );
    if (result) void settings.refetch();
  };
  if (settings.isLoading) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;
  const selectTab = (id: string) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      next.set("tab", id);
      return next;
    });
  };
  return <>{!embedded && <PageHeader title="运行设置" />}<div className="tabs">{tabs.map(([id,label]) => <button className={active === id ? "active" : ""} key={id} onClick={() => selectTab(id)}>{label}</button>)}</div><form className="panel settings-form" onSubmit={save}>{active === "paths" && <div className="form-grid"><CloudPathField label="115 临时目录" value={form.tempDir} disabled={!canChoose115Folder} onChoose={() => setPicking("tempDir")} onClear={() => set("tempDir", "")} /><CloudPathField label="115 媒体目录" value={form.targetDir} disabled={!canChoose115Folder} onChoose={() => setPicking("targetDir")} onClear={() => set("targetDir", "")} /><Field label="NAS 本地根目录" value={form.localMediaRoot} onChange={(value) => set("localMediaRoot", value)} /><Field label="公开重定向地址" value={form.redirectBaseURL} onChange={(value) => set("redirectBaseURL", value)} />{!canChoose115Folder && !drives.isLoading && <p className="form-hint">请先在 <Link to="/config?section=services&tab=115">配置中心</Link> 配置默认 115 云盘。</p>}</div>}{active === "network" && <div className="form-grid"><Field label="PanSou 地址" value={form.pansouAPIAddress} onChange={(value) => set("pansouAPIAddress", value)} /><Field label="HTTP 代理" value={form.httpProxy} onChange={(value) => set("httpProxy", value)} placeholder="留空不使用" /></div>}{active === "resources" && <div className="form-grid"><label>STRM 模式<select value={form.strmMode || "incremental"} onChange={(event) => set("strmMode", event.target.value)}><option value="incremental">增量</option><option value="redirect">重定向</option><option value="full">全量</option></select></label><label>资源预热范围<select value={form.resourcePrewarmScope || "subscriptions"} onChange={(event) => set("resourcePrewarmScope", event.target.value)}><option value="subscriptions">订阅媒体</option><option value="missing">仅新缺集</option><option value="disabled">停用</option></select></label></div>}{active === "security" && <div className="security-grid"><Security label="TMDB API Key" configured={form.tmdbAPIKeyConfigured} /><Security label="PanSou Token" configured={form.pansouTokenConfigured} /><Security label="Telegram API" configured={form.telegramUserAPIConfigured} /><Security label="Telegram Bot" configured={form.tgBotTokenConfigured} /></div>}<div className="form-footer"><ActionNotice feedback={action.feedback} /><button className="primary" disabled={action.busy || !Object.keys(changes).length}><Save size={16} />保存设置</button></div></form>{picking && <CloudFolderPicker label={picking === "tempDir" ? "115 临时目录" : "115 媒体目录"} onSelect={(path) => set(picking, path)} onClose={() => setPicking(null)} />}</>;
}

function Field({ label, value, onChange, placeholder }: { label: string; value?: string | null; onChange: (value: string) => void; placeholder?: string }) {
  return <label>{label}<input value={value || ""} onChange={(event) => onChange(event.target.value)} placeholder={placeholder} /></label>;
}
function CloudPathField({ label, value, disabled, onChoose, onClear }: { label: string; value?: string | null; disabled: boolean; onChoose: () => void; onClear: () => void }) {
  return <div className="cloud-path-field"><span>{label}</span><strong className={value ? "" : "text-warning"}>{value || "未选择"}</strong><div><button type="button" disabled={disabled} onClick={onChoose}><FolderOpen size={16} />选择目录</button>{value && <button type="button" className="quiet" onClick={onClear}>清除</button>}</div></div>;
}
function Security({ label, configured }: { label: string; configured: boolean }) {
  return <div><span>{label}</span><strong className={configured ? "text-success" : "text-warning"}>{configured ? "已安全配置" : "未配置"}</strong></div>;
}
