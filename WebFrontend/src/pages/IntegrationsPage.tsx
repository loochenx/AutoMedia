import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, LogOut, QrCode, RefreshCw } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, patch, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";
import { useActionFeedback } from "../hooks";

const tabs = [
  ["115", "115 网盘"],
  ["emby", "Emby 与分类映射"],
  ["pansou", "PanSou"],
  ["telegram", "Telegram 资源账号与频道"],
  ["bot", "Telegram Bot 入库通知"],
] as const;

function indexStateLabel(value?: string) {
  return ({
    pending: "排队中",
    queued: "排队继续",
    running: "读取中",
    waiting_retry: "等待重试",
    completed: "已完成",
    cancelled: "已替代",
  } as Record<string, string>)[value || ""] || "索引中";
}

function previewStatusLabel(value?: string, canSave?: boolean) {
  if (canSave) return "已识别";
  return ({
    invalid: "格式无效",
    inaccessible: "暂不可访问",
    duplicate: "已存在",
    private: "需要访问权限",
  } as Record<string, string>)[value || ""] || "需处理";
}

function channelRetryLabel(channel: any) {
  if (channel.accessState === "retrying") {
    if (channel.nextRetryAt) {
      return `下次重试 ${new Date(channel.nextRetryAt).toLocaleString("zh-CN")}`;
    }
    return "等待自动重试";
  }
  if (channel.accessState === "error") {
    return channel.lastFailureCode === "channel_inaccessible"
      ? "频道不可访问"
      : "需要重新登录或检查权限";
  }
  return "";
}

function qrStatusLabel(value?: string) {
  return ({
    pending: "等待扫码",
    scanning: "正在扫码",
    confirmed: "已确认，正在获取凭证",
    expired: "二维码已过期",
    failed: "扫码失败",
  } as Record<string, string>)[value || ""] || "等待扫码";
}

const qrApps = [
  ["web", "Web（推荐）"],
  ["tv", "TV"],
  ["android", "Android"],
  ["ios", "iOS"],
  ["windows", "Windows"],
  ["mac", "macOS"],
  ["linux", "Linux"],
] as const;

export function IntegrationsPage({ embedded = false }: { embedded?: boolean }) {
  const [params, setParams] = useSearchParams();
  const active = params.get("tab") || "115";
  const selectTab = (id: string) => {
    setParams((current) => {
      const next = new URLSearchParams(current);
      next.set("tab", id);
      return next;
    });
  };
  return (
    <>
      {!embedded && <PageHeader title="服务连接" />}
      <div className="tabs">
        {tabs.map(([id, label]) => (
          <button key={id} className={active === id ? "active" : ""} onClick={() => selectTab(id)}>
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
        <div className="panel-head"><h2>115 网盘</h2></div>
        <ActionNotice feedback={action.feedback} />
        {drives.error ? <ErrorState error={drives.error} /> : !drives.data?.length ? <Empty>暂无网盘</Empty> : (
          <div className="list">
            {drives.data.map((drive) => {
              const state = risk.data?.find((item) => item.driveId === drive.id);
              const capabilityStates = Object.values(drive.capabilities || {}) as string[];
              const circuitOpen = Boolean(state?.circuitState && state.circuitState !== "closed") || capabilityStates.includes("rate_limited");
              const credentialInvalid = state?.credentialValid === false || drive.capabilities?.account === "invalid";
              const credentialConfigured = Boolean(drive.cookieConfigured);
              const endpointIssue = capabilityStates.some((value) => ["invalid", "unsupported", "network_error"].includes(value));
              const capabilityUnknown = Boolean(credentialConfigured && drive.capabilities && capabilityStates.some((value) => value === "unknown"));
              const status = credentialInvalid
                ? { value: "failed", label: "凭证失效" }
                : circuitOpen
                  ? { value: "failed", label: "熔断中" }
                  : !credentialConfigured
                    ? { value: "warning", label: "待配置" }
                    : endpointIssue
                      ? { value: "warning", label: "部分不可用" }
                      : capabilityUnknown
                        ? { value: "warning", label: "待检查" }
                    : { value: "ok", label: "正常" };
              return (
                <article className="list-row" key={drive.id}>
                  <div><strong>{drive.name}</strong><p>登录端 {drive.loginApp || "web"} · 凭证 {credentialInvalid ? "已失效" : credentialConfigured ? "已配置" : "未配置"} · 队列 {state?.queueDepth || 0}</p>{drive.capabilities && <p className="muted">账号 {drive.capabilities.account || "未知"} · 文件 {drive.capabilities.files || "未知"} · 目录 {drive.capabilities.folders || "未知"} · 接收记录 {drive.capabilities.receiveHistory || "未知"}</p>}</div>
                  <Status value={status.value} label={status.label} />
                  <DriveCredentialForm drive={drive} onDone={() => { void client.invalidateQueries({ queryKey: ["drives"] }); void client.invalidateQueries({ queryKey: ["115-risk"] }); }} />
                  <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/drives/${drive.id}/capabilities/check`); await client.invalidateQueries({ queryKey: ["drives"] }); await client.invalidateQueries({ queryKey: ["115-risk"] }); return result; }, "能力检查完成")}>检查能力</button>
                  <button disabled={action.busy || !credentialConfigured} onClick={() => {
                    const shareUrl = window.prompt("输入 115 分享、ed2k 或 magnet 链接");
                    const targetCid = shareUrl ? window.prompt("输入已有目标目录 ID") : null;
                    if (!shareUrl || !targetCid || !window.confirm("将向 115 提交一次真实任务，不会自动重试。继续？")) return;
                    void action.run(async () => {
                      const result = await post<any>(`/api/v1/drives/${drive.id}/transfer-test`, { shareUrl, targetCid, confirm: true });
                      return result;
                    }, (result) => result?.transferType === "ed2k" || result?.transferType === "magnet" ? "115 离线下载任务已提交" : "115 转存任务已提交");
                  }}>转存/离线测试</button>
                  <button disabled={action.busy} onClick={() => void action.run(async () => {
                    const result = await post<any>(`/api/v1/drives/${drive.id}/test`);
                    await client.invalidateQueries({ queryKey: ["drives"] });
                    await client.invalidateQueries({ queryKey: ["115-risk"] });
                    return result;
                  }, (result) => result?.credentialValid === false ? "115 Cookie 已失效" : result?.ok === false ? "115 接口不可用" : "连接正常")}>测试账号</button>
                  <button className="danger" disabled={action.busy} onClick={() => {
                    if (!confirm(`删除「${drive.name}」不影响已生成 STRM。继续？`)) return;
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
        <div className="panel-head"><h2>Emby</h2><button className="primary" disabled={action.busy} onClick={() => void action.run(async () => { const result = await post("/api/v1/library/sync"); return result; }, "同步已开始") }><RefreshCw size={16} />同步</button></div>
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
      <div className="panel-head"><h3>分类映射</h3></div>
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
      <div className="panel-head"><h2>PanSou</h2><button disabled={action.busy || !address.trim()} onClick={() => void action.run(() => post("/api/v1/settings/test/pansou", { pansouAPIAddress: address.trim() }), "连接正常")}><Check size={16} />测试</button></div>
      <form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await patch("/api/v1/settings", { pansouAPIAddress: address.trim(), pansouToken: token }); setToken(""); await settings.refetch(); return result; }, "已保存"); }}>
        <label>服务地址<input value={address} onChange={(event) => setAddress(event.target.value)} /></label>
        <label>Bearer Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.pansouTokenConfigured ? "留空保留" : "可留空"} /></label>
        <div className="button-row"><button className="primary" disabled={action.busy}>保存 PanSou 配置</button>{settings.data?.pansouTokenConfigured && <button type="button" className="danger" disabled={action.busy} onClick={() => { if (confirm("确认清除 PanSou Token？")) void action.run(async () => { const result = await patch("/api/v1/settings", { clearPansouToken: true }); await settings.refetch(); return result; }, "PanSou Token 已清除"); }}>清除 Token</button>}</div>
      </form>
      <ActionNotice feedback={action.feedback} />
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
  const accessCodeBackfill = useQuery({ queryKey: ["telegram-access-codes"], queryFn: () => api<any>("/api/v1/telegram/access-codes/status"), enabled: authorized, refetchInterval: () => document.hidden ? false : 3000 });
  const accessCodeReconcile = useQuery({ queryKey: ["telegram-access-code-reconcile"], queryFn: () => api<any>("/api/v1/telegram/access-codes/reconcile/status"), enabled: authorized, refetchInterval: () => document.hidden ? false : 3000 });
  const [raw, setRaw] = useState("");
  const [previews, setPreviews] = useState<any[]>([]);
  const [qrNonce, setQrNonce] = useState(0);
  const [qrImageError, setQrImageError] = useState("");
  const statusLabels: Record<string, string> = { logged_out: "未登录", connecting: "正在连接", pending: "等待扫码", waiting_scan: "等待扫码", waiting_confirm: "等待确认", needs_2fa: "需要两步验证", password_required: "需要两步验证", completed: "已登录", authorized: "已登录", expired: "二维码已过期", failed: "登录失败" };
  const channelHealthLabels: Record<string, string> = { ok: "频道正常", retrying: "频道重试中", error: "频道同步异常" };
  const channelStateLabels: Record<string, string> = { available: "正常", retrying: "重试中", error: "异常" };
  const channelHealth = account.data?.channelHealth || "ok";
  const hasChannelHealth = Boolean(account.data && Object.prototype.hasOwnProperty.call(account.data, "channelHealth"));
  const accountStatusValue = !authorized ? (account.data?.status === "failed" ? "failed" : "warning") : channelHealth === "error" ? "failed" : channelHealth === "retrying" ? "warning" : "ok";
  const accountStatusLabel = !authorized ? (statusLabels[account.data?.status] || "未知状态") : hasChannelHealth ? channelHealthLabels[channelHealth] || "频道状态未知" : statusLabels[account.data?.status] || "已登录";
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
    }, "频道已解析");
  };
  const saveChannels = () => void action.run(async () => {
    const result = await post("/api/v1/telegram/channels", { raw, trustScore: 50 });
    setRaw(""); setPreviews([]);
    await client.invalidateQueries({ queryKey: ["telegram-channels"] });
    return result;
  }, "频道已保存");
  const indexRecent = () => {
    if (!confirm("导入已启用频道近 30 天的 115 分享，不转存。继续？")) return;
    void action.run(async () => {
      const result = await post("/api/v1/telegram/index/recent");
      await recentIndex.refetch();
      return result;
    }, "导入已开始");
  };
  const backfillAccessCodes = () => {
    if (!confirm("只回读现有缺失访问码的 Telegram 来源，不新增资源、不转存。继续？")) return;
    void action.run(async () => {
      const result = await post("/api/v1/telegram/access-codes/backfill");
      await accessCodeBackfill.refetch();
      return result;
    }, "访问码回补已开始");
  };
  const reconcileAccessCodes = () => {
    if (!confirm("复核全部 Telegram 115 来源的访问码，修正串码，不新增资源、不转存。继续？")) return;
    void action.run(async () => {
      const result = await post("/api/v1/telegram/access-codes/reconcile");
      await accessCodeReconcile.refetch();
      return result;
    }, "访问码复核已开始");
  };
  return (
    <div className="two-column">
      <section className="panel">
        <div className="panel-head"><h2>Telegram 资源账号</h2><Status value={accountStatusValue} label={accountStatusLabel} /></div>
        {account.isLoading ? <Loading /> : account.error ? <ErrorState error={account.error} /> : authorized ? <div className="detail-stack">{channelHealth !== "ok" && <p className="form-hint">{channelHealth === "retrying" ? `${account.data?.channelRetryingCount || 0} 个频道等待自动重试${account.data?.nextRetryAt ? ` · ${new Date(account.data.nextRetryAt).toLocaleString("zh-CN")}` : ""}` : `${account.data?.channelErrorCount || 0} 个频道不可访问`}</p>}<button className="danger" disabled={action.busy} onClick={() => void action.run(async () => { const result = await post("/api/v1/telegram/auth/logout"); await Promise.all([account.refetch(), client.invalidateQueries({ queryKey: ["telegram-channels"] })]); return result; }, "已注销")}><LogOut size={16} />注销</button></div> : <div className="qr-login">{!account.data?.configured && <TelegramCredentials onDone={() => { void account.refetch(); }} />}<button className="primary" disabled={!account.data?.configured || action.busy} onClick={startQr}><QrCode size={16} />{action.busy ? "连接中…" : "生成二维码"}</button>{qrImageError && <ActionNotice feedback={{ tone: "error", message: qrImageError }} />}{["pending", "waiting_scan", "waiting_confirm"].includes(account.data?.status) && <img key={qrNonce} src={`/api/v1/telegram/auth/qr/image?t=${qrNonce}`} alt="Telegram 登录二维码" onError={() => setQrImageError("二维码加载失败，请重新生成") } />}{["password_required", "needs_2fa"].includes(account.data?.status) && <TwoFactor onDone={() => { void account.refetch(); }} />}</div>}
        <ActionNotice feedback={action.feedback} />
      </section>
      <section className="panel">
        <div className="panel-head"><h2>频道白名单</h2><span>{channels.data?.filter((channel) => channel.enabled).length || 0} 已启用</span></div>
        {!authorized ? <Empty>请先登录</Empty> : <>
          <div className="detail-stack">
            <div className="button-row">
              <button className="primary" disabled={action.busy || !channels.data?.some((channel) => channel.enabled)} onClick={indexRecent}>导入近 30 天全部 115 资源</button>
              <button disabled={action.busy || !(accessCodeBackfill.data?.recoverableMessages > 0)} onClick={backfillAccessCodes}>回补缺失访问码</button>
              <button disabled={action.busy || !(accessCodeReconcile.data?.messageCount > 0)} onClick={reconcileAccessCodes}>复核多网盘访问码</button>
              {recentIndex.data?.jobId && <span className="muted">{indexStateLabel(recentIndex.data.state)} · {recentIndex.data.processedCount || 0} 条 · {recentIndex.data.resourceCount || 0} 链接 · +{recentIndex.data.uniqueResourceCount || 0}</span>}
              <span className="muted">缺失 {accessCodeBackfill.data?.missingOrigins ?? "—"} · 已恢复 {accessCodeBackfill.data?.recovered ?? 0}</span>
              <span className="muted">复核 {accessCodeReconcile.data?.processed ?? 0}/{accessCodeReconcile.data?.messageCount ?? 0} · 修正 {accessCodeReconcile.data?.corrected ?? 0} · 待确认 {accessCodeReconcile.data?.review ?? 0}</span>
            </div>
            {recentIndex.data?.jobId && <>
              <div className="stat-grid compact">
                <div><span>正文命中</span><strong>{recentIndex.data.bodyLinkCount || 0}</strong></div>
                <div><span>实体命中</span><strong>{recentIndex.data.entityLinkCount || 0}</strong></div>
                <div><span>按钮命中</span><strong>{recentIndex.data.buttonLinkCount || 0}</strong></div>
                <div><span>未解析 115 引用</span><strong>{recentIndex.data.unresolved115Count || 0}</strong></div>
              </div>
              {!!recentIndex.data.channels?.length && <details className="index-diagnostics"><summary>各频道进度</summary><div className="list">{recentIndex.data.channels.map((channel: any) => <article className="list-row" key={channel.id}><div><strong>{channel.title || channel.id}</strong><p>{indexStateLabel(channel.state)} · {channel.processedCount || 0} 条 · {channel.resourceCount || 0} 链接 · {channel.unresolved115Count || 0} 引用</p></div><span className="muted">正文 {channel.bodyLinkCount || 0} · 实体 {channel.entityLinkCount || 0} · 按钮 {channel.buttonLinkCount || 0}</span></article>)}</div></details>}
            </>}
          </div>
          <form className="stack-form" onSubmit={preview}><textarea value={raw} onChange={(event) => setRaw(event.target.value)} placeholder="@channel、t.me 链接、-100 Channel ID 或私有邀请链接" /><button disabled={action.busy || !raw.trim()}>解析频道</button></form>
          {!!previews.length && <div className="list channel-preview">{previews.map((item, index) => <article className="list-row" key={`${item.channelId || item.raw || "channel"}-${index}`}><div><strong>{item.title || item.display || item.raw}</strong><p>{previewStatusLabel(item.status, item.canSave)}{item.reason ? ` · ${item.reason}` : ""}</p></div><Status value={item.canSave ? "ok" : "warning"} label={item.canSave ? "可保存" : "需处理"} /></article>)}<button className="primary" disabled={action.busy || !previews.some((item) => item.canSave)} onClick={saveChannels}>确认保存可用频道</button></div>}
          <ActionNotice feedback={action.feedback} />
          <div className="list">{(channels.data || []).map((channel) => <article className="list-row" key={channel.id}><div><strong>{channel.title || channel.username || channel.channelId}</strong><p>{channel.category || "未分类"} · 可信度 {channel.trustScore} · {channel.enabled ? "已启用" : "已停用"} · {channelStateLabels[channel.accessState] || "状态未知"}{channelRetryLabel(channel) ? ` · ${channelRetryLabel(channel)}` : ""}</p></div><button disabled={action.busy} onClick={() => void action.run(async () => { const result = await patch(`/api/v1/telegram/channels/${channel.id}`, { enabled: !channel.enabled }); await client.invalidateQueries({ queryKey: ["telegram-channels"] }); return result; }, channel.enabled ? "已停用" : "已启用")}>{channel.enabled ? "停用" : "启用"}</button><button disabled={action.busy || !channel.enabled} onClick={() => void action.run(() => post("/api/v1/telegram/sync", { channelId: channel.id, mode: "incremental" }), "同步已开始")}>同步</button><button className="danger" disabled={action.busy} onClick={() => { if (confirm(`移除「${channel.title || channel.username || channel.channelId}」不删除已索引资源。继续？`)) void action.run(async () => { const result = await api(`/api/v1/telegram/channels/${channel.id}`, { method: "DELETE" }); await client.invalidateQueries({ queryKey: ["telegram-channels"] }); return result; }, "已移除"); }}>移除</button></article>)}</div>
        </>}
      </section>
    </div>
  );
}

function DriveForm({ onDone }: { onDone: () => void }) {
  const action = useActionFeedback();
  const [name, setName] = useState("家庭 115");
  const [loginApp, setLoginApp] = useState("web");
  const [qr, setQr] = useState<any>(null);
  const [status, setStatus] = useState("");
  const [qrImageError, setQrImageError] = useState("");
  useEffect(() => {
    if (!qr) return;
    let stopped = false;
    let exchanged = false;
    const poll = async () => {
      const query = `uid=${encodeURIComponent(qr.uid)}&time=${encodeURIComponent(qr.time)}&sign=${encodeURIComponent(qr.sign)}&app=${encodeURIComponent(qr.app || loginApp)}`;
      try {
        const state = await api<any>(`/api/v1/drives/115/qrcode/status?${query}`);
        if (stopped) return;
        setStatus(state.message || qrStatusLabel(state.status));
        if (state.status === "confirmed" && !exchanged) {
          exchanged = true;
          const result = await post<any>("/api/v1/drives/115/qrcode/cookie", {
            name: name.trim() || "115 网盘",
            driveId: null,
            app: qr.app || loginApp,
            uid: qr.uid,
            time: qr.time,
            sign: qr.sign,
          });
          if (!stopped) {
            setStatus(result.message || "账号已添加");
            setQr(null);
            onDone();
          }
        }
      } catch (reason) {
        if (!stopped) setStatus(reason instanceof Error ? reason.message : "扫码状态查询失败");
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), 3000);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [qr, loginApp, name, onDone]);
  const start = () => void action.run(async () => {
    const token = await api<any>(`/api/v1/drives/115/qrcode/token?app=${encodeURIComponent(loginApp)}`);
    setQrImageError(""); setQr(token); setStatus("请使用 115 App 扫码并确认");
    return token;
  });
  const qrUrl = qr?.uid ? `/api/v1/drives/115/qrcode/image?uid=${encodeURIComponent(qr.uid)}&app=${encodeURIComponent(qr.app || loginApp)}` : "";
  return <section className="panel"><h2>添加 115 网盘</h2><div className="stack-form"><label>云盘名称<input disabled={Boolean(qr)} value={name} onChange={(event) => setName(event.target.value)} /></label><label>登录端<select value={loginApp} disabled={Boolean(qr)} onChange={(event) => setLoginApp(event.target.value)}>{qrApps.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label><p className="form-hint">扫码期间请保持页面打开。相同登录端重复登录可能使旧会话失效。</p><button type="button" disabled={action.busy || Boolean(qr)} onClick={start}><QrCode size={16} />扫码登录</button>{qrUrl && <div className="qr-login"><img src={qrUrl} alt="115 登录二维码" onError={() => setQrImageError("二维码加载失败，请重新生成") } onLoad={() => setQrImageError("")} /><span className="muted">{status}</span>{qrImageError && <span className="error-text">{qrImageError}</span>}</div>}{!qr && status && <span className="muted">{status}</span>}</div><ActionNotice feedback={action.feedback} /></section>;
}

function DriveCredentialForm({ drive, onDone }: { drive: any; onDone: () => void }) {
  const action = useActionFeedback();
  const [loginApp, setLoginApp] = useState(drive.loginApp || "web");
  const [qr, setQr] = useState<any>(null);
  const [status, setStatus] = useState("");
  const [qrImageError, setQrImageError] = useState("");
  useEffect(() => {
    if (!qr) return;
    let stopped = false;
    let exchanged = false;
    const poll = async () => {
      const query = `uid=${encodeURIComponent(qr.uid)}&time=${encodeURIComponent(qr.time)}&sign=${encodeURIComponent(qr.sign)}&app=${encodeURIComponent(qr.app || loginApp)}`;
      try {
        const state = await api<any>(`/api/v1/drives/115/qrcode/status?${query}`);
        if (stopped) return;
        setStatus(state.message || qrStatusLabel(state.status));
        if (state.status === "confirmed" && !exchanged) {
          exchanged = true;
          const result = await post<any>("/api/v1/drives/115/qrcode/cookie", {
            driveId: drive.id,
            name: drive.name,
            app: qr.app || loginApp,
            uid: qr.uid,
            time: qr.time,
            sign: qr.sign,
          });
          if (!stopped) { setStatus(result.message || "Cookie 已更新，请重新检查能力"); setQr(null); onDone(); }
        }
      } catch (reason) {
        if (!stopped) setStatus(reason instanceof Error ? reason.message : "扫码状态查询失败");
      }
    };
    void poll();
    const timer = window.setInterval(() => void poll(), 3000);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [drive.id, drive.name, loginApp, onDone, qr]);
  const start = () => void action.run(async () => {
    const token = await api<any>(`/api/v1/drives/115/qrcode/token?app=${encodeURIComponent(loginApp)}`);
    setQrImageError(""); setQr(token); setStatus("请使用 115 App 扫码并确认");
    return token;
  });
  const qrUrl = qr?.uid ? `/api/v1/drives/115/qrcode/image?uid=${encodeURIComponent(qr.uid)}&app=${encodeURIComponent(qr.app || loginApp)}` : "";
  return <div className="inline-form"><select aria-label={`${drive.name} 登录端`} value={loginApp} disabled={Boolean(qr)} onChange={(event) => setLoginApp(event.target.value)}>{qrApps.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select><button type="button" disabled={action.busy || Boolean(qr)} onClick={start}>重新扫码</button>{qrUrl && <div className="qr-login"><img src={qrUrl} alt={`${drive.name} 登录二维码`} onError={() => setQrImageError("二维码加载失败，请重新生成") } onLoad={() => setQrImageError("")} /><span className="muted">{status}</span>{qrImageError && <span className="error-text">{qrImageError}</span>}</div>}{!qr && status && <span className="muted">{status}</span>}{action.feedback && <span className="muted">{action.feedback.message}</span>}</div>;
}

function ServerForm({ onDone }: { onDone: () => void }) {
  const action = useActionFeedback();
  const [name, setName] = useState("家庭 Emby");
  const [url, setUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  return <section className="panel"><h2>添加 Emby</h2><form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await post("/api/v1/servers", { name, kind: "emby", url, apiKey, isDefault: true, redirectPort: 11580 }); setApiKey(""); onDone(); return result; }, "已添加"); }}><label>名称<input value={name} onChange={(event) => setName(event.target.value)} /></label><label>服务器地址<input type="url" value={url} onChange={(event) => setUrl(event.target.value)} placeholder="http://192.168.0.4:8096" /></label><label>API Key<input type="password" value={apiKey} onChange={(event) => setApiKey(event.target.value)} /></label><button className="primary" disabled={action.busy || !url || !apiKey}>验证并添加</button></form><ActionNotice feedback={action.feedback} /></section>;
}

function TelegramCredentials({ onDone }: { onDone: () => void | Promise<void> }) {
  const action = useActionFeedback();
  const [apiId, setApiId] = useState("");
  const [apiHash, setApiHash] = useState("");
  return <form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await patch("/api/v1/settings", { telegramAPIId: apiId, telegramAPIHash: apiHash }); setApiId(""); setApiHash(""); await onDone(); return result; }, "已保存"); }}><label>Telegram API ID<input inputMode="numeric" value={apiId} onChange={(event) => setApiId(event.target.value)} /></label><label>Telegram API Hash<input type="password" value={apiHash} onChange={(event) => setApiHash(event.target.value)} /></label><button disabled={action.busy || !apiId || !apiHash}>保存凭证</button><ActionNotice feedback={action.feedback} /></form>;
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
  return <section className="panel narrow"><div className="panel-head"><h2>Telegram Bot</h2><Status value={settings.data?.tgBotTokenConfigured ? "ok" : "warning"} label={settings.data?.tgBotTokenConfigured ? "已配置" : "未配置"} /></div><form className="stack-form" onSubmit={(event) => { event.preventDefault(); void action.run(async () => { const result = await patch("/api/v1/settings", { tgBotToken: token, tgChatId: chat }); setToken(""); await settings.refetch(); return result; }, "已保存"); }}><label>Bot Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.tgBotTokenConfigured ? "留空保留" : "输入 Token"} /></label><label>Chat ID<input value={chat} onChange={(event) => setChat(event.target.value)} /></label><div className="button-row"><button className="primary" disabled={action.busy}>保存</button>{settings.data?.tgBotTokenConfigured && <button type="button" className="danger" disabled={action.busy} onClick={() => { if (confirm("清除 Telegram Bot Token？")) void action.run(async () => { const result = await patch("/api/v1/settings", { clearTgBotToken: true }); await settings.refetch(); return result; }, "已清除"); }}>清除 Token</button>}</div></form><ActionNotice feedback={action.feedback} /></section>;
}
