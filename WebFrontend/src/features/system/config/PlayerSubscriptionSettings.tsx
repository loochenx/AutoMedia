import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Copy } from "lucide-react";
import { api, copyText } from "../../../api";
import { ActionNotice, ErrorState, Loading, SwitchField, useConfirm } from "../../../shared/ui";
import { useActionFeedback } from "../../../hooks";
import type { PlayerSubscriptionSettings as PlayerSettings } from "../../../types";

const path = "/api/v1/player-subscriptions";
const queryKey = ["player-subscriptions"];

export function PlayerSubscriptionSettings() {
  const queryClient = useQueryClient();
  const settings = useQuery({
    queryKey,
    queryFn: ({ signal }) => api<PlayerSettings>(path, { signal }),
  });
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
  const serverOrigin = window.location.origin;

  return (
    <CardSection>
      <div className="settings-form detail-stack">
        <ActionNotice feedback={action.feedback} />
        <div className="stack-form">
          <SwitchField
            label="启用播放器订阅"
            checked={value.enabled}
            disabled={action.busy}
            onChange={(enabled) => save({ enabled, allowRemove: enabled && value.allowRemove })}
          />
          <SwitchField
            label="允许播放器取消订阅"
            checked={value.allowRemove}
            disabled={action.busy || !value.enabled}
            onChange={(allowRemove) => save({ allowRemove })}
          />
          {value.enabled && <p className="form-hint">开启后取消会同步停止对应订阅，已入库文件保留。</p>}
        </div>
        <dl className="detail-grid">
          <dt>服务器名称</dt>
          <dd>{value.name}</dd>
          <dt>服务器地址</dt>
          <dd className="break-all">{serverOrigin}</dd>
          <dt>用户名</dt>
          <dd>{value.username}</dd>
          <dt>密码与有效期</dt>
          <dd>与 AutoMedia 登录密码相同 · {value.tokenLifetimeDays} 天</dd>
        </dl>
        <div className="row-actions">
          <Button variant="outline"
            type="button"
            disabled={action.busy}
            onClick={() => void action.run(() => copyText(serverOrigin), "已复制服务器地址")}
          >
            <Copy size={16} />复制地址
          </Button>
        </div>
        <details className="secondary-details"><summary>播放器会话管理</summary>
          <Button variant="outline"
            type="button"
            disabled={action.busy}
            onClick={() => confirmation.ask({
              title: "断开播放器登录",
              message: "所有播放器需要重新登录，已创建的订阅会保留。",
              confirmLabel: "断开登录",
              onConfirm: () => void action.run(() => api(`${path}/sessions`, { method: "DELETE" }), "播放器登录已断开"),
            })}
          >
            断开所有播放器登录
          </Button>
        </details>
      </div>
      {confirmation.element}
    </CardSection>
  );
}
