import { useQueryClient } from "@tanstack/react-query";
import { api } from "../../../api";
import { useActionFeedback } from "../../../hooks";
import { ActionNotice, SwitchField } from "../../../shared/ui";
import type { InventoryOverview } from "../../../types";
import { dateTimeLabel } from "../../../uiLabels";

type InventoryRoot = InventoryOverview["roots"][number];

export function InventoryScheduleToggle({
  root,
  compact = false,
}: {
  root: InventoryRoot;
  compact?: boolean;
}) {
  const client = useQueryClient();
  const action = useActionFeedback();
  const toggle = () => void action.run(async () => {
    const result = await api(`/api/v1/assets/roots/${encodeURIComponent(root.id)}/schedule`, {
      method: "PUT",
      body: JSON.stringify({ enabled: !root.schedule.enabled }),
    });
    await client.invalidateQueries({ queryKey: ["asset-inventory"] });
    return result;
  }, root.schedule.enabled ? "定时扫描已停用" : "定时扫描已启用");

  if (compact) {
    return (
      <div className="inventory-schedule-inline">
        <ActionNotice feedback={action.feedback} />
        <SwitchField
          label={root.schedule.enabled
            ? `定时扫描（每 15 分钟${root.schedule.nextScanAt ? ` · 下次 ${dateTimeLabel(root.schedule.nextScanAt)}` : ""}）`
            : "定时扫描（已停用）"}
          checked={Boolean(root.schedule.enabled)}
          disabled={action.busy}
          onChange={() => toggle()}
        />
      </div>
    );
  }

  return (
    <>
      <ActionNotice feedback={action.feedback} />
      <div className="list-row">
        <div>
          <strong className="break-all">{root.path}</strong>
          <p>{root.schedule.enabled ? `每 15 分钟扫描 · 下次 ${dateTimeLabel(root.schedule.nextScanAt)}` : "定时扫描已停用"}</p>
        </div>
        <button disabled={action.busy} onClick={toggle}>
          {root.schedule.enabled ? "停用定时扫描" : "启用定时扫描"}
        </button>
      </div>
    </>
  );
}
