import {afterEach,beforeEach,expect,it,vi} from "vitest";
import { matchingReceipt,reserveFileReview,releaseFileReview,markFileReviewAccepted } from "../features/jobs/fileReviewState";

const A="a".repeat(64), B="b".repeat(64);
const first="00000000-0000-4000-8000-000000000001", second="00000000-0000-4000-8000-000000000002";
beforeEach(()=>localStorage.clear());
afterEach(()=>vi.restoreAllMocks());

it("跨组件和刷新共用同一任务保护；其他任务及会话不继承，错误拒绝不会解锁",()=>{
  expect(reserveFileReview(A,"task-a","replace-source",first)).toBe(true);
  expect(reserveFileReview(A,"task-a","confirm-file",second)).toBe(false);
  expect(reserveFileReview(A,"task-b","replace-source",second)).toBe(true);
  expect(reserveFileReview(B,"task-a","replace-source",second)).toBe(true);
  releaseFileReview(A,"task-a","confirm-file",first);
  releaseFileReview(A,"task-a","replace-source",second);
  expect(reserveFileReview(A,"task-a","replace-source",second)).toBe(false);
  releaseFileReview(A,"task-a","replace-source",first);
  expect(reserveFileReview(A,"task-a","replace-source",second)).toBe(true);
  markFileReviewAccepted(A,"task-a","replace-source",second);
  expect(reserveFileReview(A,"task-a","replace-source",first)).toBe(false);
  expect(reserveFileReview(null,"task-a","replace-source",first)).toBe(false);
});

it("拒绝所有不可信旧会话、坐标、结果和动作组合",()=>{
  const receipt={source:"media:one",jobId:"media:two",kind:"replaced",scope:A,subscriptionId:"sub",season:1,episode:2};
  expect(matchingReceipt(receipt,A)).toEqual(receipt);
  expect(matchingReceipt(receipt,B)).toBeNull();
  for(const raw of [{...receipt,jobId:"media:one"}, {...receipt,source:"not-media:one"}, {...receipt,kind:"unknown"},
    {...receipt,episode:-1},{...receipt,scope:undefined},{...receipt,subscriptionId:"../other"}]) {
    expect(matchingReceipt(raw,A)).toBeNull();
  }
});

it("存储读取出错或写入只假装成功不允许发出操作",()=>{
  vi.spyOn(Storage.prototype,"getItem").mockImplementationOnce(()=>{throw Error("blocked");});
  expect(reserveFileReview(A,"task-a","replace-source",first)).toBe(false);
  vi.spyOn(Storage.prototype,"setItem").mockImplementation(()=>undefined);
  expect(reserveFileReview(A,"task-a","replace-source",first)).toBe(false);
});
