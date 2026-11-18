import { useQuery } from "@tanstack/react-query";
import { FolderOpen, RefreshCw, Save } from "lucide-react";
import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, patch, post } from "../api";
import { CloudFolderPicker } from "../components/CloudFolderPicker";
import { ActionNotice, ErrorState, FormSection, Loading, SwitchField, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { useUnsavedChanges } from "../contexts/DraftContext";
import type { Drive, Settings, SettingsSaveResult } from "../types";
import { tmdbHostLabel, tmdbHostOptions } from "../uiLabels";

// 这三档决定的是「AutoMedia 自己会不会去检索」，手动预热按钮不受它约束。
const prewarmHints: Record<string, string> = {
  subscriptions: "新建订阅或发现缺集时检索。",
  missing: "仅发现新缺集时检索。",
  disabled: "仅手动检索。",
};

// 配置页按页签 key 隔离草稿，确认放弃后再返回会重新读取已保存值。
// 提交和离开保护仍只比较当前页签的字段；目录选择由按钮更新状态，不能靠
// DOM 输入事件判断是否存在未保存修改。
const settingsByTab: Record<RuntimeTab, Array<keyof Settings>> = {
  paths: ["tempDir", "targetDir", "localMediaRoot", "redirectBaseURL"],
  network: ["httpProxy", "tmdbAPIBaseURL", "tmdbUseProxy"],
  resources: ["resourcePrewarmScope", "organizeDedupeRule"],
  retention: ["jobRetentionDays", "taskEventRetentionDays", "logBufferSize"],
};

// 保留期一律以天计，0 就是永久——所以「永久」和「10 天」是同一个下拉里的同类
// 选项，不必再配一个开关。
const retentionLabel = (days: number) => (
  days === 0 ? "永久保留" : days === 365 ? "1 年" : `${days} 天`
);

export type RuntimeTab = "paths" | "network" | "resources" | "retention";

export function RuntimeSettings({ tab }: { tab: RuntimeTab }) {
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<Settings>("/api/v1/settings") });
  const drives = useQuery({ queryKey: ["drives"], queryFn: () => api<Drive[]>("/api/v1/drives") });
  const [form, setForm] = useState<Partial<Settings>>({});
  const [picking, setPicking] = useState<"tempDir" | "targetDir" | null>(null);
  // 密钥只写入，不进入设置响应。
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
  // 密钥不参与做差（没有可比的原值），但它和当前页签的改动一起提交，所以
  // 一起决定「保存设置」亮不亮。
  const payload = {
    ...changes,
    ...(tab === "network" && tmdbKey.trim() ? { tmdbAPIKey: tmdbKey.trim() } : {}),
  };
  useUnsavedChanges(Object.keys(payload).length > 0);
  const default115 = drives.data?.find((item) => item.kind === "pan115" && item.isDefault) || drives.data?.find((item) => item.kind === "pan115");
  const canChoose115Folder = Boolean(default115?.cookieConfigured);
  // 改完重定向地址，磁盘上已有的 STRM 还指向旧地址，在重建之前一律播不了。
  // 保存那一刻是唯一能把这件事说清楚的时机，所以后果提示留在这一页。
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
    // 后端存下 Key 之后会照这份配置的代理设置真的 ping 一次 TMDB。存成功但
    // ping 不通是个真结果，不能被一句绿色的「已保存」盖过去。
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
  // Initialize the first draft; background refresh keeps the form mounted.
  if (settings.isLoading || (settings.data && !initialized.current)) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;
  return (
    <>
      <form className="panel settings-form" onSubmit={save}>
        {tab === "paths" && (
          <PathsTab form={form} set={set} canChoose115Folder={canChoose115Folder} drivesLoading={drives.isLoading} onPick={setPicking} />
        )}
        {tab === "network" && <NetworkTab form={form} set={set} tmdbKey={tmdbKey} onTmdbKey={setTmdbKey} onClearTmdbKey={clearTmdbKey} />}
        {tab === "resources" && <ResourcesTab form={form} set={set} />}
        {tab === "retention" && <RetentionTab form={form} set={set} />}
        {addressStale && tab === "paths" && (
          <div className="form-callout" role="status">
            <p>现有 STRM 仍指向旧地址，需重建后播放。</p>
            <button type="button" disabled={action.busy} onClick={rebuildStrm}><RefreshCw size={16} />立即重建 STRM</button>
          </div>
        )}
        <div className="form-footer">
          <ActionNotice feedback={action.feedback} />
          <button className="primary" disabled={action.busy || !Object.keys(payload).length}><Save size={16} />保存设置</button>
        </div>
      </form>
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

function PathsTab({ form, set, canChoose115Folder, drivesLoading, onPick }: TabProps & {
  canChoose115Folder: boolean;
  drivesLoading: boolean;
  onPick: (field: "tempDir" | "targetDir") => void;
}) {
  return (
    <>
      <FormSection title="115 网盘目录" hint="先转存，再整理到媒体目录。">
        <CloudPathField label="115 临时目录" value={form.tempDir} disabled={!canChoose115Folder} onChoose={() => onPick("tempDir")} onClear={() => set("tempDir", "")} />
        <CloudPathField label="115 媒体目录" value={form.targetDir} disabled={!canChoose115Folder} onChoose={() => onPick("targetDir")} onClear={() => set("targetDir", "")} />
        {!canChoose115Folder && !drivesLoading && (
          <p className="form-hint">先在 <Link to="/config?tab=115">115 网盘</Link> 添加默认云盘。</p>
        )}
      </FormSection>
      <FormSection title="本地与外部地址" hint="本地存 STRM，播放使用重定向地址。">
        <Field label="NAS 本地根目录" value={form.localMediaRoot} onChange={(value) => set("localMediaRoot", value)} />
        <Field label="公开重定向地址" value={form.redirectBaseURL} onChange={(value) => set("redirectBaseURL", value)} />
      </FormSection>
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
      <FormSection title="出站代理" hint="用于 TMDB、Telegram 等服务。">
        <Field label="HTTP 代理" value={form.httpProxy} onChange={(value) => set("httpProxy", value)} placeholder="留空不使用" />
      </FormSection>
      <FormSection title="TMDB 元数据">
        <div className="field-group">
          <label>TMDB API Key
            <input
              type="password"
              autoComplete="off"
              value={tmdbKey}
              onChange={(event) => onTmdbKey(event.target.value)}
              placeholder={form.tmdbAPIKeyConfigured ? "留空保留现有 Key" : "在 themoviedb.org 账号设置里申请"}
            />
          </label>
          <p className="form-hint">
            {form.tmdbAPIKeyConfigured
              ? "已配置，不回显。"
              : "从 TMDB 账号申请，用于刮削元数据。"}
          </p>
          {form.tmdbAPIKeyConfigured && (
            <div className="button-row">
              <button type="button" className="danger" onClick={onClearTmdbKey}>清除 Key</button>
            </div>
          )}
          <TmdbHostField
            label="TMDB 接口地址"
            value={form.tmdbAPIBaseURL}
            options={tmdbHostOptions(form.tmdbAPIBaseURLChoices, form.tmdbAPIBaseURL)}
            onChange={(value) => set("tmdbAPIBaseURL", value)}
          />
          <p className="form-hint">连接失败可切换接口或代理。</p>
          <SwitchField label="TMDB 请求走 HTTP 代理" checked={Boolean(form.tmdbUseProxy)} disabled={!form.httpProxy} onChange={(value) => set("tmdbUseProxy", value)} />
          <p className="form-hint">{form.httpProxy ? "关闭后直连。" : "未配置代理，使用直连。"}</p>
        </div>
      </FormSection>
    </>
  );
}

function ResourcesTab({ form, set }: TabProps) {
  return (
    <>
      <FormSection title="PanSou 检索">
        <div className="field-group">
          <label>资源预热范围
            <select value={form.resourcePrewarmScope || "subscriptions"} onChange={(event) => set("resourcePrewarmScope", event.target.value)}>
              <option value="subscriptions">订阅媒体</option>
              <option value="missing">仅新缺集</option>
              <option value="disabled">停用</option>
            </select>
          </label>
          <p className="form-hint">{prewarmHints[form.resourcePrewarmScope || "subscriptions"]}</p>
        </div>
      </FormSection>
      <FormSection title="整理入库">
        <div className="field-group">
          <label>整理去重规则
            <select value={form.organizeDedupeRule || "quality"} onChange={(event) => set("organizeDedupeRule", event.target.value)}>
              <option value="quality">画质优先</option>
              <option value="size">文件大小优先</option>
            </select>
          </label>
          <p className="form-hint">
            {form.organizeDedupeRule === "size" ? "同集保留较大文件。" : "同集按分辨率、动态范围、位深比较，最后比较大小。"}
            淘汰文件移入 115 回收站，并清理对应 STRM。
          </p>
        </div>
      </FormSection>
    </>
  );
}

function RetentionTab({ form, set }: TabProps) {
  return (
    <>
      <FormSection title="作业记录">
        <div className="field-group">
          <NumberSelect
            label="作业记录保留期"
            value={form.jobRetentionDays ?? 30}
            options={[10, 30, 90, 365, 0]}
            format={retentionLabel}
            onChange={(value) => set("jobRetentionDays", value)}
          />
          <p className="form-hint">
            成功与取消记录自动清理；失败记录手动清理。
          </p>
        </div>
      </FormSection>
      <FormSection title="媒体任务">
        <div className="field-group">
          <NumberSelect
            label="任务时间线保留期"
            value={form.taskEventRetentionDays ?? 0}
            options={[30, 90, 365, 0]}
            format={retentionLabel}
            onChange={(value) => set("taskEventRetentionDays", value)}
          />
          <p className="form-hint">
            仅清理完成或取消的事件，保留任务与交付信息。
          </p>
        </div>
      </FormSection>
      <FormSection title="运行日志">
        <div className="field-group">
          <NumberSelect
            label="日志缓冲条数"
            value={form.logBufferSize ?? 2000}
            options={[500, 2000, 5000, 10000]}
            format={(size) => `${size} 条`}
            onChange={(value) => set("logBufferSize", value)}
          />
          <p className="form-hint">
            仅保存在内存，重启清空。
          </p>
        </div>
      </FormSection>
    </>
  );
}

// 值是数字，而 <select> 的 value 只能是字符串；转换收在这里，页面上就不会有
// 一个字符串 "30" 混进 changes 里、把「保存设置」按钮点亮成假的有改动。
function NumberSelect({ label, value, options, format, onChange }: {
  label: string;
  value: number;
  options: number[];
  format: (value: number) => string;
  onChange: (value: number) => void;
}) {
  return (
    <label>{label}
      <select value={String(value)} onChange={(event) => onChange(Number(event.target.value))}>
        {options.map((option) => <option key={option} value={option}>{format(option)}</option>)}
      </select>
    </label>
  );
}

function Field({ label, value, onChange, placeholder }: { label: string; value?: string | null; onChange: (value: string) => void; placeholder?: string }) {
  return <label>{label}<input value={value || ""} onChange={(event) => onChange(event.target.value)} placeholder={placeholder} /></label>;
}
// 只有这一处用得上按域名取中文说明的下拉，所以不做成通用的 SelectField。
function TmdbHostField({ label, value, options, onChange }: { label: string; value?: string | null; options: string[]; onChange: (value: string) => void }) {
  return <label>{label}<select value={value || ""} onChange={(event) => onChange(event.target.value)}>{options.map((option) => <option key={option} value={option}>{tmdbHostLabel(option)}</option>)}</select></label>;
}
// 临时目录和媒体目录各有一组按钮，可见文字都是「选择目录」「清除」。挨着看的
// 时候左边那行标题说明了是哪一个，一个个 Tab 过去就只剩两个同名按钮了——所以
// 名字里补上是哪个目录。可见文字仍在名字里，label in name 不受影响。
function CloudPathField({ label, value, disabled, onChoose, onClear }: { label: string; value?: string | null; disabled: boolean; onChoose: () => void; onClear: () => void }) {
  return <div className="cloud-path-field"><span>{label}</span><strong className={value ? "" : "text-warning"}>{value || "未选择"}</strong><div><button type="button" disabled={disabled} aria-label={`选择目录：${label}`} onClick={onChoose}><FolderOpen size={16} />选择目录</button>{value && <button type="button" className="quiet" aria-label={`清除${label}`} onClick={onClear}>清除</button>}</div></div>;
}
