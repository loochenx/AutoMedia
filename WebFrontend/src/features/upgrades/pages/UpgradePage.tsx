import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeCheckbox, NativeRadio } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { api, ApiError } from "../../../api";
import type { components } from "../../../generated/api";
import { Empty, PageHeader, SegmentedFilter, useConfirm } from "../../../shared/ui";
import { useUnsavedChanges } from "../../../app/navigation/DraftContext";
import { libraryOriginUrl } from "../../../shared/lib/detailNav";
import { validSeason } from "../workspace/workspaceModel";
import { ReviewNextLink } from "../../jobs/components/ReviewNextLink";
import { useDecisionLinks } from "../../jobs/decisionInbox";
import { RuleCheckReceipt, UpgradeHistory } from "../components/UpgradeHistory";
import { UpgradeRuleList } from "../components/UpgradeRuleList";
import { UpgradeRunDetail } from "../components/UpgradeRunDetail";
import { removeAcquisitionReceipt, useUpgradeAcquisitionReceipt } from "../model/upgradeAcquisitionReceipt";
import {
  type Asset,
  type Capabilities,
  LEGACY_STORAGE_VIEWS,
  liveAcquisition,
  type RuleRow,
  type Selection,
  UPGRADE_API_BASE,
  UPGRADE_TABS,
  assetOwnershipLabel,
  upgradeCommand,
  upgradeLabel,
  type UpgradeRun,
  workKey,
  workName,
} from "../model/upgradeModel";

type BoundTitle = { work: string; title: string; seasons: number[]; defaultSeason: number | null; origin: string };
type PreviewRequest = { generation: number; scope: string; address: string };
type ActionRequest = { url: string; body?: object; method?: string; previewRequest?: PreviewRequest };

function browserAddress() {
  // Browser navigation updates history before React commits the new route.
  // Check that address as well as the committed scope before opening a result.
  return JSON.stringify([window.location.href, window.history.state?.key]);
}

function centerTab(params: URLSearchParams) {
  if (params.get("run")) return "upgrade-runs";
  const view = UPGRADE_TABS.find(([id]) => id === params.get("view"));
  return view?.[0] || (params.has("work") ? "upgrade-assets" : "upgrade-rules");
}
function ruleFields(row?: RuleRow) {
  const p = row?.policy;
  return {
    work: p ? p.kind + "-" + p.tmdbId : "", season: p ? (p.season == null ? "all" : String(p.season)) : null,
    resolution: p?.resolution || "" as const, hours: p?.hours ?? 24, dynamic: p?.dynamic || [],
    depth: p?.depth ? String(p.depth) : "", excluded: (p?.excludeEpisodes || []).join(" "),
    automatic: p?.autoAcquire ? (p.autoReplace ? "both" : "acquire") : p?.autoReplace ? "replace" : "review",
  };
}

function soleAssetSeason(rows: Asset[]) {
  const n = rows[0]?.identity.season;
  return validSeason(n) && rows.every(a => a.identity.season === n) ? String(n) : "";
}

export default function UpgradePage() {
  const [params] = useSearchParams();
  const storage = LEGACY_STORAGE_VIEWS[params.get("view") || ""];
  if (storage && !params.get("run")) {
    const next = new URLSearchParams();
    const offset = params.get("offset");
    if (offset && /^\d+$/.test(offset)) next.set("offset", offset);
    return <Navigate replace to={"/resources/" + storage + (next.size ? "?" + next : "")} />;
  }
  // Navigation starts a fresh draft; a previous plan or consent cannot belong to another scope.
  const draft = centerTab(params) === "upgrade-assets";
  // Keep the rule check mutation mounted as its history receipt opens. A lost
  // response is reconciled against that operation, not treated as a fresh run.
  return <UpgradeWorkspace key={draft ? JSON.stringify(["draft", params.get("work"), params.get("season")]) : "records:" + (params.get("run") || "")} />;
}

export function UpgradeWorkspace({ bound }: { bound?: BoundTitle } = {}) {
  const navigate = useNavigate();
  const canonical = useDecisionLinks();
  const confirmation = useConfirm();
  const [params, setParams] = useSearchParams();
  const previewGeneration = useRef(0);
  const location = useLocation();
  const { state } = location;
  const reviewSearch = new URLSearchParams(typeof state?.jobSearch === "string" ? state.jobSearch : "");
  reviewSearch.set("view", "reviews");

  const [ruleWork, setRuleWork] = useState("");
  const run = bound ? "" : params.get("run") || "";
  const item = params.get("item") || "";
  const acquisitionReceipt = useUpgradeAcquisitionReceipt(run);
  const tab = bound ? "upgrade-assets" : centerTab(params);

  const openView = (view: string, runId?: string, itemId?: string) =>
    setParams(previous => {
      const next = new URLSearchParams(previous);
      next.set("view", view);
      if (view !== tab) {
        next.delete("offset");
        for (const key of ["edge", "dir", "rule", "check", "runState"]) next.delete(key);
      }
      if (runId !== run) {
        removeAcquisitionReceipt(next);
        for (const key of ["sourceRun", "fromLibrary", "library_query", "library_kind", "library_libraryId", "library_status"]) next.delete(key);
      }
      if (runId) next.set("run", runId);
      else next.delete("run");
      if (itemId) next.set("item", itemId);
      else next.delete("item");
      return next;
    });

  const history = (rule: string, check?: string) =>
    setParams(previous => {
      const next = new URLSearchParams(previous);
      next.set("view", "upgrade-runs");
      next.set("rule", rule);
      for (const k of ["edge", "dir", "run", "item", "runState", "check"]) next.delete(k);
      removeAcquisitionReceipt(next);
      if (check) next.set("check", check);
      return next;
    });

  const [ruleSeason, setRuleSeason] = useState<string | null>(null);
  const [ids, setIds] = useState<string[]>([]);
  const [pickEpisodes, setPickEpisodes] = useState(false);
  const [resolution, setResolution] = useState<720 | 1080 | 2160 | "">("");
  const [hours, setHours] = useState(24);
  const [automatic, setAutomatic] = useState("review");
  const [excluded, setExcluded] = useState("");
  const [depth, setDepth] = useState("");
  const [dynamic, setDynamic] = useState<string[]>([]);
  const [ruleDraft, setRuleDraft] = useState<RuleRow | "new" | null>(null);
  const [selection, setSelection] = useState<Selection[]>([]);
  const client = useQueryClient();

  const editingRule = tab === "upgrade-rules" && ruleDraft !== null;
  const originalRule = ruleDraft && ruleDraft !== "new" ? ruleDraft : null;

  const baseline = ruleFields(originalRule || undefined);
  const draftFields = { work: ruleWork, season: ruleSeason, resolution, hours, dynamic, depth, excluded, automatic };
  const dirtyRule = editingRule && JSON.stringify(baseline) !== JSON.stringify(draftFields);
  const { markSaved } = useUnsavedChanges(dirtyRule);
  const closeRule = () => { markSaved(); setRuleDraft(null); };
  const cancelRule = () => {
    if (!dirtyRule) { closeRule(); return; }
    confirmation.ask({ title: "放弃规则修改？", message: "未保存的修改将丢失。", confirmLabel: "放弃修改", onConfirm: closeRule });
  };
  // Don't clear a draft in the tab click handler; navigation may be blocked.
  // Clear after it actually commits, including browser Back/Forward.
  const [lastTab, setLastTab] = useState(tab);
  if (lastTab !== tab) {
    setLastTab(tab);
    setRuleDraft(null);
  }

  const assets = useQuery({
    enabled: tab !== "upgrade-runs",
    queryKey: ["upgrade", "assets"],
    queryFn: () => api<Asset[]>(UPGRADE_API_BASE + "upgrade-assets"),
  });
  const capabilities = useQuery({
    queryKey: ["upgrade", "capabilities"],
    queryFn: () => api<Capabilities>(UPGRADE_API_BASE + "upgrade-capabilities"),
    enabled: tab === "upgrade-assets" || tab === "upgrade-rules",
  });
  const canAcquire = capabilities.data?.automaticAcquisition === true;
  const canReplace = capabilities.data?.automaticReplacement === true;

  const works = new Map((assets.data || []).map(a => [workKey(a), a]));
  const titleCounts = new Map<string, number>();
  for (const asset of works.values()) {
    const title = workName(asset);
    titleCounts.set(title, (titleCounts.get(title) ?? 0) + 1);
  }
  const work = editingRule ? ruleWork : bound?.work || params.get("work") || "";
  const editManual = (key: "work" | "season", value: string) => {
    invalidatePreview();
    const next = new URLSearchParams(params);
    if (key === "work") {
      const chosen = (assets.data ?? []).filter(a => workKey(a) === value);
      next.delete("season");
      if (chosen[0]?.identity.kind === "tv") next.set("season", soleAssetSeason(chosen));
    }
    next.set(key, value);
    setParams(next, {replace: true});
  };
  const current = works.get(work);
  const members = (assets.data || []).filter(a => workKey(a) === work);
  const seasons = [...new Set(members.map(a => a.identity.season).filter(validSeason))]
    .filter(n => !bound || bound.seasons.includes(n)).sort((a,b) => a-b);
  // Do not infer a current season from the largest number. Only a sole unambiguous
  // season or a verified link from the media page gives us season context.
  const soleSeason = soleAssetSeason(members);
  // Pin an unambiguous deep-link default to the URL. Future inventory refreshes
  // cannot silently change the effective season under an already selected goal.
  useEffect(() => {
    if (bound || tab !== "upgrade-assets" || current?.identity.kind !== "tv" || params.has("season") || !assets.data) return;
    const next = new URLSearchParams(params);
    next.set("season", soleSeason);
    setParams(next, {replace: true});
  }, [bound, tab, current?.identity.kind, params, assets.data, soleSeason, setParams]);
  const rawSeason = (editingRule ? ruleSeason : params.get("season") ?? bound?.defaultSeason?.toString()) ?? "";
  // Existing rules have an immutable stored season, independent of what happens
  // to be on the NAS today. Never offer that exception to a new rule or draft.
  const storedSeason = originalRule?.policy?.season;
  const displayedSeasons = editingRule && validSeason(storedSeason) && !seasons.includes(storedSeason)
    ? [...seasons, storedSeason].sort((a,b) => a-b) : seasons;
  const season = rawSeason === "all" || displayedSeasons.some(n => String(n) === rawSeason) ? rawSeason : "";
  const scopeReady = !!current && (current.identity.kind === "movie" || season !== "");
  const seasonNumber = current?.identity.kind === "tv" && season && season !== "all" ? Number(season) : null;
  const matches = scopeReady ? members.filter(a => seasonNumber === null || a.identity.season === seasonNumber) : [];
  const validIds = ids.filter(id => matches.some(asset => asset.id === id));
  const scopeMode = pickEpisodes ? "selected" : seasonNumber !== null ? "season" : "all";
  const canPreview = !!current && matches.length > 0 && (!pickEpisodes || (validIds.length > 0 && validIds.length === ids.length));
  const previewScope = JSON.stringify([
    location.key, tab, bound?.origin, work, season, scopeMode, [...validIds].sort(),
    matches.map(a => a.id).sort(), resolution, depth, dynamic,
  ]);
  // Invalidate on a committed scope/route change or unmount, including changes
  // caused by fresh inventory data rather than a form event. A passive effect
  // cleanup is too late to guard a response racing a router transition.
  useLayoutEffect(() => () => { previewGeneration.current += 1; }, [previewScope]);
  useLayoutEffect(() => {
    const onPop = () => { previewGeneration.current += 1; };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);
  const previewIsCurrent = (request?: PreviewRequest) => !request || (
    request.generation === previewGeneration.current && request.scope === previewScope && request.address === browserAddress()
  );

  const rules = useQuery({
    queryKey: ["upgrade", "upgrade-rules"],
    enabled: tab === "upgrade-rules",
    queryFn: () => api<RuleRow[]>(UPGRADE_API_BASE + "upgrade-rules"),
  });
  const preview = useQuery({
    queryKey: ["upgrade", "detail", run],
    enabled: !!run,
    queryFn: () => api<UpgradeRun>(UPGRADE_API_BASE + "upgrade-runs/" + run),
    refetchInterval: q =>
      q.state.data?.state === "authorized" || q.state.data?.items.some(row => row.acquisitions?.some(liveAcquisition)) ? 5000 : false,
  });

  const action = useMutation({
    mutationFn: ({ url, body, method = "POST" }: ActionRequest) =>
      api<{ id: string; state?: string }>(UPGRADE_API_BASE + url, { method, body: body ? JSON.stringify(body) : undefined }),
    onSuccess: async (data, { url, method, previewRequest }) => {
      if (previewIsCurrent(previewRequest)) {
        setSelection([]);
        if (url === "upgrade-rules" || (url.startsWith("upgrade-rules/") && method === "PATCH")) closeRule();
        if (url === "upgrade-runs" && data?.id) {
          if (bound) {
            const receipt = new URLSearchParams(bound.origin);
            receipt.set("run", data.id);
            receipt.set("sourceRun", data.id);
            navigate("/library/upgrades?" + receipt);
          } else openView("upgrade-runs", data.id);
        }
      }
      // A completed old preview may remain in history, but it must never
      // navigate or alter the current draft's feedback.
      await Promise.all([
        client.invalidateQueries({ queryKey: ["upgrade"] }),
        client.invalidateQueries({ queryKey: ["decision-inbox"] }),
      ]);
    },
  });

  const invalidatePreviewGeneration = () => { previewGeneration.current += 1; };
  const invalidatePreview = () => {
    invalidatePreviewGeneration();
    if (action.variables?.previewRequest) action.reset();
  };
  const send = (url: string, body?: object, method?: string) => action.mutate({
    url, body, method,
    previewRequest: url === "upgrade-runs"
      ? { generation: ++previewGeneration.current, scope: previewScope, address: browserAddress() }
      : undefined,
  });

  const bindHistory = (asset: Asset, ownership: "user" | "system") => {
    if (asset.canBind !== true || !asset.versionId || !asset.bindingVersion) return;
    const body: components["schemas"]["HistoryBinding"] = {
      ...upgradeCommand(asset.bindingVersion),
      versionId: asset.versionId,
      ownership,
      confirm: true,
    };
    const managed = ownership === "system";
    confirmation.ask({
      title: managed ? "恢复系统管理" : "登记个人文件",
      message: `将只读核对 115 文件和本地签名。${asset.path}。${
        managed
          ? "原始回执匹配后，此版本可由已授权的自动规则替换。换版成功后旧文件保留 7 天，满足回收条件后可自动回收。"
          : "仅登记你拥有的文件。换版、回收仍需分别确认。"
      } 本次不会下载、移动或删除文件。`,
      confirmLabel: "确认核对并登记",
      danger: managed,
      onConfirm: () => send("upgrade-assets/" + encodeURIComponent(asset.id) + "/bind", body),
    });
  };

  const policy = current && {
    kind: current.identity.kind,
    tmdbId: current.identity.tmdb_id,
    season: seasonNumber,
    resolution: resolution || null,
    depth: depth ? Number(depth) : null,
    dynamic,
    hours,
    autoAcquire: false,
    autoReplace: false,
  };
  const exclusions = excluded.toUpperCase().split(/[，,\s]+/).filter(Boolean);
  const badExclusions = exclusions.some(key => !/^S(?:0[0-9]|[1-9][0-9]{1,3})E(?:0[1-9]|[1-9][0-9]{1,4})$/.test(key));
  const automaticPolicy = {
    ...originalRule?.policy,
    ...policy,
    autoAcquire: canAcquire && ["acquire", "both"].includes(automatic),
    autoReplace: canReplace && ["replace", "both"].includes(automatic),
    excludeEpisodes: current?.identity.kind === "tv" ? [...new Set(exclusions)] : [],
  };

  const startRule = (row?: RuleRow) => {
    const initial = ruleFields(row);
    setRuleWork(initial.work); setRuleSeason(initial.season); setResolution(initial.resolution);
    setHours(initial.hours); setDynamic(initial.dynamic); setDepth(initial.depth);
    setExcluded(initial.excluded); setAutomatic(initial.automatic); setIds([]); setPickEpisodes(false);
    setRuleDraft(row || "new");
  };

  const blockedAutomatic =
    ((automatic === "both" || automatic === "acquire") && !canAcquire) ||
    ((automatic === "both" || automatic === "replace") && !canReplace);

  const saveRule = () => {
    if (!current || !scopeReady || badExclusions || blockedAutomatic) return;
    const enabled = originalRule ? !!originalRule.enabled : true;
    const localPolicy = automaticPolicy;
    const submit = () =>
      send(
        originalRule ? "upgrade-rules/" + encodeURIComponent(originalRule.id) : "upgrade-rules",
        { ...upgradeCommand(originalRule?.version ?? 0), enabled, policy: localPolicy },
        originalRule ? "PATCH" : "POST",
      );
    if (enabled && (localPolicy.autoAcquire || localPolicy.autoReplace)) {
      confirmation.ask({
        title: "启用长期自动规则",
        message: `${localPolicy.autoAcquire ? "可能自动获取符合条件的候选。" : ""}${localPolicy.autoReplace ? "实际核验后，可能切换由 AutoMedia 管理的 STRM；保留原文件。" : "不会替换现有 STRM。"}`,
        confirmLabel: "确认",
        onConfirm: submit,
      });
    } else {
      submit();
    }
  };

  const result = preview.data;
  const hasTarget = !!item && !!result?.items.some(row => row.id === item);
  useEffect(() => {
    if (!hasTarget) return;
    const target = document.getElementById("upgrade-item-" + item);
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "nearest" });
  }, [run, item, hasTarget]);

  const actionIsCurrent = previewIsCurrent(action.variables?.previewRequest);
  const busy = action.isPending && actionIsCurrent;
  const isAcquiring = Boolean(result?.items.some(row => row.acquisitions?.some(liveAcquisition)));
  const confirmed = selection.filter(picked =>
    result?.items.some(
      i =>
        i.id === picked.id &&
        i.version_id === picked.versionId &&
        !i.stale &&
        i.options?.some(option => option.fileId === picked.fileId && option.selectable) &&
        (i.current?.ownership === "system" || (i.current?.ownership === "user" && picked.confirmOwned)),
    ),
  );
  const error =
    (!actionIsCurrent || action.variables?.url.endsWith("/check") ? null : action.error) ||
    (tab !== "upgrade-runs" && assets.error) ||
    (tab === "upgrade-rules" && rules.error) ||
    (run && preview.error);

  return (
    <div className="upgrade-center">
      <PageHeader
        title={bound ? bound.title + " · 洗版" : "洗版中心"}
        extra={tab === "upgrade-runs" ? <Button asChild variant="ghost"><Link to="/resources/transfers">查看获取记录</Link></Button> : undefined}
      />
      {run && params.get("sourceRun") === run && libraryOriginUrl(params) && <Button asChild variant="ghost"><Link to={libraryOriginUrl(params)!}>返回作品详情</Link></Button>}
      {confirmation.element}
      {!canonical && params.get("from") === "reviews" && !state?.decision && <Button asChild variant="ghost"><Link to={"/jobs?" + reviewSearch.toString()}>返回资源待确认</Link></Button>}
      <ReviewNextLink />
      {!bound && <SegmentedFilter
        label="洗版视图"
        options={UPGRADE_TABS}
        value={tab}
        onChange={id => {
          if (id !== tab || run) {
            invalidatePreview();
            openView(id);
          }
          setSelection([]);
          action.reset();
        }}
      />}
      {error && <p role="alert">{error.message}</p>}
      {run && action.error instanceof ApiError && action.error.status === 409 && (
        <Button variant="outline"
          disabled={preview.isFetching}
          onClick={() => {
            setSelection([]);
            action.reset();
            void preview.refetch();
          }}
        >
          核对计划最新状态
        </Button>
      )}
      {actionIsCurrent && action.isSuccess && !action.variables.url.endsWith("/check") && (
        <p role="status">
          {action.variables.url.endsWith("/bind")
            ? "文件归属已核验，请重新预览洗版。"
            : action.data.state
              ? upgradeLabel(action.data.state)
              : "操作已记录"}
        </p>
      )}
      {(assets.isLoading || rules.isLoading || preview.isLoading) && <p role="status">正在加载…</p>}
      {tab === "upgrade-rules" && !editingRule && (
        <Button onClick={() => startRule()}>
          新建规则
        </Button>
      )}
      {(tab === "upgrade-assets" || editingRule) && assets.data && (
        <section aria-label={editingRule ? "长期规则设置" : "洗版设置"} className="panel-stack">
          {!works.size || (bound && !current) ? (
            <Empty>{bound ? "这部作品暂无可洗版的已入库文件" : "暂无可核验的媒体资产"}</Empty>
          ) : (
            <>
              <div className="upgrade-fields">
                {!bound && <Label className="upgrade-work-field">
                  作品
                  <NativeSelect
                    aria-label="作品"
                    value={work}
                    disabled={!!originalRule || (editingRule && busy)}
                    // Native input precedes change in WebKit. Invalidate now,
                    // not after navigation or the next render.
                    onInput={editingRule ? undefined : invalidatePreviewGeneration}
                    onChange={e => {
                      if (!editingRule) { editManual("work", e.target.value); return; }
                      setRuleWork(e.target.value);
                      setResolution("");
                      setDepth("");
                      setDynamic([]);
                      setIds([]);
                      setPickEpisodes(false);
                      setRuleSeason(soleAssetSeason((assets.data ?? []).filter(a => workKey(a) === e.target.value)));
                      setAutomatic("review");
                      setExcluded("");
                    }}
                  >
                    <option value="">请选择</option>
                    {[...works].map(([k, a]) => (
                      <option key={k} value={k}>
                        {workName(a)}
                        {(titleCounts.get(workName(a)) ?? 0) > 1 ? " · TMDB " + a.identity.tmdb_id : ""}
                      </option>
                    ))}
                  </NativeSelect>
                </Label>}
                {current?.identity.kind === "tv" && (
                  <Label>
                    季
                    <NativeSelect
                      aria-label="洗版范围"
                      value={season}
                      disabled={!!originalRule || (editingRule && busy)}
                      onInput={editingRule ? undefined : invalidatePreviewGeneration}
                      onChange={e => {
                        if (!editingRule) { editManual("season", e.target.value); return; }
                        setRuleSeason(e.target.value);
                        setResolution("");
                        setDepth("");
                        setDynamic([]);
                        setIds([]);
                      }}
                    >
                      <option value="">请选择范围</option>
                      {displayedSeasons.map(n => (
                        <option key={n} value={String(n)}>
                          {n === 0 ? "特别篇" : `第 ${n} 季`}
                        </option>
                      ))}
                      <option value="all">全剧</option>
                    </NativeSelect>
                  </Label>
                )}
                {(current || editingRule) && (
                  <>
                    <Label>
                      目标分辨率
                      <NativeSelect
                        disabled={busy}
                        aria-label="目标分辨率"
                        value={resolution}
                        onChange={e => setResolution(e.target.value ? (Number(e.target.value) as 720 | 1080 | 2160) : "")}
                      >
                        <option value="">不限</option>
                        {[720, 1080, 2160].map(n => (
                          <option key={n} value={n}>
                            {n}p
                          </option>
                        ))}
                      </NativeSelect>
                    </Label>
                    <Label>
                      动态范围
                      <NativeSelect disabled={busy} value={dynamic.join(",")} onChange={e => setDynamic(e.target.value ? e.target.value.split(",") : [])}>
                        <option value="">不限</option>
                        {dynamic.length > 1 && <option value={dynamic.join(",")}>{dynamic.join("、")}</option>}
                        {["SDR", "HDR", "DV"].map(v => (
                          <option key={v}>{v}</option>
                        ))}
                      </NativeSelect>
                    </Label>
                    <Label>
                      最低位深
                      <NativeSelect disabled={busy} value={depth} onChange={e => setDepth(e.target.value)}>
                        <option value="">不限</option>
                        {[8, 10, 12].map(n => (
                          <option key={n} value={n}>
                            {n} bit
                          </option>
                        ))}
                      </NativeSelect>
                    </Label>
                  </>
                )}
                {editingRule && (
                  <Label>
                    检查间隔
                    <NativeSelect disabled={busy} value={hours} onChange={e => setHours(Number(e.target.value))}>
                      {[6, 12, 24, 72].map(n => (
                        <option key={n} value={n}>
                          {n} 小时
                        </option>
                      ))}
                    </NativeSelect>
                  </Label>
                )}
              </div>
              {!editingRule && current?.identity.kind === "tv" && scopeReady && (
                <fieldset disabled={busy}>
                  <legend>洗版范围</legend>
                  <Label>
                    <NativeRadio
                      name="upgrade-scope"
                      checked={!pickEpisodes}
                      onChange={() => {
                        setPickEpisodes(false);
                        setIds([]);
                      }}
                    />
                    {seasonNumber !== null ? "本季全部" : "全剧已入库"} · {matches.length} 集
                  </Label>
                  <Label>
                    <NativeRadio name="upgrade-scope" checked={pickEpisodes} onChange={() => setPickEpisodes(true)} />
                    指定集 · 已选 {validIds.length} 集
                  </Label>
                  {pickEpisodes && (
                    <div>
                      {matches.map(a => (
                        <Label className="upgrade-choice" key={a.id}>
                          <NativeCheckbox
                            checked={ids.includes(a.id)}
                            onChange={e => setIds(e.target.checked ? [...ids, a.id] : ids.filter(id => id !== a.id))}
                          />
                          {a.path}
                        </Label>
                      ))}
                      {ids.length !== validIds.length && (
                        <Button variant="outline" type="button" onClick={() => setIds(validIds)}>
                          移除失效选择
                        </Button>
                      )}
                    </div>
                  )}
                </fieldset>
              )}
              {!editingRule && matches.length > 0 && (
                <details>
                  <summary>文件归属 · {matches.filter(a => a.canBind !== true || a.ownership === "unknown").length} 项未核验</summary>
                  <p className="muted">交付回执只证明曾经入库，不代表允许替换文件。</p>
                  {matches.map(a => (
                    <div className="upgrade-row" key={a.id}>
                      <div>{a.path}</div>
                      {a.canBind === true && a.ownership === "unknown" && a.versionId && a.bindingVersion ? (
                        <div className="button-row">
                          <Button variant="outline" disabled={busy} onClick={() => bindHistory(a, "user")}>
                            登记个人文件
                          </Button>
                          {a.hasReceipt && (
                            <Button variant="outline" disabled={busy} onClick={() => bindHistory(a, "system")}>
                              恢复系统管理
                            </Button>
                          )}
                        </div>
                      ) : (
                        <span>{assetOwnershipLabel(a)}</span>
                      )}
                    </div>
                  ))}
                </details>
              )}
              {editingRule && (
                <fieldset>
                  <legend>{originalRule ? "编辑长期规则" : "新建长期规则"}</legend>
                  <Label>
                    执行方式
                    <NativeSelect disabled={busy} value={automatic} onChange={e => setAutomatic(e.target.value)}>
                      <option value="review">仅检查，留待确认</option>
                      {(canAcquire || automatic === "acquire") && (
                        <option value="acquire" disabled={!canAcquire}>
                          自动获取候选，不替换
                        </option>
                      )}
                      {(canReplace || automatic === "replace") && (
                        <option value="replace" disabled={!canReplace}>
                          自动替换已核验候选，不获取新文件
                        </option>
                      )}
                      {((canAcquire && canReplace) || automatic === "both") && (
                        <option value="both" disabled={!(canAcquire && canReplace)}>
                          自动获取，核验后替换
                        </option>
                      )}
                    </NativeSelect>
                  </Label>
                  {current?.identity.kind === "tv" && (
                    <Label>
                      排除分集
                      <Input disabled={busy} value={excluded} placeholder="S01E05, S01E08" aria-invalid={badExclusions} onChange={e => setExcluded(e.target.value)} />
                    </Label>
                  )}
                  {badExclusions && <p role="alert">排除分集须使用 S01E05 格式，多集用逗号分隔。</p>}
                  {!canAcquire && !canReplace && <p className="muted">当前环境未开放自动获取和换版。</p>}
                </fieldset>
              )}
              {!editingRule && current && scopeReady && !(resolution || depth || dynamic.length) &&
                <p className="muted">选择至少一项目标规格后可预览。</p>}
              {(current || editingRule) && (
                <div className="button-row">
                  {editingRule ? (
                    <>
                      <Button
                        disabled={
                          busy ||
                          !scopeReady ||
                          badExclusions ||
                          blockedAutomatic ||
                          !(resolution || dynamic?.length || depth || originalRule?.policy?.audio || originalRule?.policy?.codec)
                        }
                        onClick={saveRule}
                      >
                        {originalRule ? "保存规则" : "启用长期检查"}
                      </Button>
                      <Button variant="outline" disabled={busy} onClick={cancelRule}>
                        取消编辑
                      </Button>
                    </>
                  ) : (
                    <Button
                      disabled={busy || !canPreview || !(resolution || depth || dynamic.length)}
                      onClick={() => send("upgrade-runs", { ...upgradeCommand(), policy, scopeMode, assets: pickEpisodes ? validIds : [] })}
                    >
                      预览洗版
                    </Button>
                  )}
                </div>
              )}
            </>
          )}
        </section>
      )}
      {acquisitionReceipt.feedback}
      {run && result && (
        <UpgradeRunDetail
          run={run}
          result={result}
          item={item}
          hasTarget={hasTarget}
          canonical={!!canonical}
          params={params}
          busy={busy}
          isAcquiring={isAcquiring}
          acquisitionBlocked={acquisitionReceipt.blocked}
          selection={selection}
          confirmed={confirmed}
          setSelection={setSelection}
          onSubmitAcquisition={acquisitionReceipt.submit}
          onSend={send}
          confirmation={confirmation}
        />
      )}
      {tab === "upgrade-runs" && !run && (
        <>
          {params.get("check") && params.get("rule") && (
            <RuleCheckReceipt
              rule={params.get("rule")!}
              check={params.get("check")!}
              sending={action.isPending}
              onRun={id => openView("upgrade-runs", id)}
            />
          )}
          <UpgradeHistory onRun={id => openView("upgrade-runs", id)} />
        </>
      )}
      {tab === "upgrade-rules" && !editingRule && rules.data && (
        <UpgradeRuleList
          rules={rules.data}
          works={works}
          busy={busy}
          canAcquire={canAcquire}
          canReplace={canReplace}
          onStartRule={startRule}
          onOpenHistory={history}
          onResetAction={action.reset}
          onSend={send}
          confirmation={confirmation}
        />
      )}
    </div>
  );
}
