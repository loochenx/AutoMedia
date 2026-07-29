import { useQuery } from "@tanstack/react-query";
import { Save } from "lucide-react";
import { type FormEvent, useEffect, useRef, useState } from "react";
import { api, patch } from "../api";
import { ActionNotice, ErrorState, Loading, PageHeader } from "../components/UI";
import { useActionFeedback } from "../hooks";

const tabs = [["paths","基础路径"],["network","网络与代理"],["resources","资源策略"],["security","安全状态"]] as const;
const editableSettings = [
  "tempDir", "targetDir", "localMediaRoot", "redirectBaseURL",
  "pansouAPIAddress", "httpProxy", "strmMode", "resourcePrewarmScope",
];

export function SettingsPage() {
  const [active, setActive] = useState("paths");
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<any>("/api/v1/settings") });
  const [form, setForm] = useState<Record<string, any>>({});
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
  return <><PageHeader eyebrow="SYSTEM" title="系统设置" description="部分更新只保存明确修改的字段，隐藏配置不会被默认值覆盖。" /><div className="tabs">{tabs.map(([id,label]) => <button className={active === id ? "active" : ""} key={id} onClick={() => setActive(id)}>{label}</button>)}</div><form className="panel settings-form" onSubmit={save}>{active === "paths" && <div className="form-grid"><Field label="115 临时目录" value={form.tempDir} onChange={(value) => set("tempDir", value)} /><Field label="115 媒体目录" value={form.targetDir} onChange={(value) => set("targetDir", value)} /><Field label="NAS 本地根目录" value={form.localMediaRoot} onChange={(value) => set("localMediaRoot", value)} /><Field label="公开重定向地址" value={form.redirectBaseURL} onChange={(value) => set("redirectBaseURL", value)} /></div>}{active === "network" && <div className="form-grid"><Field label="PanSou 地址" value={form.pansouAPIAddress} onChange={(value) => set("pansouAPIAddress", value)} /><Field label="HTTP 代理" value={form.httpProxy} onChange={(value) => set("httpProxy", value)} placeholder="留空表示不使用代理" /></div>}{active === "resources" && <div className="form-grid"><label>STRM 模式<select value={form.strmMode || "incremental"} onChange={(event) => set("strmMode", event.target.value)}><option value="incremental">增量</option><option value="redirect">重定向</option><option value="full">全量</option></select></label><label>资源预热范围<select value={form.resourcePrewarmScope || "subscriptions"} onChange={(event) => set("resourcePrewarmScope", event.target.value)}><option value="subscriptions">订阅媒体</option><option value="missing">仅新缺集</option><option value="disabled">停用</option></select></label></div>}{active === "security" && <div className="security-grid"><Security label="TMDB API Key" configured={form.tmdbAPIKeyConfigured} /><Security label="PanSou Token" configured={form.pansouTokenConfigured} /><Security label="Telegram API" configured={form.telegramUserAPIConfigured} /><Security label="Telegram Bot" configured={form.tgBotTokenConfigured} /></div>}<div className="form-footer"><ActionNotice feedback={action.feedback} /><button className="primary" disabled={action.busy || !Object.keys(changes).length}><Save size={16} />保存设置</button></div></form></>;
}

function Field({ label, value, onChange, placeholder }: { label: string; value?: string | null; onChange: (value: string) => void; placeholder?: string }) {
  return <label>{label}<input value={value || ""} onChange={(event) => onChange(event.target.value)} placeholder={placeholder} /></label>;
}
function Security({ label, configured }: { label: string; configured: boolean }) {
  return <div><span>{label}</span><strong className={configured ? "text-success" : "text-warning"}>{configured ? "已安全配置" : "未配置"}</strong></div>;
}
