import assert from 'node:assert/strict';
import test from 'node:test';
import {readFileSync} from 'node:fs';
import ts from 'typescript';
const code=ts.transpileModule(readFileSync(new URL('../src/presentationPreview.ts',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText;
const mod={exports:{}};new Function('module','exports',code)(mod,mod.exports);
const {previewPage,previewImageUrl}=mod.exports;
test('preview page clamps jumps while execution always follows zero-based session cursor',()=>{
 assert.equal(previewPage(999,73),73);
 assert.equal(previewPage(-2,73),1);
 assert.equal(previewPage(NaN,73),1);
 assert.equal(previewPage(45,73,0),1);
 assert.equal(previewPage(1,73,72),73);
});
test('image addresses preserve original page order and reject malformed identity',()=>{
 assert.equal(previewImageUrl('a'.repeat(64),12),`/api/presentation/preview/${'a'.repeat(64)}/pages/12.png`);
 assert.throws(()=>previewImageUrl('../x',1));
 assert.throws(()=>previewImageUrl('a'.repeat(64),0));
});
