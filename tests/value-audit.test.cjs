'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {audit,html}=require('../value-audit.js');

test('compares all runners and surfaces an independently priced longshot candidate',()=>{
 const rows=[
  {no:1,name:'A',p:.25,odds:2.2},{no:2,name:'B',p:.2,odds:4.0},
  {no:3,name:'C',p:.15,odds:5.0},{no:4,name:'D',p:.1,odds:8.0},
  {no:9,name:'E',p:.12,odds:11.0},{no:13,name:'F',p:.1,odds:6.0},
  {no:18,name:'G',p:.08,odds:56.0}
 ];
 const result=audit(rows);
 assert.equal(result.status,'ok');
 assert.equal(result.rows.length,7);
 assert.ok(result.rows.some(x=>x.no===18));
 assert.equal(audit(rows,{marketMode:true}).candidates.length,0);
 assert.equal(audit(rows.slice(0,2)).status,'insufficient');
 assert.equal(audit(rows.map(x=>({...x,odds:null}))).status,'incomplete');
 assert.match(html(result),/人気ギャップ・穴候補チェック/);
});
