import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../../api";
import { ActionNotice, ErrorState, Loading } from "../../../shared/ui";
import { useActionFeedback } from "../../../hooks";
import type { PlayerSubscriptionSettings as PlayerSettings } from "../../../types";

const path = "/api/v1/player-subscriptions";
const queryKey = ["player-subscriptions"];

export function PlayerSubscriptionSettings() {
  const queryClient = useQueryClient();
  const settings = useQuery({ queryKey, queryFn: ({ signal }) => api<PlayerSettings>(path, { signal }) });
  const action = useActionFeedback();

  if (settings.isPending) return <Loading />;
  if (settings.isError) return <ErrorState error={settings.error} />;
  const value = settings.data;
  if (value.runtimeStatus !== "unavailable") {
    return <CardSection><p>未能确认播放器订阅状态，请检查前后端版本。</p></CardSection>;
  }
  const hasLegacyPreferences = value.storedEnabled || value.storedAllowRemove;

  return (
    <CardSection>
      <div className="settings-form detail-stack">
        <p>暂不支持从播放器添加或取消订阅，也不能在这里断开播放器登录。</p>
        {hasLegacyPreferences && <>
          <p>旧版订阅开关已保存，但未生效。</p>
          <div className="row-actions">
            <Button variant="outline" type="button" disabled={action.busy}
              onClick={() => void action.run(async () => {
                const result = await api<PlayerSettings>(path, { method: "PUT", body: JSON.stringify({ enabled: false, allowRemove: false }) });
                if (result.runtimeStatus !== "unavailable" || result.storedEnabled !== false || result.storedAllowRemove !== false) {
                  throw new Error("未能确认旧版开关已关闭");
                }
                queryClient.setQueryData(queryKey, result);
              }, "旧版开关已关闭，已有订阅未变更")}
            >关闭旧版开关</Button>
          </div>
        </>}
        <ActionNotice feedback={action.feedback} />
      </div>
    </CardSection>
  );
}
