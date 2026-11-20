import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Bell, CheckCheck } from "lucide-react";
import { useNavigate } from "react-router-dom";

import { api } from "../api";
import { useActionFeedback } from "../hooks";
import { jobDetailUrl } from "../pages/jobParts";
import { dateTimeLabel } from "../uiLabels";
import { ActionNotice, Dialog, Empty } from "./UI";

type NotificationItem = {
  id: string;
  title: string;
  functionLabel?: string;
  updatedAt?: string | null;
  unread?: boolean;
  error?: { code?: string | null; message?: string | null } | null;
};

type NotificationCondition = {
  id: string;
  tone?: string;
  message: string;
  href?: string;
};

type Notifications = {
  unread?: number;
  items?: NotificationItem[];
  conditions?: NotificationCondition[];
};

/**
 * 全站共用一份未读数：侧栏的铃铛和手机底栏「更多」上的红点读的是同一个查询，
 * 说的必须是同一个数字。TanStack 按 key 去重，挂几处都只发一次请求。
 */
export function useNotifications() {
  return useQuery({
    queryKey: ["notifications"],
    queryFn: () => api<Notifications>("/api/v1/notifications"),
    staleTime: 30_000,
    // 标签页在后台就不轮询。铃铛不是实时告警——回到这一页时再取一次，比让
    // 一个没人看的标签页每分钟醒一次划算。
    refetchInterval: () => (document.hidden ? false : 60_000),
    refetchOnWindowFocus: true,
  });
}

export function unreadLabel(base: string, unread: number): string {
  return unread ? `${base}，${unread} 条未读` : base;
}

/**
 * 按钮和面板是分开的两个导出：桌面侧栏和手机抽屉各挂一个按钮，面板由
 * AppShell 挂一次。合成一个组件的话，手机上点开面板就得让抽屉一直开着——
 * 抽屉一关，渲染面板的那个组件跟着卸载，面板当场消失。
 */
export function NotificationBell({ onOpen }: { onOpen: () => void }) {
  const unread = useNotifications().data?.unread || 0;
  // 数字要念得出来。只画一个红点，读屏用户知道「有通知」，却不知道是一条
  // 还是三十条。
  const label = unreadLabel("通知", unread);
  return (
    <button className="notify-bell" onClick={onOpen} aria-label={label} title={label}>
      <Bell size={17} />
      <span>通知</span>
      {unread > 0 && <span className="bell-dot" aria-hidden="true" />}
    </button>
  );
}

export function NotificationPanel({ onClose }: { onClose: () => void }) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const query = useNotifications();
  const action = useActionFeedback();
  const unread = query.data?.unread || 0;
  const items = query.data?.items || [];
  const conditions = query.data?.conditions || [];

  const update = (operation: "read" | "clear") => action.run(async () => {
    await api(`/api/v1/notifications/${operation}`, { method: "POST" });
    await client.invalidateQueries({ queryKey: ["notifications"] });
  });

  const go = (href: string) => {
    onClose();
    navigate(href);
  };

  return (
    <Dialog
      title="通知"
      initialFocus=".notify-read-all"
      actions={<>
        {unread > 0 && <button className="notify-read-all" disabled={action.busy} onClick={() => void update("read")}>
          <CheckCheck size={15} />全部标为已读
        </button>}
        {items.length > 0 && <button disabled={action.busy} onClick={() => void update("clear")}>清空通知</button>}
      </>}
      onClose={onClose}
    >
      <ActionNotice feedback={action.feedback} />
      {conditions.length > 0 && (
        <section className="notify-group">
          {/* 「现在」是这一组和下面那组的全部区别：这些是还没好的状态，好了
              就自己消失，所以它们不占未读数——熔断的二十分钟里红点一直亮
              着，这个红点就不再是提醒了。 */}
          <h3>现在不对劲的地方</h3>
          {conditions.map((condition) => (
            <div
              className={`notify-condition ${condition.tone || "warning"}`}
              key={condition.id}
            >
              <AlertTriangle size={16} aria-hidden="true" />
              <p>{condition.message}</p>
              {condition.href && (
                <button onClick={() => go(condition.href as string)}>去处理</button>
              )}
            </div>
          ))}
        </section>
      )}
      {items.length > 0 && <section className="notify-group">
        <h3>失败的作业与任务</h3>
        {items.map((item) => (
          <button
            className={`notify-item${item.unread ? " unread" : ""}`}
            key={item.id}
            onClick={() => go(jobDetailUrl(item.id))}
          >
            <strong>{item.title}</strong>
            <small>
              {[item.functionLabel, dateTimeLabel(item.updatedAt)]
                .filter(Boolean).join(" · ")}
            </small>
            {item.error?.message && <small className="notify-why">{item.error.message}</small>}
          </button>
        ))}
      </section>}
      {query.data && !conditions.length && !items.length && <Empty>暂无通知</Empty>}
    </Dialog>
  );
}
