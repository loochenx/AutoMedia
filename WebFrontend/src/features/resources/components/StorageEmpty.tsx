import { Button } from "@/components/ui/button";
import { Empty } from "../../../shared/ui";
import type { useStorageList } from "../model/storageShared";

export function StorageEmpty({ list }: { list: ReturnType<typeof useStorageList> }) {
  if (list.offset > 0) {
    return <Empty action={<Button variant="outline" type="button" onClick={() => list.setFilter("offset", "")}>返回第一页</Button>}>
      当前页已无结果
    </Empty>;
  }
  return <Empty action={(list.keyword || list.state) && <Button variant="outline" type="button" onClick={list.clearFilters}>清除筛选</Button>}>
    暂无符合条件的记录
  </Empty>;
}
