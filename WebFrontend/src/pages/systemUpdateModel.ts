import type { SystemUpdateStatus } from "../types";
import { api, ApiError } from "../api";
import { readStored, writeStored } from "../storage";
import { updatePhaseLabel, updateVersionLabel } from "../uiLabels";

export type UpdateRun = NonNullable<SystemUpdateStatus["run"]>;
export type UpdateOperation = "check" | "update" | "policy";
export const updateQueryKey = ["system-updates"];
export const updateStatusFreshMs = 5000;
export const activeUpdatePhases = new Set(["queued", "checking", "pulling", "waiting_idle", "backing_up", "validating", "updating", "restarting", "handing_over", "recovering", "cleaning"]);
export const suiteServices = new Set(["mediaauto", "drivemby-size-relay", "update-controller"]);
export const managedUpdateServices = new Set([...suiteServices, "pansou"]);
export const updateCacheKey = "mediaauto.update-run.v1";
const requestIdPattern = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;
const serviceIds = new Set([...managedUpdateServices, "drivemby-agent"]);
const stepStates = new Set(["pending", "running", "succeeded", "failed", "recovered", "skipped"]);

type SavedRun = { run: UpdateRun; operation?: UpdateOperation };

export function createUpdateRequestId(): string {
  // getRandomValues also works on HTTP NAS origins, where randomUUID is unavailable.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function runOperation(status?: SystemUpdateStatus): UpdateOperation | undefined {
  const details = status?.runDetails;
  return details?.runId === status?.run?.id && details?.operation ? details.operation
    : status?.run?.services.length ? "update" : undefined;
}

export function readSavedRun(): SavedRun | null {
  try {
    const raw = readStored(updateCacheKey);
    if (!raw || raw.length > 4096) return null;
    const value = JSON.parse(raw);
    const run = value?.run;
    if (!run || !requestIdPattern.test(run.id) || !activeUpdatePhases.has(run.phase)
      || !Array.isArray(run.services) || run.services.length > 5 || !run.services.every((id: string) => serviceIds.has(id))
      || !Number.isFinite(Date.parse(run.startedAt)) || Date.now() - Date.parse(run.startedAt) > 86_400_000
      || Date.parse(run.startedAt) - Date.now() > 60_000) return null;
    const steps = (Array.isArray(run.steps) && run.steps.length <= 5
      ? run.steps.filter((step: { service: string; state: string }) => serviceIds.has(step.service) && stepStates.has(step.state))
        .map((step: { service: string; state: string }) => ({ service: step.service, state: step.state })) : []) as NonNullable<UpdateRun["steps"]>;
    return {
      run: { id: run.id, phase: run.phase, services: run.services, startedAt: run.startedAt, steps,
        ...(updateVersionLabel(run.targetVersion) !== "未知版本" ? { targetVersion: run.targetVersion } : {}) },
      ...(["check", "update", "policy"].includes(value.operation) ? { operation: value.operation } : {}),
    };
  } catch {
    return null;
  }
}

export function saveRun(status: SystemUpdateStatus, operation?: UpdateOperation): SavedRun | null {
  const run = status.run;
  if (!run || !activeUpdatePhases.has(run.phase)) {
    writeStored(updateCacheKey, "");
    return null;
  }
  // Cache only workflow facts. Messages, failure details and image references stay on the server.
  const value: SavedRun = {
    run: { id: run.id, phase: run.phase, services: run.services, startedAt: run.startedAt,
      steps: run.steps?.map(step => ({ service: step.service, state: step.state || "pending" })),
      ...(updateVersionLabel(run.targetVersion) !== "未知版本" ? { targetVersion: run.targetVersion } : {}) },
    operation: operation || runOperation(status),
  };
  const raw = JSON.stringify(value);
  if (readStored(updateCacheKey) !== raw) writeStored(updateCacheKey, raw);
  return value;
}

export function runHeading(run: UpdateRun, operation?: UpdateOperation): string {
  if (run.phase === "failed") return operation === "check" ? "检查失败" : operation === "policy" ? "设置失败" : run.services.length ? "更新失败" : "操作失败";
  if (run.phase === "succeeded") return operation === "check" ? "检查完成" : operation === "policy" ? "设置已保存" : run.services.length ? "更新完成" : "已完成";
  return updatePhaseLabel(run.phase);
}

export function elapsedLabel(start: string, clock: number): string {
  const minutes = Math.floor(Math.max(0, clock - Date.parse(start)) / 60_000);
  if (!Number.isFinite(minutes)) return "—";
  if (minutes < 1) return "不足 1 分钟";
  return minutes < 60 ? `${minutes} 分钟` : `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分钟`;
}

export async function fetchUpdateStatus(signal: AbortSignal) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal.addEventListener("abort", abort, { once: true });
  if (signal.aborted) abort();
  const timeout = setTimeout(abort, 8000);
  try {
    return await api<SystemUpdateStatus>("/api/v1/system/updates", { signal: controller.signal });
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new Error("连接中断，请重新连接。", { cause: error });
  } finally {
    clearTimeout(timeout);
    signal.removeEventListener("abort", abort);
  }
}

export type UpdateIntent = { id: string; operation: UpdateOperation; createdAt: number };
const intentKey = "mediaauto.update-intent.v1";
export function readUpdateIntent(): UpdateIntent | null {
  try {
    const raw = readStored(intentKey);
    if (!raw || raw.length > 512) return null;
    const value = JSON.parse(raw);
    return value && requestIdPattern.test(value.id) && ["check", "update", "policy"].includes(value.operation)
      && Number.isFinite(value.createdAt) && Math.abs(Date.now() - value.createdAt) < 86_400_000 ? value : null;
  } catch { return null; }
}
export function saveUpdateIntent(value: UpdateIntent | null) {
  writeStored(intentKey, value ? JSON.stringify(value) : "");
}
