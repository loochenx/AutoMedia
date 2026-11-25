import { useEffect, useRef, useState } from "react";
import { api, post } from "../../api";
import { useActionFeedback } from "../../hooks";
import type { Pan115QrCookieResult, Pan115QrStatus, Pan115QrToken } from "../../types";

export const qrApps = [
  ["web", "Web（推荐）"],
  ["tv", "TV"],
  ["android", "Android"],
  ["ios", "iOS"],
  ["windows", "Windows"],
  ["mac", "macOS"],
  ["linux", "Linux"],
] as const;

export function qrStatusLabel(value?: string) {
  return ({
    pending: "等待扫码",
    scanning: "正在扫码",
    confirmed: "已确认，正在获取凭证",
    expired: "二维码已过期",
    failed: "扫码失败",
  } as Record<string, string>)[value || ""] || "等待扫码";
}

export function usePan115QrLogin({
  driveId,
  name,
  loginApp,
  successFallback,
  onDone,
}: {
  driveId: string | null;
  name: string;
  loginApp: string;
  successFallback: string;
  onDone: () => void;
}) {
  const action = useActionFeedback();
  const [qr, setQr] = useState<Pan115QrToken | null>(null);
  const [status, setStatus] = useState("");
  const [qrImageError, setQrImageError] = useState("");
  const completed = useRef(onDone);
  useEffect(() => { completed.current = onDone; }, [onDone]);

  useEffect(() => {
    if (!qr) return;
    let stopped = false;
    let exchanged = false;
    let timer: number | undefined;
    const poll = async () => {
      const query = `uid=${encodeURIComponent(qr.uid)}&time=${encodeURIComponent(qr.time)}&sign=${encodeURIComponent(qr.sign)}&app=${encodeURIComponent(qr.app || loginApp)}`;
      try {
        const state = await api<Pan115QrStatus>(`/api/v1/drives/115/qrcode/status?${query}`);
        if (stopped) return;
        setStatus(state.message || qrStatusLabel(state.status));
        if (state.status === "expired" || state.status === "failed") {
          stopped = true;
          setQr(null);
          return;
        }
        if (state.status === "confirmed" && !exchanged) {
          exchanged = true;
          const result = await post<Pan115QrCookieResult>("/api/v1/drives/115/qrcode/cookie", {
            driveId,
            name: name.trim() || "115 网盘",
            app: qr.app || loginApp,
            uid: qr.uid,
            time: qr.time,
            sign: qr.sign,
          });
          if (!stopped) {
            setStatus(result.message || successFallback);
            setQr(null);
            stopped = true;
            completed.current();
          }
        }
      } catch (reason) {
        if (!stopped) {
          setStatus(reason instanceof Error ? reason.message : "扫码状态查询失败");
          if (exchanged) {
            stopped = true;
            setQr(null);
          }
        }
      } finally {
        if (!stopped) timer = window.setTimeout(() => void poll(), 3000);
      }
    };
    void poll();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [driveId, loginApp, name, qr, successFallback]);

  const start = () => void action.run(async () => {
    const token = await api<Pan115QrToken>(`/api/v1/drives/115/qrcode/token?app=${encodeURIComponent(loginApp)}`);
    setQrImageError("");
    setQr(token);
    setStatus("请使用 115 App 扫码并确认");
    return token;
  });

  const qrUrl = qr?.uid
    ? `/api/v1/drives/115/qrcode/image?uid=${encodeURIComponent(qr.uid)}&app=${encodeURIComponent(qr.app || loginApp)}`
    : "";

  const handleImageError = () => {
    setQr(null);
    setStatus("二维码加载失败，请重新生成");
  };

  const handleImageLoad = () => setQrImageError("");

  return {
    action,
    qr,
    qrUrl,
    status,
    qrImageError,
    scanning: Boolean(qr),
    start,
    handleImageError,
    handleImageLoad,
  };
}

export function Pan115QrBox({
  qrUrl,
  alt,
  status,
  qrImageError,
  onError,
  onLoad,
}: {
  qrUrl: string;
  alt: string;
  status: string;
  qrImageError: string;
  onError: () => void;
  onLoad: () => void;
}) {
  if (!qrUrl) {
    return status ? <span className="muted">{status}</span> : null;
  }
  return (
    <div className="qr-login">
      <img src={qrUrl} alt={alt} onError={onError} onLoad={onLoad} />
      <span className="muted">{status}</span>
      {qrImageError && <span className="error-text">{qrImageError}</span>}
    </div>
  );
}
