import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { CandidateCard } from "../features/resources/components/candidateParts";
import type { TaskCandidate } from "../types";

const rawTitle = [
  "名称：凡人修仙传 年番4 慕兰之战(2020)【更185集】【4K.高码率】【内嵌简中】",
  "",
  "描述：韩立得知云梦三派即将举办试剑大会……",
  "夸克：https://pan.quark.cn/s/24329794dfc7",
].join("\n");

const candidate: TaskCandidate = {
  id: "cand-1",
  taskId: "task-1",
  title: rawTitle,
  url: "ed2k://|file|凡人修仙传.S01E185.mp4|2002086228|F2D5|/",
  urlHash: "url-hash-1",
  displayName: "凡人修仙传（2020）· S01E185",
  displayTitle: "凡人修仙传（2020）",
  coverageLabel: "S01E185",
  source: "懒狗集中营-115/阿里/百度/迅雷/夸克 影视分享",
  resolution: "4K",
  transferType: "ed2k",
  transferLabel: "115 离线下载",
  transferUrl: "ed2k://|file|凡人修仙传.S01E185.mp4|2002086228|F2D5|/",
  shareURL: "ed2k://|file|凡人修仙传.S01E185.mp4|2002086228|F2D5|/",
  publishedAt: "2026-08-01T04:29:55+00:00",
  coverageKind: "episode",
  coveredEpisodeCount: 185,
  linkState: "not_applicable",
  matchReasons: ["已绑定 TMDB 媒体", "已结构化覆盖季集"],
  sources: [{
    provider: "telegram",
    name: "懒狗集中营",
    sourceUrl: "https://t.me/vip115hot/4886",
    trustScore: 50,
    accessCodeConfigured: false,
    accessCodeState: "not_required",
    accessCodeReviewRequired: false,
    transferType: "ed2k",
    transferLabel: "115 离线下载",
  }],
  titleMatched: true,
  seasonMatched: true,
  episodeMatched: true,
  highConfidence: true,
  selected: false,
  createdAt: "2026-08-01T04:29:55+00:00",
  qualityScore: 0,
  autoExcluded: false,
  sourceCount: 1,
  linkCheckApplicable: false,
  accessCodeConfigured: false,
};

describe("候选资源卡片", () => {
  afterEach(cleanup);

  it("用资源库的规范名称当标题，原始文案收进折叠区", () => {
    render(<CandidateCard item={candidate} busy={false} onSelect={vi.fn()} />);

    expect(screen.getByText("凡人修仙传（2020）· S01E185")).toBeInTheDocument();
    expect(screen.getByText(/4K · 115 离线下载/)).toBeInTheDocument();
    expect(screen.getByText("已绑定 TMDB 媒体")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "原消息" })).toHaveAttribute("href", "https://t.me/vip115hot/4886");
    // 可信度全库都是 50，摆出来只会被当成一个有含义的分数去读。
    expect(screen.queryByText(/可信度/)).toBeNull();

    // The caption is present but folded away, so it cannot dominate the card.
    const details = screen.getByText("原始文案与链接").closest("details");
    expect(details).not.toBeNull();
    expect(details).not.toHaveAttribute("open");
    expect(details).toHaveTextContent("描述：韩立得知云梦三派即将举办试剑大会");
  });

  it("没有规范名称时回落到原始文案的首行", () => {
    render(<CandidateCard item={{ ...candidate, displayName: undefined }} busy={false} onSelect={vi.fn()} />);

    expect(screen.getByText("凡人修仙传 年番4 慕兰之战(2020)【更185集】【4K.高码率】【内嵌简中】")).toBeInTheDocument();
  });

  it("整季资源标明转存后自动处理各集", () => {
    render(
      <CandidateCard
        item={{ ...candidate, coverageKind: "season_pack", transferType: "share", transferLabel: "转存" }}
        busy={false}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByText(/整季资源，转存完成后自动处理各集/)).toBeInTheDocument();
  });

  it("链接已失效时不能选择", () => {
    const onSelect = vi.fn();
    render(
      <CandidateCard
        item={{ ...candidate, transferType: "share", linkState: "bad" }}
        busy={false}
        onSelect={onSelect}
      />,
    );

    expect(screen.getByRole("button", { name: "选择资源" })).toBeDisabled();
  });
});
