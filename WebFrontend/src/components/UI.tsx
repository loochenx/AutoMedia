import { ArrowLeft } from "lucide-react";
import { type ChangeEvent, type InputHTMLAttributes, type ReactNode, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";

/**
 * Keeps the locally composed value while an IME is active. URL-backed filters
 * otherwise update the route on every partial pinyin change and cancel the
 * composition in mobile browsers.
 */
export function ImeInput({
  value,
  onChange,
  ...props
}: Omit<InputHTMLAttributes<HTMLInputElement>, "value" | "onChange"> & {
  value: string;
  onChange: (event: ChangeEvent<HTMLInputElement>) => void;
}) {
  const composing = useRef(false);
  const [draft, setDraft] = useState(value);

  useEffect(() => {
    if (!composing.current) setDraft(value);
  }, [value]);

  return (
    <input
      {...props}
      value={draft}
      onCompositionStart={() => { composing.current = true; }}
      onCompositionEnd={(event) => {
        composing.current = false;
        setDraft(event.currentTarget.value);
        onChange(event as unknown as ChangeEvent<HTMLInputElement>);
      }}
      onChange={(event) => {
        setDraft(event.target.value);
        if (!composing.current) onChange(event);
      }}
    />
  );
}

export function PageHeader({
  title,
  actions,
}: {
  title: string;
  actions?: ReactNode;
}) {
  return (
    <header className="page-header">
      <div>
        <h1>{title}</h1>
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </header>
  );
}

export function DetailBackLink({ to, children }: { to: string; children: ReactNode }) {
  return (
    <Link className="detail-back" to={to}>
      <ArrowLeft size={15} />{children}
    </Link>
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
