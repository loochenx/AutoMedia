import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer, get} from 'node:http';
import {once} from 'node:events';
import {fixture,marker,serveIdleConsoleEvents,sizes,stats} from './list-fixture.mjs';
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

test('only the real console GET opens an idle, non-cached SSE connection', {timeout:5000}, async t=>{
  for (const [method,url] of [['POST','/api/v7/events'],['HEAD','/api/v7/events'],
    ['GET','/api/v7/events/other'],['GET','/api/v7/events?unexpected=1']]) {
    assert.equal(serveIdleConsoleEvents({method,url},null),false);
  }
  const server=createServer((req,res)=>{
    if(!serveIdleConsoleEvents(req,res)) res.writeHead(404).end();
  });
  t.after(()=>{ server.closeAllConnections(); return new Promise(resolve=>server.close(resolve)); });
  server.listen(0,'127.0.0.1'); await once(server,'listening');
  const req=get('http://127.0.0.1:'+server.address().port+'/api/v7/events');
  t.after(()=>req.destroy());
  const [response]=await once(req,'response');
  assert.equal(response.statusCode,200);
  assert.equal(response.headers['content-type'],'text/event-stream');
  assert.equal(response.headers['cache-control'],'private, no-store');
  assert.equal(response.headers['x-accel-buffering'],'no');
  const [chunk]=await once(response,'data');
  assert.equal(chunk.toString(),': connected\n\n');
  assert.equal(response.complete,false);
  req.destroy();
});
