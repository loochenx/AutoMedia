import { Card } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { ArrowLeft } from "lucide-react";
import type { ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";
import { posterReturnKey } from "../components/posterReturn";

export function DetailBackLink({
  to,
  children,
  state: extraState,
  replace,
}: {
  to: string;
  children: ReactNode;
  state?: Record<string, unknown>;
  replace?: boolean;
}) {
  const { state } = useLocation();
  const key = posterReturnKey(state, to);
  const merged = key || extraState ? { ...(extraState || {}), ...(key ? { posterReturnKey: key } : {}) } : undefined;
  return (
    <Link className="detail-back" to={to} replace={replace} state={merged}>
      <ArrowLeft size={15} />{children}
    </Link>
  );
}

export function Stat({
  label,
  value,
  hint,
  tone,
  icon,
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  tone?: "danger" | "warning" | "success";
  icon?: ReactNode;
}) {
  return (
    <Card className={`stat ${tone || ""}`}>
      {icon && <span className="stat-icon" aria-hidden="true">{icon}</span>}
      <span className="stat-label">{label}</span>
      <strong>{value}</strong>
      {hint && <small>{hint}</small>}
    </Card>
  );
}

export function Status({ value, label }: { value: string; label?: string }) {
  return <Badge variant="secondary" className={`status status-${value}`}>{label || value}</Badge>;
}
