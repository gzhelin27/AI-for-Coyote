import assert from 'node:assert/strict';
import test from 'node:test';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import ts from 'typescript';
const require=createRequire(import.meta.url);
const source=readFileSync(new URL('../src/components/PresentationControls.tsx',import.meta.url),'utf8');
const code=ts.transpileModule(source,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText;
const mod={exports:{}};new Function('require','module','exports',code)(require,mod,mod.exports);
const controls=mod.exports.default;
const nodes=n=>Array.isArray(n)?n.flatMap(nodes):n&&typeof n==='object'?[n,...nodes(n.props?.children)]:[];
const text=n=>Array.isArray(n)?n.map(text).join(''):n&&typeof n==='object'?text(n.props?.children):n??'';

test('presentation controls show page number and invoke previous/next callbacks',()=>{
 const calls=[];const tree=controls({status:'running',page:2,total:73,disabled:false,onPrevious:()=>calls.push('previous'),onNext:()=>calls.push('next'),onPause(){},onResume(){},onFinish(){}});
 assert.match(text(tree),/第 2 \/ 73 页/);
 for(const label of ['上一页','下一页']){const button=nodes(tree).find(n=>n.type==='button'&&text(n)===label);assert.equal(button.props.disabled,false);button.props.onClick();}
 assert.deepEqual(calls,['previous','next']);
});

test('first and final pages and paused state keep navigation bounded',()=>{
 for(const [page,status,label] of [[1,'running','上一页'],[73,'running','下一页'],[2,'paused','上一页'],[2,'paused','下一页']]){
  const tree=controls({status,page,total:73,disabled:false});
  assert.equal(nodes(tree).find(n=>n.type==='button'&&text(n)===label).props.disabled,true);
 }
});
