(function(){
'use strict';
const el=document.getElementById('nar-release-panel');if(!el)return;
const key='keiba-risk-ledger-v1',cfg='keiba-risk-limits-v1';
const money=n=>Number(n).toLocaleString('ja-JP')+'円';
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let rows=[],limits=null,broken=false,stopped=true;
try{stopped=localStorage.getItem('keiba-risk-stopped')==='true';rows=KeibaRisk.validate(JSON.parse(localStorage.getItem(key)||'[]'));limits=JSON.parse(localStorage.getItem(cfg)||'null');}catch(e){broken=true;}
el.innerHTML=`<h2>実用化判定・資金管理</h2><p><b>実資金投入：不可（検証用運用）</b></p><p id="release-evidence">検証結果を取得中…</p><p>購入操作はありません。上限はこの端末内の管理にのみ適用され、外部の馬券購入を止めることはできません。利益で損失枠を増やさず、未精算額を全額予約します。日次総購入額は利益や返還で回復せず、同日3レースで停止します。レース名は開催場・Rを統一して入力してください。</p><details><summary>損失上限と本人の購入記録</summary><form id="risk-limits"><label>1レース上限（円）<input name="race" type="number" min="100" step="100" required></label> <label>日次上限（円）<input name="day" type="number" min="100" step="100" required></label> <label>月次上限（円）<input name="month" type="number" min="100" step="100" required></label><button class="btn sm">上限を保存</button></form><p>記録がある場合は上限の引き上げはできません。設定前・記録破損時は停止します。</p><button class="btn sm" id="risk-stop">緊急停止</button> <button class="btn sm" id="risk-resume">手動停止を解除</button><p id="risk-state" role="status"></p><form id="risk-receipt"><label>区分<select name="mode"><option value="paper">仮想運用</option><option value="actual">本人が購入済みの実記録</option></select></label> <label>レース名<input name="race" required maxlength="100"></label> <label>購入日時（日本時間）<input name="at" type="datetime-local" required></label> <label>金額（円）<input name="stake" type="number" min="100" step="100" required></label> <label>実購入の受付番号（仮想は空欄）<input name="receipt" maxlength="100"></label><button class="btn sm">購入済み記録を追加</button></form><p>この入力は購入提案ではありません。上限超過済みの購入も記録して、次の運用を停止できます。未精算・取消・返還は明細を確認して払戻と返還を別々に記録してください。</p><div id="risk-records"></div><button class="btn sm" id="risk-export">記録をJSON保存</button><p id="risk-error" role="alert"></p></details>`;
const error=e=>{document.getElementById('risk-error').textContent=e.message;};
function save(){if(broken)throw Error('記録が破損しているため保存を停止しました');KeibaRisk.validate(rows);localStorage.setItem(key,JSON.stringify(rows));}
function render(){
 const state=document.getElementById('risk-state');
 try{
 if(broken||!limits)throw Error('停止：上限未設定、または保存記録を確認できません');
 state.textContent=['paper','actual'].map(mode=>{const x=KeibaRisk.assess(rows,limits,mode,Date.now(),0,stopped);return (mode==='paper'?'仮想':'実記録')+'：'+(x.allowed?'上限内（実資金運用は未承認）':'停止 '+x.reasons.join('・'))+'／日次損失枠使用 '+money(x.daily)+'／日次総購入額 '+money(x.todayStake)+'／記録レース '+x.todayRaces+'／月次損失枠使用 '+money(x.monthly);}).join(' ｜ ');
 }catch(e){state.textContent=e.message;}
 document.getElementById('risk-records').innerHTML=rows.map((r,i)=>`<div style="padding:12px 0;border-bottom:1px solid #ccc"><b>${esc(r.mode==='actual'?'実購入':'仮想')}：${esc(r.race)}</b> ${money(r.stake)} ／ ${esc(r.status==='open'?'未精算':'精算済み')}<br>${r.status==='open'?`<form data-settle="${i}"><label>払戻（円）<input name="returned" type="number" min="0" step="1" required></label><label>返還（円）<input name="refund" type="number" min="0" step="100" required></label><label>照合した明細番号<input name="evidence" required></label><button class="btn sm">照合して精算</button></form>`:`払戻 ${money(r.returned)}・返還 ${money(r.refund)}`}</div>`).join('');
}
if(limits)for(const k of ['race','day','month'])document.querySelector('#risk-limits [name="'+k+'"]').value=limits[k];
document.getElementById('risk-limits').onsubmit=e=>{e.preventDefault();try{const f=new FormData(e.target),next=Object.fromEntries(['race','day','month'].map(k=>[k,Number(f.get(k))]));KeibaRisk.assess(rows,next,'paper');if(rows.length&&limits&&Object.keys(next).some(k=>next[k]>limits[k]))throw Error('記録があるため上限は引き下げのみ可能です');localStorage.setItem(cfg,JSON.stringify(next));limits=next;render();}catch(e){error(e);}};
document.getElementById('risk-stop').onclick=()=>{stopped=true;localStorage.setItem('keiba-risk-stopped','true');render();};
document.getElementById('risk-resume').onclick=()=>{stopped=false;localStorage.setItem('keiba-risk-stopped','false');render();};
document.getElementById('risk-receipt').onsubmit=e=>{e.preventDefault();try{const f=new FormData(e.target);const at=f.get('at')+':00+09:00';if(!Number.isFinite(Date.parse(at))||Date.parse(at)>Date.now())throw Error('購入済みの日時を入力してください');const r={id:crypto.randomUUID(),mode:f.get('mode'),race:f.get('race'),at,stake:Number(f.get('stake')),receipt:f.get('receipt'),returned:0,refund:0,status:'open'};KeibaRisk.validate([...rows,r]);rows.push(r);save();e.target.reset();render();}catch(e){error(e);}};
document.getElementById('risk-records').onsubmit=e=>{e.preventDefault();try{const i=Number(e.target.dataset.settle),f=new FormData(e.target);if(!f.get('evidence'))throw Error('明細番号が必要です');const next=rows.map((r,j)=>j===i?{...r,status:'settled',returned:Number(f.get('returned')),refund:Number(f.get('refund')),settlementEvidence:f.get('evidence')}:r);KeibaRisk.validate(next);rows=next;save();render();}catch(e){error(e);}};
document.getElementById('risk-export').onclick=()=>{const url=URL.createObjectURL(new Blob([JSON.stringify({schema_version:1,limits,stopped,rows},null,2)],{type:'application/json'})),a=document.createElement('a');a.href=url;a.download='keiba-purchase-records.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);};
render();setInterval(render,60000);
fetch('./data/auto/nar_release.json',{cache:'no-store'}).then(r=>{if(!r.ok)throw Error();return r.json();}).then(x=>{const m=x.methods?.win_top1?.all;if(x.status!=='blocked'||!m)throw Error();document.getElementById('release-evidence').innerHTML=`公式照合・異常除外後 ${x.verified_diagnostic_races}R／保存 ${x.saved_races}R。単勝本命100円の仮想検証：的中率 ${m.hit_rate_percent}%、回収率 ${m.roi_percent}%、純損益 ${money(m.net_yen)}、最大連敗 ${m.max_consecutive_net_losses}、最大DD ${money(m.max_drawdown_yen)}。<br>事前公開の証跡と未使用データでの利益検証が不足しています。<a href="./data/auto/nar_release.json" target="_blank" rel="noopener">券種・競馬場・信頼度別の検証結果</a>（集計 ${esc(x.generated_at)}）。`;}).catch(()=>{document.getElementById('release-evidence').textContent='判定データを確認できないため、実資金運用を停止しています。';});

const allocationPanel=document.createElement('details');
allocationPanel.id='nar-allocation-audit';
allocationPanel.innerHTML='<summary>本線重視配分・仮想検証結果</summary><p id="allocation-audit-status" role="status">集計結果を取得中…</p>';
el.appendChild(allocationPanel);
fetch('./data/auto/nar_shards/paired_allocation_audit.json',{cache:'no-store'}).then(r=>{
 if(!r.ok)throw Error('取得失敗');return r.json();
}).then(x=>{
 const a=x.comparison?.uniform,b=x.comparison?.probability_weighted;
 const valid=m=>m&&['races','hits','stake','returns','net','max_drawdown','max_net_loss_streak'].every(k=>Number.isSafeInteger(m[k]))&&m.races>0&&m.stake>0&&m.hits>=0&&m.hits<=m.races&&m.returns>=0&&m.net===m.returns-m.stake&&Number.isFinite(m.roi)&&Math.abs(m.roi-100*m.returns/m.stake)<=0.011;
 if(x.diagnostic_only!==true||x.retrospective!==true||x.real_money_allowed!==false||x.same_ticket_set_and_budget!==true||!valid(a)||!valid(b)||a.races!==b.races||a.hits!==b.hits||a.stake!==b.stake)throw Error('比較条件不一致');
 const cells=[['検証レース',a.races+'R',b.races+'R'],['的中率',(100*a.hits/a.races).toFixed(2)+'%',(100*b.hits/b.races).toFixed(2)+'%'],['回収率',a.roi.toFixed(2)+'%',b.roi.toFixed(2)+'%'],['仮想収支',money(a.net),money(b.net)],['最大ドローダウン',money(a.max_drawdown),money(b.max_drawdown)],['最大連続純損失',a.max_net_loss_streak+'R',b.max_net_loss_streak+'R']];
 document.getElementById('allocation-audit-status').textContent='過去データによる比較のみ。予測確率は未校正、払戻・返還の独立照合は未完了。正式採用・実資金投入は不可。';
 const wrap=document.createElement('div');wrap.className='scroll';
 wrap.innerHTML='<table class="ledger-table"><thead><tr><th>指標</th><th>均等配分</th><th>本線重視</th></tr></thead><tbody>'+cells.map(row=>'<tr>'+row.map(v=>'<td>'+esc(v)+'</td>').join('')+'</tr>').join('')+'</tbody></table>';
 allocationPanel.appendChild(wrap);
 const note=document.createElement('p');note.textContent='同じ保存買い目・同じ仮想予算の比較です。今後の利益や個別購入金額を示すものではありません。';allocationPanel.appendChild(note);
}).catch(()=>{document.getElementById('allocation-audit-status').textContent='比較データを確認できません。実資金投入は不可。';});

const forward=document.createElement('details');
forward.id='nar-forward-review';
forward.innerHTML='<summary>競馬場別・固定条件の新規検証</summary><p id="forward-review-status" role="status">検証データを取得中…</p>';
el.appendChild(forward);
fetch('./data/auto/nar_forward_review.json',{cache:'no-store'}).then(r=>{
 if(!r.ok)throw Error('未配信');return r.json();
}).then(x=>{
 if(x.policy!=='venue_forward_v1'||x.real_money_allowed!==false||!x.candidates||x.start!=='2026-12-04'||x.end_exclusive!=='2027-01-03')throw Error('検証条件不一致');
 const labels={oi_win:'大井・単勝本命',kasamatsu_win:'笠松・単勝本命',nagoya_wide:'名古屋・多頭数ワイド上位3頭BOX',mizusawa_wide:'水沢・ワイド上位2頭',kawasaki_trifecta:'川崎・保存三連単先頭1点',kanazawa_value:'金沢・保存三連複オッズ条件'};
 const valid=m=>m&&Number.isInteger(m.races)&&m.races>=0&&Number.isInteger(m.days)&&m.days>=0&&Number.isInteger(m.stake_yen)&&m.stake_yen>=0&&Number.isInteger(m.return_yen)&&m.return_yen>=0&&(m.stake_yen===0?m.roi_percent===null:Number.isFinite(m.roi_percent)&&Math.abs(m.roi_percent-100*m.return_yen/m.stake_yen)<.011);
 const rows=Object.entries(labels).map(([key,name])=>{
  const m=x.candidates[key]?.metrics;
  if(!valid(m))throw Error('集計値不正');
  const ci=m.daily_cluster_bootstrap_roi_95_percent;
  return [name,m.races+'R / '+m.days+'日',m.roi_percent===null?'未計算':m.roi_percent.toFixed(2)+'%',money(m.net_yen),money(m.max_drawdown_yen),Array.isArray(ci)?ci.map(Number).map(n=>n.toFixed(1)+'%').join('〜'):'未計算',m.races<100||m.days<10?'標本不足':'要審査・未採用'];
 });
 document.getElementById('forward-review-status').textContent='固定期間：2026/12/4〜2027/1/2。事前観測 '+Number(x.observation_count)+'件。公式払戻照合済みのみ集計、過去の黒字条件の再現性を検証。Git記録は独立時刻認証ではありません。実資金投入不可。更新 '+String(x.generated_at);
 const wrap=document.createElement('div');wrap.className='scroll';
 wrap.innerHTML='<table class="ledger-table"><thead><tr>'+['条件','検証数','回収率','仮想収支','最大DD','95%区間（参考）','判定'].map(v=>'<th>'+esc(v)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(v=>'<td>'+esc(v)+'</td>').join('')+'</tr>').join('')+'</tbody></table>';
 forward.appendChild(wrap);
 const note=document.createElement('p');note.textContent='少数標本や複数比較による偶然の利益に注意。未予想・事後補完・観測不一致・取消/同着等は集計対象外。';forward.appendChild(note);
}).catch(()=>{document.getElementById('forward-review-status').textContent='新規検証結果は未配信または確認できません。実資金運用への採用は行いません。';});

/* Fail-closed daily eligibility summary; no purchase recommendations or automatic release. */
function eligibilitySnapshot(a,h,r,f,now){
 const today=new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(now));
 const fresh=t=>Number.isFinite(Date.parse(t))&&Date.parse(t)<=now&&now-Date.parse(t)<=15*60000;
 const groups=a?.daily_audit?.by_date_venue;
 if(a?.status!=='valid'||!Array.isArray(groups)||!fresh(a.source_updated_at)||h?.status!=='success'||!fresh(h.completed_at))return {state:'判定不能',reason:'監査データ未取得・更新遅延・取得異常',total:null,groups:[]};
 const g=groups.filter(x=>x.date===today);
 if(!g.length||g.some(x=>typeof x.venue!=='string'||!Number.isSafeInteger(x.scheduled)||x.scheduled<0||!Number.isSafeInteger(x.valid_prelock)||x.valid_prelock<0||x.valid_prelock>x.scheduled)||new Set(g.map(x=>x.venue)).size!==g.length)return {state:'判定不能',reason:'本日の開催データ未確認',total:null,groups:[]};
 const reasons=[];
 if(r?.real_money_allowed!==true||r?.status!=='approved')reasons.push('実資金運用未承認');
 if(h.odds_status!=='complete'||a.odds_feed?.date!==today||!fresh(a.odds_feed?.checked_at)||a.refresh_diagnostics?.quote_coverage?.none!==0||a.refresh_diagnostics?.quote_coverage?.partial!==0)reasons.push('最新オッズの完全性未確認');
 const candidates=Object.values(f?.candidates||{});
 const passed=candidates.filter(x=>{const m=x?.metrics;return m&&Number.isFinite(m.roi_percent)&&m.roi_percent>100&&m.races>=100&&m.days>=10&&Array.isArray(m.daily_cluster_bootstrap_roi_95_percent)&&m.daily_cluster_bootstrap_roi_95_percent.length===2&&m.daily_cluster_bootstrap_roi_95_percent.every(Number.isFinite)&&m.daily_cluster_bootstrap_roi_95_percent[0]>100;}).length;
 if(!passed)reasons.push('新規検証の収益基準未達');
 reasons.push('個別レースの正式承認・出走状態・オッズ時刻の照合未実装');
 return {state:'見送り',reason:reasons.join('／'),total:g.reduce((s,x)=>s+x.scheduled,0),groups:g.map(x=>({venue:x.venue,scheduled:x.scheduled,locked:x.valid_prelock})),passed,candidates:candidates.length,updated:a.source_updated_at};
}
const eligibility=document.createElement('section');
eligibility.id='nar-daily-eligibility';
eligibility.setAttribute('aria-label','本日の実資金運用判定');
eligibility.innerHTML='<h3>本日の実資金運用判定</h3><p id="nar-eligibility-state" role="status" aria-live="polite">判定データ取得中。実資金投入不可。</p><div id="nar-eligibility-table" class="scroll"></div><p>検証基準（暫定）：同一条件100R・10日以上、回収率100%超、95%区間下限100%超。基準を通過しても自動承認しません。開催場別集計であり、個別買い目や購入額の提案ではありません。</p>';
el.insertBefore(eligibility,el.querySelector('details'));
let eligibilityBusy=false;
async function refreshEligibility(){
 if(eligibilityBusy)return;eligibilityBusy=true;
 const status=document.getElementById('nar-eligibility-state'),table=document.getElementById('nar-eligibility-table');
 try{
  const load=async name=>{const res=await fetch('./data/auto/'+name,{cache:'no-store'});if(!res.ok)throw Error('取得失敗');return res.json();};
  const [a,h,r,f]=await Promise.all(['nar_accuracy_audit.json','nar_health.json','nar_release.json','nar_forward_review.json'].map(load));
  const x=eligibilitySnapshot(a,h,r,f,Date.now());
  status.textContent=(x.total===null?'判定不能：実資金投入不可':'実資金投入不可：基準通過 0 / '+x.total+'R（本日の登録開催分）')+'。'+x.reason+(x.updated?'。監査更新 '+x.updated+'。新規検証の数値基準通過 '+x.passed+'/'+x.candidates+'条件':'');
  table.innerHTML=x.total===null?'':'<table class="ledger-table"><thead><tr><th>開催場</th><th>登録R数</th><th>事前確定R数</th><th>判定</th></tr></thead><tbody>'+x.groups.map(g=>'<tr><td>'+esc(g.venue)+'</td><td>'+g.scheduled+'</td><td>'+g.locked+'</td><td>全R見送り</td></tr>').join('')+'</tbody></table>';
 }catch(e){status.textContent='判定不能：データ取得失敗。実資金投入不可。';table.textContent='';}
 finally{eligibilityBusy=false;}
}
refreshEligibility();setInterval(refreshEligibility,60000);

})();
