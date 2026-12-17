import { Link } from "react-router-dom";
import { Empty, ErrorState, LoadMore, Loading } from "./UI";
import { decisionTarget, type Decision, type DecisionScope,useDecisionInbox } from "../features/jobs/decisionInbox";

type Inbox=ReturnType<typeof useDecisionInbox>;
const kinds:Record<Decision["kind"],string>={media:"媒体任务",job:"作业",import:"人工入库",upgrade:"洗版",recycle:"回收"};

const issues:Record<string,string>={
  episode_mapping:"季集编号待核对", original_transfer:"原下载结果待核对",original_file:"未确认对应文件",
  ownership:"文件归属待确认", media_spec:"实际规格待核验",version_choice:"有待比较版本",
  original_request:"原请求结果未确认", needs_identification:"作品待识别",recycle:"文件存在冲突",recycle_review:"文件待决定是否保留",
};

export function DecisionInbox({inbox,scope,search}:{inbox:Inbox;scope:DecisionScope;search:string}){
  const items=[...new Map(inbox.data?.pages.flatMap(page=>page.items).map(item=>[item.id,item])).values()];
  const total=inbox.data?.pages[0]?.total;
  if(inbox.isLoading) return <Loading/>;
  if(!inbox.data && inbox.error) return <ErrorState error={inbox.error}/>;
  return <section className="resource-review-panel" aria-label="人工待办">
    {total!=null && <p aria-live="polite">已显示 {items.length} 项 · 共 {total} 项</p>}
    {!items.length ? <Empty>暂无待处理事项</Empty> :
      <ul className="resource-review-list">{items.map((item,index)=>{
        const target=decisionTarget(item,scope);
        return <li key={item.id}><span><strong>{item.title}</strong> · {issues[item.reason||""]||kinds[item.kind]}</span>
          <Link className="button-link" to={target.href} state={{jobSearch:search,decision:{
            scope,cursor:item.cursor,hasMore:index<items.length-1||inbox.hasNextPage,
          }}}>{target.action}</Link></li>;
      })}</ul>}
    <LoadMore loaded={items.length} loading={inbox.isFetchingNextPage} failed={inbox.isFetchNextPageError}
      onMore={inbox.hasNextPage?()=>void inbox.fetchNextPage():undefined}/>
  </section>;
}
