import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { ActionNotice, ErrorState, FormSection, Loading, SwitchField, useConfirm } from "../components/UI";
import { useActionFeedback } from "../hooks";

type PlayerSettings = {
  name: string;
  username: string;
  enabled: boolean;
  allowRemove: boolean;
  tokenLifetimeDays: number;
};

const path = "/api/v1/player-subscriptions";
const queryKey = ["player-subscriptions"];

export function PlayerSubscriptionSettings() {
  const queryClient = useQueryClient();
  const settings = useQuery({ queryKey, queryFn: () => api<PlayerSettings>(path) });
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const save = (changes: Partial<Pick<PlayerSettings, "enabled" | "allowRemove">>) => void action.run(async () => {
    const result = await api<PlayerSettings>(path, {
      method: "PUT",
      body: JSON.stringify({ enabled: settings.data?.enabled, allowRemove: settings.data?.allowRemove, ...changes }),
    });
    queryClient.setQueryData(queryKey, result);
    return result;
  }, "设置已生效");

  if (settings.isPending) return <Loading />;
  if (settings.isError) return <ErrorState error={settings.error} />;
  const value = settings.data;
  return (
    <div className="stack">
      <ActionNotice feedback={action.feedback} />
      <FormSection title="播放器订阅" hint="在 Rex 中显示所有正在启用的订阅，包括从管理端添加的电影和剧集。">
        <SwitchField label="启用播放器订阅" checked={value.enabled} disabled={action.busy}
          onChange={(enabled) => save({ enabled, allowRemove: enabled && value.allowRemove })} />
        <SwitchField label="允许播放器取消订阅" checked={value.allowRemove} disabled={action.busy || !value.enabled}
          onChange={(allowRemove) => save({ allowRemove })} />
        <p className="muted">开启后，在 Rex 取消会同时停止 AutoMedia 中对应的订阅，已入库文件保留；正在处理的任务需稍后取消。</p>
        <label>服务器名称<input readOnly value={value.name} /></label>
        <label>服务器地址<input readOnly value={window.location.origin} /></label>
        <label>用户名<input readOnly value={value.username} /></label>
        <p className="muted">密码与 AutoMedia 登录密码相同，请仅连接可信播放器。</p>
        <p className="muted">播放器登录有效期为 {value.tokenLifetimeDays} 天，修改密码后需重新登录。</p>
      </FormSection>
      <div className="toolbar">
        <button type="button" disabled={action.busy} onClick={() => confirmation.ask({
          title: "断开播放器登录",
          message: "所有播放器需要重新登录，已创建的订阅会保留。",
          confirmLabel: "断开登录",
          onConfirm: () => void action.run(() => api(`${path}/sessions`, { method: "DELETE" }), "播放器登录已断开"),
        })}>断开所有播放器登录</button>
      </div>
      {confirmation.element}
    </div>
  );
}
