import { useQuery } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { api } from "../api";

type DriveState = {
  kind?: string;
  credentialConfigured?: boolean;
  cookieConfigured?: boolean;
  credentialValid?: boolean | null;
  circuitState?: string | null;
  circuitUntil?: string | null;
  circuitRetryAfter?: number | null;
};

type Dashboard = {
  connections?: {
    drives?: DriveState[];
    pan115?: DriveState[];
  };
};

function remainingMinutes(drive: DriveState): number | null {
  if (drive.circuitUntil) {
    const remaining = Date.parse(drive.circuitUntil) - Date.now();
    if (Number.isFinite(remaining) && remaining > 0) {
      return Math.max(1, Math.ceil(remaining / 60_000));
    }
  }
  if (typeof drive.circuitRetryAfter === "number" && drive.circuitRetryAfter > 0) {
    return Math.max(1, Math.ceil(drive.circuitRetryAfter / 60));
  }
  return null;
}

export function ConnectionAlert() {
  const navigate = useNavigate();
  const dashboard = useQuery({
    queryKey: ["dashboard"],
    queryFn: () => api<Dashboard>("/api/v1/dashboard"),
    staleTime: 10_000,
    refetchInterval: () => (document.hidden ? false : 15_000),
    refetchOnWindowFocus: true,
  });

  if (dashboard.isLoading || dashboard.error) return null;
  const connections = dashboard.data?.connections || {};
  const drives = Array.isArray(connections.drives)
    ? connections.drives
    : Array.isArray(connections.pan115)
      ? connections.pan115
      : [];
  const pan115Drives = drives.filter((drive) => !drive.kind || drive.kind === "pan115");
  if (!pan115Drives.length) return null;

  const invalid = pan115Drives.find((drive) => drive.credentialValid === false);
  const circuit = pan115Drives.find(
    (drive) => drive.circuitState && drive.circuitState !== "closed",
  );
  const missing = pan115Drives.find(
    (drive) => !(drive.credentialConfigured ?? drive.cookieConfigured),
  );

  let message = "";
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
    <aside className={`global-alert ${tone}`} role="alert">
      <AlertTriangle size={18} aria-hidden="true" />
      <div>{message}</div>
      <button
        type="button"
        onClick={() => navigate("/config?section=services&tab=115")}
      >
        更新 Cookie
      </button>
    </aside>
  );
}
