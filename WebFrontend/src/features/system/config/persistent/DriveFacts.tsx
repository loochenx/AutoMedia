import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api";
import { ErrorState, Loading } from "@/shared/ui";
import type { Drive, Pan115RiskItem } from "@/types";
import { dateTimeLabel, stateLabel } from "@/uiLabels";

const record = (v: unknown): v is Record<string, unknown> => v !== null && typeof v === "object" && !Array.isArray(v);
const text = (v: unknown) => v == null || typeof v === "string";
function validDrive(row: unknown) {
  return record(row) && typeof row.id === "string" && text(row.name) && text(row.circuitState) && text(row.capabilityCheckedAt)
    && (row.credentialValid == null || typeof row.credentialValid === "boolean")
    && (row.capabilities == null || (record(row.capabilities) && Object.values(row.capabilities).every(v => typeof v === "string")));
}
function validRisk(row: unknown) {
  return record(row) && typeof row.driveId === "string" && text(row.circuitState)
    && (row.credentialValid == null || typeof row.credentialValid === "boolean" || row.credentialValid === 0 || row.credentialValid === 1);
}

// These endpoints read the service's existing evidence, never probe the provider.
export function DriveFacts({configured}: {configured: boolean}) {
  const drives = useQuery({queryKey:["drives"],queryFn:({signal}) => api<Drive[]>("/api/v1/drives",{signal})});
  const risk = useQuery({queryKey:["115-risk"],queryFn:({signal}) => api<Pan115RiskItem[]>("/api/v1/drives/115/risk-status",{signal})});
  if (drives.isLoading || risk.isLoading) return <Loading/>;
  if (drives.error || risk.error) return <ErrorState error={drives.error || risk.error}/>;
  const states = drives.data;
  // Do not turn missing/malformed local status into either "logged out" or
  // "no checks". Keep settings navigation and all other fields intact.
  if (!Array.isArray(states) || !states.every(validDrive) || !Array.isArray(risk.data) || !risk.data.every(validRisk)) {
    return <div role="alert"><p>账号状态数据不完整</p>
      <Button type="button" variant="outline" disabled={drives.isFetching || risk.isFetching}
        onClick={() => { void drives.refetch(); void risk.refetch(); }}>重新读取状态</Button></div>;
  }
  const accountPaused=risk.data?.some(r=>r.circuitState && r.circuitState!=="closed");
  return <section aria-label="账号连接状态" className="config-facts">
    <p>登录凭据：{configured ? "已配置" : "未配置"}</p>
    {states.length === 0 && <p>连接状态：{accountPaused?"请求已暂停":"尚无检查记录"}</p>}
    {states.map((d, i) => {
      const proof = d.capabilityCheckedAt;
      const guard = risk.data?.find(r=>r.driveId===d.id);
      const caps = Object.values(d.capabilities ?? {});
      const paused = (guard?.circuitState && guard.circuitState !== "closed") || (d.circuitState && d.circuitState !== "closed") || caps.includes("rate_limited");
      const invalid = d.credentialValid === false || guard?.credentialValid === false || guard?.credentialValid === 0 || d.capabilities?.account === "invalid";
      const status = paused ? "请求已暂停" : invalid ? "凭据失效" : !proof || !caps.length || caps.every(v=>v==="unknown") ? "尚无检查记录" : caps.every(v=>v==="ok") ? "检查正常" : "查看检查结果";
      return <div key={d.id}><p>{states.length>1 ? (d.name || `账号 ${i+1}`)+" · " : ""}连接状态：{status}</p>
        {proof && <details className="secondary-details"><summary>最近检查 · {dateTimeLabel(proof)}</summary>
          <p>账号：{stateLabel(d.capabilities?.account || "unknown")} · 文件：{stateLabel(d.capabilities?.files || "unknown")} · 目录：{stateLabel(d.capabilities?.folders || "unknown")}</p></details>}</div>;
    })}
  </section>;
}
