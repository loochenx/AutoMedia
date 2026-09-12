import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, LogOut, Plus, QrCode, RefreshCw } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, patch, post } from "../api";
import { ActionNotice, Dialog, Empty, ErrorState, Loading, MoreMenu, Status, SwitchField, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";
import type {
  Drive, EmbyServer, LibraryMapping, Settings, ServerLibraryOption,
} from "../types";
import { operationName } from "../uiLabels";

// 索引、补录、复核都只在「计划与维护」里触发，这个页签纯看进度。三个作业闲着的
// 时候仍然每 3 秒问一次，代价不止一个 HTTP 往返——两个访问码端点为了算出页面上
// 那两个计数，每次都要重扫一遍 resource_origin，而且是逐行的子查询。跑起来了再
// 回到 3 秒，停下来就退到 30 秒。
const JOB_STATUS_IDLE_STATES = new Set([
  "idle", "succeeded", "failed", "cancelled", "completed",
]);

// 认不出来的状态一律按「在跑」算。慢档下作业开始最多要等 30 秒才显出来，宁可多
// 问几次，也不要让进度停在旧数字上——这个页面是只读的，读者没有别的办法催它。
export function jobStatusInterval(state?: string): number | false {
  if (document.hidden) return false;
  return state && JOB_STATUS_IDLE_STATES.has(state) ? 30_000 : 3000;
}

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

// 92748 直接印出来要一位一位数。索引这几个数会长到六位，分位是能不能一眼读懂
// 的分界线。
function countLabel(value: unknown) {
  return typeof value === "number" ? value.toLocaleString("zh-CN") : Number(value || 0).toLocaleString("zh-CN");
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

/** 一个 Telegram 频道白名单条目，见 telegram_source.py 的 channels()。 */
type TelegramChannel = {
  id: string;
  channelId: string;
  title: string;
  username?: string | null;
  kind: string;
  category?: string | null;
  trustScore: number;
  enabled: boolean;
  accessState: string;
  lastSyncedAt?: string | null;
  lastErrorCode?: string | null;
  createdAt: string;
  updatedAt: string;
  consecutiveFailures: number;
  nextRetryAt?: string | null;
  lastAttemptAt?: string | null;
  lastSuccessAt?: string | null;
  lastFailureCode?: string | null;
  display: string;
};

/** Telegram 资源账号的登录与频道健康度，见 telegram_source.py 的 account_state()。 */
type TelegramAccountState = {
  configured: boolean;
  status: string;
  displayName?: string | null;
  username?: string | null;
  qrExpiresAt?: string | null;
  floodWaitUntil?: string | null;
  lastErrorCode?: string | null;
  updatedAt?: string | null;
  channelHealth: string;
  channelCount: number;
  channelErrorCount: number;
  channelRetryingCount: number;
  lastChannelErrorCode?: string | null;
  lastSuccessAt?: string | null;
  lastAttemptAt?: string | null;
  nextRetryAt?: string | null;
  consecutiveFailures: number;
  lastFailureCode?: string | null;
};

/**
 * 频道解析预览的一行，见 telegram_source.py 的 preview_channels() / _channel_preview()。
 * 走不同分支时字段不全一样，能拿到的只有 status/canSave，其余按需出现。
 */
type TelegramChannelPreview = {
  status: string;
  canSave: boolean;
  title?: string;
  display?: string;
  channelId?: string;
  username?: string | null;
  kind?: string;
  // 后端从不返回这两个字段，是历史遗留的兜底读取，保留但标为可选。
  reason?: string;
  raw?: string;
};

/** 最近一轮索引里一个频道读到哪了，见 telegram_source.py 的 recent_index_status()。 */
type TelegramRecentIndexChannelStatus = {
  id: string;
  title: string;
  state: string;
  processedCount: number;
  resourceCount: number;
  uniqueResourceCount: number;
  duplicateCount: number;
  bodyLinkCount: number;
  entityLinkCount: number;
  buttonLinkCount: number;
  unresolved115Count: number;
  oldestMessageAt?: string | null;
  nextRunAt?: string | null;
  lastErrorCode?: string | null;
};

/** 最近一轮索引的整体进度，闲置时只有前几个字段。 */
type TelegramRecentIndexStatus = {
  jobId: string | null;
  state: string;
  channelCount: number;
  completedChannels: number;
  processedCount: number;
  resourceCount: number;
  uniqueResourceCount: number;
  duplicateCount: number;
  bodyLinkCount?: number;
  entityLinkCount?: number;
  buttonLinkCount?: number;
  unresolved115Count?: number;
  sinceAt?: string | null;
  nextRunAt?: string | null;
  channels: TelegramRecentIndexChannelStatus[];
};

/** 访问码补录作业的进度，见 telegram_source.py 的 access_code_backfill_status()。 */
type TelegramAccessCodeBackfillStatus = {
  jobId: string | null;
  state: string;
  missingOrigins: number;
  recoverableMessages: number;
  processed: number;
  recovered: number;
  noCode?: number;
  unavailable: number;
  failed: number;
};

/** 访问码复核作业的进度，见 telegram_source.py 的 access_code_reconcile_status()。 */
type TelegramAccessCodeReconcileStatus = {
  jobId: string | null;
  state: string;
  originCount: number;
  messageCount: number;
  processed: number;
  corrected: number;
  cleared: number;
  review: number;
  unavailable: number;
  failed: number;
};

/** 115 扫码登录发的令牌，见 app/services/pan115_qr.py 的 get_token()。 */
type Pan115QrToken = {
  uid: string;
  time: number;
  sign: string;
  app: string;
  qrcodeUrl: string;
};

/** 轮询扫码状态的返回，见 Pan115QRLogin.poll_status_only()。 */
type Pan115QrStatus = {
  status: string;
  message: string;
};

/** 扫码确认后换取 Cookie 的返回，见 /drives/115/qrcode/cookie 路由。 */
type Pan115QrCookieResult = {
  status: string;
  drive: {
    id: string;
    name: string;
    kind: string;
    cookieConfigured: boolean;
    loginApp: string;
    credentialSource: string;
  };
  message: string;
};

/** 「测试账号」的返回，见 /drives/{id}/test 路由。 */
type Pan115TestResult = {
  ok: boolean;
  credentialValid: boolean | null;
  capabilities: Record<string, string>;
  checkedAt?: string | null;
  lastErrorCode?: string | null;
  loginApp: string;
};

/**
 * 转存/离线测试的返回，见 /drives/{id}/transfer-test 路由。个别失败分支
 * （提交被拒、状态不确定）不带 transferType/transferLabel/targetCid。
 */
type Pan115TransferTestResult = {
  ok: boolean;
  transferType?: string;
  transferLabel?: string;
  transferState: string;
  providerState: string;
  providerCode?: string | null;
  providerReceiveId?: string | null;
  providerProgress?: number | null;
  providerMessage?: string | null;
  targetCid?: string;
  canResubmit: boolean;
};

/** 115 账号的风控状态一行，见 /drives/115/risk-status 路由。 */
type Pan115RiskStatus = {
  driveId: string;
  queueDepth: number;
  circuitState: string;
  credentialValid: boolean | null;
};

function channelRetryLabel(channel: TelegramChannel) {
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

export function Drives() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [adding, setAdding] = useState(false);
  const [transferFor, setTransferFor] = useState<Drive | null>(null);
  const drives = useQuery({ queryKey: ["drives"], queryFn: () => api<Drive[]>("/api/v1/drives") });
  const risk = useQuery({
    queryKey: ["115-risk"],
    queryFn: () => api<Pan115RiskStatus[]>("/api/v1/drives/115/risk-status"),
    refetchInterval: () => document.hidden ? false : 15_000,
  });
  const refresh = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["drives"] }),
      client.invalidateQueries({ queryKey: ["115-risk"] }),
    ]);
  };
  if (drives.isLoading) return <Loading />;
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>115 网盘</h2>
        {/* 添加是一次性动作，常驻一栏只会把网盘卡片挤到半幅宽度里，展开在页内又会把
            下面的网盘顶走；扫码要盯着看，所以放进弹窗独占注意力。 */}
        <button className="primary" onClick={() => setAdding(true)}><Plus size={16} />添加网盘</button>
      </div>
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {drives.error ? <ErrorState error={drives.error} /> : !drives.data?.length ? <Empty hint="用 115 扫码登录添加一个云盘，转存与 STRM 都依赖它。">暂无网盘</Empty> : (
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
              <article className="list-row drive-row" key={drive.id}>
                <div className="drive-identity">
                  <strong>{drive.name}</strong>
                  <p>登录端 {drive.loginApp || "web"} · 凭证 {credentialInvalid ? "已失效" : credentialConfigured ? "已配置" : "未配置"} · 队列 {state?.queueDepth || 0}</p>
                  {drive.capabilities && (
                    <p className="muted">账号 {drive.capabilities.account || "未知"} · 文件 {drive.capabilities.files || "未知"} · 目录 {drive.capabilities.folders || "未知"} · 接收记录 {drive.capabilities.receiveHistory || "未知"}</p>
                  )}
                </div>
                <Status value={status.value} label={status.label} />
                <div className="drive-actions">
                  <DriveCredentialForm drive={drive} onDone={() => void refresh()} />
                  <button disabled={action.busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/drives/${drive.id}/capabilities/check`); await refresh(); return result; }, "能力检查完成")}>检查能力</button>
                  <button disabled={action.busy} onClick={() => void action.run(async () => {
                    const result = await post<Pan115TestResult>(`/api/v1/drives/${drive.id}/test`);
                    await refresh();
                    return result;
                  }, (result) => result?.credentialValid === false ? "115 Cookie 已失效" : result?.ok === false ? "115 接口不可用" : "连接正常")}>测试账号</button>
                  {/* 这两条都不是日常操作：一条会向 115 提交真实任务，一条不可逆。 */}
                  <MoreMenu label={`更多操作：${drive.name}`} items={[
                    {
                      key: "transfer",
                      label: "转存/离线测试",
                      disabled: action.busy || !credentialConfigured,
                      // 两次 window.prompt 串起来既看不到已填的值，也没法校验；
                      // 换成一个能一起看到链接和目标目录的表单。
                      onSelect: () => setTransferFor(drive),
                    },
                    {
                      key: "delete",
                      label: "删除",
                      danger: true,
                      disabled: action.busy,
                      onSelect: () => confirmation.ask({
                        title: "删除网盘账号",
                        message: `删除「${drive.name}」不影响已生成 STRM。`,
                        confirmLabel: "确认删除",
                        onConfirm: () => void action.run(async () => {
                          const result = await api(`/api/v1/drives/${drive.id}`, { method: "DELETE" });
                          await refresh();
                          return result;
                        }, "网盘账号已删除"),
                      }),
                    },
                  ]} />
                </div>
              </article>
            );
          })}
        </div>
      )}
      {adding && (
        <Dialog title="添加 115 网盘" initialFocus="input" onClose={() => setAdding(false)}>
          <DriveForm onDone={() => { setAdding(false); void refresh(); }} />
        </Dialog>
      )}
      {transferFor && (
        <Dialog title={`${transferFor.name} · 转存/离线测试`} initialFocus="input" onClose={() => setTransferFor(null)}>
          <TransferTestForm drive={transferFor} />
        </Dialog>
      )}
    </section>
  );
}

export function Emby() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<EmbyServer | null>(null);
  const servers = useQuery({ queryKey: ["servers"], queryFn: () => api<EmbyServer[]>("/api/v1/servers") });
  const configured = Boolean(servers.data?.length);
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Emby</h2>
        <div className="button-row">
          {/* 同步是运行动作，不是配置。全站只有「计划与维护」能触发它。 */}
          <Link className="button-link" to="/maintenance"><RefreshCw size={16} />同步媒体库</Link>
          <button className="primary" onClick={() => setAdding(true)}><Plus size={16} />添加 Emby</button>
        </div>
      </div>
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {servers.isLoading ? <Loading /> : servers.error ? <ErrorState error={servers.error} /> : !configured ? <Empty hint={<>在 <Link to="/config?tab=network">网络与代理</Link> 里填好 Emby 地址，媒体库页才有数据。</>}>尚未配置 Emby</Empty> : (
        <>
          <div className="list">
            {servers.data!.map((server) => (
              <article className="list-row" key={server.id}>
                <div><strong>{server.name}</strong><p>{server.url}</p></div>
                <Status value={server.apiKeyConfigured ? "ok" : "warning"} label={server.apiKeyConfigured ? "凭证已配置" : "缺少 API Key"} />
                {/* 删除和 115 那边一样收进溢出菜单，别和日常按钮并排。 */}
                <MoreMenu label={`更多操作：${server.name}`} items={[{
                  key: "edit",
                  label: "编辑",
                  disabled: action.busy,
                  onSelect: () => setEditing(server),
                }, {
                  key: "delete",
                  label: "删除",
                  danger: true,
                  disabled: action.busy,
                  onSelect: () => confirmation.ask({
                    title: "删除 Emby 服务器",
                    message: `删除「${server.name}」会一并清除它的分类映射。`,
                    confirmLabel: "确认删除",
                    onConfirm: () => void action.run(async () => {
                      const result = await api(`/api/v1/servers/${server.id}`, { method: "DELETE" });
                      await client.invalidateQueries({ queryKey: ["servers"] });
                      return result;
                    }, "Emby 服务器已删除"),
                  }),
                }]} />
              </article>
            ))}
          </div>
          <MappingManager servers={servers.data!} />
        </>
      )}
      {adding && (
        <Dialog title="添加 Emby" initialFocus="input" onClose={() => setAdding(false)}>
          <ServerForm onDone={() => { setAdding(false); void client.invalidateQueries({ queryKey: ["servers"] }); }} />
        </Dialog>
      )}
      {editing && (
        <Dialog title={`编辑 ${editing.name}`} initialFocus="input" onClose={() => setEditing(null)}>
          <ServerForm server={editing} onDone={() => { setEditing(null); void client.invalidateQueries({ queryKey: ["servers"] }); }} />
        </Dialog>
      )}
    </section>
  );
}

const categories = ["电影", "剧集", "动漫", "综艺"];

function MappingManager({ servers }: { servers: EmbyServer[] }) {
  const action = useActionFeedback();
  const client = useQueryClient();
  const [serverId, setServerId] = useState("");
  const [loadLibraries, setLoadLibraries] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!serverId && servers[0]?.id) setServerId(servers[0].id);
  }, [serverId, servers]);
  const mappings = useQuery({ queryKey: ["library-mappings"], queryFn: () => api<LibraryMapping[]>("/api/v1/library-mappings") });
  const libraries = useQuery({
    queryKey: ["server-libraries", serverId],
    queryFn: () => api<ServerLibraryOption[]>(`/api/v1/servers/${serverId}/libraries`),
    enabled: Boolean(serverId && loadLibraries),
    retry: false,
  });
  const currentMappings = (mappings.data || []).filter((mapping) => mapping.serverId === serverId);
  const save = (category: string, libraryId: string) => {
    if (!serverId) return;
    // libraryId 是历史遗留的兜底读取：ServerLibraryOption 只有 id，后端从不返回 libraryId。
    const library = (libraries.data || []).find((item) => item.id === libraryId || (item as { libraryId?: string }).libraryId === libraryId);
    setDrafts((current) => ({ ...current, [category]: libraryId }));
    void action.run(async () => {
      const result = libraryId
        ? await api(`/api/v1/library-mappings/${encodeURIComponent(category)}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          // title / libraryName 同样是历史遗留的兜底读取，ServerLibraryOption 只有 name。
          body: JSON.stringify({ serverId, libraryId, libraryName: library?.name || (library as { title?: string; libraryName?: string } | undefined)?.title || (library as { title?: string; libraryName?: string } | undefined)?.libraryName || libraryId }),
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
      {/* 读取媒体库要打一次 Emby，所以是手动触发的；但在那之前也得看得见现在映射到哪，
          否则这一栏在打开页面时完全是空的。 */}
      <div className="form-grid">{categories.map((category) => {
        const current = currentMappings.find((mapping) => mapping.category === category);
        const value = drafts[category] ?? current?.libraryId ?? "";
        if (!libraries.data) {
          return <div className="readonly-field" key={category}><span>{category}</span><strong className={current ? "" : "text-warning"}>{current?.libraryName || current?.libraryId || "未映射"}</strong></div>;
        }
        return <label key={category}>{category}<select value={value} onChange={(event) => save(category, event.target.value)}><option value="">未映射</option>{libraries.data.map((library) => <option key={library.id} value={library.id}>{library.name}</option>)}</select></label>;
      })}</div>
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

export function Pansou() {
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<Settings>("/api/v1/settings") });
  const action = useActionFeedback();
  const confirmation = useConfirm();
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
        <div className="button-row">
          <button className="primary" disabled={action.busy}>保存设置</button>
          {settings.data?.pansouTokenConfigured && (
            <button type="button" className="danger" disabled={action.busy} onClick={() => confirmation.ask({
              title: "清除 PanSou Token",
              message: "清除后检索会以匿名身份访问 PanSou，需要鉴权的实例将不再可用。",
              confirmLabel: "清除 Token",
              onConfirm: () => void action.run(async () => {
                const result = await patch("/api/v1/settings", { clearPansouToken: true });
                await settings.refetch();
                return result;
              }, "PanSou Token 已清除"),
            })}>清除 Token</button>
          )}
        </div>
      </form>
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}

// 登录态和频道健康度过去挤在同一个徽标里：账号明明登着，徽标却写「频道同步
// 异常」——问的是「我登上了吗」，答的是别的事。拆成两页之后各说各的。
const TELEGRAM_STATUS_LABELS: Record<string, string> = { logged_out: "未登录", connecting: "正在连接", pending: "等待扫码", waiting_scan: "等待扫码", waiting_confirm: "等待确认", needs_2fa: "需要两步验证", password_required: "需要两步验证", completed: "已登录", authorized: "已登录", expired: "二维码已过期", failed: "登录失败" };

function useTelegramAccount() {
  const account = useQuery({ queryKey: ["telegram-account"], queryFn: () => api<TelegramAccountState>("/api/v1/telegram/account"), refetchInterval: () => document.hidden ? false : 3000 });
  return { account, authorized: ["authorized", "completed"].includes(account.data?.status || "") };
}

export function TelegramAccount() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const { account, authorized } = useTelegramAccount();
  const [qrNonce, setQrNonce] = useState(0);
  const [qrImageError, setQrImageError] = useState("");
  const startQr = () => void action.run(async () => {
    const result = await post("/api/v1/telegram/auth/qr");
    setQrImageError(""); setQrNonce(Date.now());
    await account.refetch();
    return result;
  });
  const statusLabels = TELEGRAM_STATUS_LABELS;
  return (
    <div className="panel-stack">
      <section className="panel">
        <div className="panel-head">
          <h2>Telegram 资源账号</h2>
          <Status
            value={authorized ? "ok" : account.data?.status === "failed" ? "failed" : "warning"}
            label={statusLabels[account.data?.status || ""] || (authorized ? "已登录" : "未知状态")}
          />
        </div>
        {account.isLoading ? <Loading /> : account.error ? <ErrorState error={account.error} /> : authorized ? (
          <div className="detail-stack">
            <p className="form-hint">这个账号只用来读频道里的分享链接，不会发消息。频道列表在「资源频道」里维护。</p>
            <div className="button-row">
              <button className="danger" disabled={action.busy} onClick={() => void action.run(async () => {
                const result = await post("/api/v1/telegram/auth/logout");
                await Promise.all([account.refetch(), client.invalidateQueries({ queryKey: ["telegram-channels"] })]);
                return result;
              }, "已注销")}><LogOut size={16} />注销</button>
            </div>
          </div>
        ) : (
          <div className="qr-login">
            {!account.data?.configured && <TelegramCredentials onDone={() => { void account.refetch(); }} />}
            <button className="primary" disabled={!account.data?.configured || action.busy} onClick={startQr}>
              <QrCode size={16} />{action.busy ? "连接中…" : "生成二维码"}
            </button>
            {qrImageError && <ActionNotice feedback={{ tone: "error", message: qrImageError }} />}
            {["pending", "waiting_scan", "waiting_confirm"].includes(account.data?.status || "") && (
              <img key={qrNonce} src={`/api/v1/telegram/auth/qr/image?t=${qrNonce}`} alt="Telegram 登录二维码" onError={() => setQrImageError("二维码加载失败，请重新生成")} />
            )}
            {["password_required", "needs_2fa"].includes(account.data?.status || "") && <TwoFactor onDone={() => { void account.refetch(); }} />}
          </div>
        )}
        <ActionNotice feedback={action.feedback} />
      </section>
    </div>
  );
}

export function TelegramChannels() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const { account, authorized } = useTelegramAccount();
  const channels = useQuery({ queryKey: ["telegram-channels"], queryFn: () => api<TelegramChannel[]>("/api/v1/telegram/channels"), enabled: authorized });
  const recentIndex = useQuery({ queryKey: ["telegram-recent-index"], queryFn: () => api<TelegramRecentIndexStatus>("/api/v1/telegram/index/status"), enabled: authorized, refetchInterval: (query) => jobStatusInterval(query.state.data?.state) });
  const accessCodeBackfill = useQuery({ queryKey: ["telegram-access-codes"], queryFn: () => api<TelegramAccessCodeBackfillStatus>("/api/v1/telegram/access-codes/status"), enabled: authorized, refetchInterval: (query) => jobStatusInterval(query.state.data?.state) });
  const accessCodeReconcile = useQuery({ queryKey: ["telegram-access-code-reconcile"], queryFn: () => api<TelegramAccessCodeReconcileStatus>("/api/v1/telegram/access-codes/reconcile/status"), enabled: authorized, refetchInterval: (query) => jobStatusInterval(query.state.data?.state) });
  const [addingChannel, setAddingChannel] = useState(false);
  const channelStateLabels: Record<string, string> = { available: "正常", retrying: "重试中", error: "异常" };
  const channelHealthLabels: Record<string, string> = { ok: "频道正常", retrying: "频道重试中", error: "频道同步异常" };
  // 以前这里是 || "ok"：取不到就当正常。于是没登录、零频道的时候页头挂着
  // 绿色的「频道正常」，正下方写着「请先登录」，旁边还是个灰掉的「添加频
  // 道」——三个信号互相矛盾。健康度是关于「已经在读的频道」的判断，没有频
  // 道可读时它没有内容可说，就别说。
  const channelHealth = account.data?.channelHealth || "unknown";
  const enabledCount = channels.data?.filter((channel) => channel.enabled).length || 0;
  // 索引快照过去自己列一遍频道，于是同一批频道在一屏里出现两次：一次带进度、
  // 一次带按钮，名字一样数字不一样，看的人得先分清哪个是哪个。改成把进度回填
  // 到白名单行上——一个频道一行，说它是什么，也说它读到哪了。
  // 对表的键是白名单行的 id，不是 Telegram 频道号：快照里的 id 来自
  // telegram_recent_index_channel.channel_id，那一列 FK 指向 telegram_channel(id)，
  // 存的是这一行自己的 UUID。telegram_channel 另有一列 channel_id 才是频道号，
  // 两者永不相等，拿 channel.channelId 去查会一条都对不上。
  const indexByChannel = new Map<string, TelegramRecentIndexChannelStatus>(
    (recentIndex.data?.channels || []).map((row) => [String(row.id), row]),
  );
  const diagnostics = recentIndex.data;
  return (
    <div className="panel-stack">
      {confirmation.element}
      <section className="panel">
        <div className="panel-head">
          <h2>频道白名单</h2>
          <div className="button-row">
            <span className="muted">{enabledCount} 已启用</span>
            {authorized && enabledCount > 0 && (
              <Status value={channelHealth === "error" ? "failed" : channelHealth === "retrying" ? "warning" : channelHealth === "ok" ? "ok" : "unknown"} label={channelHealthLabels[channelHealth] || "频道状态未知"} />
            )}
            <button className="primary" disabled={!authorized} onClick={() => setAddingChannel(true)}><Plus size={16} />添加频道</button>
          </div>
        </div>
        {/* 只有 error / retrying 两支有话可说；unknown 和 ok 落进来就会渲染出
            一句「0 个频道不可访问」——未登录那一页上，它正好压在「请先登录」
            头上。条件跟上面的徽标对齐：有频道在读，才谈得上读得好不好。 */}
        {authorized && enabledCount > 0 && (channelHealth === "error" || channelHealth === "retrying") && (
          <p className="form-hint">
            {channelHealth === "retrying"
              ? `${account.data?.channelRetryingCount || 0} 个频道等待自动重试${account.data?.nextRetryAt ? ` · ${new Date(account.data.nextRetryAt).toLocaleString("zh-CN")}` : ""}`
              : `${account.data?.channelErrorCount || 0} 个频道不可访问`}
          </p>
        )}
        {!authorized ? (
          <Empty hint={<>频道要用 Telegram 账号去读，先在 <Link to="/config?tab=telegram">Telegram 账号</Link> 里扫码登录。</>}>请先登录</Empty>
        ) : !channels.data?.length ? (
          <Empty hint="添加频道后，系统会索引里面的分享链接，作为检索资源的补充来源。">还没有频道</Empty>
        ) : (
          <div className="list">
            {channels.data.map((channel) => {
              const progress = indexByChannel.get(String(channel.id));
              const name = channel.title || channel.username || channel.channelId;
              return (
                <article className="list-row" key={channel.id}>
                  <div>
                    <strong>{name}</strong>
                    <p>
                      {channel.category || "未分类"} · {channel.enabled ? "已启用" : "已停用"} · {channelStateLabels[channel.accessState] || "状态未知"}
                      {channelRetryLabel(channel) ? ` · ${channelRetryLabel(channel)}` : ""}
                    </p>
                    {progress && (
                      <p className="channel-index">
                        {indexStateLabel(progress.state)} · 已读 {countLabel(progress.processedCount)} 条消息 · 找到 {countLabel(progress.resourceCount)} 个链接
                      </p>
                    )}
                  </div>
                  <div className="row-actions">
                    <button disabled={action.busy} onClick={() => void action.run(async () => {
                      const result = await patch(`/api/v1/telegram/channels/${channel.id}`, { enabled: !channel.enabled });
                      await client.invalidateQueries({ queryKey: ["telegram-channels"] });
                      return result;
                    }, channel.enabled ? "已停用" : "已启用")}>{channel.enabled ? "停用" : "启用"}</button>
                    <button disabled={action.busy || !channel.enabled} onClick={() => void action.run(() => post("/api/v1/telegram/sync", { channelId: channel.id, mode: "incremental" }), "同步已开始")}>同步</button>
                    <MoreMenu
                      label={`更多操作：${name}`}
                      items={[{
                      key: "remove",
                      label: "移除",
                      danger: true,
                      disabled: action.busy,
                      onSelect: () => confirmation.ask({
                        title: "移除频道",
                        message: `移除「${name}」不删除已索引资源。`,
                        confirmLabel: "移除",
                        onConfirm: () => void action.run(async () => {
                          const result = await api(`/api/v1/telegram/channels/${channel.id}`, { method: "DELETE" });
                          await client.invalidateQueries({ queryKey: ["telegram-channels"] });
                          return result;
                        }, "已移除"),
                      }),
                    }]} />
                  </div>
                </article>
              );
            })}
          </div>
        )}
        <ActionNotice feedback={action.feedback} />
        {addingChannel && (
          <Dialog title="添加频道" initialFocus="textarea" onClose={() => setAddingChannel(false)}>
            <ChannelForm onDone={() => { setAddingChannel(false); void client.invalidateQueries({ queryKey: ["telegram-channels"] }); }} />
          </Dialog>
        )}
      </section>
      {/* 触发搬去了「计划与维护」，进度留在这儿：状态贴着被观察的对象才有用，
          能触发的入口则只该有一个。名字也从那边取，免得同一件事在两个页面上
          叫两个名。单独成块是因为它讲的不是白名单——白名单是「读哪些频道」，
          这里是「读到哪了」，挤在一个标题下面谁也说不清自己。 */}
      {authorized && (
        <section className="panel">
          <div className="panel-head"><h2>索引进度</h2></div>
          <div className="detail-stack">
            <div className="action-tiles">
              <div>
                <strong>{operationName("telegram.index.recent")}</strong>
                <span className="muted">{recentIndex.data?.jobId ? `${indexStateLabel(recentIndex.data.state)} · ${countLabel(recentIndex.data.processedCount)} 条 · ${countLabel(recentIndex.data.resourceCount)} 链接 · 新增 ${countLabel(recentIndex.data.uniqueResourceCount)}` : "尚未导入"}</span>
              </div>
              <div>
                <strong>{operationName("telegram.accesscode.backfill")}</strong>
                <span className="muted">缺失 {accessCodeBackfill.data?.missingOrigins ?? "—"} · 已恢复 {countLabel(accessCodeBackfill.data?.recovered)}</span>
              </div>
              <div>
                <strong>{operationName("telegram.accesscode.reconcile")}</strong>
                <span className="muted">复核 {countLabel(accessCodeReconcile.data?.processed)}/{countLabel(accessCodeReconcile.data?.messageCount)} · 修正 {countLabel(accessCodeReconcile.data?.corrected)} · 待确认 {countLabel(accessCodeReconcile.data?.review)}</span>
              </div>
            </div>
            <p className="form-hint">这三件事在<Link to="/maintenance">计划与维护</Link>里触发。</p>
            {/* 这四个数是解析器的自检，不驱动任何操作，所以默认收起来。摊开摆成
                一排四格的问题是：正文、实体、按钮是去重之前的计数，同一条链接
                可能三处都算一次，加起来会大于链接总数——并排放着，人一定会去加。 */}
            {diagnostics?.jobId && (
              <details className="index-diagnostics">
                <summary>解析诊断</summary>
                <dl>
                  <div><dt>正文命中</dt><dd>{countLabel(diagnostics.bodyLinkCount)}</dd></div>
                  <div><dt>实体命中</dt><dd>{countLabel(diagnostics.entityLinkCount)}</dd></div>
                  <div><dt>按钮命中</dt><dd>{countLabel(diagnostics.buttonLinkCount)}</dd></div>
                  <div><dt>未解析 115 引用</dt><dd>{countLabel(diagnostics.unresolved115Count)}</dd></div>
                </dl>
                <p className="form-hint">前三项是链接在消息里的出处，去重之前分别计数，同一条链接可能被算进多项，加起来会大于链接总数。末项是提到了 115 但取不出分享链接的地址。</p>
              </details>
            )}
          </div>
        </section>
      )}
    </div>
  );
}

function ChannelForm({ onDone }: { onDone: () => void }) {
  const action = useActionFeedback();
  const [raw, setRaw] = useState("");
  const [previews, setPreviews] = useState<TelegramChannelPreview[]>([]);
  const preview = (event: FormEvent) => {
    event.preventDefault();
    void action.run(async () => {
      const result = await post<TelegramChannelPreview[]>("/api/v1/telegram/channels/preview", { raw, trustScore: 50 });
      setPreviews(result);
      return result;
    }, "频道已解析");
  };
  return (
    <>
      <form className="stack-form" onSubmit={preview}>
        <label>频道地址<textarea value={raw} onChange={(event) => { setRaw(event.target.value); setPreviews([]); }} placeholder="@channel、t.me 链接、-100 Channel ID 或私有邀请链接，一行一个" /></label>
        <button disabled={action.busy || !raw.trim()}>解析频道</button>
      </form>
      {!!previews.length && (
        <div className="list channel-preview">
          {previews.map((item, index) => (
            <article className="list-row" key={`${item.channelId || item.raw || "channel"}-${index}`}>
              <div>
                <strong>{item.title || item.display || item.raw}</strong>
                <p>{previewStatusLabel(item.status, item.canSave)}{item.reason ? ` · ${item.reason}` : ""}</p>
              </div>
              <Status value={item.canSave ? "ok" : "warning"} label={item.canSave ? "可保存" : "需处理"} />
            </article>
          ))}
          <button className="primary" disabled={action.busy || !previews.some((item) => item.canSave)} onClick={() => void action.run(async () => {
            const result = await post("/api/v1/telegram/channels", { raw, trustScore: 50 });
            onDone();
            return result;
          }, "频道已保存")}>确认保存可用频道</button>
        </div>
      )}
      <ActionNotice feedback={action.feedback} />
    </>
  );
}

function DriveForm({ onDone }: { onDone: () => void }) {
  const action = useActionFeedback();
  const [name, setName] = useState("家庭 115");
  const [loginApp, setLoginApp] = useState("web");
  const [qr, setQr] = useState<Pan115QrToken | null>(null);
  const [status, setStatus] = useState("");
  const [qrImageError, setQrImageError] = useState("");
  useEffect(() => {
    if (!qr) return;
    let stopped = false;
    let exchanged = false;
    const poll = async () => {
      const query = `uid=${encodeURIComponent(qr.uid)}&time=${encodeURIComponent(qr.time)}&sign=${encodeURIComponent(qr.sign)}&app=${encodeURIComponent(qr.app || loginApp)}`;
      try {
        const state = await api<Pan115QrStatus>(`/api/v1/drives/115/qrcode/status?${query}`);
        if (stopped) return;
        setStatus(state.message || qrStatusLabel(state.status));
        if (state.status === "confirmed" && !exchanged) {
          exchanged = true;
          const result = await post<Pan115QrCookieResult>("/api/v1/drives/115/qrcode/cookie", {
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
    const token = await api<Pan115QrToken>(`/api/v1/drives/115/qrcode/token?app=${encodeURIComponent(loginApp)}`);
    setQrImageError(""); setQr(token); setStatus("请使用 115 App 扫码并确认");
    return token;
  });
  const qrUrl = qr?.uid ? `/api/v1/drives/115/qrcode/image?uid=${encodeURIComponent(qr.uid)}&app=${encodeURIComponent(qr.app || loginApp)}` : "";
  return (
    <>
      <div className="stack-form">
        <label>云盘名称<input disabled={Boolean(qr)} value={name} onChange={(event) => setName(event.target.value)} /></label>
        <label>登录端
          <select value={loginApp} disabled={Boolean(qr)} onChange={(event) => setLoginApp(event.target.value)}>
            {qrApps.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
        <p className="form-hint">扫码期间请保持页面打开。相同登录端重复登录可能使旧会话失效。</p>
        <button type="button" disabled={action.busy || Boolean(qr)} onClick={start}><QrCode size={16} />扫码登录</button>
        {qrUrl && (
          <div className="qr-login">
            <img src={qrUrl} alt="115 登录二维码" onError={() => setQrImageError("二维码加载失败，请重新生成")} onLoad={() => setQrImageError("")} />
            <span className="muted">{status}</span>
            {qrImageError && <span className="error-text">{qrImageError}</span>}
          </div>
        )}
        {!qr && status && <span className="muted">{status}</span>}
      </div>
      <ActionNotice feedback={action.feedback} />
    </>
  );
}

function TransferTestForm({ drive }: { drive: Drive }) {
  const action = useActionFeedback();
  const [shareUrl, setShareUrl] = useState("");
  const [targetCid, setTargetCid] = useState("");
  const ready = Boolean(shareUrl.trim() && targetCid.trim());
  return (
    <form
      className="stack-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (!ready) return;
        void action.run(
          () => post<Pan115TransferTestResult>(`/api/v1/drives/${drive.id}/transfer-test`, { shareUrl: shareUrl.trim(), targetCid: targetCid.trim(), confirm: true }),
          (result) => result?.transferType === "ed2k" || result?.transferType === "magnet" ? "115 离线下载任务已提交" : "115 转存任务已提交",
        );
      }}
    >
      <label>分享 / ed2k / magnet 链接<input value={shareUrl} onChange={(event) => setShareUrl(event.target.value)} placeholder="https://115.com/s/… 、ed2k://… 或 magnet:?…" /></label>
      <label>目标目录 ID<input inputMode="numeric" value={targetCid} onChange={(event) => setTargetCid(event.target.value)} placeholder="115 中已存在的目录 ID" /></label>
      <p className="form-hint">会向 115 提交一次真实任务，失败不自动重试；只用来确认账号能不能转存。</p>
      <button className="primary" disabled={action.busy || !ready}>提交测试</button>
      <ActionNotice feedback={action.feedback} />
    </form>
  );
}

function DriveCredentialForm({ drive, onDone }: { drive: Drive; onDone: () => void }) {
  const action = useActionFeedback();
  const [loginApp, setLoginApp] = useState(drive.loginApp || "web");
  const [qr, setQr] = useState<Pan115QrToken | null>(null);
  const [status, setStatus] = useState("");
  const [qrImageError, setQrImageError] = useState("");
  useEffect(() => {
    if (!qr) return;
    let stopped = false;
    let exchanged = false;
    const poll = async () => {
      const query = `uid=${encodeURIComponent(qr.uid)}&time=${encodeURIComponent(qr.time)}&sign=${encodeURIComponent(qr.sign)}&app=${encodeURIComponent(qr.app || loginApp)}`;
      try {
        const state = await api<Pan115QrStatus>(`/api/v1/drives/115/qrcode/status?${query}`);
        if (stopped) return;
        setStatus(state.message || qrStatusLabel(state.status));
        if (state.status === "confirmed" && !exchanged) {
          exchanged = true;
          const result = await post<Pan115QrCookieResult>("/api/v1/drives/115/qrcode/cookie", {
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
    const token = await api<Pan115QrToken>(`/api/v1/drives/115/qrcode/token?app=${encodeURIComponent(loginApp)}`);
    setQrImageError(""); setQr(token); setStatus("请使用 115 App 扫码并确认");
    return token;
  });
  const qrUrl = qr?.uid ? `/api/v1/drives/115/qrcode/image?uid=${encodeURIComponent(qr.uid)}&app=${encodeURIComponent(qr.app || loginApp)}` : "";
  return (
    <div className={qr ? "drive-credential scanning" : "drive-credential"}>
      <select aria-label={`${drive.name} 登录端`} value={loginApp} disabled={Boolean(qr)} onChange={(event) => setLoginApp(event.target.value)}>
        {qrApps.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select>
      <button type="button" disabled={action.busy || Boolean(qr)} onClick={start}>重新扫码</button>
      {qrUrl && (
        <div className="qr-login">
          <img src={qrUrl} alt={`${drive.name} 登录二维码`} onError={() => setQrImageError("二维码加载失败，请重新生成")} onLoad={() => setQrImageError("")} />
          <span className="muted">{status}</span>
          {qrImageError && <span className="error-text">{qrImageError}</span>}
        </div>
      )}
      {!qr && status && <span className="muted">{status}</span>}
      {action.feedback && <span className="muted">{action.feedback.message}</span>}
    </div>
  );
}

function ServerForm({ server, onDone }: { server?: EmbyServer; onDone: () => void }) {
  const action = useActionFeedback();
  const editing = Boolean(server);
  const [name, setName] = useState(server?.name || "家庭 Emby");
  const [url, setUrl] = useState(server?.url || "");
  // 改地址是最常见的编辑理由（比如换成容器内可达的宿主机地址），不该为此
  // 逼用户重新翻一遍 Emby 的 API Key。留空即沿用已存的那份。
  const [apiKey, setApiKey] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    void action.run(async () => {
      const result = server
        ? await api(`/api/v1/servers/${server.id}`, {
            method: "PUT",
            body: JSON.stringify(apiKey ? { name, url, apiKey } : { name, url }),
          })
        : await post("/api/v1/servers", { name, kind: "emby", url, apiKey, isDefault: true, redirectPort: 11580 });
      setApiKey("");
      onDone();
      return result;
    }, editing ? "已保存" : "已添加");
  };
  return (
    <>
      <form className="stack-form" onSubmit={submit}>
        <label>名称<input value={name} onChange={(event) => setName(event.target.value)} /></label>
        <label>服务器地址<input type="url" value={url} onChange={(event) => setUrl(event.target.value)} placeholder="http://192.168.0.4:8096" /></label>
        <label>API Key<input type="password" value={apiKey} onChange={(event) => setApiKey(event.target.value)} placeholder={editing ? "留空表示不修改" : ""} /></label>
        <p className="form-hint">保存前会先连一次，连不上不会写入。容器内请填宿主机地址，例如 http://172.17.0.1:8096。</p>
        <button className="primary" disabled={action.busy || !url || (!editing && !apiKey)}>{editing ? "验证并保存" : "验证并添加"}</button>
      </form>
      <ActionNotice feedback={action.feedback} />
    </>
  );
}

function TelegramCredentials({ onDone }: { onDone: () => void | Promise<void> }) {
  const action = useActionFeedback();
  const [apiId, setApiId] = useState("");
  const [apiHash, setApiHash] = useState("");
  return (
    <form className="stack-form" onSubmit={(event) => {
      event.preventDefault();
      void action.run(async () => {
        const result = await patch("/api/v1/settings", { telegramAPIId: apiId, telegramAPIHash: apiHash });
        setApiId("");
        setApiHash("");
        await onDone();
        return result;
      }, "已保存");
    }}>
      <label>Telegram API ID<input inputMode="numeric" value={apiId} onChange={(event) => setApiId(event.target.value)} /></label>
      <label>Telegram API Hash<input type="password" value={apiHash} onChange={(event) => setApiHash(event.target.value)} /></label>
      <button disabled={action.busy || !apiId || !apiHash}>保存设置</button>
      <ActionNotice feedback={action.feedback} />
    </form>
  );
}

function TwoFactor({ onDone }: { onDone: () => void | Promise<void> }) {
  const action = useActionFeedback();
  const [password, setPassword] = useState("");
  return (
    <form className="stack-form" onSubmit={(event) => {
      event.preventDefault();
      void action.run(async () => {
        const result = await post("/api/v1/telegram/auth/2fa", { password });
        setPassword("");
        await onDone();
        return result;
      }, "Telegram 账号已登录");
    }}>
      <input type="password" value={password} onChange={(event) => setPassword(event.target.value)} placeholder="Telegram 两步验证密码" />
      <button disabled={action.busy || !password}>提交 2FA</button>
      <ActionNotice feedback={action.feedback} />
    </form>
  );
}

export function TelegramBot() {
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<Settings>("/api/v1/settings") });
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [token, setToken] = useState("");
  const [chat, setChat] = useState("");
  const [intake, setIntake] = useState(false);
  useEffect(() => {
    if (!settings.data) return;
    setChat(settings.data.tgChatId || "");
    setIntake(Boolean(settings.data.enableTgIntake));
  }, [settings.data]);
  if (settings.isLoading) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;
  return (
    <section className="panel narrow">
      <div className="panel-head">
        <h2>Telegram Bot</h2>
        <Status value={settings.data?.tgBotTokenConfigured ? "ok" : "warning"} label={settings.data?.tgBotTokenConfigured ? "已配置" : "未配置"} />
      </div>
      <form className="stack-form" onSubmit={(event) => {
        event.preventDefault();
        void action.run(async () => {
          const result = await patch("/api/v1/settings", {
            tgBotToken: token, tgChatId: chat,
            enableTgIntake: intake,
          });
          setToken("");
          await settings.refetch();
          return result;
        }, "已保存");
      }}>
        <label>Bot Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.tgBotTokenConfigured ? "留空保留" : "输入 Token"} /></label>
        <label>Chat ID<input value={chat} onChange={(event) => setChat(event.target.value)} /></label>
        {/* 发通知只写进你自己的聊天；收消息意味着有一条从聊天窗口通到 115
            转存的路。所以它自己一道开关，默认关着。 */}
        <SwitchField
          label="接收转发的消息并补集"
          checked={intake}
          disabled={!chat}
          onChange={setIntake}
        />
        <div className="button-row">
          <button className="primary" disabled={action.busy}>保存设置</button>
          {settings.data?.tgBotTokenConfigured && (
            <button type="button" className="danger" disabled={action.busy} onClick={() => confirmation.ask({
              title: "清除 Bot Token",
              message: "清除后不再向 Telegram 推送通知，其它功能不受影响。",
              confirmLabel: "清除 Token",
              onConfirm: () => void action.run(async () => {
                const result = await patch("/api/v1/settings", { clearTgBotToken: true });
                await settings.refetch();
                return result;
              }, "已清除"),
            })}>清除 Token</button>
          )}
        </div>
      </form>
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}
