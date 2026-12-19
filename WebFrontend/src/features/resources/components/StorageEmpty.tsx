import { Empty } from "../../../shared/ui";
import type { useStorageList } from "../model/storageShared";

export function StorageEmpty({ list }: { list: ReturnType<typeof useStorageList> }) {
  if (list.offset > 0) {
    return <Empty action={<button type="button" onClick={() => list.setFilter("offset", "")}>返回第一页</button>}>
      当前页已无结果
    </Empty>;
  }
  return <Empty action={(list.keyword || list.state) && <button type="button" onClick={list.clearFilters}>清除筛选</button>}>
    暂无符合条件的记录
  </Empty>;
}
