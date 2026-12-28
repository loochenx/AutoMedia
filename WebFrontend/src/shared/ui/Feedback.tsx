import { Alert } from "@/components/ui/alert";
import { LoaderCircle } from "lucide-react";
import type { ReactNode } from "react";

export function Empty({ children, hint, action }: { children: ReactNode; hint?: ReactNode; action?: ReactNode }) {
  return (
    <div data-slot="empty" className="empty">
      <div>
        {children}
        {hint && <p className="empty-hint">{hint}</p>}
        {action && <div className="empty-action">{action}</div>}
      </div>
    </div>
  );
}

export function Loading({ children, role }: { children?: ReactNode; role?: "status" }) {
  return <div data-slot="loading" className="empty loading-state" aria-live="polite" role={role}>
    <div><LoaderCircle size={18} aria-hidden="true" /><span>{children || "正在加载…"}</span></div>
  </div>;
}

export function ErrorState({ error, action }: { error: unknown; action?: ReactNode }) {
  return (
    <Alert tone="error" className="empty error">
      {error instanceof Error ? error.message : "加载失败"}
      {action && <div className="empty-action">{action}</div>}
    </Alert>
  );
}

export function ActionNotice({
  feedback,
}: {
  feedback?: { tone: "success" | "error" | "warning"; message: string } | null;
}) {
  if (!feedback) return null;
  return (
    <Alert tone={feedback.tone} className={`action-notice ${feedback.tone}`} role="status" aria-live="polite">
      {feedback.message}
    </Alert>
  );
}
