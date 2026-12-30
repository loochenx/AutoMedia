import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { WashDecisionPage } from "../../upgrades/workspace/WashDecisionPage";
import { useLatestMutation } from "../../../shared/useLatestMutation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Info } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { episodeCode } from "../../../uiLabels";
import { ApiError, api } from "../../../api";
import { ReviewNextLink } from "../components/ReviewNextLink";
import { SourceNumberingReview } from "../../episodes/components/SourceNumberingReview";
import { TransferRecord } from "../components/TransferRecord";
import { useActionFeedback } from "../../../hooks";
import { ActionNotice, DetailBackLink, Dialog, Empty, ErrorState, Loading, PageHeader } from "../../../shared/ui";
import { decisionHref, decisionOrigin, decisionTarget, readDecision, type Decision } from "../decisionInbox";
import { fileReviewSuccessMessage, mediaReceiptId } from "../fileReviewReceipt";
import { useVerifiedFileReceipt, type ScopedFileReceipt } from "../fileReviewState";
import { PriorFileRecord } from "../components/PriorFileRecord";
import { episodeReviewAction, isPriorFileJob, jobDetailUrl } from "../presentation";
import type { EpisodeWorkView, JobDetail, SubscriptionDetail } from "../../../types";
import { SubscriptionCandidates, TransferFilePicker } from "../../subscriptions/components/TransferFilePicker";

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
function OriginalTransfer({ item, refresh, complete }: { item: Decision; refresh: () => Promise<void>; complete: (r: ScopedFileReceipt) => void }) {
  const [verify, setVerify] = useState(false);
  const feedback = useActionFeedback();
  const location = useLocation();
  const job = useQuery({
    queryKey: ["job", item.id],
    queryFn: ({ signal }) => api<JobDetail>("/api/v1/jobs/" + encodeURIComponent(item.id), { signal }),
  });
  if (job.isPending) return <Loading />;
  if (job.error) return <ErrorState error={job.error} />;
  const data = job.data;
  const action = episodeReviewAction(data);
  const record = <Button asChild variant="ghost"><Link to={jobDetailUrl(item.id)}
    state={{ jobSearch: location.state?.jobSearch, decision: location.state?.decision,
      decisionReturn: location.state?.decisionReturn || decisionOrigin(new URLSearchParams(location.search).get("returnTo")),
      decisionReturnState: location.state?.decisionReturnState }}>查看任务详情</Link></Button>;
  if (data.id !== item.id || data.domainTaskId !== item.ownerId || data.subscriptionId !== item.subscriptionId ||
    (item.episode != null && data.episode !== item.episode) || (item.season != null && data.season !== item.season) ||
    (!isPriorFileJob(data) && action?.code !== "original_request")) {
    return (
      <div className="decision-status-card">
        <p role="status">这项待办已有变化。</p>
        <div className="button-row">{record}</div>
      </div>
    );
  }
  if (isPriorFileJob(data) || item.transferReview === "prior_download") return <div className="decision-panel-body"><PriorFileRecord taskId={item.ownerId} />{record}</div>;
  if (!action) return record;
  if (action.record) {
    return (
      <div className="decision-panel-body">
        <TransferRecord job={data} />
        <div className="button-row">
          <Button variant="outline" type="button" disabled={job.isFetching || feedback.busy}
            onClick={() => void feedback.run(() => job.refetch({ throwOnError: true }), "已刷新本地记录")}>
            刷新本地记录
          </Button>
          {record}
        </div>
        <ActionNotice feedback={feedback.feedback} />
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
            <strong>等待 115 返回结果已超时</strong>
            <p>检查 115 原下载目录里有没有本集文件。检查结果仅供核对。</p>
            <p className="muted">只读取文件列表，不会重新转存或修改文件。</p>
          </div>
        </div>
        <div className="button-row">
          <Button variant="default" type="button" onClick={() => setVerify(true)}>查询 115 目录</Button>
          {record}
        </div>
      </div>
    );
  }
  return (
    <TransferFilePicker
      single
      taskId={item.ownerId}
      coordinate={{subscriptionId:item.subscriptionId || "",season:item.season ?? 0,episode:item.episode ?? 0}}
      verify={check && verify}
      onDone={refresh}
      onSelectTask={() => undefined}
      onConfirmed={complete}
    />
  );
}

export function DecisionPage({ modal = false }: { modal?: boolean }) {
  const { decisionId = "" } = useParams();
  return decisionId.startsWith("wash:")?<WashDecisionPage key={decisionId} id={decisionId} modal={modal}/>:<DecisionContent key={decisionId} id={decisionId} modal={modal} />;
}

function DecisionContent({ id, modal }: { id: string; modal: boolean }) {
  const loc = useLocation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const client = useQueryClient();
  const [receipt, setReceipt] = useState("");
  const saved = loc.state?.fileReviewReceipt?.source === id ? loc.state.fileReviewReceipt : null;
  const fileResult = useVerifiedFileReceipt(saved);
  const fileReceipt = fileResult.verified;
  const completeFile = (r: ScopedFileReceipt) => {
    if (r.source !== id) return;
    navigate(loc.pathname + loc.search, { replace: true,
      state: { ...loc.state, fileReviewReceipt: r } });
  };
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const choiceKey = ["select-candidate", id.startsWith("media:") ? id.slice(6) : null];
  const submitting = !!useLatestMutation({ mutationKey: choiceKey, status: "pending" });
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

  const returnLabel = back?.startsWith("/subscriptions/gaps") ? "返回缺集"
    : back?.startsWith("/subscriptions") ? "返回订阅" : back && !back.startsWith("/jobs") ? "返回原页面" : "返回待办";
  const navigation = !submitting && (loc.state?.decision ? <ReviewNextLink inline={modal} compact={modal} /> : modal ? (
    <Button asChild variant="ghost"><Link to={back || "/jobs/inbox"} replace state={loc.state?.decisionReturnState}>{returnLabel}</Link></Button>
  ) : (
    <DetailBackLink to={back || "/jobs/inbox"} state={loc.state?.decisionReturnState}>{returnLabel}</DetailBackLink>
  ));
  const navBar = <div className="review-nav-bar">{navigation}</div>;
  const modalActions = <div className="row-actions">{navigation}</div>;
  const version = params.get("at") || result.data?.items.find(row => row.id === id)?.updatedAt;
  const selected = useLatestMutation({ mutationKey: [...choiceKey, version], exact: true })?.status === "success";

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
        <CardSection className="decision-workbench">{body}</CardSection>
      </div>
    );
  };

  if (fileResult.receipt && !fileReceipt) return wrap("核对提交结果", fileResult.reading
    ? <Loading /> : <div><p role="status">暂时无法核对提交结果。重新读取不会重复提交。</p>
      <Button variant="outline" onClick={() => void fileResult.retry()}>重新读取</Button></div>);
  if (receipt || selected || fileReceipt) {
    const resultId = fileReceipt ? fileReceipt.jobId : id;
    const inbox = loc.state?.decision;
    const parent = back?.startsWith("/subscriptions/gaps") ? {
      ...loc.state?.decisionReturnState, gapSearch: new URL(back, "https://local.invalid").searchParams.toString(),
    } : back?.startsWith("/subscriptions/") ? {
      subscriptionBack: back, subscriptionParentState: loc.state?.decisionReturnState,
    } : inbox ? {
      inboxReturn: { ...inbox, originId: id, search: loc.state?.jobSearch },
    } : loc.state?.decisionReturnState;
    const resultState = fileReceipt ? {
      fileReceiptOrigin: { receipt: fileReceipt, parent },
    } : parent;
    return wrap(fileReceipt ? "提交结果" : "处理完成", (
      <div className="decision-status-card is-success">
        <div className="decision-status-head">
          <CheckCircle2 size={20} aria-hidden="true" />
          <p role="status">{fileReceipt ? fileReviewSuccessMessage(fileReceipt.kind) : receipt || "已选择资源，后续结果可在任务中查看。"}</p>
        </div>
        <div className="button-row">
          {mediaReceiptId(resultId) && <Button asChild variant="outline"><Link to={jobDetailUrl(resultId)} state={resultState}>查看任务结果</Link></Button>}
          {fileReceipt && !resultId && <p role="status">未返回新任务编号。</p>}
        </div>
      </div>
    ));
  }

  if (submitting) return wrap("选择资源", <p role="status">正在提交选源，请等待结果…</p>);
  if (result.isPaused) {
    return wrap("核对待办", <Empty>网络未连接，暂时无法核对这项待办</Empty>);
  }
  if (result.isPending || (!result.isError && !result.isFetchedAfterMount)) {
    return wrap("正在核对待办", <Loading />, false);
  }
  const noDecision = result.error instanceof ApiError && result.error.status === 404;
  if (result.error && !noDecision) {
    return wrap("无法读取待办", <ErrorState error={result.error} />);
  }

  const item = noDecision ? undefined : result.data?.items.find(row => row.id === id);
  if (!item) {
    return wrap("待办已结束", (
      <div className="decision-status-card">
        <Empty>这项待办已结束或不再需要处理</Empty>
        <div className="button-row">
          {id.startsWith("transfer:") && id.length > 9 && <Button asChild variant="outline"><Link to={"/resources/transfers/" + encodeURIComponent(id.slice(9))}>查看获取记录</Link></Button>}
          {/^(media|job):/.test(id) && <Button asChild variant="outline"><Link to={jobDetailUrl(id)} state={loc.state?.decisionReturnState}>查看任务记录</Link></Button>}
          {modal && <Button variant="default" type="button" onClick={closeModal}>关闭</Button>}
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
          <Button asChild variant="default"><Link
            to={decisionHref(id, item.updatedAt, undefined, back || undefined)}
            replace
            state={loc.state}
          >
            查看最新待办
          </Link></Button>
          {modal && <Button variant="outline" type="button" onClick={closeModal}>关闭</Button>}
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
      const code = item.season != null && item.episode ? episodeCode(item.season, item.episode) : "";
      const recheck = async (expected?: string) => {
        const page = await readDecision(id);
        const current = page.items.find(row => row.id === id);
        const sameTask = current && current.kind === item.kind && current.reason === item.reason &&
          current.ownerId === item.ownerId && current.subscriptionId === item.subscriptionId &&
          current.season === item.season && current.episode === item.episode;
        if (!sameTask || (expected && current.updatedAt !== expected)) {
          client.setQueryData(["current-decision", id], page);
          throw new Error("待办已有变化，请重新核对");
        }
        if (!mounted.current) return current.updatedAt;
        if (params.has("at") && current.updatedAt !== item.updatedAt) {
          navigate(decisionHref(id, current.updatedAt, undefined, back || undefined), { replace: true, state: loc.state });
        }
        client.setQueryData(["current-decision", id], page);
        return current.updatedAt;
      };
      return wrap(heading, (
        <SubscriptionCandidates
          key={item.updatedAt}
          episodeTitle={code && !item.title.includes(code) ? item.title + " · " + code : item.title}
          recheck={recheck}
          taskId={item.ownerId}
          expectedDecisionAt={item.updatedAt}
          onDone={refresh}
          onSelected={() => setReceipt("已选择资源，后续结果可在任务中查看。")}
        />
      ));
    }
    if (item.reason === "original_transfer") {
      return wrap(heading, <OriginalTransfer item={item} refresh={refresh} complete={completeFile} />);
    }
    if (item.reason === "original_file") {
      return wrap(heading, (
        <TransferFilePicker
          single
          taskId={item.ownerId}
          coordinate={{subscriptionId:item.subscriptionId || "",season:item.season ?? 0,episode:item.episode ?? 0}}
          verify={false}
          onDone={refresh}
          onSelectTask={() => undefined}
          onConfirmed={completeFile}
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
