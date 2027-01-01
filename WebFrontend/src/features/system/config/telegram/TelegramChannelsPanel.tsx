import { DisabledRecovery, useDisabledRecovery } from "../DisabledRecovery";
import { CardSection } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, patch, post } from "../../../../api";
import { useActionFeedback, useVisiblePollInterval } from "../../../../hooks";
import { ActionNotice, Dialog, Empty, MoreMenu, Status, useConfirm } from "../../../../shared/ui";
import type { TelegramChannelItem, TelegramChannelPreview } from "../../../../types";
import { operationName } from "../../../../uiLabels";
import {
  channelRetryLabel,
  countLabel,
  indexStateLabel,
  jobStatusInterval,
  previewStatusLabel,
  type TelegramRecentIndexChannelRow,
  type TelegramTaskMetrics,
  useTelegramAccount,
} from "./telegramShared";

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
        <Label>
          频道地址
          <Textarea
            value={raw}
            onChange={event => {
              setRaw(event.target.value);
              setParsed(null);
            }}
            placeholder="@channel、t.me 链接、-100 Channel ID 或私有邀请链接，一行一个"
          />
        </Label>
        <Button variant="outline" type="submit" disabled={action.busy || !raw.trim()}>解析频道</Button>
      </form>
      {!!previews.length && (
        <div className="list channel-preview">
          {previews.map((item, index) => {
            const extra = item as TelegramChannelPreview & { reason?: string; raw?: string };
            return (
              <article className="list-row" key={`${item.channelId || extra.raw || "channel"}-${index}`}>
                <div>
                  <strong>{item.title || item.display || extra.raw}</strong>
                  {!item.canSave && extra.reason && <p>{extra.reason}</p>}
                </div>
                <Status
                  value={item.canSave ? "ok" : "warning"}
                  label={item.canSave ? "可保存" : previewStatusLabel(item.status, item.canSave)}
                />
              </article>
            );
          })}
          <Button type="button"
            disabled={action.busy || !previews.some(item => item.canSave)}
            onClick={event =>
              void action.run(
                async () => {
                  const result = await post("/api/v1/telegram/channels", { raw: parsed?.raw, trustScore: 50 });
                  onDone();
                  return result;
                },
                "频道已保存",
                { commitDraft: true, target: event.currentTarget },
              )
            }
          >
            确认保存可用频道
          </Button>
        </div>
      )}
      <ActionNotice feedback={action.feedback} />
    </>
  );
}

export function TelegramChannels() {
  const recovery = useDisabledRecovery("telegram_channels");
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const { account, authorized } = useTelegramAccount();
  const channelsPoll = useVisiblePollInterval(30_000, authorized);
  const channels = useQuery({
    queryKey: ["telegram-channels"],
    queryFn: ({ signal }) => api<TelegramChannelItem[]>("/api/v1/telegram/channels", { signal }),
    enabled: authorized,
    refetchInterval: query => (query.state.status === "error" ? false : channelsPoll),
  });
  const recentIndex = useQuery({
    queryKey: ["telegram-recent-index"],
    queryFn: ({ signal }) => api<TelegramTaskMetrics>("/api/v1/telegram/index/status", { signal }),
    enabled: authorized,
    refetchInterval: query => (query.state.status === "error" || document.hidden ? false : jobStatusInterval(query.state.data?.state)),
  });
  const [params] = useSearchParams();
  const [showIndex, setShowIndex] = useState(() => params.get("return") === "maintenance" &&
    ["telegram.accesscode.backfill", "telegram.accesscode.reconcile"].includes(params.get("operation") || ""));
  function repairAccessCodes(reconcile: boolean) {
    const url = reconcile ? "/api/v1/telegram/access-codes/reconcile" : "/api/v1/telegram/access-codes/backfill";
    void action.run(async () => {
      const result = await post<TelegramTaskMetrics>(url);
      await Promise.all([client.invalidateQueries({ queryKey: ["telegram-access-codes"] }),
        client.invalidateQueries({ queryKey: ["telegram-access-code-reconcile"] }),
        client.invalidateQueries({ queryKey: ["jobs"] })]);
      if (result.state !== "completed" || !result.jobId) throw new Error("本地处理尚未完成");
      return result;
    }, reconcile ? "本地访问码复核完成" : "本地访问码回填完成");
  }
  const accessCodeBackfill = useQuery({
    queryKey: ["telegram-access-codes"],
    queryFn: ({ signal }) => api<TelegramTaskMetrics>("/api/v1/telegram/access-codes/status", { signal }),
    enabled: authorized && showIndex,
    refetchInterval: query => (query.state.status === "error" || document.hidden ? false : jobStatusInterval(query.state.data?.state)),
  });
  const accessCodeReconcile = useQuery({
    queryKey: ["telegram-access-code-reconcile"],
    queryFn: ({ signal }) => api<TelegramTaskMetrics>("/api/v1/telegram/access-codes/reconcile/status", { signal }),
    enabled: authorized && showIndex,
    refetchInterval: query => (query.state.status === "error" || document.hidden ? false : jobStatusInterval(query.state.data?.state)),
  });
  const [addingChannel, setAddingChannel] = useState(false);
  const channelHealth = account.data?.channelHealth || "unknown";
  const enabledCount = channels.data?.filter(channel => Boolean(channel.enabled)).length || 0;
  const indexByChannel = new Map<string, TelegramRecentIndexChannelRow>(
    ((recentIndex.data?.channels || []) as TelegramRecentIndexChannelRow[]).map(row => [String(row.id), row]),
  );

  return (
    <div className="panel-stack">
      {confirmation.element}
      <CardSection>
        <div className="panel-head">
          <h2>频道白名单</h2>
          <div className="button-row">
            <Button type="button" disabled={!authorized} onClick={() => setAddingChannel(true)}>
              <Plus size={16} />添加频道
            </Button>
          </div>
        </div>
        {authorized && enabledCount > 0 && (channelHealth === "error" || channelHealth === "retrying") && (
          <p className="form-hint" role="status">
            {channelHealth === "retrying"
              ? `${account.data?.channelRetryingCount || 0} 个频道等待自动重试${account.data?.nextRetryAt ? ` · ${new Date(account.data.nextRetryAt).toLocaleString("zh-CN")}` : ""}`
              : `${account.data?.channelErrorCount || 0} 个频道不可访问`}
          </p>
        )}
        {!authorized ? (
          <Empty hint={<>先在 <Link to="/config?tab=telegram">Telegram 账号</Link> 扫码登录。</>}>请先登录</Empty>
        ) : !channels.data?.length ? (
          recovery.isSuccess && !recovery.data?.length ? <Empty>暂无资源频道</Empty> : null
        ) : (
          <div className="system-status-list">
            {channels.data.map(channel => {
              const progress = indexByChannel.get(String(channel.id));
              const name = channel.title || channel.username || String(channel.channelId || channel.id);
              const isEnabled = Boolean(channel.enabled);
              return (
                <article className="list-row" key={channel.id}>
                  <div>
                    <strong>{name}</strong>
                    {(channel.category || !isEnabled || channelRetryLabel(channel)) && (
                      <p>{[channel.category, !isEnabled && "已停用", channelRetryLabel(channel)].filter(Boolean).join(" · ")}</p>
                    )}
                    {progress && (
                      <p className="channel-index">
                        {indexStateLabel(progress.state)} · 已读 {countLabel(progress.processedCount)} 条消息 · 找到{" "}
                        {countLabel(progress.resourceCount)} 个链接
                      </p>
                    )}
                  </div>
                  <div className="row-actions">
                    <Button variant="outline" type="button"
                      disabled={action.busy}
                      onClick={() =>
                        void action.run(async () => {
                          const result = await patch(`/api/v1/telegram/channels/${encodeURIComponent(channel.id)}`, {
                            enabled: !isEnabled,
                          });
                          await client.invalidateQueries({ queryKey: ["telegram-channels"] });
                          return result;
                        }, isEnabled ? "已停用" : "已启用")
                      }
                    >
                      {isEnabled ? "停用" : "启用"}
                    </Button>
                    <MoreMenu
                      label={`更多操作：${name}`}
                      items={[
                        {
                          key: "sync",
                          label: "同步此频道",
                          disabled: action.busy || !isEnabled,
                          onSelect: () =>
                            void action.run(
                              async () => {
                                try {
                                  const result = await post<{ state?: string; detail?: string }>("/api/v1/telegram/sync", {
                                    channelId: channel.id, mode: "incremental",
                                  });
                                  if (result.state === "failed") throw new Error(result.detail || "频道同步失败");
                                  return result;
                                } finally {
                                  await client.invalidateQueries({ queryKey: ["telegram-channels"] });
                                }
                              },
                              "频道同步完成",
                            ),
                        },
                        {
                          key: "remove",
                          label: "移除",
                          danger: true,
                          disabled: action.busy,
                          onSelect: () =>
                            confirmation.ask({
                              title: "移除频道",
                              message: `移除「${name}」不删除已索引资源。`,
                              confirmLabel: "移除",
                              onConfirm: () =>
                                void action.run(async () => {
                                  const result = await api(`/api/v1/telegram/channels/${encodeURIComponent(channel.id)}`, {
                                    method: "DELETE",
                                  });
                                  await client.invalidateQueries({ queryKey: ["telegram-channels"] });
                                  return result;
                                }, "已移除"),
                            }),
                        },
                      ]}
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
            <ChannelForm
              onDone={() => {
                setAddingChannel(false);
                void client.invalidateQueries({ queryKey: ["telegram-channels"] });
              }}
            />
          </Dialog>
        )}
        {authorized && (channels.data?.length || recentIndex.data?.jobId) ? (
          <div className="stack-form">
            <details open={showIndex} onToggle={event => setShowIndex(event.currentTarget.open)}>
              <summary>查看索引统计</summary>
              {showIndex && (
                <div className="system-status-list">
                  <div className="list-row">
                    <strong>{operationName("telegram.index.recent")}</strong>
                    <span className="muted">
                      {recentIndex.data?.jobId
                        ? `${indexStateLabel(recentIndex.data.state)} · ${countLabel(recentIndex.data.processedCount)} 条 · ${countLabel(recentIndex.data.resourceCount)} 链接 · 新增 ${countLabel(recentIndex.data.uniqueResourceCount)}`
                        : "尚未导入"}
                    </span>
                  </div>
                  <p className="muted">仅处理本地索引，不向 Telegram 或 115 请求。</p>
                  <div className="list-row">
                    <div><strong>{operationName("telegram.accesscode.backfill")}</strong>
                      <p className="muted">缺失 {accessCodeBackfill.data?.missingOrigins ?? "—"} · 已恢复 {countLabel(accessCodeBackfill.data?.recovered)}</p>
                    </div>
                    <Button variant="outline" type="button" disabled={action.busy} onClick={() => repairAccessCodes(false)}>手动回填</Button>
                  </div>
                  <div className="list-row">
                    <div><strong>{operationName("telegram.accesscode.reconcile")}</strong>
                      <p className="muted">复核 {countLabel(accessCodeReconcile.data?.processed)}/{countLabel(accessCodeReconcile.data?.messageCount)} · 修正{" "}
                      {countLabel(accessCodeReconcile.data?.corrected)} · 待确认 {countLabel(accessCodeReconcile.data?.review)}</p>
                    </div>
                    <Button variant="outline" type="button" disabled={action.busy} onClick={() => repairAccessCodes(true)}>手动复核</Button>
                  </div>
                </div>
              )}
            </details>
            <div className="row-actions">
              <Button asChild variant="outline"><Link to="/system/maintenance">计划与维护</Link></Button>
              {recentIndex.data?.jobId && (
                <Button asChild variant="outline"><Link to="/system/logs?diagnostic=telegram-index">查看索引诊断</Link></Button>
              )}
            </div>
          </div>
        ) : null}
        <DisabledRecovery group="telegram_channels" list={recovery} />
      </CardSection>
    </div>
  );
}
