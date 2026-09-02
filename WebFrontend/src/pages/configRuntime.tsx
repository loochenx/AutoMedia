import { useQuery } from "@tanstack/react-query";
import { FolderOpen, RefreshCw, Save } from "lucide-react";
import { type FormEvent, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, patch, post } from "../api";
import { CloudFolderPicker } from "../components/CloudFolderPicker";
import { ActionNotice, ErrorState, FormSection, Loading, SwitchField } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { tmdbHostLabel, tmdbHostOptions } from "../uiLabels";

// 这三档决定的是「MediaAuto 自己会不会去检索」，手动预热按钮不受它约束。
const prewarmHints: Record<string, string> = {
  subscriptions: "Emby 同步发现新缺集、以及新建订阅之后，都会自动去 PanSou 找一遍资源。",
  missing: "只在 Emby 同步发现新缺集时自动检索，新建订阅不再自动预热。",
  disabled: "不自动检索。订阅详情页和媒体详情页里的手动预热按钮仍然可用。",
};

// 四个页签渲染的都是 <RuntimeSettings tab="…" />：元素类型相同、在
// {active.panel} 同一个位置、没有 key，React 判定为同一个组件实例，只换
// props。于是 form 里存的是四页改动之和。按字段全集做差，「保存设置」就会
// 把你在别的页签改过、此刻屏幕上一个字段都看不见的值一并 PATCH 上去——最
// 坏的一次是公开重定向地址，改了它磁盘上每个 .strm 都得重建才能播。
// 所以脏检查的范围必须等于屏幕上看得见的范围。
const settingsByTab: Record<RuntimeTab, string[]> = {
  paths: ["tempDir", "targetDir", "localMediaRoot", "redirectBaseURL"],
  network: ["httpProxy", "embyBaseURL", "tmdbAPIBaseURL", "tmdbUseProxy"],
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
    settingsByTab[tab]
      .filter((key) => form[key] !== original.current[key])
      .map((key) => [key, form[key]]),
  );
  const default115 = drives.data?.find((item) => item.kind === "pan115" && item.isDefault) || drives.data?.find((item) => item.kind === "pan115");
  const canChoose115Folder = Boolean(default115?.cookieConfigured);
  // 改完重定向地址，磁盘上已有的 STRM 还指向旧地址，在重建之前一律播不了。
  // 保存那一刻是唯一能把这件事说清楚的时机，所以后果提示留在这一页。
  const [addressStale, setAddressStale] = useState(false);
  const rebuildStrm = async () => {
    const done = await action.run(
      () => post<any>("/api/v1/operations/strm.rebuild/run"),
      "已开始重建 STRM 文件",
    );
    if (done) setAddressStale(false);
  };
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!Object.keys(changes).length) return;
    const changedAddress = "redirectBaseURL" in changes;
    const result = await action.run(
      () => patch<any>("/api/v1/settings", changes),
      "设置已保存并已重新加载运行配置",
    );
    if (!result) return;
    if (changedAddress) setAddressStale(true);
    void settings.refetch();
  };
  if (settings.isLoading) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;
  return (
    <>
      <form className="panel settings-form" onSubmit={save}>
        {tab === "paths" && (
          <PathsTab form={form} set={set} canChoose115Folder={canChoose115Folder} drivesLoading={drives.isLoading} onPick={setPicking} />
        )}
        {tab === "network" && <NetworkTab form={form} set={set} />}
        {tab === "resources" && <ResourcesTab form={form} set={set} />}
        {tab === "retention" && <RetentionTab form={form} set={set} />}
        {addressStale && tab === "paths" && (
          <div className="form-callout" role="status">
            <p>已生成的 STRM 仍指向旧地址，重建之后才能播放。</p>
            <button type="button" disabled={action.busy} onClick={rebuildStrm}><RefreshCw size={16} />立即重建 STRM</button>
          </div>
        )}
        <div className="form-footer">
          <ActionNotice feedback={action.feedback} />
          <button className="primary" disabled={action.busy || !Object.keys(changes).length}><Save size={16} />保存设置</button>
        </div>
      </form>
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

type TabProps = { form: Record<string, any>; set: (key: string, value: any) => void };

function PathsTab({ form, set, canChoose115Folder, drivesLoading, onPick }: TabProps & {
  canChoose115Folder: boolean;
  drivesLoading: boolean;
  onPick: (field: "tempDir" | "targetDir") => void;
}) {
  return (
    <>
      <FormSection title="115 网盘目录" hint="转存先落到临时目录，整理完再移进媒体目录。">
        <CloudPathField label="115 临时目录" value={form.tempDir} disabled={!canChoose115Folder} onChoose={() => onPick("tempDir")} onClear={() => set("tempDir", "")} />
        <CloudPathField label="115 媒体目录" value={form.targetDir} disabled={!canChoose115Folder} onChoose={() => onPick("targetDir")} onClear={() => set("targetDir", "")} />
        {!canChoose115Folder && !drivesLoading && (
          <p className="form-hint">请先在 <Link to="/config?tab=115">115 网盘</Link> 里添加默认云盘。</p>
        )}
      </FormSection>
      <FormSection title="本地与外部地址" hint="STRM 文件写在本地根目录，文件里的播放链接指向公开重定向地址。">
        <Field label="NAS 本地根目录" value={form.localMediaRoot} onChange={(value) => set("localMediaRoot", value)} />
        <Field label="公开重定向地址" value={form.redirectBaseURL} onChange={(value) => set("redirectBaseURL", value)} />
      </FormSection>
    </>
  );
}

function NetworkTab({ form, set }: TabProps) {
  return (
    <>
      <FormSection title="出站代理" hint="供 TMDB、Telegram 等外部请求使用。">
        <Field label="HTTP 代理" value={form.httpProxy} onChange={(value) => set("httpProxy", value)} placeholder="留空不使用" />
      </FormSection>
      {/* 凭证状态原本挤在一个「安全状态」页签里：四个只读徽章排成一排，离
          各自的设置都很远，而其中三个在服务连接的对应页里还各有一份。TMDB
          这一份没有别处可去，就贴在 TMDB 自己的设置上——就近显示才有用。 */}
      <FormSection title="TMDB 元数据">
        <div className="field-group">
          <Security label="TMDB API Key" configured={form.tmdbAPIKeyConfigured} />
          <TmdbHostField
            label="TMDB 接口地址"
            value={form.tmdbAPIBaseURL}
            options={tmdbHostOptions(form.tmdbAPIBaseURLChoices, form.tmdbAPIBaseURL)}
            onChange={(value) => set("tmdbAPIBaseURL", value)}
          />
          <p className="form-hint">TMDB 只有这两个官方域名，api.themoviedb.org 在国内通常不可达。</p>
          <SwitchField label="TMDB 请求走 HTTP 代理" checked={Boolean(form.tmdbUseProxy)} disabled={!form.httpProxy} onChange={(value) => set("tmdbUseProxy", value)} />
          <p className="form-hint">{form.httpProxy ? "api.tmdb.org 一般可以直连；关掉后代理机器离线也不影响刮削。" : "上面没填 HTTP 代理，TMDB 一律直连。"}</p>
        </div>
      </FormSection>
      <FormSection title="Emby 媒体服务器">
        <div className="field-group">
          <Field label="Emby 地址" value={form.embyBaseURL} onChange={(value) => set("embyBaseURL", value)} placeholder="留空不启用" />
          <p className="form-hint">填写后，外网播放会直接连网盘 CDN，不再经 NAS 中转。容器内请填宿主机地址，例如 http://172.17.0.1:8096。</p>
        </div>
      </FormSection>
      <p className="form-hint">PanSou 地址与 Token 在 <Link to="/config?tab=pansou">PanSou</Link> 里配置，那里可以直接测试连通性。</p>
    </>
  );
}

function ResourcesTab({ form, set }: TabProps) {
  return (
    <>
      <FormSection title="自动检索">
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
            {form.organizeDedupeRule === "size" ? "整理时若媒体库已有同集，保留体积大的那个。" : "整理时若媒体库已有同集，按分辨率、动态范围、位深依次比较，都相同再比体积。"}
            输掉的文件会删进 115 回收站，对应的 STRM 一并清理。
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
          {/* 中文文案不断行：JSX 的换行会当成一个空格渲染出来。 */}
          <p className="form-hint">
            检索、同步、整理这些作业跑完之后，记录在任务中心里留多久。只清成功和已取消的；失败的作业一直留着，要在任务中心里手动清。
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
          {/* 这一档此前根本不存在（时间线从不清理），所以默认是永久：升级那天
              不该有人的历史被悄悄删掉。要开由这里开。 */}
          <p className="form-hint">
            每一集从检索到入库的分步记录。只清已入库或已取消的任务，还在跑的一律不动——它的时间线正是排查现场。任务本身的状态、云端路径和入库时间一直留着，这里丢掉的只是过程。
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
            运行日志存在内存里，重启一律清空——这里调的是同时能往回翻多少条，不是留多久。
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
// 密钥本身在界面上永远不出现，能说的只有「配没配」——所以它是一行状态，
// 不是一个输入框。
function Security({ label, configured }: { label: string; configured: boolean }) {
  return <div className="credential-state"><span>{label}</span><strong className={configured ? "text-success" : "text-warning"}>{configured ? "已安全配置" : "未配置"}</strong></div>;
}
