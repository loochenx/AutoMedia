import type { AsyncJobResponse } from "./types";

let csrfToken: string | null = null;
let unauthorizedHandler: (() => void) | null = null;
let jobHandler: ((job: AsyncJobResponse, reviewScope?: string) => void) | null = null;

export function configureApi(options: {
  csrf?: string | null;
  onUnauthorized?: () => void;
  onJob?: ((job: AsyncJobResponse, reviewScope?: string) => void) | null;
}) {
  if ("csrf" in options) csrfToken = options.csrf ?? null;
  if (options.onUnauthorized) unauthorizedHandler = options.onUnauthorized;
  if ("onJob" in options) jobHandler = options.onJob ?? null;
}

// File-review commands deliberately bypass automatic job tracking. Only the
// live read-proof of the exact source/target invokes this in the same session.
export function trackVerifiedReviewJob(jobId: string, scope: string): boolean {
  if (!csrfToken || !jobHandler || !/^media:[a-zA-Z0-9_-]{1,128}$/.test(jobId) || !/^[a-f0-9]{64}$/.test(scope)) return false;
  jobHandler({ jobId }, scope);
  return true;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public retryAfterMs: number | null = null,
    public reviewRejection: unknown = null,
  ) {
    super(message);
  }
}

function retryAfter(value: string | null): number | null {
  if (!value) return null;
  if (/^\d+$/.test(value.trim())) return Math.min(Number.MAX_SAFE_INTEGER, Number(value) * 1000);
  const instant = Date.parse(value);
  return Number.isFinite(instant) ? Math.max(0, instant - Date.now()) : null;
}

export async function api<T>(
  path: string,
  init: RequestInit = {},
  canTrackJob?: (payload: T) => boolean,
): Promise<T> {
  const requestSession = csrfToken;
  const method = (init.method || "GET").toUpperCase();
  const mutation = !["GET", "HEAD", "OPTIONS"].includes(method);
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (mutation && csrfToken) {
    headers.set("X-CSRF-Token", csrfToken);
  }
  const response = await fetch(path, {
    ...init,
    headers,
    credentials: "same-origin",
  });
  if (response.status === 401 && requestSession !== null && requestSession === csrfToken && path !== "/api/v1/auth/login") {
    unauthorizedHandler?.();
  }
  const contentType = response.headers.get("content-type") || "";
  const payload = contentType.includes("application/json")
    ? await response.json()
    : await response.text();
  if (!response.ok) {
    if (response.status === 403 && payload?.detail === "CSRF 校验失败" && requestSession === csrfToken) {
      window.dispatchEvent(new Event("automedia:refresh-session"));
    }
    throw new ApiError(
      response.status,
      typeof payload === "object" && typeof payload?.detail === "string"
        ? payload.detail
        : response.status === 422 ? "请求参数无效，请检查填写内容"
        : `请求失败（${response.status}）`,
      retryAfter(response.headers.get("Retry-After")),
      contentType.includes("application/json") && typeof payload?.detail === "string" ? payload.reviewRejection : null,
    );
  }
  if (requestSession && requestSession !== csrfToken) throw new Error("会话已变更");
  if (
    mutation && requestSession === csrfToken && payload &&
    typeof payload === "object" &&
    typeof payload.jobId === "string" && payload.jobId.length > 0 && (!canTrackJob || canTrackJob(payload))
  ) {
    jobHandler?.(payload as AsyncJobResponse);
  }
  return payload as T;
}

export const post = <T>(path: string, body?: unknown) =>
  api<T>(path, {
    method: "POST",
    body: body === undefined ? undefined : JSON.stringify(body),
  });

export const patch = <T>(path: string, body: unknown) =>
  api<T>(path, { method: "PATCH", body: JSON.stringify(body) });

export async function timedApi<T>(path: string, init: RequestInit = {}, timeoutMs = 8000): Promise<T> {
  const controller = new AbortController();
  const parent = init.signal;
  const abort = () => controller.abort();
  parent?.addEventListener("abort", abort, { once: true });
  if (parent?.aborted) abort();
  let timedOut = false;
  const timeout = setTimeout(() => {
    timedOut = true;
    abort();
  }, timeoutMs);
  try {
    return await api<T>(path, { ...init, signal: controller.signal });
  } catch (error) {
    if (timedOut && !parent?.aborted) throw new Error("请求超时，请稍后重试", { cause: error });
    throw error;
  } finally {
    clearTimeout(timeout);
    parent?.removeEventListener("abort", abort);
  }
}

export function safeExternalUrl(value?: string | null): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

export async function copyText(value: string): Promise<void> {
  if (!value) throw new Error("没有可复制的链接");
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      return;
    } catch { /* A browser may offer the API but deny clipboard access. */ }
  }
  const previous = document.activeElement;
  const input = document.createElement("textarea");
  input.value = value;
  input.setAttribute("readonly", "");
  input.style.position = "fixed";
  input.style.opacity = "0";
  (previous?.closest("dialog[open]") || document.body).append(input);
  try {
    input.select();
    if (document.execCommand("copy")) return;
  } catch { /* Some browsers do not support the fallback. */ }
  finally {
    input.remove();
    if (previous instanceof HTMLElement) previous.focus({ preventScroll: true });
  }
  throw new Error("复制失败，请手动复制链接");
}
