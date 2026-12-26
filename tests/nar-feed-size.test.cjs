'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const html=fs.readFileSync(require('node:path').join(__dirname,'../index.html'),'utf8');
assert.ok(html.includes("if(body.length>64*1024*1024)throw Error('自動予想データが64MiBを超えています');"),
  'NAR payload guard must accommodate the measured 35.6 MB feed while retaining a bounded memory limit');
assert.ok(!html.includes("if(body.length>32*1024*1024)"),
  'the previous 32 MiB limit rejected the current published feed');
console.log('PASS: NAR mobile payload guard accommodates current feed size');
