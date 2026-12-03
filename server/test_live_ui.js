// 외부 패키지 없이 중간 응답의 안전한 텍스트 표시·복원·스크롤·정리를 검증한다.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '../web/index.html'), 'utf8');
const elements = new Map();
class Element {
  constructor() { this.nodes = {}; this.style = { setProperty() {} }; }
  querySelector(key) { return this.nodes[key] ||= new Element(); }
  remove() { elements.delete(this.id); }
}
const log = { scrollHeight: 1000, scrollTop: 900, clientHeight: 100,
  querySelector() { return null; }, querySelectorAll() { return [...elements.values()]; },
  appendChild(el) { elements.set(el.id, el); } };
const S = { round: { live: { agent: 'codex', text: '<img src=x onerror=alert(1)>', activity: '셸 실행 중' } } };
const context = { S, document: { createElement() { return new Element(); }, getElementById(id) { return elements.get(id); } },
  agentOf() { return { name: '코덱스', color: 'green' }; },
  $(id) { return id === '#log' ? log : elements.get(id.slice(1)); } };
vm.createContext(context);
vm.runInContext(html.slice(html.indexOf('function drawLive()'), html.indexOf('function drawStatus()')), context);
context.drawLive();
let liveElement = elements.get('live-response-codex');
assert.equal(liveElement.nodes['.live-text'].textContent, S.round.live.text);
assert.equal(liveElement.nodes['.live-activity'].textContent, '셸 실행 중');
assert.equal(log.scrollTop, 1000);
const first = liveElement;
log.scrollTop = 200;
S.round.live.text = '갱신';
context.drawLive();
liveElement = elements.get('live-response-codex');
assert.equal(liveElement, first);
assert.equal(log.scrollTop, 200);
assert.equal(liveElement.nodes['.live-text'].textContent, '갱신');
S.round = null;
context.drawLive();
assert.equal(elements.size, 0);
S.round = { live: { agent: 'codex', text: '복원됨' } };
context.drawLive();
liveElement = elements.get('live-response-codex');
assert.equal(liveElement.nodes['.live-text'].textContent, '복원됨');
S.round = { execution: 'parallel', lives: {
  codex: { id: 'c1', agent: 'codex', text: '코덱스 중간' },
  claude: { id: 'a1', agent: 'claude', text: '클로드 중간' }
} };
context.drawLive();
assert.equal(elements.size, 2);
context.applyLiveEvent({ agent: 'codex', id: 'old', live: null });
assert.equal(elements.size, 2); // 이전 호출의 종료 이벤트는 새 응답을 지우지 않는다.
context.applyLiveEvent({ agent: 'codex', id: 'c1', live: null });
assert.equal(elements.size, 1);
assert.equal(elements.get('live-response-claude').nodes['.live-text'].textContent, '클로드 중간');
context.applyLiveEvent({ live: { id: 'c2', agent: 'codex', text: '재시도' } });
assert.equal(elements.size, 2);
S.round = null;
context.drawLive();
assert.equal(elements.size, 0);
console.log('Live UI: 안전 표시 / 스크롤 / 복원 / 동시 응답 / AI별 정리 / 재시도 통과');
