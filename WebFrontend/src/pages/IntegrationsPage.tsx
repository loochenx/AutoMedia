import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, LogOut, QrCode, RefreshCw } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, patch, post, safeExternalUrl } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";

const tabs = [
  ["115", "115 网盘"],
  ["emby", "Emby 与分类映射"],
  ["pansou", "PanSou"],
  ["telegram", "Telegram 资源账号与频道"],
  ["bot", "Telegram Bot 入库通知"],
] as const;

export function IntegrationsPage() {
  const [params, setParams] = useSearchParams();
  const active = params.get("tab") || "115";
  return (
    <>
      <PageHeader
        eyebrow="INTEGRATIONS"
        title="集成管理"
        description="集中管理外部服务；资源账号与 Bot 通知使用独立凭证域。"
      />
      <div className="tabs">
        {tabs.map(([id, label]) => (
          <button key={id} className={active === id ? "active" : ""} onClick={() => setParams({ tab: id })}>
            {label}
          </button>
        ))}
      </div>
      {active === "115" && <Drives />}
      {active === "emby" && <Emby />}
      {active === "pansou" && <Pansou />}
      {active === "telegram" && <TelegramSource />}
      {active === "bot" && <TelegramBot />}
    </>
  );
}

function Drives() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const drives = useQuery({ queryKey: ["drives"], queryFn: () => api<any[]>("/api/v1/drives") });
  const risk = useQuery({
    queryKey: ["115-risk"],
    queryFn: () => api<any[]>("/api/v1/drives/115/risk-status"),
    refetchInterval: () => document.hidden ? false : 15_000,
  });
  if (drives.isLoading) return <Loading />;
  return (
    <div className="two-column">
      <section className="panel">
        <div className="panel-head"><h2>115 网盘账号</h2><span className="muted">播放请求优先，后台操作严格串行</span></div>
        <ActionNotice feedback={action.feedback} />
        {drives.error ? <ErrorState error={drives.error} /> : !drives.data?.length ? <Empty>尚未配置网盘，请使用扫码登录添加</Empty> : (
          <div className="list">
            {drives.data.map((drive) => {
              const state = risk.data?.find((item) => item.driveId === drive.id);
              const circuitOpen = Boolean(state?.circuitState && state.circuitState !== "closed");
              return (
                <article className="list-row" key={drive.id}>
                  <div><strong>{drive.name}</strong><p>Cookie {drive.cookieConfigured ? "已配置" : "未配置"} · 队列 {state?.queueDepth || 0}</p></div>
                  <Status value={circuitOpen ? "failed" : drive.cookieConfigured ? "ok" : "warning"} label={circuitOpen ? "熔断中" : drive.cookieConfigured ? "正常" : "待配置"} />
                  <button disabled={action.busy} onClick={() => void action.run(() => post(`/api/v1/drives/${drive.id}/test`), "云盘连接测试已完成")}>测试</button>
                  <button className="danger" disabled={action.busy} onClick={() => {
                    if (!confirm(`确认删除「${drive.name}」？该操作不会删除已生成的 STRM。`)) return;
                    void action.run(async () => {
                      const result = await api(`/api/v1/drives/${drive.id}`, { method: "DELETE" });
                      await Promise.all([
                        client.invalidateQueries({ queryKey: ["drives"] }),
                        client.invalidateQueries({ queryKey: ["115-risk"] }),
                      ]);
                      return result;
                    }, "网盘账号已删除");
                  }}>删除</button>
                </article>
              );
            })}
          </div>
        )}
      </section>
      <DriveForm onDone={() => { void client.invalidateQueries({ queryKey: ["drives"] }); void client.invalidateQueries({ queryKey: ["115-risk"] }); }} />
    </div>
  );
}

function Emby() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const servers = useQuery({ queryKey: ["servers"], queryFn: () => api<any[]>("/api/v1/servers") });
  return (
    <div className="two-column">
      <section className="panel">
        <div className="panel-head"><h2>Emby 服务器</h2><button className="primary" disabled={action.busy} onClick={() => void action.run(async () => { const result = await post("/api/v1/library/sync"); return result; }, "已创建 Emby 快照同步作业") }><RefreshCw size={16} />同步快照</button></div>
        <ActionNotice feedback={action.feedback} />
        {servers.isLoading ? <Loading /> : servers.error ? <ErrorState error={servers.error} /> : !servers.data?.length ? <Empty>尚未配置 Emby</Empty> : (
          <>
            <div className="list">
              {servers.data.map((server) => (
                <article className="list-row" key={server.id}>
                  <div><strong>{server.name}</strong><p>{server.url}</p></div>
                  <Status value={server.apiKeyConfigured ? "ok" : "warning"} label={server.apiKeyConfigured ? "凭证已配置" : "缺少 API Key"} />
                  <button className="danger" disabled={action.busy} onClick={() => {
                    if (!confirm(`确认删除「${server.name}」？`)) return;
                    void action.run(async () => {
                      const result = await api(`/api/v1/servers/${server.id}`, { method: "DELETE" });
                      await client.invalidateQueries({ queryKey: ["servers"] });
                      return result;
                    }, "Emby 服务器已删除");
                  }}>删除</button>
                </article>
              ))}
            </div>
            <MappingManager servers={servers.data} />
          </>
        )}
      </section>
      <ServerForm onDone={() => void client.invalidateQueries({ queryKey: ["servers"] })} />
    </div>
  );
}

function MappingManager({ servers }: { servers: any[] }) {
  const action = useActionFeedback();
  const client = useQueryClient();
  const [serverId, setServerId] = useState("");
  const [loadLibraries, setLoadLibraries] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!serverId && servers[0]?.id) setServerId(servers[0].id);
  }, [serverId, servers]);
  const mappings = useQuery({ queryKey: ["library-mappings"], queryFn: () => api<any[]>("/api/v1/library-mappings") });
  const libraries = useQuery({
    queryKey: ["server-libraries", serverId],
    queryFn: () => api<any[]>(`/api/v1/servers/${serverId}/libraries`),
    enabled: Boolean(serverId && loadLibraries),
    retry: false,
  });
  const currentMappings = (mappings.data || []).filter((mapping) => mapping.serverId === serverId);
  const save = (category: string, libraryId: string) => {
    if (!serverId) return;
    const library = (libraries.data || []).find((item) => item.id === libraryId || item.libraryId === libraryId);
    setDrafts((current) => ({ ...current, [category]: libraryId }));
    void action.run(async () => {
      const result = libraryId
        ? await api(`/api/v1/library-mappings/${encodeURIComponent(category)}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ serverId, libraryId, libraryName: library?.name || library?.title || library?.libraryName || libraryId }),
        })
        : await api(`/api/v1/library-mappings/${encodeURIComponent(category)}?serverId=${encodeURIComponent(serverId)}`, { method: "DELETE" });
      await client.invalidateQueries({ queryKey: ["library-mappings"] });
      return result;
    }, libraryId ? `${category} 分类映射已保存` : `${category} 分类映射已清除`);
  };
  return (
    <section className="mapping-panel">
      <div className="panel-head"><h3>分类映射</h3><span className="muted">用于刷新对应 Emby 媒体库</span></div>
      <div className="button-row">
        <select aria-label="映射服务器" value={serverId} onChange={(event) => { setServerId(event.target.value); setLoadLibraries(false); setDrafts({}); }}>
          {servers.map((server) => <option key={server.id} value={server.id}>{server.name}</option>)}
        </select>
        <button disabled={!serverId || action.busy} onClick={() => setLoadLibraries(true)}>读取 Emby 媒体库</button>
      </div>
      {libraries.isLoading && <p className="muted">正在读取媒体库…</p>}
      {libraries.error && <ActionNotice feedback={{ tone: "error", message: libraries.error instanceof Error ? libraries.error.message : "读取媒体库失败" }} />}
      {libraries.data && <div className="form-grid">{["电影", "剧集", "动漫", "综艺"].map((category) => {
        const current = currentMappings.find((mapping) => mapping.category === category);
        const value = drafts[category] ?? current?.libraryId ?? "";
        return <label key={category}>{category}<select value={value} onChange={(event) => save(category, event.target.value)}><option value="">未映射</option>{libraries.data.map((library: any) => { const id = library.id || library.libraryId; return <option key={id} value={id}>{library.name || library.title || library.libraryName}</option>; })}</select></label>;
      })}</div>}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

function Pansou() {
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<any>("/api/v1/settings") });
  const action = useActionFeedback();
  const [address, setAddress] = useState("");
  const [token, setToken] = useState("");
  useEffect(() => setAddress(settings.data?.pansouAPIAddress || ""), [settings.data]);
  if (settings.isLoading) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;
  return (
    <section className="panel narrow">
      <div className="panel-head"><h2>PanSou</h2><button disabled={action.busy || !address.trim()} onClick={() => void action.run(() => post("/api/v1/settings/test/pansou", { pansouAPIAddress: address.trim() }), "PanSou 连接测试成功")}><Check size={16} />连接测试</button></div>
      <form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await patch("/api/v1/settings", { pansouAPIAddress: address.trim(), pansouToken: token }); setToken(""); await settings.refetch(); return result; }, "PanSou 配置已保存"); }}>
        <label>服务地址<input value={address} onChange={(event) => setAddress(event.target.value)} /></label>
        <label>Bearer Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.pansouTokenConfigured ? "留空保留原值" : "未启用认证可留空"} /></label>
        <div className="button-row"><button className="primary" disabled={action.busy}>保存 PanSou 配置</button>{settings.data?.pansouTokenConfigured && <button type="button" className="danger" disabled={action.busy} onClick={() => { if (confirm("确认清除 PanSou Token？")) void action.run(async () => { const result = await patch("/api/v1/settings", { clearPansouToken: true }); await settings.refetch(); return result; }, "PanSou Token 已清除"); }}>清除 Token</button>}</div>
      </form>
      <ActionNotice feedback={action.feedback} />
      <p className="muted">所有查询串行执行并优先复用本地缓存，不增加额外并发。</p>
    </section>
  );
}

function TelegramSource() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const account = useQuery({ queryKey: ["telegram-account"], queryFn: () => api<any>("/api/v1/telegram/account"), refetchInterval: () => document.hidden ? false : 3000 });
  const authorized = ["authorized", "completed"].includes(account.data?.status);
  const channels = useQuery({ queryKey: ["telegram-channels"], queryFn: () => api<any[]>("/api/v1/telegram/channels"), enabled: authorized });
  const recentIndex = useQuery({ queryKey: ["telegram-recent-index"], queryFn: () => api<any>("/api/v1/telegram/index/status"), enabled: authorized, refetchInterval: () => document.hidden ? false : 3000 });
  const [raw, setRaw] = useState("");
  const [previews, setPreviews] = useState<any[]>([]);
  const [qrNonce, setQrNonce] = useState(0);
  const [qrImageError, setQrImageError] = useState("");
  const statusLabels: Record<string, string> = { logged_out: "未登录", connecting: "正在连接", pending: "等待扫码", waiting_scan: "等待扫码", waiting_confirm: "等待确认", needs_2fa: "需要两步验证", password_required: "需要两步验证", completed: "已登录", authorized: "已登录", expired: "二维码已过期", failed: "登录失败" };
  const startQr = () => void action.run(async () => {
    const result = await post("/api/v1/telegram/auth/qr");
    setQrImageError(""); setQrNonce(Date.now());
    await account.refetch();
    return result;
  });
  const preview = (event: FormEvent) => {
    event.preventDefault();
    void action.run(async () => {
      const result = await post<any[]>("/api/v1/telegram/channels/preview", { raw, trustScore: 50 });
      setPreviews(result);
      return result;
    }, "频道格式已解析，请确认后保存");
  };
  const saveChannels = () => void action.run(async () => {
    const result = await post("/api/v1/telegram/channels", { raw, trustScore: 50 });
    setRaw(""); setPreviews([]);
    await client.invalidateQueries({ queryKey: ["telegram-channels"] });
    return result;
  }, "频道白名单已保存");
  const indexRecent = () => {
    if (!confirm("将读取所有已启用频道最近 30 天的消息，并只保存可规范化的 115 分享资源。不会请求 115、PanSou 或自动转存。确认开始吗？")) return;
    void action.run(async () => {
      const result = await post("/api/v1/telegram/index/recent");
      await recentIndex.refetch();
      return result;
    }, "近 30 天资源索引任务已创建，可在右下角或任务中心查看进度");
  };
  return (
    <div className="two-column">
      <section className="panel">
        <div className="panel-head"><h2>Telegram 资源账号</h2><Status value={authorized ? "ok" : account.data?.status === "failed" ? "failed" : "warning"} label={statusLabels[account.data?.status] || account.data?.status || "未登录"} /></div>
        {account.isLoading ? <Loading /> : account.error ? <ErrorState error={account.error} /> : authorized ? <div className="detail-stack"><p>账号 Session 已加密保存，可用于白名单频道的增量索引。</p><button className="danger" disabled={action.busy} onClick={() => void action.run(async () => { const result = await post("/api/v1/telegram/auth/logout"); await Promise.all([account.refetch(), client.invalidateQueries({ queryKey: ["telegram-channels"] })]); return result; }, "Telegram 资源账号已注销")}><LogOut size={16} />注销资源账号</button></div> : <div className="qr-login">{!account.data?.configured && <TelegramCredentials onDone={() => { void account.refetch(); }} />}<button className="primary" disabled={!account.data?.configured || action.busy} onClick={startQr}><QrCode size={16} />{action.busy ? "正在连接 Telegram…" : "生成登录二维码"}</button>{qrImageError && <ActionNotice feedback={{ tone: "error", message: qrImageError }} />}{["pending", "waiting_scan", "waiting_confirm"].includes(account.data?.status) && <img key={qrNonce} src={`/api/v1/telegram/auth/qr/image?t=${qrNonce}`} alt="Telegram 登录二维码" onError={() => setQrImageError("二维码加载失败，请重新生成") } />}{["password_required", "needs_2fa"].includes(account.data?.status) && <TwoFactor onDone={() => { void account.refetch(); }} />}</div>}
        <ActionNotice feedback={action.feedback} />
      </section>
      <section className="panel">
        <div className="panel-head"><h2>频道白名单</h2><span>{channels.data?.filter((channel) => channel.enabled).length || 0} 个已启用频道</span></div>
        {!authorized ? <Empty>登录 Telegram 资源账号后，才能验证并维护频道白名单。</Empty> : <>
          <div className="detail-stack">
            <p>完整索引仅读取最近 30 天的频道消息，收录可转存的 115 分享链接并在本地资源库去重；不会发起 115、PanSou 或自动转存请求。</p>
            <div className="button-row">
              <button className="primary" disabled={action.busy || !channels.data?.some((channel) => channel.enabled)} onClick={indexRecent}>导入近 30 天全部 115 资源</button>
              {recentIndex.data?.jobId && <span className="muted">{recentIndex.data.state === "queued" ? "已安全处理一批，排队继续" : recentIndex.data.state === "waiting_retry" ? "遇到临时错误，等待重试" : recentIndex.data.state === "completed" ? "索引完成" : recentIndex.data.state === "cancelled" ? "该索引已被新规则替代" : "正在索引"} · 已处理 {recentIndex.data.processedCount || 0} 条消息 · 收集 {recentIndex.data.resourceCount || 0} 个链接 · 新增 {recentIndex.data.uniqueResourceCount || 0} 个资源</span>}
            </div>
            {recentIndex.data?.jobId && <>
              <div className="stat-grid compact">
                <div><span>正文命中</span><strong>{recentIndex.data.bodyLinkCount || 0}</strong></div>
                <div><span>实体命中</span><strong>{recentIndex.data.entityLinkCount || 0}</strong></div>
                <div><span>按钮命中</span><strong>{recentIndex.data.buttonLinkCount || 0}</strong></div>
                <div><span>未解析 115 引用</span><strong>{recentIndex.data.unresolved115Count || 0}</strong></div>
              </div>
              {!!recentIndex.data.channels?.length && <details className="index-diagnostics"><summary>查看各频道索引进度</summary><div className="list">{recentIndex.data.channels.map((channel: any) => <article className="list-row" key={channel.id}><div><strong>{channel.title || channel.id}</strong><p>{channel.state === "pending" ? "排队继续" : channel.state === "running" ? "正在读取" : channel.state === "completed" ? "已完成" : channel.state === "cancelled" ? "已替代" : channel.state} · 已处理 {channel.processedCount || 0} 条 · 可用分享 {channel.resourceCount || 0} · 未解析引用 {channel.unresolved115Count || 0}</p></div><span className="muted">正文 {channel.bodyLinkCount || 0} · 实体 {channel.entityLinkCount || 0} · 按钮 {channel.buttonLinkCount || 0}</span></article>)}</div></details>}
            </>}
          </div>
          <form className="stack-form" onSubmit={preview}><textarea value={raw} onChange={(event) => setRaw(event.target.value)} placeholder="@channel、t.me 链接、-100 Channel ID 或私有邀请链接" /><button disabled={action.busy || !raw.trim()}>解析频道</button></form>
          {!!previews.length && <div className="list channel-preview">{previews.map((item, index) => <article className="list-row" key={`${item.channelId || item.raw || "channel"}-${index}`}><div><strong>{item.title || item.display || item.raw}</strong><p>{item.status || "已识别"}{item.reason ? ` · ${item.reason}` : ""}</p></div><Status value={item.canSave ? "ok" : "warning"} label={item.canSave ? "可保存" : "需处理"} /></article>)}<button className="primary" disabled={action.busy || !previews.some((item) => item.canSave)} onClick={saveChannels}>确认保存可用频道</button></div>}
          <ActionNotice feedback={action.feedback} />
          <div className="list">{(channels.data || []).map((channel) => <article className="list-row" key={channel.id}><div><strong>{channel.title || channel.username || channel.channelId}</strong><p>{channel.category || "未分类"} · 可信度 {channel.trustScore} · {channel.enabled ? "已启用" : "已停用"}</p></div><button disabled={action.busy} onClick={() => void action.run(async () => { const result = await patch(`/api/v1/telegram/channels/${channel.id}`, { enabled: !channel.enabled }); await client.invalidateQueries({ queryKey: ["telegram-channels"] }); return result; }, channel.enabled ? "频道已停用" : "频道已启用")}>{channel.enabled ? "停用" : "启用"}</button><button disabled={action.busy || !channel.enabled} onClick={() => void action.run(() => post("/api/v1/telegram/sync", { channelId: channel.id, mode: "incremental" }), "已创建频道增量同步作业")}>同步</button><button className="danger" disabled={action.busy} onClick={() => { if (confirm(`确认从白名单移除「${channel.title || channel.username || channel.channelId}」？已索引资源不会删除。`)) void action.run(async () => { const result = await api(`/api/v1/telegram/channels/${channel.id}`, { method: "DELETE" }); await client.invalidateQueries({ queryKey: ["telegram-channels"] }); return result; }, "频道已从白名单移除"); }}>移除</button></article>)}</div>
        </>}
      </section>
    </div>
  );
}

function DriveForm({ onDone }: { onDone: () => void }) {
  const action = useActionFeedback();
  const [name, setName] = useState("家庭 115");
  const [cookie, setCookie] = useState("");
  const [qr, setQr] = useState<any>(null);
  const [status, setStatus] = useState("");
  const [qrCookie, setQrCookie] = useState("");
  useEffect(() => {
    if (!qr) return;
    let stopped = false;
    let exchanged = false;
    const poll = async () => {
      const query = `uid=${encodeURIComponent(qr.uid)}&time=${encodeURIComponent(qr.time)}&sign=${encodeURIComponent(qr.sign)}&app=tv`;
      try {
        const state = await api<any>(`/api/v1/drives/115/qrcode/status?${query}`);
        if (stopped) return;
        setStatus(state.message || state.status || "等待扫码");
        if (state.status === "confirmed" && !exchanged) {
          exchanged = true;
          const result = await post<any>(`/api/v1/drives/115/qrcode/cookie?${query}`);
          if (!stopped) { setQrCookie(result.cookie); setStatus("凭证获取成功，请验证并添加"); }
        }
      } catch (reason) {
        if (!stopped) setStatus(reason instanceof Error ? reason.message : "扫码状态查询失败");
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), 3000);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [qr]);
  const start = () => void action.run(async () => {
    const token = await api<any>("/api/v1/drives/115/qrcode/token?app=tv");
    setQrCookie(""); setQr(token); setStatus("请使用 115 App 扫码并确认");
    return token;
  });
  const qrUrl = safeExternalUrl(qr?.qrcodeUrl);
  return <section className="panel"><h2>添加 115 网盘</h2><form className="stack-form" onSubmit={(event) => { event.preventDefault(); const credential = qrCookie || cookie.trim(); if (!credential) return; void action.run(async () => { const result = await post("/api/v1/drives", { name: name.trim() || "115 网盘", kind: "pan115", pan115: { cookie: credential } }); setCookie(""); setQrCookie(""); setQr(null); onDone(); return result; }, "115 网盘已验证并添加"); }}><label>云盘名称<input value={name} onChange={(event) => setName(event.target.value)} /></label><label>Cookie<input type="password" value={cookie} onChange={(event) => setCookie(event.target.value)} placeholder="手动输入，或使用扫码登录" /></label><button type="button" disabled={action.busy} onClick={start}><QrCode size={16} />扫码登录</button>{qrUrl && <div className="qr-login"><img src={qrUrl} alt="115 登录二维码" /><span className="muted">{status}</span></div>}<button className="primary" disabled={action.busy || (!cookie.trim() && !qrCookie)}>验证并添加</button></form><ActionNotice feedback={action.feedback} /></section>;
}

function ServerForm({ onDone }: { onDone: () => void }) {
  const action = useActionFeedback();
  const [name, setName] = useState("家庭 Emby");
  const [url, setUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  return <section className="panel"><h2>添加 Emby</h2><form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await post("/api/v1/servers", { name, kind: "emby", url, apiKey, isDefault: true, redirectPort: 11580 }); setApiKey(""); onDone(); return result; }, "Emby 已验证并添加"); }}><label>名称<input value={name} onChange={(event) => setName(event.target.value)} /></label><label>服务器地址<input type="url" value={url} onChange={(event) => setUrl(event.target.value)} placeholder="http://192.168.0.4:8096" /></label><label>API Key<input type="password" value={apiKey} onChange={(event) => setApiKey(event.target.value)} /></label><button className="primary" disabled={action.busy || !url || !apiKey}>验证并添加</button></form><ActionNotice feedback={action.feedback} /></section>;
}

function TelegramCredentials({ onDone }: { onDone: () => void | Promise<void> }) {
  const action = useActionFeedback();
  const [apiId, setApiId] = useState("");
  const [apiHash, setApiHash] = useState("");
  return <form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await patch("/api/v1/settings", { telegramAPIId: apiId, telegramAPIHash: apiHash }); setApiId(""); setApiHash(""); await onDone(); return result; }, "Telegram API 凭证已保存"); }}><label>Telegram API ID<input inputMode="numeric" value={apiId} onChange={(event) => setApiId(event.target.value)} /></label><label>Telegram API Hash<input type="password" value={apiHash} onChange={(event) => setApiHash(event.target.value)} /></label><button disabled={action.busy || !apiId || !apiHash}>保存 API 凭证</button><ActionNotice feedback={action.feedback} /></form>;
}

function TwoFactor({ onDone }: { onDone: () => void | Promise<void> }) {
  const action = useActionFeedback();
  const [password, setPassword] = useState("");
  return <form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await post("/api/v1/telegram/auth/2fa", { password }); setPassword(""); await onDone(); return result; }, "Telegram 账号已登录"); }}><input type="password" value={password} onChange={(event) => setPassword(event.target.value)} placeholder="Telegram 两步验证密码" /><button disabled={action.busy || !password}>提交 2FA</button><ActionNotice feedback={action.feedback} /></form>;
}

function TelegramBot() {
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<any>("/api/v1/settings") });
  const action = useActionFeedback();
  const [token, setToken] = useState("");
  const [chat, setChat] = useState("");
  useEffect(() => { if (settings.data) setChat(settings.data.tgChatId || ""); }, [settings.data]);
  if (settings.isLoading) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;
  return <section className="panel narrow"><div className="panel-head"><h2>Telegram Bot 入库通知</h2><Status value={settings.data?.tgBotTokenConfigured ? "ok" : "warning"} label={settings.data?.tgBotTokenConfigured ? "已配置" : "未配置"} /></div><form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await patch("/api/v1/settings", { tgBotToken: token, tgChatId: chat }); setToken(""); await settings.refetch(); return result; }, "通知设置已保存"); }}><label>Bot Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.tgBotTokenConfigured ? "留空保留原值" : "输入 Bot Token"} /></label><label>默认 Chat ID<input value={chat} onChange={(event) => setChat(event.target.value)} /></label><div className="button-row"><button className="primary" disabled={action.busy}>保存通知设置</button>{settings.data?.tgBotTokenConfigured && <button type="button" className="danger" disabled={action.busy} onClick={() => { if (confirm("确认清除 Telegram Bot Token？")) void action.run(async () => { const result = await patch("/api/v1/settings", { clearTgBotToken: true }); await settings.refetch(); return result; }, "Telegram Bot Token 已清除"); }}>清除 Token</button>}</div></form><ActionNotice feedback={action.feedback} /><p className="muted">仅在媒体确认入库后通知；不提供 WxPusher、Bark、Webhook 等多渠道能力。</p></section>;
}
