'use strict';
const assert=require('node:assert/strict');
const {webkit,devices}=require('playwright');
const base='https://sora4270-ux.github.io/keiba-lab/';
(async()=>{
 const browser=await webkit.launch({headless:true});
 try{
  const page=await browser.newPage({...devices['iPhone 13'],serviceWorkers:'block'});
  const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  const res=await page.goto(base+'?mobile-check='+Date.now(),{waitUntil:'domcontentloaded',timeout:90000});
  assert.ok(res?.ok(),'public site HTTP success');
  // Read the feed through Playwright's APIRequestContext, not CDP response.json().
  // WebKit can evict a large response body from the inspector cache before response.json() reads it.
  const feedResponse=await page.request.get(base+'data/auto/nar_predictions.json?mobile-check='+Date.now(),{timeout:90000});
  assert.ok(feedResponse.ok(),'public predictions JSON HTTP '+feedResponse.status()+' at '+feedResponse.url());
  const data=await feedResponse.json();
  assert.ok(Array.isArray(data.races)&&Array.isArray(data.schedule),'public race and schedule arrays');
  // A rendered historical result must never be mistaken for a recovered live feed. The mobile smoke check also guards the current published payload-size limit.
  const healthResponse=await page.request.get(base+'data/auto/nar_health.json?check='+Date.now(),{timeout:30000});
  assert.ok(healthResponse.ok(),'public health JSON HTTP success');
  const health=await healthResponse.json();
  const now=new Date();
  const jst=new Date(now.getTime()+9*3600000);
  const clock=jst.getUTCHours()*60+jst.getUTCMinutes();
  const age=(now.getTime()-Date.parse(health.last_success_at))/60000;
  if(clock>=6*60+15&&clock<23*60+40){
    assert.equal(health.status,'success','latest public refresh must be successful');
    assert.equal(health.history_status,'valid','published history integrity');
    assert.equal(health.settlement_recovery,false,'partial recovery is not a healthy refresh');
    assert.equal(health.consecutive_failures,0,'no consecutive refresh failures');
    assert.ok(Number.isFinite(age)&&age>=-5&&age<=15,'public data freshness: '+age.toFixed(1)+' minutes');
  }
  console.log(JSON.stringify({publicHealth:health.status,lastSuccessAt:health.last_success_at,ageMinutes:Math.round(age*10)/10}));
  await page.waitForFunction(()=>{const count=document.querySelector('#nar-count')?.textContent.trim()||'';const status=document.querySelector('#nar-status')?.textContent||'';return count.length>0||status.includes('まだ自動予想データを取得できません');},null,{timeout:45000});
  const initialCount=await page.locator('#nar-count').innerText();
  assert.ok(initialCount.includes('開催情報'),'NAR app did not render prediction mode; count="'+initialCount+'" status="'+await page.locator('#nar-status').innerText()+'" pageErrors='+JSON.stringify(errors));
  await page.locator('.mobile-dock [data-jump="nar"][data-display="results"]').click();
  const sealed=data.races.filter(r=>Array.isArray(r.result)&&r.result.length===3);
  const ids=new Set(data.races.map(r=>r.id));
  const resultOnly=(data.schedule||[]).filter(r=>!ids.has(r.id)&&Array.isArray(r.official_result)&&r.official_result.length===3);
  const dates=[...sealed,...resultOnly].map(r=>r.date).sort();
  assert.ok(dates.length,'live feed contains verified results');
  const today=new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Tokyo'});
  const latest=dates.filter(d=>d<=today).at(-1);
  // Only explicit, date-scoped organizer announcements can exempt a race.
  const registry=JSON.parse(require('node:fs').readFileSync(require('node:path').join(__dirname,'../data/auto/nar_official_cancellations.json'),'utf8'));
  assert.equal(registry.schema_version,1);
  const cancellationKeys=new Set();
  for(const event of registry.cancellations){
    assert.ok(/^https:\/\/(www\.keiba\.or\.jp|www\.sagakeiba\.net|www\.keiba\.go\.jp)\//.test(event.source),'official cancellation evidence');
    for(const n of event.race_numbers) cancellationKeys.add(event.date+'|'+event.venue+'|'+n);
  }
  const cancelled=r=>cancellationKeys.has(r.date+'|'+r.venue+'|'+Number(r.race_no));
  const cancelledToday=data.schedule.filter(r=>r.date===today&&cancelled(r));
  const conflicts=[...sealed,...resultOnly].filter(cancelled);
  assert.deepEqual(conflicts.map(r=>r.id),[],'official cancellation conflicts with published result');
  console.log(JSON.stringify({officialCancelled:cancelledToday.map(r=>r.venue+' '+r.race_no+'R')}));
  const completedSchedule=(data.schedule||[]).filter(r=>r.date===today&&!cancelled(r)&&Date.parse(r.start_at)<Date.now()-30*60000);
  const resultIds=new Set([...sealed,...resultOnly].map(r=>r.id));
  const todaySchedule=(data.schedule||[]).filter(r=>r.date===today);
  const todayResults=new Set([...sealed,...resultOnly].filter(r=>r.date===today).map(r=>r.id));
  const overdue=todaySchedule.filter(r=>!cancelled(r)&&Date.parse(r.start_at)<Date.now()-60*60000&&!todayResults.has(r.id));
  const overdueLabels=overdue.map(r=>r.venue+' '+r.race_no+'R');
  // A missing official outcome is an investigation alert, not a fabricated result.
  // Allow one hour for official publication or race delays; investigate cancellations separately.
  console.log(JSON.stringify({todaySchedule:todaySchedule.length,todayResults:todayResults.size,overdueResults:overdueLabels}));
  assert.deepEqual(overdueLabels,[],'official results unconfirmed more than 60 minutes after scheduled start; investigate official status');
  const outstanding=completedSchedule.filter(r=>!resultIds.has(r.id)).map(r=>r.venue+' '+r.race_no+'R');
  console.log(JSON.stringify({scheduledOver30Minutes:completedSchedule.length,unconfirmedResults:outstanding}));
  await page.locator('#nar-view-date').selectOption(latest===today?'today':latest);
  const count=sealed.filter(r=>r.date===latest).length;
  const only=resultOnly.filter(r=>r.date===latest).length;
  await page.waitForFunction(({count,only})=>document.querySelector('#nar-count')?.textContent.includes('確定結果 '+(count+only)+'R')&&document.querySelector('#nar-count')?.textContent.includes('予想なし結果 '+only+'R'),{count,only},{timeout:30000});
  assert.ok(await page.locator('#nar-races .nar-race').first().isVisible(),'result card visible');
  const cards=page.locator('#nar-races .nar-race');
  assert.equal(await cards.count(),count+only,'every confirmed race has exactly one rendered card');
  const result=await page.locator('#nar-races').innerText();
  assert.match(result,/結果確定|公式着順/);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=document.documentElement.clientWidth+2),'no horizontal page overflow');
  assert.deepEqual(errors,[],'no uncaught JavaScript errors');
  console.log(JSON.stringify({publicHttp:res.status(),engine:'iPhone 13 WebKit emulation',date:latest,matchedResults:count,resultOnly:only,visibleCards:await page.locator('#nar-races .nar-race').count(),feedUpdatedAt:data.updated_at}));
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
