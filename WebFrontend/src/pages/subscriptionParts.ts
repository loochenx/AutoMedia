import type { SubscriptionListItem } from "../types";
import { subscriptionStatusLabels } from "../uiLabels";
import { subscriptionDone } from "./libraryParts";

type Subscription = Pick<SubscriptionListItem, "kind" | "enabled" | "archivedAt"> & { status?: string | null };
type Segment = "tracking" | "missing" | "done" | "archived" | "paused";

const missingStatuses = new Set(["partial", "missing", "not_in_library"]);

export function subscriptionSegment(item: Subscription): Segment {
  if (item.archivedAt) return "archived";
  if (item.enabled === false || item.enabled === 0) return "paused";
  if (item.status && missingStatuses.has(item.status)) return "missing";
  if (subscriptionDone(item)) return "done";
  return "tracking";
}

const badgeValues = { tracking: "running", missing: "partial", done: "subscribed_done", archived: "archived", paused: "paused" };

export function subscriptionBadge(item: Subscription) {
  const state = subscriptionSegment(item);
  return {
    value: badgeValues[state],
    label: state === "missing" && item.kind === "movie" ? "未入库" : subscriptionStatusLabels[state],
  };
}
