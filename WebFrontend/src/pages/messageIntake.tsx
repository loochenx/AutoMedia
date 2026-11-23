import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading } from "../components/UI";
import { markFormSaved, useActionFeedback } from "../hooks";
import { linkKindLabel } from "../uiLabels";
import { episodeCode, PackFillDialog, type Resumable } from "./packParts";

type Fill = { taskId: string; season: number; episode: number; title?: string | null };

type LinkMatch = {
  subscriptionId: string;
  title: string;
  kind?: string | null;
  season: number;
  titleAgrees: boolean;
  fills: Fill[];
};

type KnownResource = {
  resourceId: string;
  title: string;
  firstSeenAt: string;
  permanentState?: string | null;
};

type LinkRow = {
  url: string;
  transferType: string;
  transferLabel: string;
  hasAccessCode: boolean;
  knownResource?: KnownResource | null;
  structuredTitle?: string | null;
  season?: number | null;
  titleAgrees: boolean;
  matches: LinkMatch[];
  state: string;
};

type Preview = { linkCount: number; subscriptionCount: number; rows: LinkRow[] };

type CommitResult = {
  scanJobs: { subscriptionId: string; title: string; jobId: string }[];
  attachedTaskCount: number;
};

type PickableSubscription = {
  id: string;
  title: string;
  kind?: string | null;
  season?: number | null;
  missingCount?: number;
};

const key = (row: number, subscriptionId: string) => `${row}:${subscriptionId}`;

/**
 * 一条链接身上最短的、认得出是它的那一段：分享码、ed2k 的文件名、磁力的 dn。
 *
 * 同一段消息里两条分享补同一部订阅是常事，两个勾选框就会叫同一个名字——看得
 * 见的人靠底下那行地址分得开，读屏的人只听得到名字。
 */
export function linkTail(url: string): string {
  const share = /\/s\/([^?#/]+)/.exec(url);
  if (share) return share[1];
  const filename = /^ed2k:\/\/\|file\|([^|]+)\|/i.exec(url)?.[1] || /[?&]dn=([^&]+)/i.exec(url)?.[1];
  if (filename) {
    try {
      return decodeURIComponent(filename);
    } catch {
      return filename;
    }
  }
  const hash = /btih:([A-Za-z0-9]+)/i.exec(url);
  return hash ? hash[1].slice(0, 12) : url.slice(0, 24);
}

/** 「还缺 4 集」比「4」多说了一句，而挑订阅的时候要看的就是这一句。 */
// 同一部剧的两季是两条订阅，标题一模一样。看得见的人从右边那栏分得开，读屏
// 的人只听得到勾选框的名字——所以季号得写进名字里。
function pickLabel(item: PickableSubscription): string {
  return item.kind === "movie"
    ? `比对 ${item.title}`
    : `比对 ${item.title} 第 ${item.season || 1} 季`;
}

function gapLabel(item: PickableSubscription): string {
  const missing = Number(item.missingCount || 0);
  if (item.kind === "movie") return missing > 0 ? "待收" : "已入库";
  return missing > 0 ? `还缺 ${missing} 集` : "不缺集";
}

/**
 * 一条分享在读它的目录之前说不清哪个文件是哪一集，所以剧集分享不在这张表上
 * 点集——确认之后交给那次扫描，它读得到目录。离线链接相反：文件名里就写着是
 * 第几集，确认即投递。
 */
function fillsLabel(row: LinkRow, match: LinkMatch): string {
  if (row.transferType === "share" && match.kind !== "movie") {
    // 「这部还缺 12 集」摆在后果那一栏，读起来像在说这条链接能补 12 集。它数
    // 的是缺口，不是这条链接的量——先说去处，缺口留在句尾当范围。
    return `先扫描目录，再从还缺的 ${match.fills.length} 集里挑`;
  }
  if (match.kind === "movie") return "整条收下";
  return match.fills.map((fill) => episodeCode(fill.season, fill.episode)).join("、");
}

function ComposeScreen({
  text,
  setText,
  picked,
  toggle,
  onPreview,
  busy,
}: {
  text: string;
  setText: (value: string) => void;
  picked: Set<string>;
  toggle: (id: string) => void;
  onPreview: () => void;
  busy: boolean;
}) {
  const [query, setQuery] = useState("");
  const subscriptions = useQuery({
    queryKey: ["subscriptions", "message-intake"],
    queryFn: () => api<PickableSubscription[]>("/api/v1/subscriptions"),
  });

  const options = useMemo(() => {
    const all = subscriptions.data || [];
    const wanted = query.trim().toLowerCase();
    // 默认只列有缺口的：贴一段消息是为了补东西，一部不缺集的订阅出现在这里
    // 只会让人多读一行。搜索框够得到其余的——已经选上的也一直留在列表里，
    // 否则改一下搜索词，刚勾的那部就从眼前消失了。
    return all
      .filter((item) => (
        picked.has(item.id)
        || (wanted
          ? item.title.toLowerCase().includes(wanted)
          : Number(item.missingCount || 0) > 0)
      ))
      .sort((left, right) => Number(right.missingCount || 0) - Number(left.missingCount || 0));
  }, [subscriptions.data, query, picked]);

  return (
    <section className="pack-panel">
      <label className="field-group">
        <span>消息原文</span>
        <textarea
          id="message-text"
          rows={6}
          value={text}
          disabled={busy}
          placeholder="把频道里那段消息整段贴进来，链接、访问码、集数说明都留着"
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      <p className="form-hint">
        支持 115 分享、电驴和磁力链接，可一次粘贴多条，自动识别旁边的访问码。
      </p>
      <label className="field-group">
        <span>比对哪几部</span>
        <input
          id="message-subscription-search"
          value={query}
          placeholder="搜索订阅标题"
          onChange={(event) => setQuery(event.target.value)}
        />
      </label>
      {/* 作用域由人给，不做全量匹配：一段消息里夹带的别的作品，系统认不出来
          是夹带；而你知道自己在补哪一部。 */}
      <p className="form-hint">只在你选中的订阅里比对。至少选一部。</p>
      {subscriptions.isLoading ? <Loading /> : subscriptions.error ? (
        <ErrorState error={subscriptions.error} />
      ) : !options.length ? (
        <Empty hint={query ? "换个词再找找。" : "所有订阅都不缺东西，没什么可补的。"}>
          没有可选的订阅
        </Empty>
      ) : (
        <div className="pack-rows">
          {options.map((item) => (
            <label className={`pack-row${picked.has(item.id) ? " is-picked" : ""}`} key={item.id}>
              <span className="pack-pick">
                <input
                  type="checkbox"
                  disabled={busy}
                  checked={picked.has(item.id)}
                  aria-label={pickLabel(item)}
                  onChange={() => toggle(item.id)}
                />
                <strong>{item.title}</strong>
              </span>
              <span className="pack-file">
                <span className="muted">
                  {item.kind === "movie" ? "电影" : `第 ${item.season || 1} 季`}
                </span>
              </span>
              <span className="pack-meta">
                <span className="muted">{gapLabel(item)}</span>
              </span>
            </label>
          ))}
        </div>
      )}
      <div className="pack-foot">
        <button
          className="primary"
          disabled={busy || !text.trim() || !picked.size}
          onClick={onPreview}
        >
          看看能补什么
        </button>
      </div>
    </section>
  );
}

/**
 * 预览：一条链接一张卡，卡里每一行是它的一个去处。
 *
 * 摊成平表也能勾，但摊平之后就看不出「这两行是同一条链接」——而那正是一段消
 * 息的真实结构：一条链接可能有几个去处。卡头说这条链接是谁（类型 + 尾巴 + 它
 * 自己声称的作品），卡内每行说它到哪去、会怎样、有什么可疑。
 */
function PreviewScreen({
  preview,
  checked,
  setChecked,
  onBack,
  onCommit,
  busy,
}: {
  preview: Preview;
  checked: Record<string, boolean>;
  setChecked: (next: Record<string, boolean>) => void;
  onBack: () => void;
  onCommit: (button: HTMLButtonElement) => void;
  busy: boolean;
}) {
  if (!preview.rows.length) {
    return (
      <section className="pack-panel">
        <Empty hint="115 分享、电驴、磁力三种都认；这段里一条都没有。">
          没有从这段文字里读出链接
        </Empty>
        <div className="pack-foot">
          <button onClick={onBack}>改一改再试</button>
        </div>
      </section>
    );
  }

  const chosen = preview.rows.flatMap((row, index) => row.matches
    .filter((match) => checked[key(index, match.subscriptionId)])
    .map((match) => ({ row, match })));
  // 同一集被两条链接补是常事，报账的时候得算一次。
  const episodes = new Set<string>();
  let movies = 0;
  let scans = 0;
  for (const { row, match } of chosen) {
    if (match.kind === "movie") movies += 1;
    else if (row.transferType === "share") scans += 1;
    else match.fills.forEach((fill) => episodes.add(fill.taskId));
  }
  // 两种后果两个单位（集 / 部），塞进一个「确认这 N 条」正是这一屏以前读不通
  // 的地方。数字交给这句总账，按钮就不必再数一遍。
  const landing = [
    episodes.size ? `${episodes.size} 集` : "",
    movies ? `${movies} 部电影` : "",
  ].filter(Boolean).join("、");
  const tally = [
    landing ? `确认后立即收下 ${landing}` : "",
    scans ? `${scans} 部先扫描目录再挑集` : "",
  ].filter(Boolean).join("；") || "还没有勾选任何一条";

  return (
    <section className="pack-panel">
      <p className="muted">
        读出 {preview.linkCount} 条链接，在你选的 {preview.subscriptionCount} 部里比对
      </p>
      <div className="pack-rows">
        {preview.rows.map((row, index) => (
          <div className="link-card" key={key(index, row.url)}>
            <div className="link-head">
              <strong>{linkKindLabel(row.transferType)}</strong>
              {/* 地址原文以前整行铺开，是行里最长、最不需要读的东西。认得出是
                  哪一条靠的是尾巴那一段，完整地址挂在 title 上备查。 */}
              <span className="link-tail muted" title={row.url}>{linkTail(row.url)}</span>
              {row.hasAccessCode && <span className="muted">带访问码</span>}
            </div>
            {/* 链接自己声称的作品挂在链接头上，不跟某一部并排——「哪个作数」
                就不用再解释一遍：你指定的那部作数，这里只是它自己怎么说。 */}
            {row.structuredTitle && (
              <span className="muted">消息里写的是《{row.structuredTitle}》</span>
            )}
            {/* 资源库早就收录过的链接说一声。分享的目录扫描每秒只发一个请求，
                一个深包要烧掉 115 账号几分钟的限速预算——花在系统已经知道的
                东西上是纯粹的浪费。仍然让勾：作用域是你指定的。 */}
            {row.knownResource && (
              <span className="muted">
                资源库已有（{row.knownResource.firstSeenAt.slice(0, 10)} 收录）
              </span>
            )}
            {row.matches.length ? row.matches.map((match) => {
              const id = key(index, match.subscriptionId);
              return (
                <label className={`pack-row${checked[id] ? " is-picked" : ""}`} key={id}>
                  <span className="pack-pick">
                    <input
                      type="checkbox"
                      checked={Boolean(checked[id])}
                      disabled={busy}
                      aria-label={
                        `用 ${linkKindLabel(row.transferType)} ${linkTail(row.url)} 补 ${match.title}`
                      }
                      onChange={(event) => setChecked({ ...checked, [id]: event.target.checked })}
                    />
                    <strong>{match.title}</strong>
                  </span>
                  <span className="pack-file">
                    <span>{fillsLabel(row, match)}</span>
                  </span>
                  <span className="pack-meta">
                    {/* 你指名了是哪一部，标题比不过你的指定——它只说一句，不拦。
                        贴在这一行，是因为「对不上」是这一部和这条链接之间的关
                        系，不是这条链接的属性。 */}
                    {!match.titleAgrees && (
                      <span className="pack-warn">标题对不上，确认一下别贴错了</span>
                    )}
                  </span>
                </label>
              );
            }) : (
              <span className="muted">对不上你选的任何一部的缺口，这一条不会动。</span>
            )}
          </div>
        ))}
      </div>
      <div className="pack-foot">
        <span className="pack-tally muted">{tally}</span>
        <button disabled={busy} onClick={onBack}>改一改再试</button>
        <button className="primary" disabled={busy || !chosen.length} onClick={event => onCommit(event.currentTarget)}>
          确认
        </button>
      </div>
    </section>
  );
}

function workStatus(scan: Resumable | null): string {
  if (!scan) return "已挑完";
  if (scan.state !== "succeeded") return "扫描中";
  return `还剩 ${scan.remainingCount} 集`;
}

type BatchScan = { subscriptionId: string; jobId: string };

function encodeBatchScan(scan: BatchScan) {
  return `${scan.subscriptionId},${scan.jobId}`;
}

function readBatchScans(params: URLSearchParams): BatchScan[] {
  return [...new Set(params.getAll("batchScan"))].flatMap(entry => {
    const [subscriptionId, jobId, extra] = entry.split(",");
    return subscriptionId && jobId && !extra ? [{ subscriptionId, jobId }] : [];
  });
}

function BatchPickScreen({ batch, attachedTaskCount, onClose, onDone }: {
  batch: BatchScan[];
  attachedTaskCount: number;
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [params, setParams] = useSearchParams();
  const current = batch.find(item => item.jobId === params.get("scan")) ?? batch[0];
  const subscriptions = useQuery({
    queryKey: ["subscriptions", "message-intake"],
    queryFn: () => api<PickableSubscription[]>("/api/v1/subscriptions"),
  });
  const titleOf = (id: string) => subscriptions.data?.find(item => item.id === id)?.title || id;

  const select = (jobId: string) => setParams(current => {
    const next = new URLSearchParams(current);
    next.set("scan", jobId);
    return next;
  }, { replace: true });

  const advance = () => {
    const remaining = batch.filter(item => item.jobId !== current.jobId);
    if (!remaining.length) {
      onClose();
      return;
    }
    setParams(value => {
      const next = new URLSearchParams(value);
      next.delete("batchScan");
      remaining.forEach(item => next.append("batchScan", encodeBatchScan(item)));
      next.set("scan", remaining[0].jobId);
      return next;
    }, { replace: true });
  };

  return <section className="pack-panel">
    {attachedTaskCount > 0 && <p className="muted">{attachedTaskCount} 集已排入 115 离线下载，进度在任务中心。</p>}
    {batch.length > 1 && <div className="work-tabs">
      {batch.map((item, index) => {
        const title = titleOf(item.subscriptionId);
        const sameTitle = batch.filter(other => titleOf(other.subscriptionId) === title).length > 1;
        const active = current.jobId === item.jobId;
        return <button key={item.jobId} type="button" className={active ? "is-current" : undefined}
          aria-pressed={active} onClick={() => { if (!active) select(item.jobId); }}>
          {sameTitle ? `${title} · 扫描 ${index + 1}` : title}
        </button>;
      })}
    </div>}
    <PackFillDialog key={current.jobId} subscriptionId={current.subscriptionId} scanId={current.jobId}
      onClose={advance} onDone={onDone}
      onRestart={{ label: batch.length > 1 ? "挑下一条" : "知道了", run: advance }} />
  </section>;
}

// Older bookmarks identify subscriptions and resolve their most recent scan.
function PickScreen({
  works,
  attachedTaskCount,
  onClose,
  onDone,
}: {
  works: string[];
  attachedTaskCount: number;
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [params, setParams] = useSearchParams();
  const queryClient = useQueryClient();
  const sub = params.get("sub") || "";

  const subscriptions = useQuery({
    queryKey: ["subscriptions", "message-intake"],
    queryFn: () => api<PickableSubscription[]>("/api/v1/subscriptions"),
    enabled: works.length > 0,
  });
  const titleOf = (id: string) => (
    (subscriptions.data || []).find((item) => item.id === id)?.title || id
  );

  const scans = useQueries({
    queries: works.map((id) => ({
      queryKey: ["pack-resume", id],
      queryFn: () => api<{ scan: Resumable | null }>(
        `/api/v1/subscriptions/${encodeURIComponent(id)}/pack/scan`,
      ),
      // 问的是自家 SQLite，不碰 115。只在还有扫描在读目录的时候问，读完就停。
      refetchInterval: (query: { state: { data?: { scan: Resumable | null } } }) => {
        const state = query.state.data?.scan?.state;
        return state === "queued" || state === "running" ? 3000 : false;
      },
    })),
  });

  const open = works
    .map((id, index) => ({ id, scan: scans[index]?.data?.scan || null }))
    .filter((work): work is { id: string; scan: Resumable } => Boolean(work.scan));
  const current = open.find((work) => work.id === sub) || open[0] || null;
  const loading = scans.some((item) => item.isLoading);

  const go = (next: { id: string; scan: Resumable } | null) => setParams((value) => {
    const query = new URLSearchParams(value);
    if (!next) {
      query.delete("sub");
      query.delete("scan");
      return query;
    }
    query.set("sub", next.id);
    // 换一部就换一次扫描。作业号直接填上，省掉落在「贴一个分享链接」那一屏
    // 再点一下「接着挑」——那一屏在这里是另一个功能的入口。
    query.set("scan", next.scan.jobId);
    return query;
  }, { replace: true });

  useEffect(() => {
    if (current) {
      if (current.id !== sub || params.get("scan") !== current.scan.jobId) go(current);
    } else if (sub || params.get("scan")) {
      go(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [current?.id, current?.scan.jobId, sub, params]);

  // 挑完一部（或从这一部退出来）就落到下一部还等着挑的；一部都不剩才是真完了。
  const advance = () => {
    const next = open.find((work) => work.id !== current?.id);
    if (next) go(next);
    else onClose();
  };

  return (
    <section className="pack-panel">
      {attachedTaskCount > 0 && (
        <p className="muted">
          {attachedTaskCount} 集已排入 115 离线下载，进度在任务中心。
        </p>
      )}
      {works.length > 1 && (
        <div className="work-tabs">
          {works.map((id, index) => {
            const scan = scans[index]?.data?.scan || null;
            return (
              <button
                type="button"
                key={id}
                className={current?.id === id ? "is-current" : undefined}
                disabled={!scan}
                onClick={() => scan && go({ id, scan })}
              >
                {titleOf(id)}
                <span className="muted"> · {workStatus(scan)}</span>
              </button>
            );
          })}
        </div>
      )}
      {current ? (
        <PackFillDialog
          key={current.id}
          subscriptionId={current.id}
          onClose={advance}
          onDone={async () => {
            await queryClient.invalidateQueries({ queryKey: ["pack-resume"] });
            await onDone();
          }}
          onRestart={{ label: open.length > 1 ? "挑下一部" : "知道了", run: advance }}
        />
      ) : loading ? (
        <Loading>正在看这一批还有什么可挑</Loading>
      ) : (
        <>
          {works.length > 0 && (
            <Empty hint="剩下的都在任务中心跑，不用守着。">这一批没有要挑的集了</Empty>
          )}
          <div className="pack-foot">
            <button className="primary" onClick={onClose}>知道了</button>
          </div>
        </>
      )}
    </section>
  );
}

/**
 * 批量补集：贴一段频道消息，选定要比对的订阅，把里面的链接认出来补进缺口。
 *
 * 三屏：贴消息 → 预览 → 挑集。预览完全只读——不碰 115、不写资源库、不动任何
 * 任务，所以中途关掉没有任何后果。第三屏是真正干活的地方，全程不离开这一页。
 *
 * 确认那一步把原文一起送回后端，是为了访问码：它常常写在链接旁边的正文里，
 * 服务端重读一遍就能补回链接上，一次都不用把码送进浏览器。
 */
export function MessageIntakeDialog({
  onClose,
  onDone,
}: {
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [params, setParams] = useSearchParams();
  const [text, setText] = useState("");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [preview, setPreview] = useState<Preview | null>(null);
  const [checked, setChecked] = useState<Record<string, boolean>>({});
  const [result, setResult] = useState<CommitResult | null>(null);
  const action = useActionFeedback();

  // 这一批要挑的几部写在地址里，所以刷新、后退、甚至直接贴地址进来都还在挑集
  // 那一屏——扫描作业花掉的是账号的 115 速率预算，丢了就得重来一遍。
  const works = (params.get("works") || "").split(",").filter(Boolean);
  const batch = readBatchScans(params);

  const toggle = (id: string) => setPicked((current) => {
    const next = new Set(current);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });

  const runPreview = () => void action.run(async () => {
    const data = await post<Preview>("/api/v1/message/preview", {
      text,
      subscriptionIds: [...picked],
    });
    setPreview(data);
    // 对得上的默认勾上：预览的意义是让人否掉不该做的，而不是把每一条再点一遍。
    setChecked(Object.fromEntries(
      data.rows.flatMap((row, index) => row.matches.map(
        (match) => [key(index, match.subscriptionId), match.titleAgrees === true],
      )),
    ));
    return data;
  });

  const runCommit = (button: HTMLButtonElement) => void action.run(async () => {
    const selections = (preview?.rows || []).flatMap((row, index) => row.matches
      .filter((match) => checked[key(index, match.subscriptionId)])
      .map((match) => ({
        url: row.url,
        subscriptionId: match.subscriptionId,
        taskIds: row.transferType === "share" && match.kind !== "movie"
          ? []
          : match.fills.map((fill) => fill.taskId),
      })));
    const data = await post<CommitResult>("/api/v1/message/commit", { text, selections });
    if (button.isConnected) {
      markFormSaved(button);
      if (data.scanJobs.length) {
        setParams(current => {
          const next = new URLSearchParams(current);
          for (const name of ["works", "sub", "scan", "batchScan"]) next.delete(name);
          data.scanJobs.forEach(job => next.append("batchScan", encodeBatchScan(job)));
          next.set("scan", data.scanJobs[0].jobId);
          return next;
        }, { replace: true });
      }
      setResult(data);
    }
    await onDone();
    return data;
  });

  return (
    <>
      {batch.length ? (
        <BatchPickScreen batch={batch} attachedTaskCount={result?.attachedTaskCount || 0} onClose={onClose} onDone={onDone} />
      ) : result || works.length ? (
        <PickScreen
          works={works}
          attachedTaskCount={result?.attachedTaskCount || 0}
          onClose={onClose}
          onDone={onDone}
        />
      ) : preview ? (
        <PreviewScreen
          preview={preview}
          checked={checked}
          setChecked={setChecked}
          onBack={() => setPreview(null)}
          onCommit={runCommit}
          busy={action.busy}
        />
      ) : (
        <ComposeScreen
          text={text}
          setText={setText}
          picked={picked}
          toggle={toggle}
          onPreview={runPreview}
          busy={action.busy}
        />
      )}
      <ActionNotice feedback={action.feedback} />
    </>
  );
}
