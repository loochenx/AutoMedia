import { DisabledRecovery, useDisabledRecovery } from "./DisabledRecovery";
import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api, patch, post } from "../../../api";
import { ActionNotice, Dialog, Empty, ErrorState, Loading, MoreMenu, SwitchField, useConfirm } from "../../../shared/ui";
import type { components } from "../../../generated/api";
import { useActionFeedback, useVisiblePollInterval } from "../../../hooks";
import { dateTimeLabel, externalSourceErrors, sourceLabel } from "../../../uiLabels";

type Source = components["schemas"]["ExternalSourceItem"];

function validEnclosurePath(path: string) {
  return path.length <= 512 && /^\/[A-Za-z0-9_~.-]+(?:\/[A-Za-z0-9_~.-]+)*$/.test(path)
    && !path.split("/").some(part => part === "." || part === "..");
}
function supportsEnclosureAddress(address: string) {
  try {
    const url = new URL(address);
    return url.protocol === "https:" && url.port === "" && !url.username && !url.password;
  } catch {
    return false;
  }
}

const base = "/api/v1/external-sources";
const endpoint = (source: Source) => `${base}/${encodeURIComponent(source.id)}`;

export function ExternalSources() {
  const recovery = useDisabledRecovery("external_sources");
  const list = useQuery({
    queryKey: ["external-sources"],
    queryFn: ({ signal }) => api<Source[]>(base, { signal }),
    refetchInterval: useVisiblePollInterval(30_000),
  });
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [editor, setEditor] = useState<"new" | Source | null>(null);
  const change = (operation: () => Promise<unknown>, message: string) => void action.run(async () => {
    await operation();
    await list.refetch();
  }, message);

  return (
    <CardSection>
      <div className="panel-head">
        <h2>外部来源</h2>
        <Button type="button" disabled={action.busy} onClick={() => setEditor("new")}>添加来源</Button>
      </div>
      <ActionNotice feedback={action.feedback} />
      {list.error && <ErrorState error={list.error} />}
      {list.isLoading && <Loading />}
      {list.data?.length === 0 && recovery.isSuccess && !recovery.data?.length && <Empty>尚未添加外部来源</Empty>}
      {!!list.data?.length && <div className="system-status-list">
        {list.data.map(source => (
          <article className="list-row" aria-label={source.name} key={source.id}>
            <div>
              <strong>{source.name}</strong>
              <p className="break-all">{sourceLabel(source.kind)} · {source.address}</p>
              {source.errorCode && <p><span className="text-warning">{externalSourceErrors[source.errorCode] ?? "来源异常"}</span></p>}
              <details>
                <summary>{!source.enabled ? "已停用 · " : ""}已收录 {source.resourceCount} 条</summary>
                {(source.lastCheckedAt || source.lastSuccessAt) && <p>{source.lastCheckedAt && `上次检查 ${dateTimeLabel(source.lastCheckedAt)}`}{source.lastSuccessAt && ` · 上次成功 ${dateTimeLabel(source.lastSuccessAt)}`}</p>}
                {source.lastCheckedAt && <p>上批结果 {source.lastResultCount} 条 · 不支持的条目 {source.unsupportedCount} 条</p>}
                {source.enabled && source.nextRunAt && <p>下次执行 {dateTimeLabel(source.nextRunAt)}</p>}
              </details>
            </div>
            <div className="row-actions">
              <Button variant="outline" type="button" disabled={action.busy} onClick={() => setEditor(source)}>编辑</Button>
              <MoreMenu label={`更多操作：${source.name}`} items={[
                { key: "test", label: "测试连接", disabled: action.busy, onSelect: () => void action.run(
                  () => post<{ message: string }>(`${endpoint(source)}/test`), result => `${source.name} · ${result.message}`,
                ) },
                { key: "enable", label: source.enabled ? "停用" : "启用", disabled: action.busy, onSelect: () => change(
                  () => patch(endpoint(source), { enabled: !source.enabled }), `${source.name} 已${source.enabled ? "停用" : "启用"}`,
                ) },
                { key: "delete", label: "删除", danger: true, disabled: action.busy, onSelect: () => confirmation.ask({
                  title: "删除来源", message: `删除「${source.name}」的配置并停止采集？`, confirmLabel: "删除来源",
                  onConfirm: () => change(() => api(endpoint(source), { method: "DELETE" }), "已删除来源"),
                }) },
              ]} />
            </div>
          </article>
        ))}
      </div>}
      {editor && <SourceEditor source={editor === "new" ? undefined : editor}
        onClose={() => setEditor(null)}
        onSave={() => {
          setEditor(null);
          action.report({ tone: "success", message: "已保存来源" });
          void list.refetch();
        }} />}
      {confirmation.element}
      <DisabledRecovery group="external_sources" list={recovery} />
    </CardSection>
  );
}

function SourceEditor({ source, onClose, onSave }: { source?: Source; onClose: () => void; onSave: () => void }) {
  const [name, setName] = useState(source?.name ?? "");
  const [kind, setKind] = useState(source?.kind ?? "torznab");
  const [url, setUrl] = useState("");
  const [token, setToken] = useState("");
  const [clearToken, setClearToken] = useState(false);
  const [enabled, setEnabled] = useState(true);
  const [enclosure, setEnclosure] = useState<boolean | null>(null);
  const [enclosurePath, setEnclosurePath] = useState("");
  const action = useActionFeedback();
  const credentials = {
    ...(url.trim() && { url: url.trim() }),
    ...(token.trim() && { token: token.trim() }),
  };
  const keepToken = source?.tokenConfigured && !url.trim();
  const retainEnclosure = source?.enclosureEnabled === true && !url.trim();
  const enclosureOn = enclosure ?? retainEnclosure;
  const path = enclosurePath.trim();
  const enclosureAddress = url.trim() || source?.address || "";
  const invalidAddress = enclosureOn && !supportsEnclosureAddress(enclosureAddress);
  const invalidPath = enclosureOn && (path ? !validEnclosurePath(path) : !retainEnclosure);
  const canSave = !!name.trim() && (!!source || !!url.trim()) && !invalidAddress && !invalidPath;
  return (
    <Dialog title={source ? "编辑来源" : "添加来源"} initialFocus="[name=name]" onClose={onClose}>
      <form className="stack-form" autoComplete="off" onChange={action.clearFeedback} onSubmit={event => {
        event.preventDefault();
        if (!canSave) return;
        const body = {
          name: name.trim(), ...credentials,
          ...(enclosureOn && path ? { enclosurePath: path }
            : !enclosureOn && retainEnclosure ? { enclosurePath: null } : {}),
        };
        void action.run(() => source
          ? patch<Source>(endpoint(source), { ...body, ...(keepToken && clearToken && { clearToken: true }) })
          : post<Source>(base, { ...body, kind, enabled }),
        undefined, { commitDraft: true, target: event.currentTarget }).then(saved => {
          if (saved) onSave();
        });
      }}>
        <Label>名称<Input name="name" maxLength={80} required value={name} onChange={event => setName(event.target.value)} /></Label>
        <Label>类型<NativeSelect value={kind} disabled={!!source} onChange={event => setKind(event.target.value as Source["kind"])}>
          <option value="torznab">Torznab</option>
          <option value="rss">RSS / Atom</option>
        </NativeSelect></Label>
        <Label>完整地址<Input type="url" maxLength={2048} required={!source} value={url} spellCheck={false}
          placeholder={source ? `留空保留 · ${source.address}` : "https://…"}
          onChange={event => {
            if (url.trim() !== event.target.value.trim()) {
              setEnclosure(null);
              setEnclosurePath("");
            }
            setUrl(event.target.value);
            setClearToken(false);
          }} /></Label>
        {source?.tokenConfigured && url.trim() && <span className="text-warning">修改地址会移除原密钥。如需鉴权，请重新填写。</span>}
        <Label>{kind === "torznab" ? "API Key" : "Bearer Token"}<Input type="password" autoComplete="new-password" maxLength={1024}
          value={token} disabled={clearToken} placeholder={keepToken && !clearToken ? "留空保留" : "可留空"}
          onChange={event => setToken(event.target.value)} /></Label>
        {keepToken && !token.trim() && <SwitchField label="清除原密钥" checked={clearToken} onChange={setClearToken} />}
        {!source && <SwitchField label="启用" checked={enabled} onChange={setEnabled} />}
        {source?.enclosureEnabled && url.trim() && <span className="text-warning">
          替换地址后不会沿用原种子附件授权。
        </span>}
        <details>
          <summary>种子附件{enclosureOn ? " · 已启用" : "（可选）"}</summary>
          <div className="stack-form">
            <p className="muted">启用后，在该来源搜集资源时少量核对同一 HTTPS 主机的种子附件。只读取文件清单，不下载媒体。</p>
            <SwitchField label="读取种子附件的文件清单" checked={enclosureOn} disabled={action.busy}
              onChange={checked => { setEnclosure(checked); if (!checked) setEnclosurePath(""); }} />
            {enclosureOn && <>
              <Label>允许的附件路径
                <Input type="text" name="enclosure-path" maxLength={512} spellCheck={false} autoComplete="off"
                  placeholder={retainEnclosure ? "留空保留" : undefined}
                  value={enclosurePath} required={!retainEnclosure} aria-invalid={Boolean(path && invalidPath)}
                  aria-describedby="enclosure-path-hint" onChange={event => setEnclosurePath(event.target.value)} />
              </Label>
              <small id="enclosure-path-hint" className={path && invalidPath ? "text-warning" : "muted"}>
                只填一个精确路径，例如 /download。不填域名或参数。
              </small>
              {invalidAddress && <span className="text-warning">读取种子附件需要公开的 HTTPS 来源地址（标准端口 443）。</span>}
            </>}
          </div>
        </details>
        <ActionNotice feedback={action.feedback} />
        <div className="button-row">
          {(!source || url.trim()) && <Button variant="outline" type="button" disabled={action.busy || !url.trim()} onClick={() => void action.run(
            () => post<{ message: string }>(`${base}/test`, { kind, ...credentials }), result => result.message,
          )}>测试连接</Button>}
          <Button type="submit" disabled={action.busy || !canSave}>保存来源</Button>
        </div>
      </form>
    </Dialog>
  );
}
