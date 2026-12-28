import { Button } from "@/components/ui/button";
import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { DetailBackLink } from "../../../shared/ui";
import { decisionHref, decisionOrigin, decisionPage, decisionTarget, type Decision, type DecisionContext } from "../decisionInbox";

type ReviewNavigation = { jobSearch?: string; reviewTrail?: unknown; decision?: DecisionContext; backgroundLocation?: unknown };

function reviewPath(value: unknown): value is string {
  if (typeof value !== "string" || value.length > 1200 || !value.startsWith("/") || value.includes("\\")) return false;
  try {
    const url = new URL(value, "https://internal.invalid");
    if (url.origin !== "https://internal.invalid" || url.hash) return false;
    // These routes only load the review, never submit an action.
    return url.pathname === "/library/upgrades" || /^\/(jobs|subscriptions)\/[a-zA-Z0-9%_:-]+$/.test(url.pathname);
  } catch {
    return false;
  }
}

function opensInModal(item: Decision) {
  return item.kind === "media" && (
    (item.reason === "episode_mapping" && Boolean(item.subscriptionId) && item.season != null && Boolean(item.episode))
    || item.reason === "source_choice"
    || item.reason === "original_transfer"
    || item.reason === "original_file"
  );
}

export function ReviewNextLink({ inline = false, compact = false }: { inline?: boolean; compact?: boolean } = {}) {
  const location = useLocation();
  const state = location.state as (ReviewNavigation & { decisionReturn?: unknown; decisionReturnState?: unknown }) | null;
  const d = state?.decision;
  if (d && (d.scope === "all" || d.scope === "resources") && typeof d.cursor === "string" && d.cursor.length <= 768) {
    return (
      <DecisionNext
        key={d.cursor}
        context={d}
        search={state?.jobSearch || ""}
        backgroundLocation={state?.backgroundLocation}
        inline={inline}
        compact={compact}
      />
    );
  }
  if (!Array.isArray(state?.reviewTrail)) {
    if (!new URLSearchParams(location.search).has("pending")) return null;
    const b = decisionOrigin(state?.decisionReturn) || decisionOrigin(new URLSearchParams(location.search).get("returnTo"));
    return b
      ? <DetailBackLink to={b}>返回原页面</DetailBackLink>
      : <DetailBackLink to="/jobs/inbox">返回待办</DetailBackLink>;
  }
  const remaining = state.reviewTrail.slice(0, 50).filter(reviewPath);
  const [next, ...tail] = remaining;
  return next ? (
    <div className="review-nav-bar">
      <Button asChild variant="ghost"><Link to={next} state={{ jobSearch: state.jobSearch, reviewTrail: tail }}>下一项</Link></Button>
    </div>
  ) : null;
}

function DecisionNext({
  context,
  search,
  backgroundLocation,
  inline,
  compact,
}: {
  context: DecisionContext;
  search: string;
  backgroundLocation?: unknown;
  inline: boolean;
  compact: boolean;
}) {
  const navigate = useNavigate();
  const [status, setStatus] = useState<"idle" | "loading" | "done" | "error">("idle");
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);
  const path = context.inboxPath === "/jobs/inbox" ? "/jobs/inbox" : "/jobs";
  const backParams = new URLSearchParams(search || (path === "/jobs" ? "state=attention" : ""));
  const cursor = context.previousCursor || context.pageCursor;
  if (cursor) backParams.set("after", cursor);
  if (context.scope === "resources") {
    backParams.set("scope", "resources");
    if (path === "/jobs") backParams.set("state", "attention");
  }
  const back = path + (backParams.size ? "?" + backParams : "");
  const next = async () => {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setStatus("loading");
    try {
      const page = await decisionPage(context.scope, context.cursor, 1, controller.signal);
      if (controller.signal.aborted) return;
      const item = page.items[0];
      if (!item) {
        setStatus("done");
        return;
      }
      // The global draft guard can keep this screen mounted if the user stays.
      setStatus("idle");
      const keepModal = Boolean(backgroundLocation && context.canonical && opensInModal(item));
      const nextReturn = new URLSearchParams(backParams);
      nextReturn.set("after", context.cursor);
      navigate(
        item.kind==="wash"?decisionHref(item.id,item.updatedAt,undefined,back,item.ownerId):context.canonical ? decisionHref(item.id, item.updatedAt) : decisionTarget(item, context.scope).href,
        {
          replace: inline && keepModal,
          state: {
            jobSearch: search,
            ...(keepModal ? {
              backgroundLocation, decisionReturn: path + "?" + nextReturn,
              decisionReturnState: { reviewFocus: item.id, reviewFocusExact: true },
            } : {}),
            decision: {
              canonical: context.canonical,
              inboxPath: context.inboxPath,
              scope: context.scope,
              cursor: item.cursor,
              originId: item.id,
              previousCursor: context.cursor,
              hasMore: !!page.nextCursor,
            },
          },
        },
      );
    } catch {
      if (!controller.signal.aborted) setStatus("error");
    } finally {
      request.current = null;
    }
  };
  return (
    <div className={compact ? "row-actions" : "review-nav-bar"}>
      {compact ? (
        <Button asChild variant="ghost"><Link to={back} replace state={{ reviewFocus: context.originId, reviewFocusExact: true }}>返回待办</Link></Button>
      ) : (
        <DetailBackLink to={back} state={{ reviewFocus: context.originId, reviewFocusExact: true }}>返回待办</DetailBackLink>
      )}
      {context.hasMore && status !== "done" && (
        <Button variant={compact ? "ghost" : "outline"} type="button" disabled={status === "loading"} onClick={() => void next()}>
          {status === "loading" ? "正在查找…" : "下一项"}
        </Button>
      )}
      {status === "error" && <span className="muted" role="alert">未能读取下一项，可重试。</span>}
      {status === "done" && <span className="muted" role="status">后面没有待办了</span>}
    </div>
  );
}
