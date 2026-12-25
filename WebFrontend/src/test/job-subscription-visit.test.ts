import { expect,it } from "vitest";
import {jobSubscriptionVisit,readJobSubscriptionVisit} from "../features/jobs/jobSubscriptionVisit";

const open=(id="media:example", sub="series", episode:string|null="1x67", queue:unknown={}) =>
  jobSubscriptionVisit(id,sub,episode,queue,"");
it("入口只绑定本订阅和本集，独立打开和变化的目标不会继承来源",()=>{
  const visit=open();
  expect(readJobSubscriptionVisit(visit,"series","1x67")?.to).toBe("/jobs/media%3Aexample");
  expect(readJobSubscriptionVisit(visit,"different","1x67")).toBeUndefined();
  expect(readJobSubscriptionVisit(visit,"series","1x68")).toBeUndefined();
  expect(readJobSubscriptionVisit({}, "series","1x67")).toBeUndefined();
  expect(readJobSubscriptionVisit(open("job:movie","movie",null),"movie",null)?.to).toBe("/jobs/job%3Amovie");
});
it("只恢复已知队列筛选和匹配的行；不继承动作或自定义返回目的地",()=>{
  const q={jobListPath:"/jobs/queue",jobSearch:"state=done&history=all&function=system&view=logs&action=queue&task=else",
    rowAnchor:{id:"media:example",url:"/jobs/queue?state=done&history=all&function=system",top:42,pages:2},
    backgroundLocation:{pathname:"/system"},decisionReturn:"/system/config"};
  const r=readJobSubscriptionVisit(open(undefined,undefined,undefined,q),"series","1x67")!;
  expect(r.state.jobSearch).toBe("state=done&history=all&function=system");
  expect(r.state.rowAnchor).toEqual(q.rowAnchor);
  expect(r.state).not.toHaveProperty("decisionReturn");
  expect(readJobSubscriptionVisit(open(undefined,undefined,undefined,{...q,jobListPath:"/other"}),"series","1x67")!.state.jobListPath).toBeUndefined();
});
it("历史状态不是任意 URL；其他页面、保留路由和非单段 ID 均无效",()=>{
  for(const id of ["", ".", "..","foo/bar","queue","INBOX","https://example.test","%2f"]) {
    expect(readJobSubscriptionVisit({jobSubscriptionVisit:{id,sub:"series",episode:"1x67"}}, "series","1x67")).toBeUndefined();
  }
});

it("再次打开原订阅时保留其原始队列，不把另一集或另一条任务变成父路径",()=>{
  const parent=open();
  const child={subscriptionBack:"/subscriptions/series?episode=1x67",subscriptionParentState:parent};
  expect(readJobSubscriptionVisit(open("media:child","series","1x67",child),"series","1x67")?.to).toBe("/jobs/media%3Aexample");
  expect(open("media:child","series","1x68",child)).toBeUndefined();
});
