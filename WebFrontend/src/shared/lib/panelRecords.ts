export const recordObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
export const nonemptyText = (value: unknown): value is string => typeof value === "string" && value.trim() !== "";
export const nonnegativeInteger = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0;

// An absent or corrupt array is not evidence that a record set is empty.
// Preserve usable rows of a partial response but expose that the list is incomplete.
export function panelRecords<T>(payload: unknown, field: string, valid: (row: unknown) => row is T, title: string) {
  const rows = recordObject(payload) ? payload[field] : null;
  if (!Array.isArray(rows)) throw new Error(title + "数据不完整");
  const items = rows.filter(valid);
  return { items, partial: items.length !== rows.length };
}
