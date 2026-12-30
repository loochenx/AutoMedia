import { useConnectionStatus } from "../../../shared/queries/useConnectionStatus";
import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { useQuery } from "@tanstack/react-query";
import { FolderOpen, RefreshCw, Save } from "lucide-react";
import { type FormEvent, type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, patch, post } from "../../../api";
import { CloudFolderPicker } from "../../../shared/components/CloudFolderPicker";
import { ActionNotice, ErrorState, Loading, SwitchField, useConfirm, SegmentedFilter } from "../../../shared/ui";
import { useActionFeedback, useCompactHeader } from "../../../hooks";
import { useUnsavedChanges } from "../../../app/navigation/DraftContext";
import type { Drive, Settings, SettingsSaveResult } from "../../../types";
import { tmdbHostLabel, tmdbHostOptions } from "../../../uiLabels";

const settingsByTab: Record<RuntimeTab, Array<keyof Settings>> = {
  paths: ["tempDir", "targetDir", "localMediaRoot", "redirectBaseURL"],
  network: ["httpProxy", "tmdbAPIBaseURL", "tmdbUseProxy"],
  resources: ["resourcePrewarmScope", "organizeDedupeRule"],
  retention: ["jobRetentionDays", "taskEventRetentionDays", "logBufferSize"],
};

const retentionLabel = (days: number) => (
  days === 0 ? "永久保留" : days === 365 ? "1 年" : `${days} 天`
);

export type RuntimeTab = "paths" | "network" | "resources" | "retention";

export function RuntimeSettings({ tab }: { tab: RuntimeTab }) {
  const [params] = useSearchParams();
  const settings = useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => api<Settings>("/api/v1/settings", { signal }),
  });
  const drives = useQuery({
    queryKey: ["drives"],
    queryFn: ({ signal }) => api<Drive[]>("/api/v1/drives", { signal }),
  });
  const [form, setForm] = useState<Partial<Settings>>({});
  const [picking, setPicking] = useState<"tempDir" | "targetDir" | null>(null);
  const [tmdbKey, setTmdbKey] = useState("");
  const original = useRef<Partial<Settings>>({});
  const initialized = useRef(false);
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const acknowledged = useRef<Partial<Settings> | null>(null);
  const receiveSettings = useCallback((server: Settings) => {
    const previous = original.current;
    const submitted = acknowledged.current;
    setForm(current => Object.fromEntries(Object.entries(server).map(([key, value]) => {
      const name = key as keyof Settings;
      const dirty = name in current && current[name] !== previous[name];
      const saved = submitted && name in submitted && current[name] === submitted[name];
      return [key, dirty && !saved ? current[name] : value];
    })) as Partial<Settings>);
    original.current = server;
    initialized.current = true;
    acknowledged.current = null;
  }, []);
  useEffect(() => {
    if (settings.data) receiveSettings(settings.data);
  }, [settings.data, receiveSettings]);
  const set = <K extends keyof Settings>(key: K, value: Settings[K]) =>
    setForm((current) => ({ ...current, [key]: value }));
  const changes = Object.fromEntries(
    settingsByTab[tab]
      .filter((key) => form[key] !== original.current[key])
      .map((key) => [key, form[key]]),
  );
  const payload = {
    ...changes,
    ...(tab === "network" && tmdbKey.trim() ? { tmdbAPIKey: tmdbKey.trim() } : {}),
  };
  useUnsavedChanges(Object.keys(payload).length > 0);
  const default115 = drives.data?.find((item) => item.kind === "pan115" && item.isDefault) || drives.data?.find((item) => item.kind === "pan115");
  const connections = useConnectionStatus({enabled: tab === "paths"});
  const deploymentManaged = connections.data?.driveManagementMode === "deployment";
  const canChoose115Folder = connections.isSuccess && !deploymentManaged && Boolean(default115?.cookieConfigured);
  const [addressStale, setAddressStale] = useState(false);
  const rebuildStrm = async () => {
    const done = await action.run(
      () => post("/api/v1/operations/strm.rebuild/run"),
      "STRM 重建已排队",
    );
    if (done) setAddressStale(false);
  };
  const save = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!Object.keys(payload).length) return;
    const submittedForm = event.currentTarget;
    const submittedKey = tmdbKey;
    const changedAddress = "redirectBaseURL" in payload;
    const result = await action.run(
      async () => {
        const saved = await patch<SettingsSaveResult>("/api/v1/settings", payload);
        acknowledged.current = changes;
        submittedForm.dispatchEvent(new CustomEvent("automedia:form-saved", { bubbles: true }));
        const refreshed = await settings.refetch();
        if (refreshed.isSuccess && refreshed.data) receiveSettings(refreshed.data);
        return saved;
      },
      "设置已生效",
    );
    if (!result) return;
    setTmdbKey(current => current === submittedKey ? "" : current);
    if (changedAddress) setAddressStale(true);
    if (result.status === "warning" && result.message) {
      action.report({ tone: "warning", message: result.message });
    }
  };
  const clearTmdbKey = () => confirmation.ask({
    title: "清除 TMDB API Key",
    message: "清除后无法刮削标题、简介和海报。",
    confirmLabel: "清除 Key",
    onConfirm: () => void action.run(async () => {
      const result = await patch<SettingsSaveResult>("/api/v1/settings", { clearTMDBAPIKey: true });
      setTmdbKey("");
      await settings.refetch();
      return result;
    }, "TMDB API Key 已清除"),
  });

  if (settings.isLoading || (settings.data && !initialized.current)) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;
  return (
    <>
      <CardSection><form className={`settings-form field-group${tab === "resources" ? " resource-policy" : ""}`} onSubmit={save}>
        {tab === "paths" && (
          <PathsTab form={form} set={set} deploymentManaged={deploymentManaged} canChoose115Folder={canChoose115Folder} drivesLoading={drives.isLoading || connections.isLoading} onPick={setPicking} />
        )}
        {tab === "network" && <NetworkTab form={form} set={set} tmdbKey={tmdbKey} onTmdbKey={setTmdbKey} onClearTmdbKey={clearTmdbKey} />}
        {tab === "resources" && <ResourcesTab form={form} set={set} />}
        {tab === "retention" && <RetentionTab form={form} set={set} />}
        {addressStale && tab === "paths" && (
          <div className="form-callout" role="status">
            <p>现有 STRM 仍指向旧地址，需重建后播放。</p>
            <Button variant="outline" type="button" disabled={action.busy} onClick={rebuildStrm}><RefreshCw size={16} />立即重建 STRM</Button>
          </div>
        )}
        <div className="form-footer">
          <ActionNotice feedback={action.feedback} />
          <Button type="submit" disabled={action.busy || !Object.keys(payload).length}><Save size={16} />保存设置</Button>
          {tab === "paths" && params.get("return") === "manual-import" && settings.data?.tempDir &&
            <Link to="/library/import">返回人工入库</Link>}
        </div>
      </form></CardSection>
      {confirmation.element}
      {picking && (
        <CloudFolderPicker
          label={picking === "tempDir" ? "115 临时目录" : "115 媒体目录"}
          onSelect={(path) => set(picking, path)}
          onClose={() => setPicking(null)}
        />
      )}
    </>
  );
}

type TabProps = {
  form: Partial<Settings>;
  set: <K extends keyof Settings>(key: K, value: Settings[K]) => void;
};

// The route has one outer panel; sections are groups of fields, not nested cards.
function SettingsGroup({ title, children }: {title: string; children: ReactNode}) {
  return <section><h3>{title}</h3><div className="form-grid">{children}</div></section>;
}

function PathsTab({ form, set, deploymentManaged, canChoose115Folder, drivesLoading, onPick }: TabProps & {
  deploymentManaged: boolean;
  canChoose115Folder: boolean;
  drivesLoading: boolean;
  onPick: (field: "tempDir" | "targetDir") => void;
}) {
  return (
    <>
      <SettingsGroup title="115 网盘目录">
        <CloudPathField label="115 临时目录" value={form.tempDir} readOnly={deploymentManaged} disabled={!canChoose115Folder} onChoose={() => onPick("tempDir")} onClear={() => set("tempDir", "")} />
        <CloudPathField label="115 媒体目录" value={form.targetDir} readOnly={deploymentManaged} disabled={!canChoose115Folder} onChoose={() => onPick("targetDir")} onClear={() => set("targetDir", "")} />
        {!canChoose115Folder && !drivesLoading && (
          <p className="form-hint">{deploymentManaged ? "115 目录由部署配置管理。" : <>先在 <Link to="/config?tab=115">115 网盘</Link> 添加默认云盘。</>}</p>
        )}
      </SettingsGroup>
      <SettingsGroup title="本地与外部地址">
        <Field label="NAS 本地根目录" value={form.localMediaRoot} onChange={(value) => set("localMediaRoot", value)} />
        <div className="field-group">
          <Field label="重定向地址" value={form.redirectBaseURL} onChange={(value) => set("redirectBaseURL", value)}
            describedBy={!form.redirectBaseURL?.trim() ? "redirect-address-help" : undefined} />
          {!form.redirectBaseURL?.trim() && <p className="form-hint" id="redirect-address-help">填写播放器能访问的地址，局域网即可。</p>}
        </div>
      </SettingsGroup>
    </>
  );
}

function NetworkTab({ form, set, tmdbKey, onTmdbKey, onClearTmdbKey }: TabProps & {
  tmdbKey: string;
  onTmdbKey: (value: string) => void;
  onClearTmdbKey: () => void;
}) {
  return (
    <>
      <div className="form-grid">
        <Field label="HTTP 代理" value={form.httpProxy} onChange={(value) => set("httpProxy", value)} placeholder="留空不使用" />
      </div>
      <SettingsGroup title="TMDB 元数据">
        <div className="field-group">
          <Label>TMDB API Key
            <Input
              type="password"
              autoComplete="off"
              value={tmdbKey}
              onChange={(event) => onTmdbKey(event.target.value)}
              placeholder={form.tmdbAPIKeyConfigured ? "留空保留现有 Key" : "在 themoviedb.org 账号设置里申请"}
            />
          </Label>
          {form.tmdbAPIKeyConfigured && (
            <div className="button-row">
              <Button variant="destructive" type="button" onClick={onClearTmdbKey}>清除 Key</Button>
            </div>
          )}
          <TmdbHostField
            label="TMDB 接口地址"
            value={form.tmdbAPIBaseURL}
            options={tmdbHostOptions(form.tmdbAPIBaseURLChoices, form.tmdbAPIBaseURL)}
            onChange={(value) => set("tmdbAPIBaseURL", value)}
          />

          <SwitchField label="TMDB 请求走 HTTP 代理" checked={Boolean(form.tmdbUseProxy)} disabled={!form.httpProxy} onChange={(value) => set("tmdbUseProxy", value)} />
          {!form.httpProxy && form.tmdbUseProxy && <p className="form-hint">未设代理，直连。</p>}
        </div>
      </SettingsGroup>
    </>
  );
}

function ResourcesTab({ form, set }: TabProps) {
  return (
    <>
      <SettingsGroup title="PanSou 检索">
        <div className="field-group">
          <SegmentedFilter label="资源预热范围" showLabel value={form.resourcePrewarmScope || "subscriptions"}
            options={[["subscriptions", "订阅媒体"], ["missing", "仅新缺集"], ["disabled", "停用"]]} onChange={value => set("resourcePrewarmScope", value)} />
          {(!form.resourcePrewarmScope || form.resourcePrewarmScope === "subscriptions") && <p className="form-hint">新建订阅或发现缺集时检索。</p>}
        </div>
      </SettingsGroup>
      <SettingsGroup title="整理入库">
        <div className="field-group">
          <SegmentedFilter label="候选优选规则" showLabel value={form.organizeDedupeRule || "quality"}
            options={[["quality", "画质优先"], ["size", "文件大小优先"]]} onChange={value => set("organizeDedupeRule", value)} />
          <p className="form-hint">
            {form.organizeDedupeRule !== "size" && "同集按分辨率、动态范围、位深比较，最后比较大小。"}
            已有版本保持不变。
          </p>
        </div>
      </SettingsGroup>
    </>
  );
}

function RetentionTab({ form, set }: TabProps) {
  return (
    <>
      <div className="form-grid">
        <div className="field-group">
          <NumberChoices
            label="作业记录保留期"
            value={form.jobRetentionDays ?? 30}
            options={[10, 30, 90, 365, 0]}
            format={retentionLabel}
            onChange={(value) => set("jobRetentionDays", value)}
          />
          <p className="form-hint">成功与取消记录自动清理；失败记录手动清理。</p>
        </div>
      </div>
      <div className="form-grid">
        <div className="field-group">
          <NumberChoices
            label="任务时间线保留期"
            value={form.taskEventRetentionDays ?? 0}
            options={[30, 90, 365, 0]}
            format={retentionLabel}
            onChange={(value) => set("taskEventRetentionDays", value)}
          />
          <p className="form-hint">仅清理完成或取消的事件，保留任务与交付信息。</p>
        </div>
      </div>
      <div className="form-grid">
        <div className="field-group">
          <NumberChoices
            label="日志缓冲条数"
            value={form.logBufferSize ?? 2000}
            options={[500, 2000, 5000, 10000]}
            format={(size) => `${size} 条`}
            onChange={(value) => set("logBufferSize", value)}
          />
          <p className="form-hint">仅保存在内存，重启清空。</p>
        </div>
      </div>
    </>
  );
}

function NumberChoices({ label, value, options, format, onChange }: {
  label: string;
  value: number;
  options: number[];
  format: (value: number) => string;
  onChange: (value: number) => void;
}) {
  const compact = useCompactHeader();
  if (compact) {
    return <Label>
      <span>{label}</span>
      <NativeSelect value={value} onChange={event => onChange(Number(event.target.value))}>
        {!options.includes(value) && <option value={value}>{format(value)}</option>}
        {options.map(option => <option key={option} value={option}>{format(option)}</option>)}
      </NativeSelect>
    </Label>;
  }
  return (
    <SegmentedFilter
      label={label}
      showLabel
      value={String(value)}
      options={options.map(option => [String(option), format(option)])}
      onChange={option => onChange(Number(option))}
    />
  );
}

function Field({ label, value, onChange, placeholder, describedBy }: { label: string; value?: string | null; onChange: (value: string) => void; placeholder?: string; describedBy?: string }) {
  return <Label>{label}<Input value={value || ""} onChange={(event) => onChange(event.target.value)} placeholder={placeholder} aria-describedby={describedBy} /></Label>;
}

function TmdbHostField({ label, value, options, onChange }: { label: string; value?: string | null; options: string[]; onChange: (value: string) => void }) {
  return <Label>{label}<NativeSelect value={value || ""} onChange={(event) => onChange(event.target.value)}>{options.map((option) => <option key={option} value={option}>{tmdbHostLabel(option)}</option>)}</NativeSelect></Label>;
}

function CloudPathField({ label, value, disabled, readOnly, onChoose, onClear }: { label: string; value?: string | null; disabled: boolean; readOnly?: boolean; onChoose: () => void; onClear: () => void }) {
  return (
    <div className="cloud-path-field">
      <span>{label}</span>
      <strong className={value ? "" : "text-warning"}>{value || "未选择"}</strong>
      {!readOnly && <div>
        <Button variant="outline" type="button" disabled={disabled} aria-label={`选择目录：${label}`} onClick={onChoose}><FolderOpen size={16} />选择目录</Button>
        {value && <Button variant="ghost" type="button" aria-label={`清除${label}`} onClick={onClear}>清除</Button>}
      </div>}
    </div>
  );
}
