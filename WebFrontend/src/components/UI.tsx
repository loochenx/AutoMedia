import type { ReactNode } from "react";

export function PageHeader({
  eyebrow,
  title,
  description,
  actions,
}: {
  eyebrow?: string;
  title: string;
  description?: string;
  actions?: ReactNode;
}) {
  return (
    <header className="page-header">
      <div>
        {eyebrow && <p className="eyebrow">{eyebrow}</p>}
        <h1>{title}</h1>
        {description && <p className="muted">{description}</p>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </header>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export function Loading() {
  return <div className="empty">正在加载…</div>;
}

export function ErrorState({ error }: { error: unknown }) {
  return (
    <div className="empty error">
      {error instanceof Error ? error.message : "加载失败"}
    </div>
  );
}

export function ActionNotice({
  feedback,
}: {
  feedback?: { tone: "success" | "error"; message: string } | null;
}) {
  if (!feedback) return null;
  return (
    <p className={`action-notice ${feedback.tone}`} role="status" aria-live="polite">
      {feedback.message}
    </p>
  );
}

export function Stat({
  label,
  value,
  tone,
}: {
  label: string;
  value: ReactNode;
  tone?: "danger" | "warning" | "success";
}) {
  return (
    <article className={`stat ${tone || ""}`}>
      <span>{label}</span>
      <strong>{value}</strong>
    </article>
  );
}

export function Status({ value, label }: { value: string; label?: string }) {
  return <span className={`status status-${value}`}>{label || value}</span>;
}
