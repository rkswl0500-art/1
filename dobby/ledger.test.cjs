'use strict';
// dobby/ledger.gs 회귀 테스트 — dobby-os 원본 ledger.gs 의 상태 서열·되돌림 가드·계획 규칙을
// 합성 그리드로 확인한다(실제 시트 데이터 없음). 실행: node --test dobby/ledger.test.cjs
const assert = require('node:assert/strict');
const test = require('node:test');
const ledger = require('./ledger.gs');
const {headers, stateStages, stateStage, isDowngrade, planLedger, syncWith} = ledger;

function row(values) {
  const out = Array(headers.length).fill('');
  for (const [key, value] of Object.entries(values)) out[headers.indexOf(key)] = value;
  return out;
}

function liveGrid() {
  const grid = [headers.slice()];
  grid[1] = row({'업무 ID': 'SYN-01', '분야': '검증', '업무': '샘플 1', '상태': '예정', '예상 비용': 5000});
  grid[2] = []; // 시트 중간의 빈 행 — 마지막 데이터 행 계산에서 건너뛰어야 한다
  grid[3] = row({'업무 ID': 'SYN-02', '상태': '잠정 산출물 · 증거 대조 대기'});
  grid[4] = row({'업무 ID': 'SYN-03', '상태': '완료', '다음 행동 / 결과': '끝'});
  return grid;
}

function clone(grid) { return grid.map(r => (r ? r.slice() : r)); }

test('exports the full dobby-os ledger API', () => {
  for (const key of ['headers', 'stateStages', 'stateStage', 'isDowngrade', 'planLedger', 'syncWith', 'syncLedger']) {
    assert.ok(key in ledger, key);
  }
  assert.equal(stateStages.length, 4);
});

test('stateStage ranks the full status vocabulary and leaves unknown states unranked', () => {
  assert.equal(stateStage('예정').tier, 0);
  assert.equal(stateStage('대기').tier, 0);
  assert.equal(stateStage('미착수').tier, 0);
  assert.equal(stateStage('신규').tier, 0);
  assert.equal(stateStage('접수 전').tier, 0);
  assert.equal(stateStage('진행 중').stage, 'active');
  assert.equal(stateStage('  진행   중  ').tier, 1);
  assert.equal(stateStage('진행').tier, 1);
  assert.equal(stateStage('착수').tier, 1);
  assert.equal(stateStage('처리 중').tier, 1);
  assert.equal(stateStage('잠정 산출물 · 증거 대조 대기').tier, 2);
  assert.equal(stateStage('잠정 검수 수용 · 인증 대기').tier, 2);
  assert.equal(stateStage('검수 수용').tier, 2);
  assert.equal(stateStage('증거 대조').tier, 2);
  assert.equal(stateStage('인증 대기').tier, 2);
  assert.equal(stateStage('완료').tier, 3);
  assert.equal(stateStage('종결').tier, 3);
  assert.equal(stateStage('예정됨'), null);
  assert.equal(stateStage(''), null);
  assert.equal(stateStage(null), null);
  assert.equal(stateStage('보류'), null);
  assert.equal(stateStage('확인 필요'), null);
  assert.equal(stateStage('미완료'), null);
  assert.equal(stateStage('검수 수용 미완료'), null);
});

test('isDowngrade treats lower tiers and unranked states over progress as regressions', () => {
  assert.equal(isDowngrade('잠정 산출물 · 증거 대조 대기', '진행 중'), true);
  assert.equal(isDowngrade('진행 중', '예정'), true);
  assert.equal(isDowngrade('완료', '보류'), true);
  assert.equal(isDowngrade('잠정 검수 수용 · 인증 대기', '확인 필요'), true);
  assert.equal(isDowngrade('완료', '미완료'), true);
  assert.equal(isDowngrade('예정', '진행 중'), false);
  assert.equal(isDowngrade('진행 중', '보류'), false);
  assert.equal(isDowngrade('보류', '예정'), false);
  assert.equal(isDowngrade('', '예정'), false);
  assert.equal(isDowngrade('보류', '보류'), false);
});

test('planLedger plans forward transitions and skips unchanged values', () => {
  const grid = liveGrid();
  const cells = planLedger(grid, [{'업무 ID': 'SYN-01', '상태': '진행 중'}]);
  assert.deepEqual(cells, [{id: 'SYN-01', row: 7, col: 5, before: '예정', value: '진행 중'}]);
  assert.deepEqual(planLedger(grid, [{'업무 ID': 'SYN-01', '상태': '예정'}]), []);
  assert.deepEqual(planLedger(grid, [{'업무 ID': 'SYN-03', '상태': '완료'}]), []);
});

test('planLedger accepts unranked states over planned rows but not over provisional or done rows', () => {
  const grid = liveGrid();
  assert.equal(planLedger(grid, [{'업무 ID': 'SYN-01', '상태': '보류'}]).length, 1);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-02', '상태': '보류'}]), /downgrade blocked/);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-02', '상태': '확인 필요'}]), /downgrade blocked/);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-03', '상태': '진행 중'}]),
    /downgrade blocked: SYN-03 "완료" -> "진행 중"/);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-03', '상태': '보류'}]), /downgrade blocked/);
});

test('allowDowngrade is the only way to write an older state', () => {
  const grid = liveGrid();
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-03', '상태': '진행 중'}], {allowDowngrade: false}),
    /downgrade blocked/);
  const cells = planLedger(grid, [{'업무 ID': 'SYN-03', '상태': '진행 중'}], {allowDowngrade: true});
  assert.deepEqual(cells, [{id: 'SYN-03', row: 10, col: 5, before: '완료', value: '진행 중'}]);
});

test('planLedger applies several patches and appends a new ID after the last non-empty row', () => {
  const grid = liveGrid();
  const cells = planLedger(grid, [
    {'업무 ID': 'SYN-01', '상태': '진행 중'},
    {'업무 ID': 'SYN-NEW', '상태': '예정', '예상 비용': 12000, '다음 행동 / 결과': '새 행'}
  ]);
  assert.deepEqual(cells.map(c => [c.id, c.row, c.col, c.value]), [
    ['SYN-01', 7, 5, '진행 중'],
    ['SYN-NEW', 11, 2, 'SYN-NEW'],
    ['SYN-NEW', 11, 5, '예정'],
    ['SYN-NEW', 11, 9, 12000],
    ['SYN-NEW', 11, 10, '새 행']
  ]);
  assert.equal(cells.every(c => c.before === '' || c.id === 'SYN-01'), true);
});

test('numeric cells compare strictly and only strings or finite numbers are accepted', () => {
  const grid = liveGrid();
  assert.deepEqual(planLedger(grid, [{'업무 ID': 'SYN-01', '예상 비용': 5000}]), []);
  assert.deepEqual(planLedger(grid, [{'업무 ID': 'SYN-01', '예상 비용': 6000}])[0].value, 6000);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-01', '상태': null}]), /use a string or finite number/);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-01', '예상 비용': Number.NaN}]), /use a string or finite number/);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-01', '예상 비용': Number.POSITIVE_INFINITY}]), /use a string or finite number/);
});

test('planLedger fails closed on headers, duplicate grid IDs and invalid patches', () => {
  const grid = liveGrid();
  assert.throws(() => planLedger([headers.slice(1)], []), /unexpected B6:M6 headers/);
  const dup = clone(grid);
  dup.push(row({'업무 ID': 'SYN-01', '상태': '예정'}));
  assert.throws(() => planLedger(dup, []), /duplicate ledger ID SYN-01/);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-01', '메모': 'x'}]), /unknown ledger column/);
  assert.throws(() => planLedger(grid, [{'업무 ID': ' SYN-01', '상태': '예정'}]), /invalid or repeated input ID/);
  assert.throws(() => planLedger(grid, [{'업무 ID': 42, '상태': '예정'}]), /invalid or repeated input ID/);
  assert.throws(() => planLedger(grid, [{'업무 ID': 'SYN-01', '상태': '예정'}, {'업무 ID': 'SYN-01', '상태': '진행 중'}]),
    /invalid or repeated input ID/);
});

test('syncWith defaults to a dry run and only writes when dryRun is false', () => {
  const grid = liveGrid();
  let writes = 0;
  let written = null;
  const dry = syncWith({read: () => clone(grid), write(c) { writes++; written = c; }},
    [{'업무 ID': 'SYN-01', '상태': '진행 중'}]);
  assert.equal(dry.dryRun, true);
  assert.equal(dry.cells.length, 1);
  assert.equal(writes, 0);
  const applied = syncWith({read: () => clone(grid), write(c) { writes++; written = c; }},
    [{'업무 ID': 'SYN-01', '상태': '진행 중'}], false);
  assert.equal(applied.dryRun, false);
  assert.equal(writes, 1);
  assert.equal(written.length, 1);
  const noop = syncWith({read: () => clone(grid), write() { writes++; }},
    [{'업무 ID': 'SYN-01', '상태': '예정'}], false);
  assert.deepEqual(noop.cells, []);
  assert.equal(writes, 1);
});
