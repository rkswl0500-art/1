'use strict';
// DOBBY OS 3단계 — 자동 러너.
//
// 입력  : Slack #dobi-briefing 메시지 목록 + `업무 원장` 현재 그리드(B6:M)
// 처리  : dopi-bridge 로 [DOPI-REQ] / [DOPI-DONE] / [DOPI -> DOBBY] 신호를 파싱하고,
//         ledger.gs 의 planLedger(grid, patches, {allowDowngrade:false}) 로 실제로 바뀌어야 하는 셀만 계산한다.
//         바뀔 셀이 없으면 no-op. 있으면 셀 단위 diff 를 보고한다.
// 안전  : 기본은 --dry-run(쓰기 0회). 실제 반영은 `--apply --yes` 를 둘 다 줘야 하며,
//         writer(gog | 외부 명령)가 성공하고 재조회 검증까지 통과했을 때만 상태 파일에 적용 이력을 남긴다.
//
// 사용 예
//   node runner.cjs --slack live/slack.json --ledger live/ledger.json
//   node runner.cjs --live                      # slack search + gog sheets get 을 직접 실행(읽기 전용)
//   node runner.cjs --live --apply --yes        # 실제 시트 반영 (정렬 님 승인 후에만)
const fs = require('node:fs');
const path = require('node:path');
const {createHash} = require('node:crypto');
const {spawnSync} = require('node:child_process');
const bridge = require('./dopi-bridge.cjs');
const ledger = require('./ledger.gs');

const SHEET_ID = process.env.SHEET_ID || '';
const TAB = '업무 원장';
const CHANNEL = '#dobi-briefing';
const HEADERS = ledger.headers;
const MAX_CELLS_DEFAULT = 30;
const STATE_VERSION = 1;
const WORKSPACE_ROOT = '/workspace';

class RunnerError extends Error {
  constructor(message, code) { super(message); this.code = code || 'runner_error'; }
}

const sha256 = text => createHash('sha256').update(String(text), 'utf8').digest('hex');

function workspacePath(abs) {
  const resolved = path.resolve(abs);
  if (resolved.startsWith(WORKSPACE_ROOT + path.sep)) return resolved.slice(WORKSPACE_ROOT.length + 1);
  return resolved;
}

function colLetter(col) {
  let n = Number(col), out = '';
  while (n > 0) { const r = (n - 1) % 26; out = String.fromCharCode(65 + r) + out; n = Math.floor((n - 1) / 26); }
  return out;
}

// ── 입력 정규화 ─────────────────────────────────────────────────────────────
// Slack CLI/저장 envelope({ok,data:{matches}}), gog envelope({ok,data:{values}}),
// 손으로 만든 {messages,grid} 를 모두 같은 모양으로 받는다.
function pickMessages(input) {
  if (Array.isArray(input)) return input;
  if (!input || typeof input !== 'object') return null;
  if (Array.isArray(input.messages)) return input.messages;
  if (input.data && Array.isArray(input.data.matches)) return input.data.matches;
  if (Array.isArray(input.matches)) return input.matches;
  return null;
}

function pickGrid(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) return null;
  if (Array.isArray(input.grid)) return input.grid;
  if (input.data && Array.isArray(input.data.values)) return input.data.values;
  if (Array.isArray(input.values)) return input.values;
  return null;
}

function normalizeGrid(values) {
  if (!Array.isArray(values) || values.length === 0) {
    throw new RunnerError('원장 그리드가 비어 있습니다 (B6:M 범위를 읽어 주세요)', 'missing_grid');
  }
  const grid = values.map(row => {
    const cells = Array.isArray(row) ? row.map(v => (v == null ? '' : String(v))) : [];
    while (cells.length < HEADERS.length) cells.push('');
    return cells;
  });
  if (JSON.stringify(grid[0]) !== JSON.stringify(HEADERS)) {
    throw new RunnerError(`원장 헤더(B6:M6)가 규격과 다릅니다: ${JSON.stringify(grid[0])}`, 'bad_header');
  }
  return grid;
}

function dataRowCount(grid) {
  let n = 0;
  for (let i = 1; i < grid.length; i++) if (String(grid[i][0] ?? '').trim()) n++;
  return n;
}

function validateMessages(messages) {
  if (!Array.isArray(messages)) throw new RunnerError('Slack 메시지 목록이 없습니다', 'missing_messages');
  const bad = messages.findIndex(m => !m || typeof m !== 'object');
  if (bad >= 0) throw new RunnerError(`메시지 ${bad}번이 객체가 아닙니다`, 'bad_message');
  return messages;
}

// ── 계획 ───────────────────────────────────────────────────────────────────
function planCells(grid, patches) {
  // allowDowngrade 는 러너에서 절대 열지 않는다. 되돌림이 필요하면 사람이 원장을 직접 고친다.
  return ledger.planLedger(grid, patches, {allowDowngrade: false});
}

function ledgerRow(grid, id) {
  for (let i = 1; i < grid.length; i++) if (String(grid[i][0] ?? '').trim() === id) return grid[i];
  return null;
}

function patchDiff(grid, patch) {
  const row = ledgerRow(grid, patch['업무 ID']);
  const diff = [];
  for (const [key, value] of Object.entries(patch)) {
    const col = HEADERS.indexOf(key);
    if (col < 0) continue;
    const before = row ? String(row[col] ?? '') : null;
    if (before !== String(value)) diff.push({column: key, before, after: String(value)});
  }
  return {exists: !!row, diff};
}

// 이미 반영된 패치인가? (확인일만 다른 경우는 값 변경이 아니므로 no-op 으로 본다)
function alreadySatisfied(grid, patch) {
  const {exists, diff} = patchDiff(grid, patch);
  if (!exists || diff.length === 0) return {satisfied: exists, checkDateOnly: false};
  return {satisfied: false, checkDateOnly: diff.every(d => d.column === '확인일')};
}

// Slack ts(초.마이크로초) 를 비교 가능한 숫자로. ts 가 없는 수동 입력은 0 으로 본다.
function messageTs(item) {
  return Number(item && item.source && item.source.ts) || 0;
}

function messageKey(item) {
  const source = item.source || {};
  if (source.ts) return `${source.channel || CHANNEL}:${source.ts}`;
  return `sha:${sha256([item.tag, item.id, item.title, item.task, item.result].join('|'))}`;
}

function loadState(file) {
  try {
    const state = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (state && state.version === STATE_VERSION && state.applied && typeof state.applied === 'object') return state;
  } catch (_) { /* 없는 상태 파일은 첫 실행으로 본다 */ }
  return {version: STATE_VERSION, applied: {}};
}

function saveState(file, state) {
  fs.mkdirSync(path.dirname(file), {recursive: true});
  const tmp = `${file}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(state, null, 2));
  fs.renameSync(tmp, file);
}

function buildPlan({messages, grid, state, today}) {
  if (!today) throw new RunnerError('today 가 필요합니다', 'missing_today');
  const parsed = bridge.parseMessages(messages, {today});
  const {patches, warnings} = bridge.toLedgerChanges(parsed.items, {grid, today, allowDowngrade: false});
  // toLedgerChanges 는 유효 항목(ok)만 순서대로 패치 하나씩 만든다. ok 는 id 가 있어야만 참이므로
  // (id 가 없으면 missing_id 로 ok=false) 아래 validItems 는 patches 와 1:1 같은 순서다.
  // 같은 업무 ID 의 [DOPI-REQ] 와 [DOPI-DONE] 이 한 배치에 있으면 둘은 서로 다른 메시지이므로,
  // ID 로 묶어 찾으면 한쪽 키가 다른 쪽 패치에 붙어 DONE 이 already_applied 로 억제된다. 그래서 인덱스로 짝짓는다.
  const validItems = parsed.items.filter(i => i.ok && i.id);
  const suppressed = [];
  const applyRecords = [];

  // 한 배치에 같은 업무 ID 의 서로 다른 메시지가 남으면([DOPI-REQ] + [DOPI-DONE] 등) 원장 한 행의
  // 최종 모습은 가장 최근 메시지가 정한다. 둘 다 그대로 planLedger 에 넘기면 같은 ID 반복으로 거부되고,
  // 오래된 요청만 남겨 반영하면 이미 완료된 행의 다음 행동/결과를 과거로 되돌리게 된다.
  // 그래서 먼저 ID 마다 하나(최신)를 고르고, 진 쪽은 superseded_in_batch 로 기록한다.
  const byId = new Map();
  for (let patchIndex = 0; patchIndex < patches.length; patchIndex++) {
    const patch = patches[patchIndex];
    const item = validItems[patchIndex] || null;
    const entry = {patch, item, key: item ? messageKey(item) : null, patchIndex};
    const id = patch['업무 ID'];
    const prev = byId.get(id);
    if (!prev) { byId.set(id, entry); continue; }
    const newer = messageTs(entry.item) >= messageTs(prev.item) ? entry : prev;   // 같은 시각이면 목록에서 뒤엣것
    const older = newer === entry ? prev : entry;
    suppressed.push({key: older.key, id, reason: 'superseded_in_batch', supersededBy: newer.key});
    byId.set(id, newer);
  }
  // 이미 처리된 메시지는 반영 대상에서 빼고, 남은 것만 시트와 비교한다.
  for (const entry of byId.values()) {
    const {patch, key} = entry;
    const applied = key && state && state.applied ? state.applied[key] : null;
    if (applied) {
      suppressed.push({key, id: patch['업무 ID'], reason: 'already_applied', appliedAt: applied.at});
      continue;
    }
    const check = alreadySatisfied(grid, patch);
    if (check.satisfied || check.checkDateOnly) {
      suppressed.push({key, id: patch['업무 ID'], reason: check.satisfied ? 'already_in_sheet' : 'check_date_only'});
      continue;
    }
    applyRecords.push({key, id: patch['업무 ID'], patch, patchIndex: entry.patchIndex});
  }
  // 계획 순서는 메시지(=패치) 순서 그대로 유지한다.
  applyRecords.sort((a, b) => a.patchIndex - b.patchIndex);
  const keptPatches = applyRecords.map(record => record.patch);

  const cells = keptPatches.length ? planCells(grid, keptPatches) : [];
  const rows = new Map();
  for (const cell of cells) {
    if (!rows.has(cell.id)) rows.set(cell.id, {id: cell.id, row: cell.row, cells: []});
    rows.get(cell.id).cells.push({column: HEADERS[cell.col - 2], col: cell.col, before: cell.before, after: cell.value});
  }

  const items = parsed.items.map(item => ({
    ts: item.source.ts || null,
    channel: item.source.channel || null,
    user: item.source.user || null,
    type: item.type,
    tag: item.tag,
    id: item.id,
    title: item.title,
    ok: item.ok,
    errors: item.errors,
    warnings: item.warnings
  }));

  return {
    messages: messages.length,
    skipped: parsed.skipped,
    items,
    requests: parsed.requests.length,
    done: parsed.done.length,
    valid: parsed.items.filter(i => i.ok).length,
    invalid: parsed.items.filter(i => !i.ok).length,
    patches: keptPatches,
    suppressed,
    applyRecords,
    warnings,
    cells,
    rows: [...rows.values()],
    noop: cells.length === 0
  };
}

function inputFingerprint(messages, grid) {
  const msgs = messages.map(m => `${m.channel || ''}:${m.ts || ''}:${sha256(m.text || '')}`).sort();
  return sha256(JSON.stringify({messages: msgs, grid}));
}

// ── 반영(writer) ───────────────────────────────────────────────────────────
function parseCliJson(stdout) {
  const text = String(stdout || '').trim();
  if (!text) return null;
  try { return JSON.parse(text); } catch (_) { return null; }
}

function loadCliEnvelope(stdout) {
  const envelope = parseCliJson(stdout);
  if (!envelope) return null;
  const codes = new Set((envelope.warnings || []).map(w => w.code));
  if (codes.has('output_storage_failed')) throw new RunnerError('CLI 결과 저장 실패(output_storage_failed)', 'cli_output_failed');
  if (codes.has('output_saved') && envelope.data && envelope.data.saved_to) {
    const saved = path.isAbsolute(envelope.data.saved_to)
      ? envelope.data.saved_to
      : path.join(WORKSPACE_ROOT, envelope.data.saved_to);
    return JSON.parse(fs.readFileSync(saved, 'utf8'));
  }
  return envelope;
}

function runCli(command, args, options = {}) {
  const proc = spawnSync(command, args, {
    encoding: 'utf8',
    timeout: options.timeout || 120000,
    maxBuffer: 32 * 1024 * 1024,
    input: options.input
  });
  if (proc.error) throw new RunnerError(`${command} 실행 실패: ${proc.error.message}`, 'cli_spawn_failed');
  const envelope = loadCliEnvelope(proc.stdout);
  if (!envelope) {
    throw new RunnerError(`${command} 출력을 JSON으로 읽지 못했습니다 (rc=${proc.status}): ${String(proc.stderr || proc.stdout).slice(0, 300)}`, 'cli_output_invalid');
  }
  return {status: proc.status, stderr: proc.stderr, envelope};
}

function gogWriter({sheetId = SHEET_ID, tab = TAB} = {}) {
  return {
    name: 'gog',
    write(cells, {outDir}) {
      const data = cells.map(cell => ({
        range: `'${tab}'!${colLetter(cell.col)}${cell.row}`,
        values: [[String(cell.value)]]
      }));
      fs.mkdirSync(outDir, {recursive: true});
      const file = path.join(outDir, `batch-update-${Date.now()}.json`);
      fs.writeFileSync(file, JSON.stringify(data, null, 2));
      const {status, envelope, stderr} = runCli('gog', [
        'sheets', 'batch-update', '--data-json', `@${path.resolve(file)}`,
        '--input', 'RAW', '--no-input', sheetId
      ]);
      return {
        ok: envelope.ok === true && status === 0,
        writer: 'gog',
        request: workspacePath(file),
        ranges: data.map(d => d.range),
        detail: envelope.message || stderr || null
      };
    },
    readGrid(maxRow) {
      const range = `${tab}!B6:M${Math.max(60, maxRow || 60)}`;
      const {envelope} = runCli('gog', ['--readonly', 'sheets', 'get', sheetId, range]);
      if (!envelope.ok || !envelope.data || !Array.isArray(envelope.data.values)) {
        throw new RunnerError(`원장 재조회 실패: ${envelope.message || 'values 없음'}`, 'readback_failed');
      }
      return normalizeGrid(envelope.data.values);
    }
  };
}

function cmdWriter(command) {
  return {
    name: `cmd:${command}`,
    write(cells, {outDir}) {
      const proc = spawnSync('/bin/sh', ['-c', command], {
        encoding: 'utf8',
        timeout: 120000,
        maxBuffer: 32 * 1024 * 1024,
        input: JSON.stringify({sheetId: SHEET_ID, tab: TAB, cells})
      });
      if (proc.error) return {ok: false, writer: this.name, detail: proc.error.message};
      const parsed = parseCliJson(proc.stdout);
      return {
        ok: proc.status === 0 && (!parsed || parsed.ok !== false),
        writer: this.name,
        detail: (parsed && (parsed.message || parsed.detail)) || String(proc.stderr || '').slice(0, 300) || null,
        outDir
      };
    }
  };
}

function makeWriter(spec) {
  if (!spec || spec === 'gog') return gogWriter();
  if (spec.startsWith('cmd:')) return cmdWriter(spec.slice(4));
  if (spec === 'none') return null;
  throw new RunnerError(`알 수 없는 writer: ${spec} (gog | cmd:<명령> | none)`, 'bad_writer');
}

function applyPlan({grid, cells, writer, outDir, maxCells = MAX_CELLS_DEFAULT}) {
  if (!writer) throw new RunnerError('반영할 writer가 없습니다', 'no_writer');
  if (!cells.length) return {requested: 0, written: 0, verified: null, mismatches: [], skipped: true};
  if (cells.length > maxCells) {
    throw new RunnerError(`한 번에 ${cells.length}셀은 너무 많습니다 (--max-cells ${maxCells}). 계획을 나누거나 한도를 올리세요.`, 'max_cells');
  }
  const result = writer.write(cells, {outDir});
  if (!result.ok) throw new RunnerError(`writer 실패: ${result.detail || 'unknown'}`, 'writer_failed');

  let verified = null;
  let mismatches = [];
  if (typeof writer.readGrid === 'function') {
    const maxRow = Math.max(...cells.map(c => c.row));
    const after = writer.readGrid(maxRow);
    verified = 0;
    for (const cell of cells) {
      const row = after[cell.row - 6];
      const actual = row ? String(row[cell.col - 2] ?? '') : null;
      if (actual === String(cell.value)) verified++;
      else mismatches.push({row: cell.row, col: cell.col, column: HEADERS[cell.col - 2], expected: cell.value, actual});
    }
  }
  return {
    requested: cells.length,
    written: result.ranges ? result.ranges.length : cells.length,
    verified,
    mismatches,
    writer: result.writer || writer.name,
    detail: result.detail || null
  };
}

// ── live 입력 (읽기 전용) ───────────────────────────────────────────────────
function kstDay(now) { return bridge.kstToday(now); }

function daysBefore(dayString, days) {
  const d = new Date(`${dayString}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() - days);
  return d.toISOString().slice(0, 10);
}

function fetchLive({now, sinceDays = 2, needMessages = true, needGrid = true}) {
  const today = kstDay(now);
  const since = daysBefore(today, sinceDays);
  const query = `in:${CHANNEL} after:${since}`;
  const result = {messages: null, grid: null, sources: {}};
  if (needMessages) {
    const slack = runCli('slack', ['search', query, '--sort', 'timestamp', '--count', '50']);
    const slackEnvelope = slack.envelope;
    if (!slackEnvelope.ok || !slackEnvelope.data || !Array.isArray(slackEnvelope.data.matches)) {
      throw new RunnerError(`Slack 검색 실패: ${slackEnvelope.message || 'matches 없음'}`, 'slack_failed');
    }
    result.messages = slackEnvelope.data.matches;
    result.sources.slack = `slack search '${query}' (${slackEnvelope.data.matches.length}건)`;
  }
  if (needGrid) {
    const sheet = runCli('gog', ['--readonly', 'sheets', 'get', SHEET_ID, `${TAB}!B6:M200`]);
    const sheetEnvelope = sheet.envelope;
    if (!sheetEnvelope.ok || !sheetEnvelope.data || !Array.isArray(sheetEnvelope.data.values)) {
      throw new RunnerError(`원장 조회 실패: ${sheetEnvelope.message || 'values 없음'}`, 'sheet_failed');
    }
    result.grid = sheetEnvelope.data.values;
    result.sources.ledger = `${TAB}!${sheetEnvelope.data.range || 'B6:M200'}`;
  }
  return result;
}

// ── 리포트 ────────────────────────────────────────────────────────────────
function stamp(now) {
  return new Date(now).toISOString().replace(/[-:]/g, '').replace(/\.\d{3}Z$/, 'Z');
}

function summarize(report) {
  const lines = [];
  const p = report.plan;
  lines.push(`[runner] ${report.mode} · ${report.today} KST · ${report.ok ? 'ok' : 'FAILED'}`);
  lines.push(`입력: Slack ${report.input.messages}건 / 원장 ${report.input.gridRows}행(데이터 ${report.input.gridDataRows}) · fp ${report.input.fingerprint.slice(0, 12)}`);
  lines.push(`신호: 태그 ${report.signals.tagged} (요청 ${report.signals.requests} · 완료 ${report.signals.done}) · 유효 ${report.signals.valid} · 무효 ${report.signals.invalid} · 무시 ${report.signals.skipped}`);
  if (report.signals.invalid) {
    for (const item of report.items.filter(i => !i.ok)) {
      lines.push(`  - 무효 ${item.ts || ''} ${item.tag} ${item.id || '(ID 없음)'}: ${item.errors.map(e => e.code).join(', ')}`);
    }
  }
  lines.push(p.noop
    ? '계획: 변경 0셀 → no-op'
    : `계획: 변경 ${p.cellCount}셀 / ${p.rows.length}행`);
  for (const row of p.rows) {
    lines.push(`  · ${row.id} (${row.row}행): ${row.cells.map(c => `${c.column} ${JSON.stringify(c.before)}→${JSON.stringify(c.after)}`).join(' | ')}`);
  }
  if (p.suppressed.length) lines.push(`이미 처리: ${p.suppressed.length}건 (${p.suppressed.map(s => `${s.id}:${s.reason}`).join(', ')})`);
  if (report.apply) {
    lines.push(`반영: writer=${report.apply.writer} 요청 ${report.apply.requested}셀 · 검증 ${report.apply.verified == null ? '미지원' : `${report.apply.verified}/${report.apply.requested}`}`);
    if (report.apply.mismatches.length) lines.push(`  ! 불일치 ${report.apply.mismatches.length}건`);
  }
  lines.push(`리포트: ${report.artifacts.report}`);
  return lines.join('\n');
}

// ── CLI ──────────────────────────────────────────────────────────────────
function usage() {
  return [
    'node runner.cjs [--input <file>] [--slack <file>] [--ledger <file>] [--live] [--since-days 2]',
    '                [--out runner-out] [--state <file>] [--now <ISO>] [--json] [--strict]',
    '                [--apply --yes] [--writer gog|cmd:<명령>|none] [--max-cells 30]'
  ].join('\n');
}

function parseArgs(argv) {
  const opts = {out: 'runner-out', sinceDays: 2, maxCells: MAX_CELLS_DEFAULT, writer: 'gog', strict: false};
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    const value = () => {
      const v = argv[++i];
      if (v == null) throw new RunnerError(`${arg} 값이 없습니다`, 'usage');
      return v;
    };
    switch (arg) {
      case '--input': opts.input = value(); break;
      case '--slack': opts.slack = value(); break;
      case '--ledger': opts.ledger = value(); break;
      case '--live': opts.live = true; break;
      case '--since-days': opts.sinceDays = Number(value()); break;
      case '--out': opts.out = value(); break;
      case '--state': opts.state = value(); break;
      case '--now': opts.now = value(); break;
      case '--apply': opts.apply = true; break;
      case '--yes': opts.yes = true; break;
      case '--writer': opts.writer = value(); break;
      case '--max-cells': opts.maxCells = Number(value()); break;
      case '--json': opts.json = true; break;
      case '--strict': opts.strict = true; break;
      case '--help': case '-h': opts.help = true; break;
      default:
        if (arg.startsWith('--')) throw new RunnerError(`알 수 없는 옵션: ${arg}`, 'usage');
    }
  }
  if (!(opts.sinceDays >= 0) || !Number.isFinite(opts.sinceDays)) throw new RunnerError('--since-days 는 0 이상의 숫자', 'usage');
  if (!(opts.maxCells > 0) || !Number.isInteger(opts.maxCells)) throw new RunnerError('--max-cells 는 1 이상의 정수', 'usage');
  return opts;
}

function readJsonFile(file) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')); }
  catch (err) { throw new RunnerError(`${file} 읽기 실패: ${err.message}`, 'input_read_failed'); }
}

function gatherInput(opts) {
  let messages = null;
  let grid = null;
  const sources = {};

  if (opts.input) {
    const input = readJsonFile(opts.input);
    messages = pickMessages(input);
    grid = pickGrid(input);
    sources.input = path.resolve(opts.input);
  }
  if (opts.slack) {
    messages = pickMessages(readJsonFile(opts.slack));
    sources.slack = path.resolve(opts.slack);
  }
  if (opts.ledger) {
    grid = pickGrid(readJsonFile(opts.ledger));
    sources.ledger = path.resolve(opts.ledger);
  }
  if (opts.live) {
    const live = fetchLive({now: opts.now, sinceDays: opts.sinceDays, needMessages: !messages, needGrid: !grid});
    if (!messages) { messages = live.messages; sources.slack = live.sources.slack; }
    if (!grid) { grid = live.grid; sources.ledger = live.sources.ledger; }
  }
  if (messages == null && !process.stdin.isTTY) {
    const raw = fs.readFileSync(0, 'utf8');
    if (raw.trim()) {
      const input = JSON.parse(raw);
      messages = pickMessages(input);
      grid = grid || pickGrid(input);
      sources.stdin = 'stdin';
    }
  }
  return {messages, grid, sources};
}

function main(argv) {
  const startedAt = new Date().toISOString();
  const opts = parseArgs(argv);
  if (opts.help) { console.log(usage()); return 0; }

  const now = opts.now || startedAt;
  const today = kstDay(now);
  const outDir = path.resolve(opts.out);
  const statePath = opts.state ? path.resolve(opts.state) : path.join(outDir, 'state.json');

  let input = {messages: null, grid: null, sources: {}};
  try {
    input = gatherInput(opts);
    const messages = validateMessages(input.messages);
    const grid = normalizeGrid(input.grid);
    const state = loadState(statePath);
    const plan = buildPlan({messages, grid, state, today});

    const report = {
      runner: {name: 'dobby-os runner', version: '3.0.0', channel: CHANNEL, sheetId: SHEET_ID},
      ok: true,
      mode: opts.apply ? 'apply' : 'dry-run',
      startedAt,
      finishedAt: null,
      now,
      today,
      input: {
        messages: messages.length,
        gridRows: grid.length,
        gridDataRows: dataRowCount(grid),
        sources: input.sources,
        fingerprint: inputFingerprint(messages, grid)
      },
      signals: {
        tagged: plan.items.length,
        requests: plan.requests,
        done: plan.done,
        valid: plan.valid,
        invalid: plan.invalid,
        skipped: plan.skipped
      },
      items: plan.items,
      plan: {
        patches: plan.patches,
        cells: plan.cells.map(c => ({id: c.id, row: c.row, col: c.col, column: HEADERS[c.col - 2], before: c.before, after: c.value})),
        cellCount: plan.cells.length,
        rows: plan.rows,
        noop: plan.noop,
        suppressed: plan.suppressed,
        warnings: plan.warnings
      },
      apply: null,
      artifacts: {}
    };

    if (opts.apply) {
      if (!opts.yes) throw new RunnerError('실제 반영에는 --apply 와 --yes 가 모두 필요합니다 (기본은 dry-run)', 'confirm_required');
      if (plan.cells.length === 0) {
        report.apply = {requested: 0, written: 0, verified: null, mismatches: [], skipped: true, writer: opts.writer};
      } else {
        const writer = makeWriter(opts.writer);
        report.apply = applyPlan({grid, cells: plan.cells, writer, outDir, maxCells: opts.maxCells});
        if (report.apply.mismatches.length) {
          report.ok = false;
          throw new RunnerError(`반영 후 재조회에서 ${report.apply.mismatches.length}셀이 계획과 다릅니다`, 'verify_mismatch');
        }
        const appliedAt = new Date().toISOString();
        for (const record of plan.applyRecords) {
          if (!record.key) continue;
          state.applied[record.key] = {id: record.id, at: appliedAt, patch: record.patch};
        }
        const keys = Object.keys(state.applied);
        if (keys.length > 500) {
          keys.sort((a, b) => String(state.applied[a].at).localeCompare(String(state.applied[b].at)));
          for (const key of keys.slice(0, keys.length - 500)) delete state.applied[key];
        }
        state.updatedAt = appliedAt;
        saveState(statePath, state);
        report.artifacts.state = workspacePath(statePath);
      }
    }

    report.finishedAt = new Date().toISOString();
    if (opts.strict && (plan.invalid > 0)) report.ok = false;

    const reportName = `run-${stamp(now)}${opts.apply ? '-apply' : ''}.json`;
    fs.mkdirSync(outDir, {recursive: true});
    const reportPath = path.join(outDir, reportName);
    fs.writeFileSync(reportPath, JSON.stringify(report, null, 2));
    fs.writeFileSync(path.join(outDir, 'last.json'), JSON.stringify(report, null, 2));
    report.artifacts.report = workspacePath(reportPath);
    fs.writeFileSync(reportPath, JSON.stringify(report, null, 2));

    if (opts.json) console.log(JSON.stringify(report, null, 2));
    else console.log(summarize(report));
    return report.ok ? 0 : 1;
  } catch (err) {
    const code = err instanceof RunnerError ? err.code : 'error';
    const report = {
      runner: {name: 'dobby-os runner', version: '3.0.0', channel: CHANNEL, sheetId: SHEET_ID},
      ok: false,
      mode: opts.apply ? 'apply' : 'dry-run',
      startedAt,
      finishedAt: new Date().toISOString(),
      now,
      today,
      input: input.messages ? {messages: input.messages.length, sources: input.sources} : {sources: input.sources},
      error: {code, message: err.message},
      artifacts: {}
    };
    try {
      fs.mkdirSync(outDir, {recursive: true});
      const file = path.join(outDir, `run-${stamp(now)}-error.json`);
      fs.writeFileSync(file, JSON.stringify(report, null, 2));
      report.artifacts.report = workspacePath(file);
    } catch (_) { /* 리포트 저장 실패는 원래 오류를 가리지 않는다 */ }
    if (opts.json) console.log(JSON.stringify(report, null, 2));
    else console.error(`[runner] 실패(${code}): ${err.message}\n${usage()}`);
    if (code === 'usage' || code === 'bad_writer') return 2;
    if (code === 'confirm_required' || code === 'max_cells' || code === 'no_writer') return 3;
    if (code === 'verify_mismatch') return 4;
    return 1;
  }
}

if (require.main === module) process.exitCode = main(process.argv.slice(2));

module.exports = {
  RunnerError, SHEET_ID, TAB, CHANNEL, MAX_CELLS_DEFAULT,
  sha256, workspacePath, colLetter, pickMessages, pickGrid, normalizeGrid, dataRowCount,
  planCells, ledgerRow, patchDiff, alreadySatisfied, messageKey,
  loadState, saveState, buildPlan, inputFingerprint,
  gogWriter, cmdWriter, makeWriter, applyPlan, fetchLive, summarize, parseArgs, main
};
