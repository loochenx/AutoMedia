import { episodeStatusLabel } from "../uiLabels";
import type { LibraryItem } from "../types";

// 剧集只有一根轴，缺集优先：缺集 → 完结 → 追更中。完结与追更中说的是这部剧
// 在 TMDB 上播完没有，跟「我这儿齐不齐」是两件事——后者由订阅角标承接。
// in_library 是连播出状态都还没取回来时的退路，不是一种结论。
const statusLabels: Record<string, string> = {
  // 电影只有在与不在，没有第三种；详情页那一行现在叫「状态」，
  // 写「电影已入库」等于把类型再说一遍。
  complete: "已入库",
  ended: "完结",
  current_complete: "追更中",
  partial: "缺集",
  missing: "存在缺集",
  in_library: "已入库",
  not_in_library: "未入库",
};

export function episodeProgress(item: LibraryItem) {
  const present = Number(item.presentEpisodeCount || 0);
  const expected = Number(item.expectedEpisodeCount || 0);
  if (item.expectedEpisodeCountKnown && expected > 0) {
    return `${present}/${expected} 集`;
  }
  const season = Number(item.latestEpisodeSeason || 0);
  const episode = Number(item.latestEpisodeNumber || 0);
  if (season > 0 && episode > 0) {
    return `已入库 ${present} 集 · 更新至第 ${season} 季第 ${episode} 集`;
  }
  return `已入库 ${present} 集`;
}

/**
 * The list row could afford `已入库 94 集 · 更新至第 6 季第 26 集`; a poster tile
 * is ~145px wide, so the wall gets the counts and leaves the rest to the detail
 * page.
 */
export function episodeSummary(item: LibraryItem) {
  const present = Number(item.presentEpisodeCount || 0);
  const expected = Number(item.expectedEpisodeCount || 0);
  if (item.expectedEpisodeCountKnown && expected > 0) {
    return `${present}/${expected} 集`;
  }
  return `${present} 集`;
}

/**
 * 这条订阅还有没有下文：剧已完结且不缺集，或者电影已经进了库。两者的共同点是
 * 往后不会再有新东西——「订阅中」在这时候是一句永远不会兑现的承诺。
 */
// 媒体库和订阅列表两种卡片共用这一句判断，两边的行只有 status 是同一个意思，
// 所以入参只认 status，不认 LibraryItem 的其余字段。
export function subscriptionDone(item: { status?: string | null }) {
  return item.status === "ended" || item.status === "complete";
}

/**
 * 海报墙的角标只回答两件事：这部剧还在追吗、集数齐了吗。两者互相独立——追平
 * 的订阅只剩「订阅中」，取消订阅但还缺集的只剩「缺集」——所以按各自的条件分别
 * 挂，不合成一个状态。都不成立就不挂，让缺集的那几张能从满屏海报里跳出来。
 * 「缺集」只给剧集：电影没有集数概念，挂上去读起来是错的。
 */
export function mediaBadges(item: LibraryItem): Array<{ value: string; label: string }> {
  const badges = [];
  if (item.subscriptionTracked) {
    badges.push(subscriptionDone(item)
      ? { value: "subscribed_done", label: "订阅完成" }
      : { value: "subscribed", label: "订阅中" });
  }
  if (item.kind === "tv" && Number(item.missingEpisodeCount || 0) > 0) {
    badges.push({ value: "missing", label: "缺集" });
  }
  return badges;
}

export function mediaStatus(item: LibraryItem) {
  return statusLabels[item.status] || (item.status ? episodeStatusLabel(item.status) : "已入库");
}
