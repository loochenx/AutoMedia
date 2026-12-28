import { Button } from "@/components/ui/button";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Bell, CheckCheck, ChevronRight, Trash2 } from "lucide-react";
import { useNavigate } from "react-router-dom";

import { useDecisionInbox } from "../../features/jobs/decisionInbox";
import { api } from "../../api";
import { useActionFeedback, useVisiblePollInterval } from "../../hooks";
import { jobDetailUrl } from "../../features/jobs/presentation";
import { dateTimeLabel } from "../../uiLabels";
import type { NotificationItem, NotificationsResponse as Notifications } from "../../types";
import { ActionNotice, Dialog, ErrorState, Loading, useConfirm } from "../../shared/ui";

const notificationKey = ["notifications"] as const;

function useNotifications(poll = false) {
  const refetchInterval = useVisiblePollInterval(60_000, poll);
  return useQuery({
    queryKey: notificationKey,
    queryFn: ({ signal }) => api<Notifications>("/api/v1/notifications", { signal }),
    staleTime: 30_000,
    refetchInterval,
    refetchOnWindowFocus: poll,
  });
}

function unreadLabel(base: string, unread: number): string {
  return unread ? `${base}，${unread} 条未读` : base;
}

export function NotificationBell({ onOpen }: { onOpen: () => void }) {
  const unread = useNotifications(true).data?.unread || 0;
  // 数字要念得出来。只画一个红点，读屏用户知道「有通知」，却不知道是一条
  // 还是三十条。
  const label = unreadLabel("通知", unread);
  return (
    <Button variant="ghost" type="button"
      className="notify-bell"
      onClick={(event) => {
        event.currentTarget.focus({ preventScroll: true });
        onOpen();
      }}
      aria-label={label}
      aria-haspopup="dialog"
      title={label}
    >
      <span className="bell-icon" aria-hidden="true">
        <Bell size={17} />
        {unread > 0 && <span className="bell-dot" />}
      </span>
      <span>通知</span>
    </Button>
  );
}

export function NotificationPanel({ onClose }: { onClose: () => void }) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const query = useNotifications();
  const action = useActionFeedback();
  const confirm = useConfirm();
  const inbox=useDecisionInbox("all",query.data?.decisionInbox===true);
  const pending=query.data?.decisionInbox ? inbox.data?.pages[0]?.total : undefined;
  const unread = query.data?.unread || 0;
  const items = query.data?.items || [];
  const conditions = query.data?.conditions || [];

  const update = (operation: "read" | "clear", button: HTMLButtonElement) => action.run(async () => {
    const visible = new Map(items.map(({ id, updatedAt }) => [id, updatedAt]));
    const result = await api<{ unread: number }>(`/api/v1/notifications/${operation}`, { method: "POST" });
    await client.cancelQueries({ queryKey: notificationKey });
    if (document.activeElement === button) {
      button.closest("dialog")?.querySelector<HTMLButtonElement>(".dialog-close")?.focus();
    }
    client.setQueryData<Notifications>(notificationKey, (current) => {
      if (!current) return current;
      const wasVisible = (item: NotificationItem) =>
        visible.has(item.id) && visible.get(item.id) === item.updatedAt;
      return {
        ...current,
        unread: result.unread,
        items: operation === "clear"
          ? current.items?.filter((item) => !wasVisible(item))
          : current.items?.map((item) => wasVisible(item) ? { ...item, unread: false } : item),
      };
    });
    void client.invalidateQueries({ queryKey: notificationKey });
  });

  const go = (href: string) => {
    onClose();
    navigate(href);
  };

  return <>
    <Dialog
      title="通知"
      presentation="sheet"
      className="notification-panel"
      initialFocus=".dialog-close"
      actions={<>
        {unread > 0 && <Button variant="ghost" type="button" className="notification-action" aria-label="全部标为已读" aria-disabled={action.busy} onClick={(event) => void update("read", event.currentTarget)}>
          <CheckCheck size={16} aria-hidden="true" />全部已读
        </Button>}
        {items.length > 0 && <Button variant="ghost" type="button" className="notification-action text-(--danger-fg-2) hover:bg-(--danger-bg) hover:text-(--danger-fg)" aria-label="清空通知" aria-haspopup="dialog" aria-disabled={action.busy} onClick={(event) => {
          if (action.busy) return;
          const trigger = event.currentTarget;
          trigger.focus({ preventScroll: true });
          confirm.ask({ title: "清空通知？", message: "清空后无法恢复，不影响任务和实时告警。", confirmLabel: "确认清空", onConfirm: () => void update("clear", trigger) });
        }}>
          <Trash2 size={15} aria-hidden="true" />清空
        </Button>}
      </>}
      onClose={onClose}
    >
      <ActionNotice feedback={action.feedback} />
      {!query.data && (query.isError ? (
        <div className="notification-error">
          <ErrorState error={query.error} />
          <Button variant="outline" type="button" onClick={() => void query.refetch()}>重试</Button>
        </div>
      ) : <Loading />)}
      {pending!=null && pending>0 && <Button variant="outline" type="button" onClick={()=>go("/jobs/inbox")}>待我处理 · 全部 {pending} 项</Button>}
      {conditions.length > 0 && (
        <section className="notification-alerts" aria-label="实时告警">
          {conditions.map(({ id, tone, message, href }) => (
            <div className={`notify-condition ${tone || "warning"}`} key={id}>
              <AlertTriangle size={17} aria-hidden="true" />
              <p>{message}</p>
              {href && <Button variant="ghost" type="button" onClick={() => go(href)}>去处理 <ChevronRight size={15} aria-hidden="true" /></Button>}
            </div>
          ))}
        </section>
      )}
      {items.length > 0 && (
        <section className="notification-history" aria-label="历史通知">
          {items.map((item) => (
            <Button variant="outline" type="button"
              className={`notify-item${item.unread ? " unread" : ""}`}
              key={item.id}
              onClick={() => go(jobDetailUrl(item.id))}
            >
              <span className="notify-item-content">
                <strong>{item.title}{item.unread && <span className="notify-unread-label">（未读）</span>}</strong>
                <small className="notify-item-meta">
                  {item.functionLabel}
                  {item.functionLabel && item.updatedAt && " · "}
                  {item.updatedAt && <time dateTime={item.updatedAt}>{dateTimeLabel(item.updatedAt)}</time>}
                </small>
                {item.error?.message && <small className="notify-why">{item.error.message}</small>}
              </span>
              <ChevronRight size={16} aria-hidden="true" />
            </Button>
          ))}
        </section>
      )}
      {query.data && !pending && !conditions.length && !items.length && <div className="notification-empty" role="status">
        <Bell size={25} aria-hidden="true" />
        暂无通知
      </div>}
    </Dialog>
    {confirm.element}
  </>;
}
