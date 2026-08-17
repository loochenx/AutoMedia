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

export function mediaStatus(item: any) {
  if (item.kind === "tv" && item.subscriptionTracked && item.status === "in_library") {
    return "已追更";
  }
  return statusLabels[item.status] || (item.status ? episodeStatusLabel(item.status) : "已入库");
}
