'use strict';
(function(root){
  function finite(value){if(value===null||value===undefined||value==='')return null;const n=Number(value);return Number.isFinite(n)?n:null;}
  function audit(rows, options={}){
    if(!Array.isArray(rows)||rows.length<3) return {status:'insufficient',rows:[],candidates:[]};
    const horses=rows.map(row=>({no:Number(row.no),name:String(row.name||''),p:finite(row.p??row.win_probability),odds:finite(row.odds)}));
    if(horses.some(h=>!Number.isInteger(h.no)||h.no<1||!h.name||h.p===null||h.p<0||h.odds===null||h.odds<1))
      return {status:'incomplete',rows:[],candidates:[]};
    const total=horses.reduce((sum,h)=>sum+h.p,0);
    const marketRaw=horses.map(h=>1/h.odds);
    const marketTotal=marketRaw.reduce((a,b)=>a+b,0);
    if(total<=0||marketTotal<=0) return {status:'incomplete',rows:[],candidates:[]};
    const modelRank=new Map(horses.slice().sort((a,b)=>b.p-a.p||a.no-b.no).map((h,i)=>[h.no,i+1]));
    const marketRank=new Map(horses.slice().sort((a,b)=>a.odds-b.odds||a.no-b.no).map((h,i)=>[h.no,i+1]));
    const ranked=horses.map((h,i)=>{
      const modelShare=h.p/total, marketShare=marketRaw[i]/marketTotal;
      return {...h,modelRank:modelRank.get(h.no),marketRank:marketRank.get(h.no),
        valueRatio:modelShare/marketShare,modelShare,marketShare,
        rankGap:marketRank.get(h.no)-modelRank.get(h.no)};
    }).sort((a,b)=>b.valueRatio-a.valueRatio||a.modelRank-b.modelRank);
    const marketOnly=options.marketMode===true;
    const candidates=marketOnly?[]:ranked.filter(h=>
      h.marketRank>=6 && h.modelRank<=Math.ceil(horses.length*0.6) &&
      h.rankGap>=3 && h.valueRatio>=1.25
    ).slice(0,4);
    return {status:'ok',marketOnly,rows:ranked,candidates};
  }
  function html(result){
    const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    if(result.status==='insufficient') return '<section class="jra-card"><b>人気ギャップ検証</b><p class="tiny muted">3頭以上のデータが必要です。</p></section>';
    if(result.status!=='ok') return '<section class="jra-card"><b>人気ギャップ検証</b><p class="tiny muted">全頭の単勝オッズとモデル推定値が揃っていないため判定を保留します。欠損を補完・推測しません。</p></section>';
    const candidates=result.candidates.length?result.candidates.map(h=>
      '<li><b>'+esc(h.no)+'番 '+esc(h.name)+'</b> ／ 市場'+h.marketRank+'番人気・モデル'+h.modelRank+'位 ／ 比率 '+h.valueRatio.toFixed(2)+'倍</li>'
    ).join(''):'<li>現データで条件を満たす穴候補はありません。</li>';
    const table=result.rows.map(h=>'<tr><td>'+h.modelRank+'</td><td>'+esc(h.no)+' '+esc(h.name)+'</td><td>'+h.marketRank+'人気</td><td>'+h.valueRatio.toFixed(2)+'</td></tr>').join('');
    return '<section class="jra-card" aria-label="人気ギャップ検証"><h3>🔎 人気ギャップ・穴候補チェック</h3>'+
      '<p class="tiny muted">'+(result.marketOnly?'市場支持率モードのため独立した割安判定は行いません。':'モデル推定と単勝市場の順位差を別枠で点検。人気薄を自動で本命へ昇格させません。')+'</p>'+
      '<b>条件該当候補</b><ul>'+candidates+'</ul><details><summary>全頭のモデル順位・人気順位・比率</summary>'+
      '<div class="scroll"><table class="intel-all-table"><thead><tr><th>モデル</th><th>馬番・馬名</th><th>人気</th><th>モデル/市場比</th></tr></thead><tbody>'+table+'</tbody></table></div></details>'+
      '<p class="tiny muted">比率はモデル推定シェア÷単勝オッズ由来の市場シェア。確率の校正や期待値を保証せず、候補抽出用の診断値です。</p></section>';
  }
  const api={audit,html};
  if(typeof module==='object'&&module.exports) module.exports=api;
  else root.KeibaValueAudit=api;
})(globalThis);
