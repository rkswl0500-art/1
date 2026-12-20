'use strict';
// 도피 ↔ 도비 협업 브리지.
// #dobi-briefing 메시지의 [DOPI-REQ] / [DOPI-DONE] / [DOPI -> DOBBY] 블록을 읽어
// 업무 원장(ledger.gs)의 planLedger 입력 패치로 바꾼다. Slack 쓰기는 하지 않는다.
const {headers, stateStage, isDowngrade} = require('./ledger.gs');

const TAG_PATTERNS = [
  {type: 'request', pattern: /\[DOPI\s*[-–—]\s*REQ\]/i, label: '[DOPI-REQ]'},
  {type: 'done', pattern: /\[DOPI\s*[-–—]\s*DONE\]/i, label: '[DOPI-DONE]'},
  {type: 'done', pattern: /\[DOPI\s*(?:->|→|=>|>)\s*DOBBY\]/i, label: '[DOPI -> DOBBY]'}
];

// 필드 이름은 띄어쓰기·가운뎃점·슬래시를 지운 뒤 비교한다.
const FIELD_ALIASES = new Map(Object.entries({
  '업무id': 'id', '업무아이디': 'id', 'id': 'id', '작업id': 'id', '이슈id': 'id', '업무번호': 'id',
  '필요한작업': 'task', '필요작업': 'task', '작업내용': 'task', '수행할일': 'task',
  '할일': 'task', '요청': 'task', '요청사항': 'task', '작업': 'task',
  '조건제약': 'constraints', '제약조건': 'constraints', '조건': 'constraints', '제약': 'constraints',
  '제한': 'constraints', '제한사항': 'constraints',
  '마감우선순위': 'due', '마감일시': 'due', '마감시각': 'due', '마감일': 'due', '마감': 'due',
  '우선순위': 'due', '기한': 'due', '기한일시': 'due',
  '참조링크': 'links', '근거링크': 'links', '참조': 'links', '링크': 'links', '근거': 'links', '원본': 'links',
  '상태': 'status', '진행상태': 'status',
  '결과': 'result', '산출물': 'result', '완료내용': 'result', '처리결과': 'result', '회신': 'result'
}));

const DUE_PRIORITIES = ['높음', '보통', '낮음'];
const DEFAULT_DONE_STATE = '잠정 산출물 · 증거 대조 대기';
const DEFAULT_REQUEST_STATE = '진행 중';
const LEDGER_KEYS = new Set(headers);

function normalizeText(value) {
  return String(value ?? '')
    .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'")
    .replace(/&amp;/g, '&')
    .replace(/\r\n?/g, '\n');
}

function normalizeLabel(label) {
  return String(label ?? '').toLowerCase().replace(/[\s·・/,\-_:()]/g, '');
}

function collectLinks(text) {
  const links = [];
  const push = (url, label) => {
    const clean = String(url).replace(/[.,)]+$/, '');
    const hit = links.find(l => l.url === clean);
    if (hit) { if (label && !hit.label) hit.label = label; return; }
    links.push(label ? {url: clean, label} : {url: clean});
  };
  for (const m of String(text ?? '').matchAll(/<(https?:\/\/[^|>\s]+)(?:\|([^>]*))?>/g)) push(m[1], m[2] && m[2].trim());
  for (const m of String(text ?? '').matchAll(/(^|[\s(（])(https?:\/\/[^\s<>|]+)/g)) push(m[2]);
  return links;
}

// Slack mrkdwn 링크를 라벨/URL로 풀어 둔 텍스트. 필드 값 비교에는 이 텍스트를 쓴다.
function findTag(text) {
  let best = null;
  for (const tag of TAG_PATTERNS) {
    const m = tag.pattern.exec(text);
    if (!m) continue;
    if (!best || m.index < best.index) best = {tag, index: m.index, text: m[0]};
  }
  return best;
}

function plainText(text) {
  return normalizeText(text)
    .replace(/<(https?:\/\/[^|>\s]+)\|([^>]*)>/g, (_, url, label) => `${label.trim()} ${url}`)
    .replace(/<(https?:\/\/[^|>\s]+)>/g, (_, url) => url);
}

function parseDue(value, today) {
  const text = String(value ?? '').trim();
  const result = {text, dueAt: null, priority: null, errors: []};
  const priority = text.match(/(높음|보통|낮음)/);
  if (priority) result.priority = priority[1];
  const full = text.match(/(\d{4})\s*[-./]\s*(\d{1,2})\s*[-./]\s*(\d{1,2})(?:[^\d]{0,3}(\d{1,2}):(\d{2}))?/);
  const short = full ? null : text.match(/(?:^|[^\d])(\d{1,2})\s*\/\s*(\d{1,2})(?:[^\d]{0,3}(\d{1,2}):(\d{2}))?/);
  const base = today || new Date().toISOString().slice(0, 10);
  let y = null, mo = null, d = null, hh = null, mm = null;
  if (full) { y = Number(full[1]); mo = Number(full[2]); d = Number(full[3]); hh = full[4]; mm = full[5]; }
  else if (short) { y = Number(base.slice(0, 4)); mo = Number(short[1]); d = Number(short[2]); hh = short[3]; mm = short[4]; }
  if (y === null) return result;
  if (!(mo >= 1 && mo <= 12) || !(d >= 1 && d <= 31) || (hh != null && !(Number(hh) <= 23 && Number(mm) <= 59))) {
    result.errors.push({code: 'invalid_due', field: 'due', message: `마감 일시를 읽을 수 없습니다: ${text}`});
    return result;
  }
  const iso = `${y}-${String(mo).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
  const probe = new Date(Date.UTC(y, mo - 1, d));
  if (probe.getUTCFullYear() !== y || probe.getUTCMonth() !== mo - 1 || probe.getUTCDate() !== d) {
    result.errors.push({code: 'invalid_due', field: 'due', message: `없는 날짜입니다: ${iso}`});
    return result;
  }
  result.dueAt = hh != null ? `${iso} ${String(hh).padStart(2, '0')}:${mm}` : iso;
  return result;
}

function parseFields(plain) {
  const fields = new Map();
  const extras = [];
  for (const raw of plain.split('\n')) {
    const line = raw
      .replace(/^\s*(?:[•·▪◦]|[-–—*]+|\d+[.)])\s*/, '')
      .replace(/\*/g, '')
      .trim();
    if (!line) continue;
    const m = line.match(/^([^:：]{1,24})[:：]\s*(.*)$/);
    const key = m && FIELD_ALIASES.get(normalizeLabel(m[1]));
    if (!key) { extras.push(line); continue; }
    const value = m[2].trim();
    if (!fields.has(key)) fields.set(key, []);
    if (value) fields.get(key).push(value);
  }
  const joined = new Map();
  for (const [key, values] of fields) joined.set(key, values.join(' '));
  return {fields: joined, extras};
}

function inlineId(plain) {
  const withoutUrls = plain
    .replace(/<@[^>]*>/g, ' ').replace(/<#[^>]*>/g, ' ')
    .replace(/https?:\/\/\S+/g, ' ')
    .replace(/\([^)]*\)/g, ' ');
  for (const m of withoutUrls.matchAll(/\b([A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+)\b/g)) {
    const id = m[1];
    if (/^(SHA|UTF|ISO|KST|URL|UTC)/i.test(id)) continue;
    if (/-/.test(id) && /\d/.test(id)) return id;
  }
  return null;
}

// 메시지 하나를 판정한다. 태그가 없으면 null (신호 아님).
function parseMessage(message, options = {}) {
  const source = message || {};
  const text = normalizeText(source.text);
  const found = findTag(text);
  if (!found) return null;
  const tag = found.tag;
  const plain = plainText(text);
  const plainAfter = (() => {
    const idx = plain.search(tag.pattern);
    return idx >= 0 ? plain.slice(idx + plain.slice(idx).match(tag.pattern)[0].length) : plain;
  })();
  const lines = plainAfter.split('\n').map(s => s.trim()).filter(Boolean);
  const title = (lines[0] || '').replace(/^[:：\-–—]\s*/, '').slice(0, 160);
  const {fields, extras} = parseFields(plain);
  const links = collectLinks(text);
  const idField = fields.get('id') || null;
  const idParts = idField ? idField.match(/^([A-Za-z0-9][A-Za-z0-9._-]{1,63})\s*(.*)$/) : null;
  const idValue = idParts ? idParts[1] : inlineId(plain);
  const due = parseDue(fields.get('due'), options.today);
  const item = {
    ok: false,
    type: tag.type,
    tag: tag.label,
    id: idValue || null,
    title,
    task: fields.get('task') || null,
    constraints: fields.get('constraints') || null,
    dueText: due.text || null,
    dueAt: due.dueAt,
    priority: due.priority,
    links,
    status: fields.get('status') || null,
    result: fields.get('result') || null,
    extras,
    errors: [...due.errors],
    warnings: [],
    source: {
      channel: source.channel || null,
      ts: source.ts || null,
      permalink: source.permalink || null,
      user: source.user_name || source.user || null,
      bot_id: source.bot_id || null
    }
  };
  const require = (key, code, message) => {
    if (!item[key]) item.errors.push({code, field: key, message});
  };
  if (idParts && idParts[2]) {
    item.warnings.push({code: 'id_trailing_text', field: 'id', message: `업무 ID 뒤 문장을 무시했습니다: ${idParts[2]}`});
    item.idExtra = idParts[2];
  }
  if (!item.id) require('id', 'missing_id', '업무 ID가 없습니다');
  else if (!/^[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+){1,6}$/.test(item.id) || item.id.length > 64) {
    item.errors.push({code: 'invalid_id', field: 'id', message: `업무 ID 형식이 아닙니다: ${item.id}`});
  }
  if (tag.type === 'request') {
    require('task', 'missing_task', '필요한 작업이 없습니다');
    require('constraints', 'missing_constraints', '조건·제약이 없습니다');
    require('dueText', 'missing_due', '마감·우선순위가 없습니다');
    if (!links.length) item.errors.push({code: 'missing_links', field: 'links', message: '참조 링크가 없습니다'});
    if (item.dueText && !item.dueAt && !item.priority && !due.errors.length) {
      item.errors.push({code: 'invalid_due', field: 'due', message: `마감 일시에 날짜·우선순위가 없습니다: ${item.dueText}`});
    }
  } else {
    require('result', 'missing_result', '완료 결과가 없습니다');
    if (item.status && !stateStage(item.status)) {
      item.warnings.push({code: 'unknown_state', field: 'status', message: `원장 상태 어휘가 아닙니다: ${item.status}`});
    }
  }
  item.ok = item.errors.length === 0;
  return item;
}

function parseMessages(messages, options = {}) {
  const items = [];
  let skipped = 0;
  for (const message of messages || []) {
    const item = parseMessage(message, options);
    if (!item) { skipped++; continue; }
    items.push(item);
  }
  const seen = new Map();
  for (const item of items) {
    if (!item.id) continue;
    const key = `${item.type}:${item.id}`;
    if (seen.has(key)) {
      for (const target of [seen.get(key), item]) {
        target.errors.push({code: 'duplicate_id', field: 'id', message: `같은 배치에 같은 ID가 두 번 있습니다: ${item.id}`});
        target.ok = false;
      }
    } else seen.set(key, item);
  }
  return {items, skipped, requests: items.filter(i => i.type === 'request'), done: items.filter(i => i.type === 'done')};
}

function kstToday(now) {
  const d = now ? new Date(now) : new Date();
  return new Date(d.getTime() + 9 * 3600 * 1000).toISOString().slice(0, 10);
}

function currentState(grid, id) {
  if (!grid || !Array.isArray(grid)) return null;
  for (let i = 1; i < grid.length; i++) {
    const row = grid[i];
    if (!row) continue;
    if (String(row[0] ?? '').trim() === id) return String(row[3] ?? '');
  }
  return null;
}

function composeRequestNext(item) {
  const parts = [`도비 요청 ${item.tag}: ${item.task}`];
  if (item.constraints) parts.push(`[조건] ${item.constraints}`);
  if (item.links.length) parts.push(`[참조] ${item.links[0].url}`);
  return parts.join(' ');
}

function composeDoneNext(item) {
  const parts = [`도피 완료: ${item.result}`];
  if (item.links.length) parts.push(`[참조] ${item.links[0].url}`);
  return parts.join(' ');
}

// Slack 검색 결과의 퍼머링크에는 스레드가 달리면 `?thread_ts=...` 가 붙는다. 같은 메시지이므로
// 원장 출처에는 쿼리 없는 메시지 주소를 쓴다(기존 행과 같은 형식, 스레드 활동만으로 인한 재기록 방지).
function canonicalPermalink(url) {
  return String(url ?? '').trim().replace(/[?#].*$/, '');
}

// 유효한 항목 하나를 planLedger 입력 패치 하나로 바꾼다.
// grid를 주면 지금 원장 상태를 보고 되돌림이 되는 상태 변경은 빼고 경고를 남긴다.
function toLedgerPatch(item, options = {}) {
  if (!item || !item.ok) throw Error('invalid bridge item');
  const today = options.today || kstToday(options.now);
  const permalink = item.source && item.source.permalink ? canonicalPermalink(item.source.permalink) : null;
  const existing = options.grid ? currentState(options.grid, item.id) : null;
  const patch = {'업무 ID': item.id};
  const warnings = [];
  if (item.type === 'request') {
    if (item.priority) patch['우선순위'] = item.priority;
    if (item.dueAt) patch['마감/일시 (KST)'] = item.dueAt;
    patch['다음 행동 / 결과'] = composeRequestNext(item);
    patch['상태'] = DEFAULT_REQUEST_STATE;
  } else {
    patch['다음 행동 / 결과'] = composeDoneNext(item);
    patch['상태'] = item.status || DEFAULT_DONE_STATE;
  }
  if (permalink) patch['출처'] = permalink;
  else if (item.links.length) patch['출처'] = item.links[0].url;
  patch['확인일'] = today;
  if (existing !== null && patch['상태'] && isDowngrade(existing, patch['상태']) && options.allowDowngrade !== true) {
    warnings.push({code: 'state_kept', field: '상태',
      message: `원장이 이미 "${existing}"이므로 "${patch['상태']}"로 되돌리지 않습니다`});
    delete patch['상태'];
  }
  for (const key of Object.keys(patch)) {
    if (!LEDGER_KEYS.has(key)) throw Error('unknown ledger column ' + key);
    if (patch[key] === '' || patch[key] == null) delete patch[key];
  }
  return {patch, warnings};
}

function toLedgerChanges(items, options = {}) {
  const patches = [];
  const warnings = [];
  for (const item of items || []) {
    if (!item.ok) continue;
    const {patch, warnings: w} = toLedgerPatch(item, options);
    patches.push(patch);
    warnings.push(...w.map(x => ({...x, id: item.id})));
  }
  return {patches, warnings};
}

// CLI: node dopi-bridge.cjs < messages.json  → 파싱 결과와 원장 계획(쓰기 없음)을 출력.
if (require.main === module) {
  const fs = require('node:fs');
  const {planLedger} = require('./ledger.gs');
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const messages = Array.isArray(input) ? input : input.messages || [];
  const grid = Array.isArray(input.grid) ? input.grid : null;
  const parsed = parseMessages(messages);
  const {patches, warnings} = toLedgerChanges(parsed.items, {grid, today: kstToday()});
  let planned = [];
  if (grid) planned = planLedger(grid, patches);
  const report = {
    ok: parsed.items.every(i => i.ok),
    messages: messages.length, skipped: parsed.skipped,
    items: parsed.items.map(i => ({ok: i.ok, type: i.type, id: i.id, errors: i.errors, warnings: i.warnings})),
    patches, warnings, plannedCells: planned
  };
  console.log(JSON.stringify(report, null, 2));
  if (!report.ok) process.exitCode = 1;
}

module.exports = {
  TAG_PATTERNS, FIELD_ALIASES, DEFAULT_REQUEST_STATE, DEFAULT_DONE_STATE,
  normalizeText, plainText, collectLinks, parseDue, canonicalPermalink, parseMessage, parseMessages,
  kstToday, currentState, toLedgerPatch, toLedgerChanges
};
