import { useLayoutEffect, useRef, useState } from "react";
import { useQueryClient, type QueryKey, type UseQueryResult } from "@tanstack/react-query";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ApiError } from "../../api";
import { ErrorState } from "./Feedback";

function isTransientReadFailure(error: unknown) {
  // fetch rejects on a network failure; a session change, validation error or
  // malformed payload is NOT permission to show the previous data.
  return error instanceof TypeError || (error instanceof ApiError && (
    [408, 425, 429].includes(error.status) || (error.status >= 500 && error.status < 600)
  ));
}

type ReadResult<T> = Pick<UseQueryResult<T>, "data" | "status" | "error" | "isPlaceholderData" | "isFetching" | "refetch">;

// No second data cache: only remember whether this mounted view saw a successful
// read of this exact scope. Once forbidden/not found, a subsequent 503 cannot
// resurrect React Query's retained data. Remounting or changing scope fails closed.
export function useListReadRecovery<T>(query: ReadResult<T>, queryKey: QueryKey, scopeReady = true, scope = JSON.stringify(queryKey)) {
  const client = useQueryClient();
  // React Query intentionally retains data after a refetch error. A denial or
  // disappeared record is not stale-while-revalidate: erase the payload but
  // preserve the error/observer (removing the whole active query loses its
  // manual retry state). A newer successful response must never be overwritten.
  useLayoutEffect(() => {
    if (!query.error || isTransientReadFailure(query.error)) return;
    const record = client.getQueryCache().find({queryKey, exact:true});
    if (record?.state.status === "error" && record.state.error === query.error && record.state.data !== undefined) {
      record.setState({data:undefined, dataUpdatedAt:0});
    }
  }, [client, queryKey, query.error]);
  const [seen, setSeen] = useState<string | null>(null);
  const available = scopeReady && !query.isPlaceholderData && query.data !== undefined;
  const fresh = available && query.status === "success";
  const stale = available && seen === scope && query.status === "error" && isTransientReadFailure(query.error);
  const nextSeen = fresh || stale ? scope : null;
  if (seen !== nextSeen) setSeen(nextSeen);
  return {
    data: fresh || stale ? query.data : undefined,
    stale,
    busy: query.isFetching,
    loading: !scopeReady || query.status === "pending",
    error: scopeReady ? query.error : null,
    retry: () => { void query.refetch({ cancelRefetch: false }); },
  };
}

type Notice = Pick<ReturnType<typeof useListReadRecovery>, "stale" | "busy" | "loading" | "error" | "retry">;
export function ListReadNotice({ read }: { read: Notice }) {
  const target = useRef<HTMLSpanElement>(null);
  const requested = useRef(false);
  useLayoutEffect(() => {
    if (read.error || read.loading || read.busy || !requested.current) return;
    requested.current = false;
    if (document.activeElement === document.body) target.current?.focus({ preventScroll: true });
  }, [read.error, read.loading, read.busy]);
  if (!read.error) return <span className="sr-only" tabIndex={-1} ref={target}>{requested.current && !read.loading && !read.busy ? "已更新" : ""}</span>;
  const retry = <Button variant="outline" type="button" aria-disabled={read.busy}
    onClick={() => { if (!read.busy) { requested.current = true; read.retry(); } }}>重试</Button>;
  return read.stale
    ? <Alert tone="warning" role="status" className="flex flex-wrap items-center gap-2">更新失败，显示上次结果{retry}</Alert>
    : <ErrorState error={read.error} action={retry} />;
}
