import { AlertBanner } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { timedApi } from "../../api";

import type { components } from "../../generated/api";

type DriveState = components["schemas"]["Pan115Connection"];

function remainingMinutes(drive: DriveState): number | null {
  if (drive.circuitUntil) {
    const remaining = Date.parse(drive.circuitUntil) - Date.now();
    if (Number.isFinite(remaining) && remaining > 0) {
      return Math.max(1, Math.ceil(remaining / 60_000));
    }
  }
  return null;
}

export function ConnectionAlert() {
  const navigate = useNavigate();
  const status = useQuery({
    queryKey: ["connection-status"],
    queryFn: ({ signal }) => timedApi<components["schemas"]["ConnectionStatus"]>("/api/v1/system/connections", { signal }),
    staleTime: 10_000,
    refetchInterval: () => document.hidden ? false : 15_000,
    refetchOnWindowFocus: true,
  });

  if (status.isError) {
    return (
      <AlertBanner className="warning" role="alert" aria-label="服务连接状态">
        <AlertTriangle size={18} aria-hidden="true" />
        <div>暂时无法连接服务，正在重试</div>
        <Button variant="outline" type="button" disabled={status.isFetching} onClick={() => void status.refetch()}>
          {status.isFetching ? "连接中…" : "重试连接"}
        </Button>
      </AlertBanner>
    );
  }

  const pan115Drives = status.data?.pan115 ?? [];
  if (!pan115Drives.length) return null;

  const invalid = pan115Drives.find((drive) => drive.credentialValid === false);
  const circuit = pan115Drives.find(
    (drive) => drive.circuitState && drive.circuitState !== "closed",
  );
  const missing = pan115Drives.find(
    (drive) => !drive.credentialConfigured,
  );

  let message: string;
  let tone = "danger";
  if (invalid) {
    message = "115 Cookie 已失效，自动转存与目录检查已暂停";
  } else if (circuit) {
    const minutes = remainingMinutes(circuit);
    message = minutes
      ? `115 请求已暂停，预计 ${minutes} 分钟后恢复`
      : "115 请求已暂停，请稍后重试";
    tone = "warning";
  } else if (missing) {
    message = "尚未配置 115 Cookie，转存与目录检查不可用";
    tone = "warning";
  } else {
    return null;
  }

  return (
    <AlertBanner className={tone} role="alert">
      <AlertTriangle size={18} aria-hidden="true" />
      <div>{message}</div>
      <Button variant="outline"
        type="button"
        onClick={() => navigate("/config?tab=115")}
      >
        更新 Cookie
      </Button>
    </AlertBanner>
  );
}
