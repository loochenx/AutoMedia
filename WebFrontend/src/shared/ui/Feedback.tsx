import { LoaderCircle } from "lucide-react";
import type { ReactNode } from "react";

export function Empty({ children, hint, action }: { children: ReactNode; hint?: ReactNode; action?: ReactNode }) {
  return (
    <div className="empty">
      <div>
        {children}
        {hint && <p className="empty-hint">{hint}</p>}
        {action && <div className="empty-action">{action}</div>}
      </div>
    </div>
  );
}

export function Loading({ children }: { children?: ReactNode }) {
  return <div className="empty loading-state" aria-live="polite">
    <div><LoaderCircle size={18} aria-hidden="true" /><span>{children || "正在加载…"}</span></div>
  </div>;
}

export function ErrorState({ error }: { error: unknown }) {
  return (
    <div className="empty error" role="alert">
      {error instanceof Error ? error.message : "加载失败"}
    </div>
  );
}

export function ActionNotice({
  feedback,
}: {
  feedback?: { tone: "success" | "error" | "warning"; message: string } | null;
}) {
  if (!feedback) return null;
  return (
    <p className={`action-notice ${feedback.tone}`} role="status" aria-live="polite">
      {feedback.message}
    </p>
  );
}
