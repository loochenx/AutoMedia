// Exact same generator, HTTP API and historical sample distribution for both bundles.
// No network/provider/production data; rows use stable names so an empty state cannot pass.
export const baseline = 'edc0cea39fb46b435b7f1388ba6669ec89c7d233';
export const sizes = [12, 1000];
export const views = {
  library: ['/library', '.poster-grid .poster-card'],
  subscriptions: ['/subscriptions', '.poster-grid .poster-card'],
  resources: ['/resources', '.resource-list .resource-row'],
  jobs: ['/jobs?state=running', '.job-list .job-card-main'],
};
export const marker = '样本作品0001';
const date = '2026-10-24T08:00:00Z';
export function fixture(size) {
  const rows = Array.from({length:size}, (_, i) => {
    const title = '样本作品' + String(i+1).padStart(4, '0');
    return {id:'fixture-'+(i+1), title, kind:'tv', season:1, originalTitle:title, posterURL:null,
      tmdbId:900000+i, productionYear:2026, status:'missing', enabled:true, subscriptionTracked:true,
      presentEpisodeCount:3, expectedEpisodeCount:5, expectedEpisodeCountKnown:true, missingEpisodeCount:2,
      activeTaskCount:0, missingCount:2, episodes:[], tasks:[], prewarm:{}, resourceRefresh:{}};
  });
  const resources = rows.map(({id,title}) => ({id,title,displayTitle:title,displayName:title,compactDisplayName:title,
    structuredKind:'tv',transferType:'share',providers:['telegram'],sourceCount:1,linkState:'unchecked',latestPublishedAt:date}));
  const jobs = rows.map(({id,title}) => ({id:'job:'+id,title,kind:'media_pipeline',module:'media',state:'running',
    function:'search',functionLabel:'检索',source:'subscription',stage:'pending_search',createdAt:date,updatedAt:date}));
  const media = rows.map(row=>({...row,status:'partial'}));
  const counts = {running:size,queued:0,waitingUser:0,failed:0};
  const staticReplies = {
    'auth/session':{authenticated:true,csrfToken:'fixture-only'},notifications:{items:[],conditions:[],unread:0},
    'system/connections':{pan115:[]}, dashboard:{stats:{subscriptions:size,activeTasks:size,importedRecently:0,importedPreviously:0},connections:{pan115:[],pansou:{configured:true,resourceRefresh:{}}},recentImported:[]},
    'library/options':[], subscriptions:rows, 'resources/stats':{resourceCount:size,availableCount:0,uncheckedCount:size,suspectedCount:0,permanentInvalidCount:0,latestResourceAt:date,latestTelegramSyncAt:date},
    'telegram/stats':{channelCount:0,channelHealth:'ok',lastSyncedAt:date},'resources/media-options':[],
    'jobs/summary':{modules:{media:counts},functions:{search:counts},queues:[],decisionInbox:true},
    'reviews/inbox':{items:[],scope:'all',total:0,nextCursor:null,asOf:date}, 'jobs/track':{items:[],missingIds:[]}
  };
  return function reply(url) {
    const key = url.pathname.replace(/^\/api\/v1\//,'');
    const list = {jobs,library:media,resources}[key];
    if (list) {
      const limit = Math.max(1,Math.min(200,Number(url.searchParams.get('limit') || 40)));
      const offset = Number(url.searchParams.get('cursor')||0);
      return {items:list.slice(offset,offset+limit),total:list.length,nextCursor:offset+limit<list.length?String(offset+limit):null};
    }
    return Object.hasOwn(staticReplies,key) ? staticReplies[key] : undefined;
  };
}
// The v7 shell opens the authenticated console stream on each navigation.
// This fixture is already signed in; an idle console emits no business events.
// Keep the stream open until navigation/disconnect, as completing it immediately
// triggers EventSource reconnects and changes the cold/warm workload.
export function serveIdleConsoleEvents(req, res) {
  if (req.method !== 'GET' || req.url !== '/api/v7/events') return false;
  res.writeHead(200, {
    'Content-Type':'text/event-stream', 'Cache-Control':'private, no-store',
    'Connection':'keep-alive', 'X-Accel-Buffering':'no',
  });
  res.write(': connected\n\n');
  const heartbeat = setInterval(() => res.write(': ping\n\n'), 25_000);
  // Both bounds exceed the 10s first-row timeout; normal navigations close first.
  const deadline = setTimeout(() => res.end(), 35_000);
  heartbeat.unref(); deadline.unref();
  res.once('close', () => { clearInterval(heartbeat); clearTimeout(deadline); });
  return true;
}
export function stats(xs) {
  if (!xs.length || xs.some(x=>!Number.isFinite(x))) throw Error('missing or invalid observation');
  const s=[...xs].sort((a,b)=>a-b), half=Math.floor(s.length/2);
  return {n:s.length,median:s.length%2?s[half]:(s[half-1]+s[half])/2,p95:s[Math.ceil(.95*s.length)-1]};
}
