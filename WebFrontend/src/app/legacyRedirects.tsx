import { Navigate, useLocation, useParams } from "react-router-dom";
import { legacyConfigTab } from "../features/system/config/configPaths";

export function LegacyRedirect({ to, query, remove }: { to: string; query?: Record<string, string>; remove?: string | string[] }) {
  const { search, hash, state } = useLocation();
  const params = new URLSearchParams(search);
  const removals = typeof remove === "string" ? [remove] : remove || [];
  for (const key of removals) params.delete(key);
  for (const [key, value] of Object.entries(query || {})) params.set(key, value);
  return <Navigate replace state={state} to={{ pathname: to, search: params.toString(), hash }} />;
}

export function LegacyManageRedirect() {
  const { search, hash, state } = useLocation();
  const params = new URLSearchParams(search);
  if (params.get("view") === "logs") {
    params.delete("view");
    return <Navigate replace state={state} to={{ pathname: "/system/logs", search: params.toString(), hash }} />;
  }
  return <Navigate replace state={state} to={{ pathname: "/system/status", search: params.toString(), hash }} />;
}

export function LegacyConfigurationRedirect({ fallback }: { fallback: string }) {
  const { search, hash, state } = useLocation();
  const params = new URLSearchParams(search);
  const requested = params.get("tab") || (params.get("section") === "runtime" ? "paths" : params.get("section") === "services" ? "115" : null);
  const tab = legacyConfigTab(requested, fallback);
  params.delete("tab");
  params.delete("section");
  return <Navigate replace state={state} to={{ pathname: `/system/config/${encodeURIComponent(tab)}`, search: params.toString(), hash }} />;
}

export function LegacyImportHistoryRedirect() {
  const { previewId = "" } = useParams();
  return <LegacyRedirect to={`/library/import/history/${encodeURIComponent(previewId)}`} />;
}
