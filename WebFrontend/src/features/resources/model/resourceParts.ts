export function resourceKind(value?: string | null) {
  return value === "tv" ? "剧集" : value === "movie" ? "电影" : "待识别";
}

export function transferLabel(value?: string | null) {
  return value === "ed2k" || value === "magnet" ? "115 离线下载" : "转存";
}

export function resourceDate(value?: string | null) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleDateString("zh-CN");
}
