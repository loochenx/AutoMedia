import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Info } from "lucide-react";
import { type ReactNode, useState } from "react";
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api } from "../../../api";
import { ReviewNextLink } from "../components/ReviewNextLink";
import { SourceNumberingReview } from "../../episodes/components/SourceNumberingReview";
import { DetailBackLink, Dialog, Empty, ErrorState, Loading, PageHeader } from "../../../shared/ui";
import { decisionHref, decisionOrigin, decisionTarget, readDecision, type Decision } from "../decisionInbox";
import { episodeReviewAction, jobDetailUrl } from "../presentation";
import type { EpisodeWorkView, JobDetail, SubscriptionDetail } from "../../../types";
import { SubscriptionCandidates, TransferFilePicker, fileReviewSuccessMessage } from "../../subscriptions/components/TransferFilePicker";

function isInlineDecision(item: Decision) {
  return item.kind === "media" && (
    (item.reason === "episode_mapping" && Boolean(item.subscriptionId) && item.season != null && Boolean(item.episode))
    || item.reason === "source_choice"
    || item.reason === "original_transfer"
    || item.reason === "original_file"
  );
}

function Numbering({ item, done, proposalToken }: { item: Decision; done: () => void; proposalToken: string | null }) {
  const sub = useQuery({
    queryKey: ["subscription", item.subscriptionId],
    queryFn: ({ signal }) => api<SubscriptionDetail>("/api/v1/subscriptions/" + encodeURIComponent(item.subscriptionId!), { signal }),
  });
  const tmdb = sub.data?.tmdbId;
  const work = useQuery({
    queryKey: ["episode-work", tmdb],
    enabled: !!tmdb,
    queryFn: ({ signal }) => api<EpisodeWorkView>("/api/v1/episode-identities/" + tmdb, { signal }),
  });
  if (sub.error || work.error) return <ErrorState error={sub.error || work.error} />;
  if (sub.isPending || (tmdb && work.isPending)) return <Loading />;
  if (!work.data?.primaryTmdbId) return <Empty>尚未确认主条目，不能确认来源编号</Empty>;
  return (
    <SourceNumberingReview
      tmdbId={work.data.primaryTmdbId}
      readOnly={!work.data.commandsEnabled}
      focus={{
        season: item.season!,
        episode: item.episode!,
        taskId: item.ownerId,
        updatedAt: item.updatedAt,
        episodeId: item.numberingEpisodeId,
        proposalToken,
      }}
      onConfirmed={done}
    />
  );
}

// Inspect the local task first. A bookmark or opening a list row must never
// silently make a provider verification request.
function OriginalTransfer({ item, refresh, complete }: { item: Decision; refresh: () => Promise<void>; complete: (s: string) => void }) {
  const [verify, setVerify] = useState(false);
  const job = useQuery({
    queryKey: ["job", item.id],
    queryFn: ({ signal }) => api<JobDetail>("/api/v1/jobs/" + encodeURIComponent(item.id), { signal }),
  });
  if (job.isPending) return <Loading />;
  if (job.error) return <ErrorState error={job.error} />;
  const data = job.data;
  const action = episodeReviewAction(data);
  const record = <Link className="button-link quiet" to={jobDetailUrl(item.id)}>查看原任务记录</Link>;
  if (data.domainTaskId !== item.ownerId || data.subscriptionId !== item.subscriptionId || action?.code !== "original_request") {
    return (
      <div className="decision-status-card">
        <p role="status">这项待办已有变化。</p>
        <div className="button-row">{record}</div>
      </div>
    );
  }
  if (action.record) {
    return (
      <div className="decision-status-card">
        <p role="status">原请求已有记录，不会重复提交。</p>
        <div className="button-row">{record}</div>
      </div>
    );
  }
  const check = new URL(action.href, "https://local.invalid").searchParams.get("action") === "check-transfer";
  if (check && !verify) {
    return (
      <div className="decision-panel-body">
        <div className="decision-callout">
          <Info size={18} aria-hidden="true" />
          <div>
            <strong>核对原下载目录</strong>
            <p>核对所选任务的原下载目录，不会重新转存。</p>
          </div>
        </div>
        <div className="button-row">
          <button type="button" className="primary" onClick={() => setVerify(true)}>核对原下载目录</button>
          {record}
        </div>
      </div>
    );
  }
  return (
    <TransferFilePicker
      single
      taskId={item.ownerId}
      verify={check && verify}
      onDone={refresh}
      onSelectTask={() => undefined}
      onConfirmed={r => complete(fileReviewSuccessMessage(r))}
    />
  );
}

export function DecisionPage({ modal = false }: { modal?: boolean }) {
  const { decisionId = "" } = useParams();
  return <DecisionContent key={decisionId} id={decisionId} modal={modal} />;
}

function DecisionContent({ id, modal }: { id: string; modal: boolean }) {
  const loc = useLocation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const client = useQueryClient();
  const [receipt, setReceipt] = useState("");
  const back = decisionOrigin(loc.state?.decisionReturn) || decisionOrigin(params.get("returnTo"));
  const result = useQuery({
    queryKey: ["current-decision", id],
    queryFn: ({ signal }) => readDecision(id, signal),
    staleTime: 0,
    refetchOnMount: "always",
    retry: false,
  });
  const refresh = async () => {
    await Promise.all(["decision-inbox", "job-summary", "jobs", "job", "subscriptions", "subscription", "subscription-gaps"].map(key =>
      client.invalidateQueries({ queryKey: [key] })));
  };
  const closeModal = () => {
    const bg = loc.state?.backgroundLocation as { pathname?: string; search?: string } | undefined;
    const fallback = back || (bg?.pathname ? `${bg.pathname}${bg.search || ""}` : "/jobs/inbox");
    navigate(fallback, {
      replace: true,
      state: loc.state?.decisionReturnState ?? (loc.state?.decision?.originId ? { reviewFocus: loc.state.decision.originId } : undefined),
    });
  };

  const navBar = (
    <div className="review-nav-bar">
      {back && <DetailBackLink to={back} state={loc.state?.decisionReturnState}>返回原页面</DetailBackLink>}
      {loc.state?.decision ? <ReviewNextLink inline={modal} /> : !back && <DetailBackLink to="/jobs/inbox">返回待办</DetailBackLink>}
    </div>
  );

  const modalActions = (
    <div className="row-actions">
      {back && <Link className="button-link quiet" to={back} replace state={loc.state?.decisionReturnState}>返回原页面</Link>}
      {loc.state?.decision ? <ReviewNextLink inline compact /> : !back && <Link className="button-link quiet" to="/jobs/inbox" replace>返回待办</Link>}
    </div>
  );

  const wrap = (title: string, body: ReactNode, showHeader = true) => {
    if (modal) {
      return (
        <Dialog
          title={title}
          className="decision-dialog"
          actions={modalActions}
          onClose={closeModal}
        >
          <div className="decision-workbench">{body}</div>
        </Dialog>
      );
    }
    return (
      <div className="decision-page">
        {navBar}
        {showHeader && <PageHeader title={title} />}
        <section className="panel decision-workbench">{body}</section>
      </div>
    );
  };

  if (receipt) {
    return wrap("处理完成", (
      <div className="decision-status-card is-success">
        <div className="decision-status-head">
          <CheckCircle2 size={20} aria-hidden="true" />
          <p role="status">{receipt}</p>
        </div>
        <div className="button-row">
          {id.startsWith("media:") && <Link className="button-link" to={jobDetailUrl(id)}>查看任务结果</Link>}
          {modal ? (
            <button type="button" className="primary" onClick={closeModal}>返回待办列表</button>
          ) : (
            <Link className="button-link primary" to={back || "/jobs/inbox"}>返回待办</Link>
          )}
        </div>
      </div>
    ));
  }

  if (result.isPaused) {
    return wrap("核对待办", <Empty>网络未连接，暂时无法核对这项待办</Empty>);
  }
  if (result.isPending || (!result.isError && !result.isFetchedAfterMount)) {
    return wrap("正在核对待办", <Loading />, false);
  }
  if (result.error) {
    return wrap("无法读取待办", <ErrorState error={result.error} />);
  }

  const item = result.data.items.find(row => row.id === id);
  if (!item) {
    return wrap("待办已结束", (
      <div className="decision-status-card">
        <Empty>这项待办已结束或不再需要处理</Empty>
        <div className="button-row">
          {/^(media|job):/.test(id) && <Link className="button-link" to={jobDetailUrl(id)}>查看任务记录</Link>}
          {modal && <button type="button" className="primary" onClick={closeModal}>关闭</button>}
        </div>
      </div>
    ));
  }

  const scope = loc.state?.decision?.scope === "resources" ? "resources" : "all";
  const target = decisionTarget(item, scope);
  const heading = `${target.action} · ${item.title}`;

  if (params.get("at") && params.get("at") !== item.updatedAt) {
    return wrap(heading, (
      <div className="decision-status-card">
        <p role="status">这项待办已有变化。</p>
        <div className="button-row">
          <Link
            className="button-link primary"
            to={decisionHref(id, item.updatedAt, undefined, back || undefined)}
            replace
            state={loc.state}
          >
            查看最新待办
          </Link>
          {modal && <button type="button" onClick={closeModal}>关闭</button>}
        </div>
      </div>
    ));
  }

  if (isInlineDecision(item)) {
    if (item.reason === "episode_mapping" && item.subscriptionId && item.season != null && item.episode) {
      return wrap(heading, (
        <Numbering
          item={item}
          proposalToken={params.get("proposal")}
          done={() => {
            setReceipt("编号已确认，未提交转存。");
            void refresh();
          }}
        />
      ));
    }
    if (item.reason === "source_choice") {
      return wrap(heading, (
        <SubscriptionCandidates
          taskId={item.ownerId}
          expectedDecisionAt={item.updatedAt}
          onDone={refresh}
          onSelected={() => setReceipt("已选择资源，后续结果可在任务中查看。")}
        />
      ));
    }
    if (item.reason === "original_transfer") {
      return wrap(heading, <OriginalTransfer item={item} refresh={refresh} complete={setReceipt} />);
    }
    if (item.reason === "original_file") {
      return wrap(heading, (
        <TransferFilePicker
          single
          taskId={item.ownerId}
          verify={false}
          onDone={refresh}
          onSelectTask={() => undefined}
          onConfirmed={r => setReceipt(fileReviewSuccessMessage(r))}
        />
      ));
    }
  }

  // Exact run/item/group/entry (or read-only task result), with the domain's same
  // ownership/version checks and single mutation owner. Never open a verify=true provider read.
  const destination = new URL(target.href, "https://app.invalid");
  destination.searchParams.set("pending", id);
  destination.searchParams.set("decisionAt", item.updatedAt);
  if (back) destination.searchParams.set("returnTo", back);
  const nextState = { ...(loc.state || {}), canonicalDecision: id };
  delete nextState.backgroundLocation;
  return <Navigate replace to={destination.pathname + destination.search} state={nextState} />;
}
