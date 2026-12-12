import { Link, useSearchParams } from "react-router-dom";
import { subscriptionStatusLabels } from "../../uiLabels";
import { listUrl } from "../detailNav";

export function SubscriptionSections({ active }: { active: "list" | "archived" | "gaps" }) {
  const [params] = useSearchParams();
  const listParams = new URLSearchParams(active === "gaps" ? undefined : params);
  if (active === "archived") listParams.delete("status");
  const archivedParams = new URLSearchParams(listParams);
  archivedParams.set("status", "archived");

  return (
    <nav className="module-section-nav" aria-label="订阅分区">
      <Link to={listUrl("/subscriptions", listParams)} aria-current={active === "list" ? "page" : undefined}>订阅列表</Link>
      <Link to={active === "gaps" ? listUrl("/subscriptions/gaps", params) : "/subscriptions/gaps"} aria-current={active === "gaps" ? "page" : undefined}>缺集管理</Link>
      <Link to={listUrl("/subscriptions", archivedParams)} aria-current={active === "archived" ? "page" : undefined}>{subscriptionStatusLabels.archived}</Link>
    </nav>
  );
}
