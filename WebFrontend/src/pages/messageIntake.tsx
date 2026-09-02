import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading } from "../components/UI";
import { useActionFeedback } from "../hooks";
import { linkKindLabel } from "../uiLabels";
import { episodeCode } from "./packParts";

type Fill = { taskId: string; season: number; episode: number; title?: string | null };

type LinkMatch = {
  subscriptionId: string;
  title: string;
  kind?: string | null;
  season: number;
  titleAgrees: boolean;
  fills: Fill[];
};

type LinkRow = {
  url: string;
  transferType: string;
  transferLabel: string;
  hasAccessCode: boolean;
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
  const ed2k = /^ed2k:\/\/\|file\|([^|]+)\|/i.exec(url);
  if (ed2k) return decodeURIComponent(ed2k[1]);
  const magnet = /[?&]dn=([^&]+)/i.exec(url);
  if (magnet) {
    try {
      return decodeURIComponent(magnet[1]);
    } catch {
      return magnet[1];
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
 * 点集——确认之后交给「手动补集」那次扫描，它读得到目录。离线链接相反：文件
 * 名里就写着是第几集，确认即投递。
 */
function fillsLabel(row: LinkRow, match: LinkMatch): string {
  if (row.transferType === "share" && match.kind !== "movie") {
    return `扫描后逐集挑，这部还缺 ${match.fills.length} 集`;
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
          placeholder="把频道里那段消息整段贴进来，链接、访问码、集数说明都留着"
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      <p className="form-hint">
        115 分享、电驴、磁力都认，一段里有几条就读几条；访问码写在链接旁边的
        文字里也认得出来，不用手工拆开。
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
  onCommit: () => void;
  busy: boolean;
}) {
  const chosen = Object.values(checked).filter(Boolean).length;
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

  // 一条链接命中两部订阅就是两个决定，摊平成两行。挤在一行里的话，勾选框和
  // 它管的那一部之间就得靠缩进说话，而缩进说不清楚。
  const entries = preview.rows.flatMap((row, index) => (
    row.matches.length
      ? row.matches.map((match) => ({ row, index, match }))
      : [{ row, index, match: null as LinkMatch | null }]
  ));

  return (
    <section className="pack-panel">
      <p className="muted">
        读出 {preview.linkCount} 条链接，在你选的 {preview.subscriptionCount} 部里比对
      </p>
      <div className="pack-rows">
        {entries.map(({ row, index, match }) => {
          const id = key(index, match?.subscriptionId || "none");
          return (
            <div className={`pack-row${checked[id] ? " is-picked" : ""}`} key={id}>
              <label className="pack-pick">
                <input
                  type="checkbox"
                  checked={Boolean(checked[id])}
                  disabled={!match}
                  aria-label={match
                    ? `用 ${linkKindLabel(row.transferType)} ${linkTail(row.url)} 补 ${match.title}`
                    : `${linkKindLabel(row.transferType)} ${linkTail(row.url)} 没有可补的地方`}
                  onChange={(event) => setChecked({ ...checked, [id]: event.target.checked })}
                />
                <strong>{linkKindLabel(row.transferType)}</strong>
              </label>
              <div className="pack-file">
                <strong>
                  {match
                    ? `${match.title} · ${fillsLabel(row, match)}`
                    : "对不上你选的任何一部的缺口，这一条不会动。"}
                </strong>
                {row.structuredTitle && (
                  <span className="muted">消息里认出的是《{row.structuredTitle}》</span>
                )}
                <span className="pack-path" title={row.url}>{row.url}</span>
              </div>
              <div className="pack-meta">
                {/* 你指名了是哪一部，标题比不过你的指定——它只说一句，不拦。 */}
                {match && !match.titleAgrees && (
                  <span className="pack-warn">标题对不上，确认一下别贴错了</span>
                )}
                {row.hasAccessCode && <span className="muted">带访问码</span>}
              </div>
            </div>
          );
        })}
      </div>
      <div className="pack-foot">
        <button disabled={busy} onClick={onBack}>改一改再试</button>
        <button className="primary" disabled={busy || !chosen} onClick={onCommit}>
          确认这 {chosen} 条
        </button>
      </div>
    </section>
  );
}

function DoneScreen({ result, onClose }: { result: CommitResult; onClose: () => void }) {
  const navigate = useNavigate();
  return (
    <section className="pack-panel">
      {result.attachedTaskCount > 0 && (
        <p className="muted">
          {result.attachedTaskCount} 集已排入 115 离线下载，进度在任务中心。
        </p>
      )}
      {result.scanJobs.length > 0 && (
        <>
          <p className="muted">
            分享要先读一遍目录才知道哪个文件是哪一集，扫描已经开始：
          </p>
          <div className="pack-rows">
            {result.scanJobs.map((job) => (
              <div className="pack-row" key={job.jobId}>
                <div className="pack-file"><strong>{job.title}</strong></div>
                <div className="pack-meta">
                  <button
                    onClick={() => navigate(
                      `/subscriptions/${encodeURIComponent(job.subscriptionId)}`
                      + `?action=pack&scan=${encodeURIComponent(job.jobId)}`,
                    )}
                  >
                    去挑集
                  </button>
                </div>
              </div>
            ))}
          </div>
        </>
      )}
      <div className="pack-foot">
        <button className="primary" onClick={onClose}>知道了</button>
      </div>
    </section>
  );
}

/**
 * 从消息补集：贴一段频道消息，选定要比对的订阅，把里面的链接认出来补进缺口。
 *
 * 三屏：填 → 预览 → 结果。预览完全只读——不碰 115、不写资源库、不动任何任务，
 * 所以中途关掉没有任何后果。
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
  const [text, setText] = useState("");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [preview, setPreview] = useState<Preview | null>(null);
  const [checked, setChecked] = useState<Record<string, boolean>>({});
  const [result, setResult] = useState<CommitResult | null>(null);
  const action = useActionFeedback();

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
        (match) => [key(index, match.subscriptionId), true],
      )),
    ));
    return data;
  });

  const runCommit = () => void action.run(async () => {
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
    setResult(data);
    await onDone();
    return data;
  });

  return (
    <>
      {result ? (
        <DoneScreen result={result} onClose={onClose} />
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
