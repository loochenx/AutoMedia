import { useState } from "react";
import { post } from "../api";
import { ActionNotice, Empty, Status } from "../components/UI";
import type { useActionFeedback } from "../hooks";
import type { EpisodeMappingOverview, SeasonAlias, TmdbSibling } from "../types";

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
  aliases: SeasonAlias[];
};

/** 本剧恒在第一行——所有映射的坐标都记在它的号下面，它是这张表的原点。 */
export function mappingEntries(
  data: EpisodeMappingOverview | undefined,
  tmdbId: number,
  title: string,
): MappingEntry[] {
  const aliases = data?.aliases || [];
  const siblings = data?.siblings || [];
  const owned = (owner: number | null) => aliases.filter(
    (alias) => (alias.sourceTmdbId || null) === owner,
  );
  const entries: MappingEntry[] = [{
    tmdbId,
    title,
    role: "self",
    marker: "",
    usedForDates: true,
    aliases: owned(null),
  }];
  for (const sibling of siblings) {
    entries.push({
      tmdbId: sibling.tmdbId,
      title: sibling.title,
      role: sibling.state,
      marker: sibling.marker || "",
      firstAirDate: sibling.firstAirDate,
      usedForDates: sibling.usedForDates,
      aliases: owned(sibling.tmdbId),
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
      aliases: owned(owner),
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
export function entryHint(entry: MappingEntry, probed: boolean): string {
  // 本剧自己不用说「归不归本订阅」。它只在一种情况下有话讲：探过了，没算出任何
  // 映射——那不是「没数据」，是一条结论：发布组的编号跟 TMDB 本来就对得上。
  if (entry.role === "self") {
    return entry.aliases.length || !probed ? "" : "编号与 TMDB 一致，不需要翻译";
  }
  const landing = entry.role === "duplicate"
    ? "同一部剧，同一套集号"
    : entry.role === "allowed"
      ? "资源可以归入本订阅"
      : "资源不归本订阅";
  // 已经真的算出过映射的条目不用再说「可以用来推算」——它底下那条就是。
  if (entry.aliases.length) return landing;
  return `${landing}；${
    entry.usedForDates ? "播出日期用来推算映射" : "集号和本剧对不上，不参与推算"
  }`;
}

const ROLE_LABELS: Record<MappingEntry["role"], string> = {
  self: "本剧",
  duplicate: "同名重复条目",
  allowed: "已放行",
  blocked: "",
};

function entryMeta(entry: MappingEntry): string {
  const role = entry.role === "blocked" ? entry.marker : ROLE_LABELS[entry.role];
  return [
    `TMDB ${entry.tmdbId}`,
    entry.role === "self" ? "" : role,
    entry.firstAirDate ? `首播 ${entry.firstAirDate.slice(0, 10)}` : "",
  ].filter(Boolean).join(" · ");
}

function aliasStatus(alias: SeasonAlias): { value: string; label: string } {
  if (alias.applied) return { value: "ok", label: "已应用到资源库" };
  if (alias.state === "rejected") return { value: "failed", label: "已标记为错误" };
  return alias.state === "active"
    ? { value: "warning", label: "证据充分，待应用" }
    : { value: "warning", label: "证据不足，待确认" };
}

/**
 * 详情网格那一行说什么。要人动手的排在最前，因为那是唯一需要人看见的状态。
 */
export function mappingSummary(
  data: EpisodeMappingOverview | undefined,
): { tone: "ok" | "warning" | null; text: string } {
  const aliases = data?.aliases || [];
  const siblings = data?.siblings || [];
  const pending = aliases.filter(
    (alias) => !alias.applied && alias.state !== "rejected",
  ).length;
  if (pending > 0) return { tone: "warning", text: `${pending} 条映射待确认` };
  const family = siblings.length ? `同族 ${siblings.length} 条` : "";
  const applied = aliases.filter((alias) => alias.applied).length;
  if (applied > 0) {
    return { tone: null, text: [`已应用 ${applied} 条`, family].filter(Boolean).join(" · ") };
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
 * TMDB 把同一部剧拆成了好几条：重剪版、年番、续作，甚至干脆是条重复。这些条目
 * 干两件事——**默认不绑**（《完美世界合集篇》的名字里带着《完美世界》，子串匹配
 * 照样命中，重剪版的集号会被记成正片的），以及**当日期表**（映射的偏移就是拿它们
 * 的播出日期对撞出来的）。自动搜靠的是名字，换了主名的兄弟（《斩神 第2季》之于
 * 《斩神之凡尘神域》）未必搜得出来，所以留了一个直接粘 TMDB ID 的口子。
 */
export function EpisodeMappingDialog({
  subscriptionId,
  tmdbId,
  title,
  data,
  action,
  onChanged,
}: {
  subscriptionId: string;
  tmdbId: number;
  title: string;
  data: EpisodeMappingOverview | undefined;
  action: Action;
  onChanged: () => Promise<void>;
}) {
  const [draft, setDraft] = useState("");
  const entries = mappingEntries(data, tmdbId, title);
  const probed = Boolean(data?.probe?.lastRunAt);
  const empty = entries.length === 1 && !entries[0].aliases.length;

  const act = (alias: SeasonAlias, verb: "apply" | "reject") => void action.run(async () => {
    const result = await post(
      `/api/v1/subscriptions/${subscriptionId}/season-aliases/${alias.publisherSeason}/${verb}`,
    );
    await onChanged();
    return result;
  }, verb === "apply" ? "已应用，等资源的任务下一轮就能选到源" : "已标记为错误");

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

  return (
    <>
      <p className="form-hint">
        发布组写的季号和集号是另一套编号，这里把它翻成 TMDB 的坐标；同一部剧在 TMDB
        上的其它条目也在这张表里，它们的资源默认不归本订阅。
      </p>
      {empty ? (
        <Empty hint={data?.probe?.lastRunAt
          ? "同族条目和编号差异都可以手工补：粘一个 TMDB ID 加进名单，或者重新探测一次。"
          : "探测会按剧名去 TMDB 找同族条目，再拿它们的播出日期推算发布组的季号落在哪。"}>
          {data?.probe?.lastRunAt
            ? "编号和 TMDB 一致，也没有同族条目"
            : "还没探测过这部剧的编号"}
        </Empty>
      ) : (
        <section className="mapping-list">
          {entries.map((entry) => (
            <article className="mapping-entry" key={entry.tmdbId}>
              <header>
                <div>
                  <strong>{entry.title}{entry.role === "self" ? " · 本剧" : ""}</strong>
                  <p>{entryMeta(entry)}</p>
                  {entryHint(entry, probed) && <p>{entryHint(entry, probed)}</p>}
                </div>
                {(entry.role === "blocked" || entry.role === "allowed") && (
                  <div className="candidate-actions">
                    {entry.role === "blocked" ? (
                      <button disabled={action.busy} onClick={() => setState(entry, "allowed")}>
                        放行
                      </button>
                    ) : (
                      <button disabled={action.busy} onClick={() => setState(entry, "blocked")}>
                        改回不绑
                      </button>
                    )}
                  </div>
                )}
              </header>
              {entry.aliases.map((alias) => (
                <div className="mapping-alias" key={alias.publisherSeason}>
                  <div>
                    <strong>{alias.summary}</strong>
                    {alias.basis && <p>依据：{alias.basis}</p>}
                    {alias.segments.length > 1 && (
                      <p>这一季在 TMDB 上跨了 {alias.segments.length} 季，应用时整季一起生效</p>
                    )}
                    {alias.matches.length > 0 && (
                      <p>
                        {alias.matches.length} 份资源的发布日期与播出日期分别差{" "}
                        {alias.matches.map((match) => `${match.days}`).join(" / ")} 天
                      </p>
                    )}
                    {alias.reason && <p>{alias.reason}</p>}
                    <p><Status {...aliasStatus(alias)} /></p>
                  </div>
                  <div className="candidate-actions">
                    {!alias.applied && alias.state !== "rejected" && (
                      <button
                        className="primary"
                        disabled={action.busy}
                        onClick={() => act(alias, "apply")}
                      >
                        应用到资源库
                      </button>
                    )}
                    {alias.state !== "rejected" && (
                      <button disabled={action.busy} onClick={() => act(alias, "reject")}>
                        这是错的
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </article>
          ))}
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
