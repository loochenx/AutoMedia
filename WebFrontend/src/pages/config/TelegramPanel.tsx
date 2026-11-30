import { useQuery, useQueryClient } from "@tanstack/react-query";
import { LogOut, Plus, QrCode } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Link } from "react-router-dom";
import { api, patch, post } from "../../api";
import { ActionNotice, Dialog, Empty, ErrorState, Loading, MoreMenu, Status, SwitchField, useConfirm } from "../../components/UI";
import { useActionFeedback, useVisiblePollInterval } from "../../hooks";
import type {
  Settings,
  TelegramAccountState,
  TelegramChannelItem,
  TelegramChannelPreview,
  TelegramTaskStatus,
} from "../../types";
import { operationName } from "../../uiLabels";

const JOB_STATUS_IDLE_STATES = new Set([
  "idle", "succeeded", "failed", "cancelled", "completed",
]);

export function jobStatusInterval(state?: string): number | false {
  if (document.hidden) return false;
  return state && JOB_STATUS_IDLE_STATES.has(state) ? 30_000 : 3000;
}

function indexStateLabel(value?: string) {
  return ({
    pending: "排队中",
    queued: "排队继续",
    running: "读取中",
    waiting_retry: "待重试",
    completed: "已完成",
    cancelled: "已替代",
  } as Record<string, string>)[value || ""] || "索引中";
}

function countLabel(value: unknown) {
  return typeof value === "number" ? value.toLocaleString("zh-CN") : Number(value || 0).toLocaleString("zh-CN");
}

function previewStatusLabel(value?: string | null, canSave?: boolean | null) {
  if (canSave) return "已识别";
  return ({
    invalid: "格式无效",
    inaccessible: "暂不可访问",
    duplicate: "已存在",
    private: "需要访问权限",
  } as Record<string, string>)[value || ""] || "需处理";
}

type TelegramRecentIndexChannelRow = {
  id: string;
  title?: string;
  state?: string;
  processedCount?: number;
  resourceCount?: number;
};

type TelegramTaskMetrics = TelegramTaskStatus & {
  bodyLinkCount?: number;
  entityLinkCount?: number;
  buttonLinkCount?: number;
  unresolved115Count?: number;
  missingOrigins?: number;
  recovered?: number;
  processed?: number;
  corrected?: number;
  review?: number;
};

function channelRetryLabel(channel: TelegramChannelItem) {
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

const TELEGRAM_STATUS_LABELS: Record<string, string> = {
  logged_out: "未登录",
  connecting: "正在连接",
  pending: "等待扫码",
  waiting_scan: "等待扫码",
  waiting_confirm: "等待确认",
  needs_2fa: "需要两步验证",
  password_required: "需要两步验证",
  completed: "已登录",
  authorized: "已登录",
  expired: "二维码已过期",
  failed: "登录失败",
};

function useTelegramAccount() {
  const poll = useVisiblePollInterval(3000);
  const account = useQuery({
    queryKey: ["telegram-account"],
    queryFn: ({ signal }) => api<TelegramAccountState>("/api/v1/telegram/account", { signal }),
    refetchInterval: query => query.state.status === "error" ? false : poll,
  });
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
    setQrImageError("");
    setQrNonce(Date.now());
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
            <p className="form-hint">仅读频道链接，不发送消息；频道在「资源频道」管理。</p>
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
  const channelsPoll = useVisiblePollInterval(30_000, authorized);
  const channels = useQuery({
    queryKey: ["telegram-channels"],
    queryFn: ({ signal }) => api<TelegramChannelItem[]>("/api/v1/telegram/channels", { signal }),
    enabled: authorized,
    refetchInterval: query => query.state.status === "error" ? false : channelsPoll,
  });
  const recentIndex = useQuery({
    queryKey: ["telegram-recent-index"],
    queryFn: ({ signal }) => api<TelegramTaskMetrics>("/api/v1/telegram/index/status", { signal }),
    enabled: authorized,
    refetchInterval: (query) => query.state.status === "error" || document.hidden ? false : jobStatusInterval(query.state.data?.state),
  });
  const accessCodeBackfill = useQuery({
    queryKey: ["telegram-access-codes"],
    queryFn: ({ signal }) => api<TelegramTaskMetrics>("/api/v1/telegram/access-codes/status", { signal }),
    enabled: authorized,
    refetchInterval: (query) => query.state.status === "error" || document.hidden ? false : jobStatusInterval(query.state.data?.state),
  });
  const accessCodeReconcile = useQuery({
    queryKey: ["telegram-access-code-reconcile"],
    queryFn: ({ signal }) => api<TelegramTaskMetrics>("/api/v1/telegram/access-codes/reconcile/status", { signal }),
    enabled: authorized,
    refetchInterval: (query) => query.state.status === "error" || document.hidden ? false : jobStatusInterval(query.state.data?.state),
  });
  const [addingChannel, setAddingChannel] = useState(false);
  const channelStateLabels: Record<string, string> = { available: "正常", retrying: "重试中", error: "异常" };
  const channelHealthLabels: Record<string, string> = { ok: "频道正常", retrying: "频道重试中", error: "频道同步异常" };
  const channelHealth = account.data?.channelHealth || "unknown";
  const enabledCount = channels.data?.filter((channel) => Boolean(channel.enabled)).length || 0;
  const indexByChannel = new Map<string, TelegramRecentIndexChannelRow>(
    ((recentIndex.data?.channels || []) as TelegramRecentIndexChannelRow[]).map((row) => [String(row.id), row]),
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
        {authorized && enabledCount > 0 && (channelHealth === "error" || channelHealth === "retrying") && (
          <p className="form-hint">
            {channelHealth === "retrying"
              ? `${account.data?.channelRetryingCount || 0} 个频道等待自动重试${account.data?.nextRetryAt ? ` · ${new Date(account.data.nextRetryAt).toLocaleString("zh-CN")}` : ""}`
              : `${account.data?.channelErrorCount || 0} 个频道不可访问`}
          </p>
        )}
        {!authorized ? (
          <Empty hint={<>先在 <Link to="/config?tab=telegram">Telegram 账号</Link> 扫码登录。</>}>请先登录</Empty>
        ) : !channels.data?.length ? (
          <Empty hint="添加频道以索引分享链接。">还没有频道</Empty>
        ) : (
          <div className="list">
            {channels.data.map((channel) => {
              const progress = indexByChannel.get(String(channel.id));
              const name = channel.title || channel.username || String(channel.channelId || channel.id);
              const isEnabled = Boolean(channel.enabled);
              return (
                <article className="list-row" key={channel.id}>
                  <div>
                    <strong>{name}</strong>
                    <p>
                      {channel.category || "未分类"} · {isEnabled ? "已启用" : "已停用"} · {channelStateLabels[channel.accessState || ""] || "状态未知"}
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
                      const result = await patch(`/api/v1/telegram/channels/${encodeURIComponent(channel.id)}`, { enabled: !isEnabled });
                      await client.invalidateQueries({ queryKey: ["telegram-channels"] });
                      return result;
                    }, isEnabled ? "已停用" : "已启用")}>{isEnabled ? "停用" : "启用"}</button>
                    <button disabled={action.busy || !isEnabled} onClick={() => void action.run(() => post("/api/v1/telegram/sync", { channelId: channel.id, mode: "incremental" }), "同步已开始")}>同步</button>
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
                            const result = await api(`/api/v1/telegram/channels/${encodeURIComponent(channel.id)}`, { method: "DELETE" });
                            await client.invalidateQueries({ queryKey: ["telegram-channels"] });
                            return result;
                          }, "已移除"),
                        }),
                      }]}
                    />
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
            <p className="form-hint">在<Link to="/maintenance">计划与维护</Link>执行。</p>
            {diagnostics?.jobId && (
              <details className="index-diagnostics">
                <summary>解析诊断</summary>
                <dl>
                  <div><dt>正文命中</dt><dd>{countLabel(diagnostics.bodyLinkCount)}</dd></div>
                  <div><dt>实体命中</dt><dd>{countLabel(diagnostics.entityLinkCount)}</dd></div>
                  <div><dt>按钮命中</dt><dd>{countLabel(diagnostics.buttonLinkCount)}</dd></div>
                  <div><dt>未解析 115 引用</dt><dd>{countLabel(diagnostics.unresolved115Count)}</dd></div>
                </dl>
                <p className="form-hint">来源可重复计数；未解析项为未提取到分享的 115 地址。</p>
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
  const [parsed, setParsed] = useState<{ raw: string; channels: TelegramChannelPreview[] } | null>(null);
  const previews = parsed?.raw === raw ? parsed.channels : [];
  const preview = (event: FormEvent) => {
    event.preventDefault();
    void action.run(async () => {
      const result = await post<TelegramChannelPreview[]>("/api/v1/telegram/channels/preview", { raw, trustScore: 50 });
      setParsed({ raw, channels: result });
      return result;
    }, "频道已解析");
  };
  return (
    <>
      <form className="stack-form" onSubmit={preview}>
        <label>频道地址<textarea value={raw} onChange={(event) => { setRaw(event.target.value); setParsed(null); }} placeholder="@channel、t.me 链接、-100 Channel ID 或私有邀请链接，一行一个" /></label>
        <button disabled={action.busy || !raw.trim()}>解析频道</button>
      </form>
      {!!previews.length && (
        <div className="list channel-preview">
          {previews.map((item, index) => {
            const extra = item as TelegramChannelPreview & { reason?: string; raw?: string };
            return (
              <article className="list-row" key={`${item.channelId || extra.raw || "channel"}-${index}`}>
                <div>
                  <strong>{item.title || item.display || extra.raw}</strong>
                  <p>{previewStatusLabel(item.status, item.canSave)}{extra.reason ? ` · ${extra.reason}` : ""}</p>
                </div>
                <Status value={item.canSave ? "ok" : "warning"} label={item.canSave ? "可保存" : "需处理"} />
              </article>
            );
          })}
          <button className="primary" disabled={action.busy || !previews.some((item) => item.canSave)} onClick={(event) => void action.run(async () => {
            const result = await post("/api/v1/telegram/channels", { raw: parsed?.raw, trustScore: 50 });
            onDone();
            return result;
          }, "频道已保存", { commitDraft: true, target: event.currentTarget })}>确认保存可用频道</button>
        </div>
      )}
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
      }, "已保存", { commitDraft: true, target: event.currentTarget });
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
      }, "Telegram 账号已登录", { commitDraft: true, target: event.currentTarget });
    }}>
      <input aria-label="Telegram 两步验证密码" type="password" value={password} onChange={(event) => setPassword(event.target.value)} placeholder="Telegram 两步验证密码" />
      <button disabled={action.busy || !password}>提交 2FA</button>
      <ActionNotice feedback={action.feedback} />
    </form>
  );
}

export function TelegramBot() {
  const settings = useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => api<Settings>("/api/v1/settings", { signal }),
  });
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [token, setToken] = useState("");
  const [draftChat, setChat] = useState<string | null>(null);
  const [draftIntake, setIntake] = useState<boolean | null>(null);
  const chat = draftChat ?? settings.data?.tgChatId ?? "";
  const intake = Boolean(chat.trim()) && (draftIntake ?? Boolean(settings.data?.enableTgIntake));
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
          setChat(null); setIntake(null);
          return result;
        }, "已保存", { commitDraft: true, target: event.currentTarget });
      }}>
        <label>Bot Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.tgBotTokenConfigured ? "留空保留" : "输入 Token"} /></label>
        <label>Chat ID<input value={chat} onChange={(event) => { setChat(event.target.value); if (!event.target.value.trim()) setIntake(false); }} /></label>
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
              message: "停止 Telegram 通知，其他功能保留。",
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
