import { Button } from "@/components/ui/button";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { post } from "../../../api";
import { recycleReceipt } from "../model/recycleReceipt";
import { createRequestId } from "../../../requestId";
import { DetailBackLink, Dialog, FilterBar, Loading, OffsetPager, PageHeader } from "../../../shared/ui";
import { dateTimeLabel } from "../../../uiLabels";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import { decisionHref, useDecisionLinks } from "../../jobs/decisionInbox";
import { VersionRestoreAction, VersionRestoreReceipt } from "../components/VersionRestore";
import { StorageEmpty } from "../components/StorageEmpty";
import { RecycleOperationReceipt, type RecycleDecision } from "../components/RecycleOperationReceipt";
import {
  canDecideRecycle,
  formatStorageDisplayName,
  ownershipLabel,
  RECYCLE_GROUPS,
  STORAGE_PAGE_LIMIT,
  STORAGE_STATES,
  STORAGE_TITLES,
  storageStateLabel,
  type StorageItem,
  type StoragePageData,
  useStorageList,
} from "../model/storageShared";

import { ListReadNotice, useListReadRecovery } from "../../../shared/ui/ListReadRecovery";

export function RecyclePage() {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const canonical = useDecisionLinks();
  const entry = params.get("entry") || "";
  const receipt = recycleReceipt(params);
  const versionEntry=params.get("versionEntry")||"";
  const versionOp=params.get("versionOp")||"";
  const versionReceipt=!!versionEntry&&!!versionOp;
  const client = useQueryClient();
  const [choice, choose] = useState<{ id: string; version: number; verb: RecycleDecision; scope: string } | null>(null);
  const action = useMutation({
    mutationKey: ["recycle-decision"],
    retry: false,
    networkMode: "always",
    mutationFn: ({ entry, verb, operation, version }: { entry: string; verb: RecycleDecision; operation: string; version: number }) =>
      post("/api/v1/recycle-entries/" + encodeURIComponent(entry) + "/" + verb, { operationId: operation, version }),
    onSettled: (_result, _error, { entry }) => {
      void client.invalidateQueries({ queryKey: ["resource-storage"] });
      void client.invalidateQueries({ queryKey: ["decision-inbox"] });
      void client.invalidateQueries({ queryKey: ["resource-storage-file", entry] });
    },
  });
  const list = useStorageList("recycle", { entry, enabled: !receipt&&!versionReceipt });
  const { offset, keyword, state, listQuery, setFilter } = list;

  const scope = JSON.stringify(list.queryKey);
  const read = useListReadRecovery(listQuery, list.queryKey, list.scopeReady);
  const items = read.data?.items ?? [];
  // Never carry an old confirmation through a failed read, filter change,
  // refresh, or server-side version change. The user must choose again.
  const actionable = !receipt && !!read.data && !read.stale && !read.busy;
  const selected = actionable && choice?.scope === scope && items.find(item =>
    item.id === choice.id && item.version === choice.version && canDecideRecycle(item, choice.verb));
  if (choice && !selected) choose(null);

  const stateOptions: Array<[string, string]> = [
    ["", "全部状态"],
    ...RECYCLE_GROUPS,
    ...STORAGE_STATES.recycle.filter(([s]) => s === state && !RECYCLE_GROUPS.some(([v]) => v === s)),
  ];

  const recycleAction = (item: StorageItem, verb: RecycleDecision) => {
    if (actionable && !action.isPending && canDecideRecycle(item, verb)) {
      choose({ id: item.id, version: item.version!, verb, scope });
    }
  };
  const confirmChoice = () => {
    choose(null);
    if (!choice || !selected || !actionable || action.isPending) return;
    // The query may already have changed before React paints its notification.
    const snapshot = client.getQueryState<StoragePageData>(list.queryKey);
    const current = snapshot?.data?.items.find(item => item.id === choice.id);
    if (snapshot?.status !== "success" || snapshot.fetchStatus !== "idle" || !current ||
        current.version !== choice.version || !canDecideRecycle(current, choice.verb)) return;
    const operation = createRequestId();
    action.mutate({ entry: current.id, verb: choice.verb, operation, version: choice.version });
    const next = new URLSearchParams(params);
    next.delete("pending");
    next.delete("decisionAt");
    next.set("entry", current.id);
    next.set("op", operation);
    next.set("decision", choice.verb);
    next.set("rev", String(choice.version));
    setParams(next, { replace: params.has("pending"), state: location.state });
  };

  if(versionReceipt) return <div className="resource-storage"><PageHeader title={STORAGE_TITLES.recycle}/><VersionRestoreReceipt entry={versionEntry} operation={versionOp} onBack={()=>{const next=new URLSearchParams(params);next.delete("versionEntry");next.delete("versionOp");setParams(next);void client.invalidateQueries({queryKey:["resource-storage"]});}}/></div>;

  if (receipt) return (
    <div className="resource-storage">
      <ReviewNextLink />
      <PageHeader title={STORAGE_TITLES.recycle} />
      <RecycleOperationReceipt {...receipt} />
    </div>
  );

  return (
    <div className="resource-storage">
      <ReviewNextLink />
      {entry && <DetailBackLink to="/resources/recycle">查看全部回收记录</DetailBackLink>}
      <PageHeader title={STORAGE_TITLES.recycle} />
      {choice && selected && <Dialog title={choice.verb === "keep" ? "保留原文件" : "恢复旧版"} presentation="sheet" onClose={() => choose(null)}>
        <p>{choice.verb === "keep" ? "保留此文件，不再自动回收。"
          : "只恢复「" + (selected.asset_path || selected.path || "当前文件") + "」；恢复完成后暂停这部作品的洗版规则，不删除文件。"}</p>
        <div className="button-row">
          <Button variant="outline" onClick={() => choose(null)}>取消</Button>
          <Button variant={choice.verb === "keep" ? "default" : "destructive"} onClick={confirmChoice}>
            {choice.verb === "keep" ? "保留原文件" : "恢复旧版"}
          </Button>
        </div>
      </Dialog>}
      <FilterBar
        search={{
          trackHistory: true,
          value: keyword,
          placeholder: "文件或目录",
          onChange: (value, session) => setFilter("query", value.slice(0, 128), session),
        }}
        filters={[{
          key: "state",
          label: "状态",
          value: state,
          options: stateOptions,
          onChange: value => setFilter("state", value),
        }]}
        showApplied
      />
      <ListReadNotice read={read} />
      {read.loading ? (
        <Loading />
      ) : !read.data ? null : !items.length ? (
        <StorageEmpty list={list} />
      ) : (
        <section aria-label={STORAGE_TITLES.recycle + "列表"} className="list">
          <ul className="storage-list">
            {items.map(item => {
              const needsReview =
                canonical &&
                item.state === "review" &&
                canDecideRecycle(item, "keep") &&
                params.get("pending") !== "recycle:" + item.id;
              return (
                <li className="list-row storage-row" key={item.id}>
                  <div>
                    <strong>{formatStorageDisplayName(item)}</strong>
                    <p>
                      {storageStateLabel("recycle", item.state)}
                      {item.ownership ? " · " + ownershipLabel(item.ownership) : ""}
                      {item.due_at && item.state === "protected" ? " · 保护至 " + dateTimeLabel(item.due_at) : ""}
                    </p>
                  </div>
                  <div className="row-actions">
                    {needsReview && actionable && (
                      <Button asChild><Link to={decisionHref("recycle:" + item.id)} state={{ decisionReturn: location.pathname + location.search }}>
                        处理待办
                      </Link></Button>
                    )}
                    {!needsReview && canDecideRecycle(item, "keep") && (
                      <Button type="button" variant="ghost" disabled={action.isPending || !actionable} onClick={() => recycleAction(item, "keep")}>
                        保留文件
                      </Button>
                    )}
                    {(!needsReview && (item.restoreChoice||item.restoreReason))&&<VersionRestoreAction item={item} disabled={!actionable||action.isPending} onReceipt={(id,op)=>{const next=new URLSearchParams(params);next.set("versionEntry",id);next.set("versionOp",op);setParams(next);}}/>}
                    {!needsReview && canDecideRecycle(item, "restore") && (
                      <Button type="button" variant="ghost" disabled={action.isPending || !actionable} onClick={() => recycleAction(item, "restore")}>
                        恢复旧版
                      </Button>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
          <OffsetPager
            label={STORAGE_TITLES.recycle + "分页"}
            offset={offset}
            limit={STORAGE_PAGE_LIMIT}
            total={read.data.total}
            disabled={listQuery.isFetching}
            onChange={next => setFilter("offset", next ? String(next) : "")}
          />
        </section>
      )}
    </div>
  );
}
