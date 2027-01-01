import { expect, it } from "vitest";
import { decisionTarget, type Decision } from "../features/jobs/decisionInbox";

it("opens the exact transfer batch from a pending decision", () => {
  const item: Decision = {
    id: "transfer:tr_one", kind: "import", ownerId: "tr_one", itemId: null,
    reason: "original_transfer", title: "转存记录", cursor: "1", updatedAt: "1",
  };
  expect(decisionTarget(item, "all").href).toBe("/resources/transfers/tr_one");
});

it("routes a protected local STRM conflict to the task, not to source selection", () => {
  const item: Decision = {
    id: "media:conflict", kind: "media", ownerId: "conflict", itemId: null,
    subscriptionId: "sub", season: 1, episode: 1,
    reason: "local_strm_conflict", title: "测试剧", cursor: "1", updatedAt: "1",
  };
  expect(decisionTarget(item, "all")).toEqual({ href: "/jobs/media%3Aconflict", action: "查看任务" });
});
