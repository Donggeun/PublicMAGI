// 외부 패키지 없이 토글 위치·선택 저장·전송과 전체 스크립트 문법을 검증한다.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../web/index.html'), 'utf8');
for (const script of html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)) new vm.Script(script[1]);

class Element {
  constructor() { this.children = []; this.style = { setProperty() {} }; this.classList = { toggle() {} }; }
  setAttribute() {}
  set innerHTML(text) {
    this.html = text; this.children = [];
    this.buttons = [...text.matchAll(/<button([^>]*)>(.*?)<\/button>/g)].map(([, attrs, label]) => {
      const dataset = Object.fromEntries([...attrs.matchAll(/data-([\w]+)="([^"]*)"/g)].map(([, k, v]) => [k, v]));
      return { dataset, textContent: label, attrs };
    });
  }
  querySelectorAll() { return this.buttons; }
  appendChild(el) { this.children.push(el); }
}
const box = new Element(), composer = new Element(), text = { value: '질문', style: {}, scrollHeight: 100 };
const storage = new Map(), TAB_MEM = new Map();
const S = { project: 'test', thread: 't', agents: [], picked: [], pending: [], turns: 1,
  execution: 'sequential', sending: false, round: null };
let payload;
const context = { S, TAB_MEM, document: { createElement() { return new Element(); } },
  $(selector) { return { '#chips': box, '.composer': composer, '#text': text }[selector]; },
  localStorage: { setItem(k, v) { storage.set(k, v); }, getItem(k) { return storage.get(k); } },
  esc: String, agState() {}, agentOf(id) { return { name: id }; },
  prompt() {}, drawPending() {}, clearDraftIfUnchanged() {}, grow() {}, alert(msg) { throw Error(msg); },
  fetch: async (url, req) => { payload = JSON.parse(req.body); return { ok: true }; } };
vm.createContext(context);
vm.runInContext(html.slice(html.indexOf('function tabKey('), html.indexOf('function cleanOrphanDrafts(')), context);
vm.runInContext(html.slice(html.indexOf('function drawChips()'), html.indexOf('let draggedThreadId')), context);
const sendAt = html.indexOf('async function send()');
vm.runInContext(html.slice(sendAt, html.indexOf('\nfunction grow()', sendAt)), context);

(async () => {
  context.drawChips();
  assert.deepEqual(box.children[0].buttons.map(b => b.textContent), ['순차', '동시']);
  assert.equal(box.children[1].buttons[0].textContent, '1');
  box.children[0].buttons[1].onclick();
  assert.equal(S.execution, 'parallel');
  assert.equal(storage.get('magi:execution:test:t'), 'parallel');
  assert.ok(box.children[0].buttons[1].attrs.includes('aria-pressed="true"'));
  S.execution = 'sequential';
  context.restoreTabMem('test', 't');
  assert.equal(S.execution, 'parallel');
  TAB_MEM.clear();
  S.execution = 'sequential';
  context.restoreTabMem('test', 't');
  assert.equal(S.execution, 'parallel'); // 새로고침 후 복원
  await context.send();
  assert.equal(payload.execution, 'parallel');
  assert.equal(payload.turns, 1);
  assert.equal(S.execution, 'parallel'); // 전송 뒤 선택 유지
  context.restoreTabMem('test', 'other');
  assert.equal(S.execution, 'sequential');
  console.log('Parallel UI: 토글 위치 / 접근성 / 대화별 저장 / 새로고침 복원 / 전송 / 선택 유지 / 전체 문법 통과');
})().catch(err => { console.error(err); process.exitCode = 1; });
