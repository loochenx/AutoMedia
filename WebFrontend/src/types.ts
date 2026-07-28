export type JobState =
  | "queued"
  | "running"
  | "waiting_user"
  | "waiting_retry"
  | "succeeded"
  | "failed"
  | "cancelled";

export interface JobSummary {
  id: string;
  module: "media" | "resources" | "sync" | "system";
  kind: string;
  title: string;
  source: string;
  state: JobState;
  stage?: string;
  progress?: {
    type: "none" | "count" | "steps" | "indeterminate";
    current: number;
    total?: number;
    percent?: number;
    unit?: string;
  };
  updatedAt: string;
  canRetry: boolean;
  canCancel: boolean;
  error?: { code?: string; message?: string };
}

export interface AsyncJobResponse {
  jobId: string;
  state?: string;
  deduplicated?: boolean;
}

export interface CursorPage<T> {
  items: T[];
  nextCursor?: string | null;
  total?: number;
}
