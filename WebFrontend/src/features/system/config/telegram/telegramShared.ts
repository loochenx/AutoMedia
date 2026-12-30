import { useQuery } from "@tanstack/react-query";
import { api } from "../../../../api";
import { useVisiblePollInterval } from "../../../../hooks";
import type { TelegramAccountState, TelegramChannelItem, TelegramTaskStatus } from "../../../../types";

const JOB_STATUS_IDLE_STATES = new Set([
  "idle",
  "succeeded",
  "failed",
  "cancelled",
  "completed",
]);

export function jobStatusInterval(state?: string): number | false {
  if (document.hidden) return false;
  return state && JOB_STATUS_IDLE_STATES.has(state) ? 30_000 : 3000;
}

export function indexStateLabel(value?: string) {
  return (
    ({
      pending: "排队中",
      queued: "排队继续",
      running: "读取中",
      waiting_retry: "待重试",
      completed: "已完成",
      succeeded: "已完成",
      failed: "失败",
      idle: "未开始",
      cancelled: "已替代",
    } as Record<string, string>)[value || ""] || "状态未知"
  );
}

export function countLabel(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) ? value.toLocaleString("zh-CN") : "—";
}

export function previewStatusLabel(value?: string | null, canSave?: boolean | null) {
  if (canSave) return "已识别";
  return (
    ({
      invalid: "格式无效",
      inaccessible: "暂不可访问",
      duplicate: "已存在",
      private: "需要访问权限",
    } as Record<string, string>)[value || ""] || "需处理"
  );
}

export type TelegramRecentIndexChannelRow = {
  id: string;
  title?: string;
  state?: string;
  processedCount?: number;
  resourceCount?: number;
};

export type TelegramTaskMetrics = TelegramTaskStatus & {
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

export function channelRetryLabel(channel: TelegramChannelItem) {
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

export const TELEGRAM_STATUS_LABELS: Record<string, string> = {
  logged_out: "未登录",
  logging_out: "正在注销",
  logout_failed: "注销未完成",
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

export function useTelegramAccount() {
  const poll = useVisiblePollInterval(3000);
  const account = useQuery({
    queryKey: ["telegram-account"],
    queryFn: ({ signal }) => api<TelegramAccountState>("/api/v1/telegram/account", { signal }),
    refetchInterval: query => (query.state.status === "error" ? false : poll),
  });
  return { account, authorized: ["authorized", "completed"].includes(account.data?.status || "") };
}
