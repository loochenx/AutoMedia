import { Button } from "@/components/ui/button";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Bell, CheckCheck, ChevronRight, Trash2 } from "lucide-react";
import { useState } from "react";
import { useNavigate } from "react-router-dom";

import { useDecisionInbox } from "../../features/jobs/decisionInbox";
import { api } from "../../api";
import { useActionFeedback, useVisiblePollInterval } from "../../hooks";
import { jobDetailUrl } from "../../features/jobs/presentation";
import { dateTimeLabel } from "../../uiLabels";
import type { NotificationItem, NotificationsResponse as Notifications } from "../../types";
import { ActionNotice, Dialog, ErrorState, Loading, useConfirm } from "../../shared/ui";

const pageSize = 20;
const notificationKey = ["notifications"] as const;

function useNotifications(poll = false, offset = 0) {
  const refetchInterval = useVisiblePollInterval(60_000, poll);
  return useQuery({
    queryKey: offset ? [...notificationKey, offset] : notificationKey,
    queryFn: ({ signal }) => api<Notifications>(`/api/v1/notifications${offset ? `?offset=${offset}` : ""}`, { signal }),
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
  const [offset,setOffset] = useState(0);
  const query = useNotifications(false,offset);
  const action = useActionFeedback();
  const confirm = useConfirm();
  const inbox=useDecisionInbox("all",query.data?.decisionInbox===true);
  const pending=query.data?.decisionInbox ? inbox.data?.pages[0]?.total : undefined;
  const unread = query.data?.unread || 0;
  const items = query.data?.items || [];
  const conditions = query.data?.conditions || [];

  const update = (operation: "read" | "clear", button: HTMLButtonElement) => action.run(async () => {
    const visible = new Map(items.map(({ id, updatedAt }) => [id, updatedAt]));
    const result = await api<{ unread: number }>(`/api/v1/notifications/${operation}${query.data?.through != null ? `?through=${query.data.through}` : ""}`, { method: "POST" });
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
    if(operation === "clear") setOffset(0);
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
              onClick={() => {
                if(item.jobId && item.unread) void action.run(async()=>{
                  await api(`/api/v1/notifications/${encodeURIComponent(item.id)}/read`,{method:"POST"});
                  await client.invalidateQueries({queryKey:notificationKey});
                  if(item.canOpen !== false) go(jobDetailUrl(item.jobId!));
                });
                else if(item.canOpen !== false) go(jobDetailUrl(item.jobId ?? item.id));
              }}
              disabled={item.canOpen === false && !item.unread}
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
              {item.canOpen !== false && <ChevronRight size={16} aria-hidden="true" />}
            </Button>
          ))}
        </section>
      )}
      {(offset > 0 || (query.data?.total ?? 0) > pageSize) && <nav aria-label="通知分页">
        <Button variant="ghost" disabled={offset === 0} onClick={()=>setOffset(Math.max(0,offset-pageSize))}>上一页</Button>
        <Button variant="ghost" disabled={offset+pageSize >= (query.data?.total ?? 0)} onClick={()=>setOffset(offset+pageSize)}>下一页</Button>
      </nav>}
      {query.data && !offset && !pending && !conditions.length && !items.length && <div className="notification-empty" role="status">
        <Bell size={25} aria-hidden="true" />
        暂无通知
      </div>}
    </Dialog>
    {confirm.element}
  </>;
}
