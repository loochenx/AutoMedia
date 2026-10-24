import type { AsyncJobResponse } from "./types";
import type { paths } from "./generated/api";

/** Route-specific GET result; requests still use the same authenticated wrapper. */
export type ApiGetResponse<Path extends keyof paths> = paths[Path] extends {
  get: { responses: { 200: { content: { "application/json": infer Body } } } };
} ? Body : never;

let csrfToken: string | null = null;
let unauthorizedHandler: (() => void) | null = null;
let jobHandler: ((job: AsyncJobResponse) => void) | null = null;

export function configureApi(options: {
  csrf?: string | null;
  onUnauthorized?: () => void;
  onJob?: (job: AsyncJobResponse) => void;
}) {
  if ("csrf" in options) csrfToken = options.csrf ?? null;
  if (options.onUnauthorized) unauthorizedHandler = options.onUnauthorized;
  if (options.onJob) jobHandler = options.onJob;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function api<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const requestSession = csrfToken;
  const method = (init.method || "GET").toUpperCase();
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (!["GET", "HEAD", "OPTIONS"].includes(method) && csrfToken) {
    headers.set("X-CSRF-Token", csrfToken);
  }
  const response = await fetch(path, {
    ...init,
    headers,
    credentials: "same-origin",
  });
  if (response.status === 401 && requestSession === csrfToken) {
    unauthorizedHandler?.();
  }
  const contentType = response.headers.get("content-type") || "";
  const payload = contentType.includes("application/json")
    ? await response.json()
    : await response.text();
  if (!response.ok) {
    throw new ApiError(
      response.status,
      typeof payload === "object" && typeof payload?.detail === "string"
        ? payload.detail
        : response.status === 422 ? "请求参数无效，请检查填写内容"
        : `请求失败（${response.status}）`,
    );
  }
  if (
    payload &&
    typeof payload === "object" &&
    typeof payload.jobId === "string"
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

export function safeExternalUrl(value?: string | null): string | null {
  if (!value) return null;
  try {
    const url = new URL(value, window.location.origin);
    return ["http:", "https:"].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

export async function copyText(value: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(value);
    return;
  }
  const input = document.createElement("textarea");
  input.value = value;
  input.setAttribute("readonly", "");
  input.style.position = "fixed";
  input.style.opacity = "0";
  document.body.append(input);
  input.select();
  document.execCommand("copy");
  input.remove();
}
