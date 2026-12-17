import test from 'node:test';
import assert from 'node:assert/strict';
import {fixture,marker,sizes,stats} from './list-fixture.mjs';
for(const n of sizes) test('fixed first item, pagination, unpaged subscriptions, no fallback writes: '+n,()=>{
  const read=part=>fixture(n)(new URL('/api/v1/'+part,'http://localhost'));
  for(const key of ['library','resources','jobs']){
    const page=read(key+'?limit=10');
    assert.equal(page.total,n); assert.equal(page.items.length,10);
    assert.equal(page.items[0].title,marker);
    const next=read(key+'?limit=10&cursor='+page.nextCursor);
    assert.notEqual(next.items[0].id,page.items[0].id);
  }
  assert.equal(read('subscriptions').length,n);
  assert.equal(read('anything/new'),undefined);
});
test('median and nearest rank P95, fail closed for invalid observations',()=>{
  assert.deepEqual(stats(Array.from({length:30},(_,i)=>30-i)),{n:30,median:15.5,p95:29});
  assert.throws(()=>stats([])); assert.throws(()=>stats([NaN]));
});
