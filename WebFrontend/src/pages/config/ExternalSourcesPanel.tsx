import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api, patch, post } from "../../api";
import { ActionNotice, Dialog, Empty, ErrorState, Loading, SwitchField, useConfirm } from "../../components/UI";
import type { components } from "../../generated/api";
import { useActionFeedback, useVisiblePollInterval } from "../../hooks";
import { dateTimeLabel, externalSourceErrors, sourceLabel } from "../../uiLabels";

type Source = components["schemas"]["ExternalSourceItem"];
const base = "/api/v1/external-sources";
const endpoint = (source: Source) => `${base}/${encodeURIComponent(source.id)}`;

export function ExternalSources() {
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
    <section className="panel">
      <div className="panel-head">
        <h2>外部来源</h2>
        <button className="primary" disabled={action.busy} onClick={() => setEditor("new")}>添加来源</button>
      </div>
      <p className="muted">Torznab 按需补搜，RSS / Atom 定时收取。支持 115 分享、磁力和 ED2K。</p>
      <ActionNotice feedback={action.feedback} />
      {list.error && <ErrorState error={list.error} />}
      {list.isLoading && <Loading />}
      {list.data?.length === 0 && <Empty>尚未添加外部来源</Empty>}
      <div className="list">
        {list.data?.map(source => (
          <article className="list-row source-row" aria-label={source.name} key={source.id}>
            <div>
              <strong>{source.name}</strong>
              <p>{sourceLabel(source.kind)} · {source.address}{source.tokenConfigured && " · 已配置密钥"}</p>
              {source.errorCode && <p><span className="text-warning">{externalSourceErrors[source.errorCode] ?? "来源异常"}</span></p>}
            </div>
            <div className="row-actions">
              <button disabled={action.busy} onClick={() => void action.run(
                () => post<{ message: string }>(`${endpoint(source)}/test`), result => `${source.name} · ${result.message}`,
              )}>测试</button>
              <button disabled={action.busy} onClick={() => setEditor(source)}>编辑</button>
              <button disabled={action.busy} onClick={() => change(
                () => patch(endpoint(source), { enabled: !source.enabled }),
                `${source.name} 已${source.enabled ? "停用" : "启用"}`,
              )}>{source.enabled ? "停用" : "启用"}</button>
              <button className="danger" disabled={action.busy} onClick={() => confirmation.ask({
                title: "删除来源",
                message: `删除「${source.name}」的配置并停止采集？`,
                confirmLabel: "删除来源",
                onConfirm: () => change(() => api(endpoint(source), { method: "DELETE" }), "已删除来源"),
              })}>删除</button>
            </div>
            <details>
              <summary>{source.enabled ? "已启用" : "已停用"} · 已收录 {source.resourceCount} 条</summary>
              <p>上次检查 {dateTimeLabel(source.lastCheckedAt)} · 上次成功 {dateTimeLabel(source.lastSuccessAt)}</p>
              {source.lastCheckedAt && <p>上批结果 {source.lastResultCount} 条 · 不支持的条目 {source.unsupportedCount} 条</p>}
              {source.enabled && source.nextRunAt && <p>下次执行 {dateTimeLabel(source.nextRunAt)}</p>}
            </details>
          </article>
        ))}
      </div>
      {editor && <SourceEditor source={editor === "new" ? undefined : editor}
        onClose={() => setEditor(null)}
        onSave={() => {
          setEditor(null);
          action.report({ tone: "success", message: "已保存来源" });
          void list.refetch();
        }} />}
      {confirmation.element}
    </section>
  );
}

function SourceEditor({ source, onClose, onSave }: { source?: Source; onClose: () => void; onSave: () => void }) {
  const [name, setName] = useState(source?.name ?? "");
  const [kind, setKind] = useState(source?.kind ?? "torznab");
  const [url, setUrl] = useState("");
  const [token, setToken] = useState("");
  const [clearToken, setClearToken] = useState(false);
  const [enabled, setEnabled] = useState(true);
  const action = useActionFeedback();
  const credentials = {
    ...(url.trim() && { url: url.trim() }),
    ...(token.trim() && { token: token.trim() }),
  };
  const keepToken = source?.tokenConfigured && !url.trim();
  const canSave = !!name.trim() && (!!source || !!url.trim());
  return (
    <Dialog title={source ? "编辑来源" : "添加来源"} initialFocus="[name=name]" onClose={onClose}>
      <form className="stack-form" autoComplete="off" onChange={action.clearFeedback} onSubmit={event => {
        event.preventDefault();
        if (!canSave) return;
        const body = { name: name.trim(), ...credentials };
        void action.run(() => source
          ? patch<Source>(endpoint(source), { ...body, ...(keepToken && clearToken && { clearToken: true }) })
          : post<Source>(base, { ...body, kind, enabled }),
        undefined, { commitDraft: true, target: event.currentTarget }).then(saved => {
          if (saved) onSave();
        });
      }}>
        <label>名称<input name="name" maxLength={80} required value={name} onChange={event => setName(event.target.value)} /></label>
        <label>类型<select value={kind} disabled={!!source} onChange={event => setKind(event.target.value as Source["kind"])}>
          <option value="torznab">Torznab</option>
          <option value="rss">RSS / Atom</option>
        </select></label>
        <label>完整地址<input type="url" maxLength={2048} required={!source} value={url} spellCheck={false}
          placeholder={source ? `留空保留 · ${source.address}` : "https://…"}
          onChange={event => { setUrl(event.target.value); setClearToken(false); }} /></label>
        {source?.tokenConfigured && url.trim() && <span className="text-warning">修改地址会移除原密钥。如需鉴权，请重新填写。</span>}
        <label>{kind === "torznab" ? "API Key" : "Bearer Token"}<input type="password" autoComplete="new-password" maxLength={1024}
          value={token} disabled={clearToken} placeholder={keepToken && !clearToken ? "留空保留" : "可留空"}
          onChange={event => setToken(event.target.value)} /></label>
        {keepToken && !token.trim() && <SwitchField label="清除原密钥" checked={clearToken} onChange={setClearToken} />}
        {!source && <SwitchField label="启用" checked={enabled} onChange={setEnabled} />}
        <ActionNotice feedback={action.feedback} />
        <div className="button-row">
          {(!source || url.trim()) && <button type="button" disabled={action.busy || !url.trim()} onClick={() => void action.run(
            () => post<{ message: string }>(`${base}/test`, { kind, ...credentials }), result => result.message,
          )}>测试连接</button>}
          <button className="primary" disabled={action.busy || !canSave}>保存来源</button>
        </div>
      </form>
    </Dialog>
  );
}
