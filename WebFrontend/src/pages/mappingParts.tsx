import { useState } from "react";
import { post } from "../api";
import { PosterImage } from "../components/PosterImage";
import { ActionNotice, Empty, Status } from "../components/UI";
import type { useActionFeedback } from "../hooks";
import type {
  EpisodeMappingOverview,
  SeasonAlias,
  TmdbSeasonShape,
  TmdbSibling,
} from "../types";

type Action = ReturnType<typeof useActionFeedback>;

/**
 * 一个 TMDB 条目，和它在这部剧的映射里担的角色。
 *
 * 「发布组季号对照」和「同族条目」从前是两个列表，其实是同一个问题的两半：
 * 这个编号落到本剧的第几季第几集。``season_alias.source_tmdb_id`` 记的就是
 * 「这条映射由哪个条目算出来」——为空是本剧自己的剧集组，有值是那个同族条目。
 * 所以一行一个条目，映射挂在推算出它的那一行底下，位置本身就把出处说完了。
 */
export type MappingEntry = {
  tmdbId: number;
  title: string;
  role: "self" | "blocked" | "allowed" | "duplicate";
  marker: string;
  firstAirDate?: string | null;
  usedForDates: boolean;
  /** 共几季、每季多少集。空数组是「还没查过」，界面上说「季数未知」。 */
  seasons: TmdbSeasonShape[];
  posterURL?: string | null;
  aliases: SeasonAlias[];
  /**
   * 本订阅名下已生效的别名，恰好和这个条目算出来的落点完全一致时，是不是靠
   * 剧集组算出来的（否则是后备规律）——不占季号，只用来选「一致」那句文案。
   * ``undefined`` 表示这个条目和本订阅现有别名都对不上。
   */
  sameAsSelfViaGroup?: boolean;
};

/** 本订阅恒在第一行——所有映射的坐标都记在它的号下面，它是这张表的原点。 */
export function mappingEntries(
  data: EpisodeMappingOverview | undefined,
  tmdbId: number,
  title: string,
  posterURL?: string | null,
  firstAirDate?: string | null,
): MappingEntry[] {
  const aliases = data?.aliases || [];
  const siblings = data?.siblings || [];
  const owned = (owner: number | null) => aliases.filter(
    (alias) => (alias.sourceTmdbId || null) === owner,
  );
  const selfAliases = owned(null);
  // 本订阅名下已生效的别名，和哪些同族条目的落点完全一致——那些条目自己不用
  // 再占一条别名，界面上借这张表判断该显示「与本订阅剧集组一致」还是「别名
  // 一致」。
  const sameAsSelf = new Map<number, boolean>();
  for (const alias of selfAliases) {
    if (!alias.applied || !alias.sameAs?.length) continue;
    const viaGroup = Boolean(alias.basis?.startsWith("TMDB 剧集组"));
    for (const id of alias.sameAs) sameAsSelf.set(id, viaGroup);
  }
  const entries: MappingEntry[] = [{
    tmdbId,
    title,
    role: "self",
    marker: "",
    // 本订阅的首播日期和海报都从详情那一份来，不用后端在这个接口再给一遍。
    firstAirDate,
    usedForDates: true,
    seasons: data?.self?.seasons || [],
    posterURL,
    aliases: selfAliases,
  }];
  for (const sibling of siblings) {
    entries.push({
      tmdbId: sibling.tmdbId,
      title: sibling.title,
      role: sibling.state,
      marker: sibling.marker || "",
      firstAirDate: sibling.firstAirDate,
      usedForDates: sibling.usedForDates,
      seasons: sibling.seasons || [],
      posterURL: sibling.posterURL,
      aliases: owned(sibling.tmdbId),
      sameAsSelfViaGroup: sameAsSelf.get(sibling.tmdbId),
    });
  }
  // 出处不在名单里的映射不该有，真有了也不能让它凭空消失——按它自己报的名字
  // 补一行，起码看得见是谁算的。
  const known = new Set(entries.map((entry) => entry.tmdbId));
  for (const alias of aliases) {
    const owner = alias.sourceTmdbId;
    if (!owner || known.has(owner)) continue;
    known.add(owner);
    entries.push({
      tmdbId: owner,
      title: alias.sourceTitle || "名单外的条目",
      role: "blocked",
      marker: "",
      usedForDates: true,
      seasons: [],
      aliases: owned(owner),
      sameAsSelfViaGroup: sameAsSelf.get(owner),
    });
  }
  return entries;
}

/**
 * 挡资源和配日期表是两回事，一句话要把两条轴都交代清楚。
 *
 * 放行过的条目谁也不挡；``blocked`` 的挡资源；而够不够格拿播出日期去推算映射，
 * 看的是它说不说得清自己是同一批集（合集篇把好几集压成一集，番外是另一个故事），
 * 和挡不挡资源无关。写成一句 `usedForDates ? A : B`，「已放行」的条目底下就会
 * 跟着一句「只用来挡资源」，自相矛盾。所以两条轴各占一个分句，谁也不替谁说话。
 */
export function entryHint(
  entry: MappingEntry,
  probed: boolean,
  self?: EpisodeMappingOverview["self"],
): string {
  // 本订阅自己不用说「归不归本订阅」，但要交代它的别名是怎么来的：已经生效的
  // 别名就报一句依据；一条别名都没有、又确实探过了，那是一条结论——资源的
  // 编号跟 TMDB 本来就对得上，不是「没数据」。
  if (entry.role === "self") {
    const appliedBasis = [...new Set(
      entry.aliases
        .filter((alias) => alias.applied && alias.basis)
        .map((alias) => alias.basis as string),
    )];
    const base = appliedBasis.length
      ? `别名：${appliedBasis.join("、")}`
      : entry.aliases.length || !probed ? "" : "编号与 TMDB 一致，不需要别名";
    // 剧集组分不出来（或者人关掉了）时，那句「为什么」跟着别名一起摆出来，
    // 不然「换个组」的入口摆在那儿，人却不知道现在为什么是这个状态。
    const groupNote = self?.groups?.length && !self.groupId && self.groupReason
      ? self.groupReason
      : "";
    return [base, groupNote].filter(Boolean).join("；");
  }
  // 同名重复条目不参与拦截，「归不归本订阅」无从说起，也不另起名目解释它是什么：
  // 在人眼里它和别的条目一样，只看映射了没有。
  const landing = entry.role === "allowed"
    ? "资源可以归入本订阅"
    : entry.role === "blocked" ? "资源不归本订阅" : "";
  // 已经映射过的条目不用再说「可以用来推算」——状态标签就是结果。
  if (entry.aliases.length) return landing;
  return [
    landing,
    entry.usedForDates ? "播出日期用来推算映射" : "集号和本订阅对不上，不参与推算",
  ].filter(Boolean).join("；");
}

/**
 * 一个条目在映射这件事上的状态。**这是界面上唯一该出现的映射结构。**
 *
 * 底下那些「资源方第 2 季 → TMDB 第 1 季第 53 集起」是词典的内部结构：它由映射
 * 算出来，供翻译时查，人既不需要逐条确认，也不需要知道它拆成了几条。人说的是
 * 一句话——「按这个条目的编号来」——那就该是一行一个状态、一次点击。
 *
 * 四种状态里**没有一种是「等你确认」**：判得死的算完就生效，判不死的就是映射
 * 失败（``unresolved``），出口只有重新映射。第五种 ``same`` 是这个条目自己压根
 * 没有别名，但它算出来的落点和本订阅现有别名完全一致——不用再映射一遍。
 */
export function entryMappingState(
  entry: MappingEntry,
): "none" | "unresolved" | "applied" | "rejected" | "same" {
  if (!entry.aliases.length) {
    return entry.sameAsSelfViaGroup === undefined ? "none" : "same";
  }
  if (entry.aliases.some((alias) => alias.applied)) return "applied";
  if (entry.aliases.every((alias) => alias.state === "rejected")) return "rejected";
  return "unresolved";
}

/**
 * 「与本订阅一致」那句话该怎么说：本订阅这条别名是靠剧集组算出来的就说剧集组，
 * 否则是后备规律，说「别名一致」——这是按条目现算的，不能塞进下面那张静态表。
 */
export function sameAsSelfLabel(entry: MappingEntry): string {
  return entry.sameAsSelfViaGroup ? "与本订阅剧集组一致" : "与本订阅别名一致";
}

/** 没算出来时那句「为什么」。生效了的行不给理由——那又成了让人琢磨的东西。 */
export function entryReason(entry: MappingEntry): string {
  const hit = entry.aliases.find((alias) => !alias.applied && alias.reason);
  return hit?.reason ? `没能算出映射：${hit.reason}` : "";
}

const MAPPING_STATUS: Record<string, { value: string; label: string }> = {
  applied: { value: "ok", label: "已作为别名映射" },
  unresolved: { value: "warning", label: "没能算出映射" },
  rejected: { value: "failed", label: "已标记为错误" },
};

const CHINESE_DIGITS = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十"];

/** 一行摆下去最多四段，再多只会把行挤爆；余下的用省略号交代还有。 */
const MAX_SEASON_SEGMENTS = 4;

/**
 * 第一行：**这是哪一条**。标题、首播日期，同族条目再带上它的标记或「已放行」。
 *
 * 三条同名的《一念永恒》里，能把它们分开的只有首播日期和海报，所以日期跟着
 * 标题走，第二行让给编号结构。本订阅不在这里标，它在操作区是个标签；同名重复
 * 条目哪里都不标，只按映射了没有挂状态标签。
 */
export function entryTitleLine(entry: MappingEntry): string {
  const role = entry.role === "blocked"
    ? entry.marker
    : entry.role === "allowed" ? "已放行" : "";
  return [
    entry.title,
    entry.firstAirDate ? `首播 ${entry.firstAirDate.slice(0, 10)}` : "",
    role,
  ].filter(Boolean).join(" · ");
}

/**
 * 「共四季 · S01E52/S02E54/S03E59/S04E35」。
 *
 * 这一句才是这次要摆出来的东西：52+54+59+35 = 200，挨着本订阅那行的
 * 「共一季 · S01E200」，「发布组的第 3 季就是本订阅第 107 集起」自己就跳出来了。
 * 查不到季集结构时返回空串——写「共 0 季」是在陈述一个假事实，那条剧只是还没
 * 被探测补上这一列而已。
 */
export function seasonLine(seasons: TmdbSeasonShape[]): string {
  if (!seasons.length) return "";
  const count = seasons.length <= 10
    ? `共${CHINESE_DIGITS[seasons.length]}季`
    : `共 ${seasons.length} 季`;
  const shown = seasons.slice(0, MAX_SEASON_SEGMENTS).map(
    (item) => `S${String(item.season).padStart(2, "0")}E${item.episodeCount}`,
  );
  if (seasons.length > MAX_SEASON_SEGMENTS) shown.push("…");
  return `${count} · ${shown.join("/")}`;
}

/** 第二行：**它和本订阅差在哪**。TMDB 号加编号结构。 */
export function entryMeta(entry: MappingEntry): string {
  return [`TMDB ${entry.tmdbId}`, seasonLine(entry.seasons)]
    .filter(Boolean).join(" · ");
}

/**
 * 详情网格那一行说什么。要人动手的排在最前，因为那是唯一需要人看见的状态。
 */
export function mappingSummary(
  data: EpisodeMappingOverview | undefined,
): { tone: "ok" | "warning" | null; text: string } {
  const aliases = data?.aliases || [];
  const siblings = data?.siblings || [];
  // 「还没对上」排在「没算出来」前面：前者说的是库里压着一批翻不动的资源，后者
  // 说的是某个条目算不出映射。数的是条目，不是底下那些季号对照——那是词典的内部
  // 结构，一个字都不该漏到这一行来。
  if ((data?.pendingSeasons?.length || 0) > 0) {
    return { tone: "warning", text: "资源编号还没和 TMDB 对上" };
  }
  const sources = new Set<number | null>();
  const appliedSources = new Set<number | null>();
  for (const alias of aliases) {
    if (alias.state === "rejected") continue;
    const owner = alias.sourceTmdbId || null;
    (alias.applied ? appliedSources : sources).add(owner);
  }
  const unresolved = [...sources].filter((owner) => !appliedSources.has(owner)).length;
  if (unresolved > 0) {
    return { tone: "warning", text: `${unresolved} 个条目没能算出映射` };
  }
  // 本订阅和同族是两件不同的事，分开说：前者报一句依据，后者数几个条目借了它的
  // 编号。都数的是条目，不是底下拆出来的季号对照——那是词典的内部结构。
  const selfBasis = [...new Set(
    aliases
      .filter((alias) => !alias.sourceTmdbId && alias.applied && alias.basis)
      .map((alias) => alias.basis as string),
  )];
  const selfText = selfBasis.length ? `别名：${selfBasis.join("、")}` : "";
  const appliedSiblingCount = [...appliedSources].filter((owner) => owner !== null).length;
  const siblingText = appliedSiblingCount > 0 ? `${appliedSiblingCount} 个条目已作为别名映射` : "";
  const family = siblings.length ? `同族 ${siblings.length} 条` : "";
  if (selfText || siblingText) {
    return { tone: null, text: [selfText, siblingText, family].filter(Boolean).join(" · ") };
  }
  if (family) return { tone: null, text: `编号一致 · ${family}` };
  // 「探过了没差异」和「从没探过」是两件事。前者是结论，后者只是还没问过。
  return { tone: null, text: data?.probe?.lastRunAt ? "未发现编号差异" : "尚未探测" };
}

/** 探测还在跑的时候要接着轮询；排队和失败也得看得见，所以看的是最新那一条。 */
export function probeRunning(data: EpisodeMappingOverview | undefined): boolean {
  const state = data?.probe?.state;
  return state === "queued" || state === "running" || state === "waiting_retry";
}

/**
 * 剧集映射：这部剧的编号落到 TMDB 的哪一套坐标上。
 *
 * 本订阅天生有两套编号：主命名是 TMDB 默认季集；别名来自它自己在 TMDB 上的
 * 剧集组——整部剧只认一个组，探测算完就生效，弹窗里能换组或关掉。组覆盖不到
 * 的季号，退回两种后备规律（季标签只是装饰 / 全剧连续编号），一样记在本订阅
 * 名下。
 *
 * TMDB 还把同一部剧拆成了好几条：重剪版、年番、续作，甚至干脆是条重复。这些
 * 条目干两件事——**默认不绑**（《完美世界合集篇》的名字里带着《完美世界》，
 * 子串匹配照样命中，重剪版的集号会被记成正片的），以及**当日期表**（映射的
 * 偏移就是拿它们的播出日期对撞出来的）。自动搜靠的是名字，换了主名的兄弟
 * （《斩神 第2季》之于《斩神之凡尘神域》）未必搜得出来，所以留了一个直接粘
 * TMDB ID 的口子。它算出来的落点如果和本订阅现有别名完全一致，就记在本订阅
 * 名下，那一行只显示「与本订阅一致」，不再单占一条别名。
 */
export function EpisodeMappingDialog({
  subscriptionId,
  tmdbId,
  title,
  posterURL,
  firstAirDate,
  data,
  action,
  onChanged,
}: {
  subscriptionId: string;
  tmdbId: number;
  title: string;
  posterURL?: string | null;
  firstAirDate?: string | null;
  data: EpisodeMappingOverview | undefined;
  action: Action;
  onChanged: () => Promise<void>;
}) {
  const [draft, setDraft] = useState("");
  const entries = mappingEntries(data, tmdbId, title, posterURL, firstAirDate);
  const probed = Boolean(data?.probe?.lastRunAt);
  // 本订阅一条别名都没有、又没有同族条目时才真的「什么都没有」；探到了剧集组
  // 就还有事可做——挑一个组，或者看一眼「为什么分不清」，这行不能被空态吞掉。
  const empty = entries.length === 1 && !entries[0].aliases.length
    && !(data?.self?.groups?.length);
  const pendingSeasons = data?.pendingSeasons || [];

  // 推翻是人唯一的否决权，也是唯一能撤下一条已生效对照的东西。没有对应的「采信」
  // ——判得死的算完就生效，判不死的就是失败，没有中间态可以让人一键采信。
  const reject = (entry: MappingEntry) => void action.run(async () => {
    const result = await post(
      `/api/v1/subscriptions/${subscriptionId}/episode-mapping/${entry.tmdbId}/reject`,
    );
    await onChanged();
    return result;
  }, "已标记为错误");

  // 映射走的是探测那条作业线，所以按钮点完只能说「算起来了」。真正的结论要等
  // 作业跑完、弹窗轮询刷新出那一行才看得到。
  const mapFrom = (entry: MappingEntry) => void action.run(async () => {
    const result = await post(
      `/api/v1/subscriptions/${subscriptionId}/tmdb-siblings/${entry.tmdbId}/map`,
    );
    await onChanged();
    return result;
  }, `正在按《${entry.title}》的编号推算别名`);

  const setState = (entry: MappingEntry, state: TmdbSibling["state"]) =>
    void action.run(async () => {
      const result = await post(
        `/api/v1/subscriptions/${subscriptionId}/tmdb-siblings/${entry.tmdbId}`,
        { state },
      );
      await onChanged();
      return result;
    }, state === "allowed" ? "已放行，这个条目的资源可以归入本订阅" : "已改回默认不绑");

  const add = () => void action.run(async () => {
    const result = await post(
      `/api/v1/subscriptions/${subscriptionId}/tmdb-siblings`,
      { tmdbId: Number(draft) },
    );
    setDraft("");
    await onChanged();
    return result;
  }, "已加入名单，默认不绑");

  // 换剧集组或者关掉它，走的也是探测那条作业线——选完只能说「算起来了」，
  // 结论要等作业跑完、这次请求刷新出新的 basis 才看得到。
  const setGroup = (groupId: string | null) => {
    const group = data?.self?.groups?.find((item) => item.id === groupId);
    void action.run(async () => {
      const result = await post(
        `/api/v1/subscriptions/${subscriptionId}/season-aliases/group`,
        { groupId },
      );
      await onChanged();
      return result;
    }, groupId
      ? `正在按剧集组「${group?.name ?? ""}」推算别名`
      : "已停用剧集组，正在重新推算别名");
  };

  return (
    <>
      {/* 中文句子里不留 JSX 折行留下的那个空格：整句进表达式，折行由加号接。 */}
      <p className="form-hint">
        {"资源里的季号和集号常常是另一套编号。本订阅在 TMDB 上的剧集组默认就是一套别名；"
          + "剧集组覆盖不到的，把季集结构对得上的 TMDB 条目映射到订阅，它的编号也会成为"
          + "别名。这些条目自己的资源默认不归本订阅。"}
      </p>
      {pendingSeasons.length > 0 && (
        <p className="form-hint" role="status">
          {`资源库里有标着${
            pendingSeasons.map((season) => `第 ${season} 季`).join("、")
          }的资源，编号还没和 TMDB 对上，它们转存前会停下来等你确认。`
            + "下面挑一个季集结构对得上的条目，点「映射到订阅」。"}
        </p>
      )}
      {empty ? (
        <Empty hint={data?.probe?.lastRunAt
          ? "同族条目和编号差异都可以手工补：粘一个 TMDB ID 加进名单，或者重新探测一次。"
          : "探测会按剧名去 TMDB 找同族条目，再拿它们的播出日期算出资源的编号落在哪。"}>
          {data?.probe?.lastRunAt
            ? "编号和 TMDB 一致，也没有同族条目"
            : "还没探测过这部剧的编号"}
        </Empty>
      ) : (
        <section className="mapping-list">
          {entries.map((entry) => {
            const mapped = entryMappingState(entry);
            return (
            <article className="mapping-entry" key={entry.tmdbId}>
              <header>
                <div className="mapping-poster">
                  <PosterImage src={entry.posterURL} title={entry.title} />
                </div>
                <div className="mapping-headline">
                  <strong>{entryTitleLine(entry)}</strong>
                  <p>{entryMeta(entry)}</p>
                  {entryReason(entry) && <p>{entryReason(entry)}</p>}
                  {entryHint(entry, probed, data?.self) && (
                    <p>{entryHint(entry, probed, data?.self)}</p>
                  )}
                </div>
                <div className="candidate-actions">
                  {/* 本订阅那一行挂一个标签，探到了非空剧集组就再摆一个下拉框——
                      换组或者关掉都走它，重新探测走标题旁边的「重新探测」。 */}
                  {entry.role === "self" && <Status value="self" label="本订阅" />}
                  {entry.role === "self" && (data?.self?.groups?.length || 0) > 0 && (
                    <select
                      aria-label="本订阅的剧集组"
                      value={data?.self?.groupId ?? ""}
                      disabled={action.busy}
                      onChange={(event) => setGroup(event.target.value || null)}
                    >
                      {data?.self?.groups?.map((group) => (
                        <option key={group.id} value={group.id}>{`剧集组「${group.name}」`}</option>
                      ))}
                      <option value="">不用剧集组</option>
                    </select>
                  )}
                  {/* same：这个条目自己没有别名，但落点和本订阅现有别名完全一致，
                      不用再映射一遍，也就没有「这是错的」「映射到订阅」这两个
                      按钮——真出错了，推翻的是本订阅那条别名。 */}
                  {entry.role !== "self" && mapped !== "none" && (
                    mapped === "same"
                      ? <Status value="ok" label={sameAsSelfLabel(entry)} />
                      : <Status {...MAPPING_STATUS[mapped]} />
                  )}
                  {/* 「映射到订阅」拿它的编号当别名；「放行」说的是它自己的资源
                      归不归本订阅——两回事，所以同名重复条目两个都有。 */}
                  {entry.role !== "self" && mapped !== "none" && mapped !== "rejected"
                    && mapped !== "same" && (
                    <button disabled={action.busy} onClick={() => reject(entry)}>
                      这是错的
                    </button>
                  )}
                  {entry.role !== "self" && mapped !== "same" && (
                    <button disabled={action.busy} onClick={() => mapFrom(entry)}>
                      {mapped === "none" ? "映射到订阅" : "重新映射"}
                    </button>
                  )}
                  {entry.role === "blocked" ? (
                    <button disabled={action.busy} onClick={() => setState(entry, "allowed")}>
                      放行
                    </button>
                  ) : entry.role === "allowed" ? (
                    <button disabled={action.busy} onClick={() => setState(entry, "blocked")}>
                      改回不绑
                    </button>
                  ) : null}
                </div>
              </header>
            </article>
            );
          })}
        </section>
      )}
      <div className="candidate-tools">
        <input
          type="number"
          min="1"
          value={draft}
          placeholder="搜漏了就粘 TMDB ID"
          onChange={(event) => setDraft(event.target.value)}
        />
        <button disabled={action.busy || !Number(draft)} onClick={add}>加入名单</button>
      </div>
      <ActionNotice feedback={action.feedback} />
    </>
  );
}
