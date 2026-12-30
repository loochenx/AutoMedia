import { useQuery } from "@tanstack/react-query";
import { api } from "@/api";
import { ErrorState, Loading } from "@/shared/ui";
import type { Drive, Pan115RiskItem } from "@/types";
import { dateTimeLabel, stateLabel } from "@/uiLabels";

// These endpoints read the service's existing evidence, never probe the provider.
export function DriveFacts({configured}: {configured: boolean}) {
  const drives = useQuery({queryKey:["drives"],queryFn:({signal}) => api<Drive[]>("/api/v1/drives",{signal})});
  const risk = useQuery({queryKey:["115-risk"],queryFn:({signal}) => api<Pan115RiskItem[]>("/api/v1/drives/115/risk-status",{signal})});
  if (drives.isLoading || risk.isLoading) return <Loading/>;
  if (drives.error || risk.error) return <ErrorState error={drives.error || risk.error}/>;
  const states = drives.data ?? [];
  const accountPaused=risk.data?.some(r=>r.circuitState && r.circuitState!=="closed");
  return <section aria-label="账号连接状态" className="config-facts">
    <p>登录凭据：{configured ? "已配置" : "未配置"}</p>
    {states.length === 0 && <p>连接状态：{accountPaused?"请求已暂停":"尚无检查记录"}</p>}
    {states.map((d, i) => {
      const proof = d.capabilityCheckedAt;
      const guard = risk.data?.find(r=>r.driveId===d.id);
      const caps = Object.values(d.capabilities ?? {});
      const paused = (guard?.circuitState && guard.circuitState !== "closed") || (d.circuitState && d.circuitState !== "closed") || caps.includes("rate_limited");
      const invalid = d.credentialValid === false || guard?.credentialValid === false || d.capabilities?.account === "invalid";
      const status = paused ? "请求已暂停" : invalid ? "凭据失效" : !proof || !caps.length || caps.every(v=>v==="unknown") ? "尚无检查记录" : caps.every(v=>v==="ok") ? "检查正常" : "查看检查结果";
      return <div key={d.id}><p>{states.length>1 ? (d.name || `账号 ${i+1}`)+" · " : ""}连接状态：{status}</p>
        {proof && <details className="secondary-details"><summary>最近检查 · {dateTimeLabel(proof)}</summary>
          <p>账号：{stateLabel(d.capabilities?.account || "unknown")} · 文件：{stateLabel(d.capabilities?.files || "unknown")} · 目录：{stateLabel(d.capabilities?.folders || "unknown")}</p></details>}</div>;
    })}
  </section>;
}
