import { episodeStatusLabel } from "../uiLabels";

const statusLabels: Record<string, string> = {
  complete: "电影已入库",
  current_complete: "当前完整",
  partial: "部分入库",
  missing: "存在缺集",
  importing: "入库中",
  in_library: "已入库（未追更）",
};

export function episodeProgress(item: any) {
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
export function episodeSummary(item: any) {
  const present = Number(item.presentEpisodeCount || 0);
  const expected = Number(item.expectedEpisodeCount || 0);
  if (item.expectedEpisodeCountKnown && expected > 0) {
    return `${present}/${expected} 集`;
  }
  return `${present} 集`;
}

/**
 * 海报墙的角标只回答两件事：这部剧还在追吗、集数齐了吗。两者互相独立——追平
 * 的订阅只剩「订阅中」，取消订阅但还缺集的只剩「缺集」——所以按各自的条件分别
 * 挂，不合成一个状态。都不成立就不挂，让缺集的那几张能从满屏海报里跳出来。
 * 「缺集」只给剧集：电影没有集数概念，挂上去读起来是错的。
 */
export function mediaBadges(item: any): Array<{ value: string; label: string }> {
  const badges = [];
  if (item.subscriptionTracked) badges.push({ value: "subscribed", label: "订阅中" });
  if (item.kind === "tv" && Number(item.missingEpisodeCount || 0) > 0) {
    badges.push({ value: "missing", label: "缺集" });
  }
  return badges;
}

export function mediaStatus(item: any) {
  if (item.kind === "tv" && item.subscriptionTracked && item.status === "in_library") {
    return "已追更";
  }
  return statusLabels[item.status] || (item.status ? episodeStatusLabel(item.status) : "已入库");
}
