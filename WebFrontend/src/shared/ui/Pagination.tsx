import { Button } from "@/components/ui/button";
export function LoadMore({
  loaded,
  total,
  loading,
  failed,
  onMore,
}: {
  loaded: number;
  total?: number;
  loading?: boolean;
  failed?: boolean;
  onMore?: () => void;
}) {
  if (!loaded) return null;
  return (
    <div className="load-more">
      {failed && <span role="alert">下一页加载失败，已加载的内容仍可查看。</span>}
      {onMore && (
        <Button variant="outline" type="button" disabled={loading} onClick={onMore}>
          {loading ? "加载中…" : failed ? "重试加载" : "加载更多"}
        </Button>
      )}
      <span>
        {onMore && total !== undefined ? `已加载 ${loaded} / 共 ${total} 条`
          : onMore ? `已加载 ${loaded} 条`
            : `共 ${total ?? loaded} 条`}
      </span>
    </div>
  );
}

export function OffsetPager({
  offset,
  limit,
  total,
  hasNext,
  disabled = false,
  label = "分页",
  onChange,
}: {
  offset: number;
  limit: number;
  total?: number;
  hasNext?: boolean;
  disabled?: boolean;
  label?: string;
  onChange: (nextOffset: number) => void;
}) {
  const safeLimit = Math.max(1, limit);
  const page = Math.floor(Math.max(0, offset) / safeLimit) + 1;
  const totalPages = total !== undefined ? Math.max(1, Math.ceil(total / safeLimit)) : undefined;
  if (total !== undefined && totalPages !== undefined && offset > 0 && offset >= total) {
    return <nav className="offset-pager" aria-label={label}>
      <span>当前页已无结果 · 共 {total} 条</span>
      <Button variant="outline" type="button" disabled={disabled} onClick={() => onChange((totalPages - 1) * safeLimit)}>
        {totalPages === 1 ? "返回第一页" : "返回最后一页"}
      </Button>
    </nav>;
  }
  const canPrev = offset > 0;
  const canNext = hasNext !== undefined
    ? hasNext
    : total !== undefined
      ? offset + safeLimit < total
      : false;
  if (!canPrev && !canNext) return null;

  return (
    <nav className="offset-pager" aria-label={label}>
      <span>
        {totalPages !== undefined ? `第 ${page} / ${totalPages} 页 · 共 ${total} 条` : `第 ${page} 页`}
      </span>
      <div className="button-row">
        <Button variant="outline"
          type="button"
          disabled={disabled || !canPrev}
          onClick={() => onChange(Math.max(0, offset - safeLimit))}
        >
          上一页
        </Button>
        <Button variant="outline"
          type="button"
          disabled={disabled || !canNext}
          onClick={() => onChange(offset + safeLimit)}
        >
          下一页
        </Button>
      </div>
    </nav>
  );
}
