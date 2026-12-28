import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Link } from "react-router-dom";
import type { components } from "../../../generated/api";
import { dateTimeLabel, subscriptionInventoryBlockLabels } from "../../../uiLabels";

type Block = components["schemas"]["SubscriptionInventoryBlock"];

export function SubscriptionInventoryNotice({ block, previous = false }: { block?: Block | null; previous?: boolean }) {
  if (previous) return <p className="muted" role="status">{block?.reason === "identity_backfill_pending" ? "正在核对剧集编号" : "正在扫描"}，数量取自上次核对{block?.lastCompleteAt ? "（" + dateTimeLabel(block.lastCompleteAt) + "）" : ""}。</p>;
  const assetUrl = block?.rootId ? `/library/assets?root=${encodeURIComponent(block.rootId)}` : "/library/assets";
  return <CardSection aria-label="库存核对">
    <p role="status">{block ? subscriptionInventoryBlockLabels[block.reason] : "库存暂不可用"}</p>
    {block?.lastCompleteAt && <p className="muted">上次完整扫描 {dateTimeLabel(block.lastCompleteAt)}</p>}
    <div className="button-row">
      <Button asChild variant="outline"><Link to={assetUrl}>{block?.reason === "not_configured" ? "登记媒体目录" : "查看扫描与媒体目录"}</Link></Button>
      {block?.reconcileJobId && <Button asChild variant="outline"><Link to={`/jobs/${encodeURIComponent(block.reconcileJobId)}`}>查看等待库存的核对作业</Link></Button>}
    </div>
  </CardSection>;
}
