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
  const dataPromise=page.waitForResponse(r=>r.url().includes('/nar_predictions.json?')&&r.ok(),{timeout:90000}).then(r=>r.json());
  const res=await page.goto(base+'?mobile-check='+Date.now(),{waitUntil:'domcontentloaded',timeout:90000});
  assert.ok(res?.ok(),'public site HTTP success');
  const data=await dataPromise;
  await page.waitForFunction(()=>document.querySelector('#nar-count')?.textContent.includes('開催情報'),null,{timeout:90000});
  await page.locator('.mobile-dock [data-jump="nar"][data-display="results"]').click();
  const sealed=data.races.filter(r=>Array.isArray(r.result)&&r.result.length===3);
  const ids=new Set(data.races.map(r=>r.id));
  const resultOnly=(data.schedule||[]).filter(r=>!ids.has(r.id)&&Array.isArray(r.official_result)&&r.official_result.length===3);
  const dates=[...sealed,...resultOnly].map(r=>r.date).sort();
  assert.ok(dates.length,'live feed contains verified results');
  const today=new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Tokyo'});
  const latest=dates.filter(d=>d<=today).at(-1);
  await page.locator('#nar-view-date').selectOption(latest===today?'today':latest);
  const count=sealed.filter(r=>r.date===latest).length;
  const only=resultOnly.filter(r=>r.date===latest).length;
  await page.waitForFunction(({count,only})=>document.querySelector('#nar-count')?.textContent.includes('確定結果 '+(count+only)+'R')&&document.querySelector('#nar-count')?.textContent.includes('予想なし結果 '+only+'R'),{count,only},{timeout:30000});
  assert.ok(await page.locator('#nar-races .nar-race').first().isVisible(),'result card visible');
  const result=await page.locator('#nar-races').innerText();
  assert.match(result,/結果確定|公式着順/);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=document.documentElement.clientWidth+2),'no horizontal page overflow');
  assert.deepEqual(errors,[],'no uncaught JavaScript errors');
  console.log(JSON.stringify({publicHttp:res.status(),engine:'iPhone 13 WebKit emulation',date:latest,matchedResults:count,resultOnly:only,visibleCards:await page.locator('#nar-races .nar-race').count(),feedUpdatedAt:data.updated_at}));
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
