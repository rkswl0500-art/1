// Jarvis compatibility module for the single-message runner, not DOBBY Apps Script.
const headers = ['업무 ID','분야','업무','상태','우선순위','마감/일시 (KST)','기한 근거','예상 비용','다음 행동 / 결과','출처','확인일','완료일'];
function stateStage(s) {
  const i = ['예정','진행 중','잠정','완료'].findIndex(x => String(s).trim().startsWith(x));
  return i+1;
}
function isDowngrade(old, next) {
  return stateStage(old) > stateStage(next);
}
function planLedger(grid, patches) {
  if (JSON.stringify(grid[0]) !== JSON.stringify(headers) || patches.length > 1)
    throw Error('expected B6:M and at most one patch');
  if (!patches.length) return [];
  const patch = patches[0], id = patch['업무 ID'];
  if (!id) throw Error('missing ID');
  const indices = [];
  grid.forEach((r,i) => { if (String(r[0] || '').trim() === id) indices.push(i); });
  if (indices.length > 1) throw Error('duplicate ID');
  const i = indices[0] ?? grid.length, row = grid[i] || [];
  const cells = [];
  for (const [key,value] of Object.entries(patch)) {
    const j = headers.indexOf(key), before = String(row[j] ?? '');
    if (j < 0 || !value) throw Error('bad field');
    if (key === '상태' && (!stateStage(value) || (before && !stateStage(before)) || isDowngrade(before,value)))
      throw Error('unsafe status');
    if (before !== String(value)) cells.push({id,row:i+6,col:j+2,before,value:String(value)});
  }
  return cells;
}
module.exports = {headers,stateStage,isDowngrade,planLedger};
