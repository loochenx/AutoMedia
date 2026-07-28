import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Play } from "lucide-react";
import { api, post } from "../api";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";

export function AutomationsPage() {
  const client = useQueryClient();
  const plans = useQuery({ queryKey: ["automations"], queryFn: () => api<any[]>("/api/v1/automations") });
  const toggle = async (plan: any) => {
    await api(`/api/v1/automations/${plan.id}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: !plan.enabled, cron: plan.cron }) });
    void client.invalidateQueries({ queryKey: ["automations"] });
  };
  return <><PageHeader eyebrow="SCHEDULES" title="自动化" description="这里只管理执行计划与手动运行；频道白名单归入集成管理。" />{plans.isLoading ? <Loading /> : plans.error ? <ErrorState error={plans.error} /> : !plans.data?.length ? <Empty>暂无自动化计划</Empty> : <section className="media-list">{plans.data.map((plan) => <article className="media-row" key={plan.id}><div className="automation-icon"><Play size={18} /></div><div className="media-main"><div><strong>{plan.name || plan.id}</strong><p>{plan.cron} · 下次 {plan.nextRunAt || "未计划"}</p></div><Status value={plan.enabled ? "ok" : "cancelled"} label={plan.enabled ? "已启用" : "已停用"} /><button onClick={() => void toggle(plan)}>{plan.enabled ? "停用" : "启用"}</button><button className="primary" onClick={() => void post(`/api/v1/automations/${plan.id}/run`)}><Play size={15} />立即运行</button></div></article>)}</section>}</>;
}
