// Google Apps Script V8. The same planner runs under Node for dry-run and tests.
// Call syncLedger([{ '업무 ID':'...', '상태':'...' }]); dryRun defaults to true.
// All programmatic writers must use the same script lock. It cannot lock human editors.
const bookId = '1Fp2d7p0DpOLWi_oKPDxfcSX4KwY8QDl3DGjn9YioxKk';
const tabName = '업무 원장';
const headers = ['업무 ID','분야','업무','상태','우선순위','마감/일시 (KST)','기한 근거','예상 비용','다음 행동 / 결과','출처','확인일','완료일'];
// Status vocabulary, lowest first. A state the table does not know stays unranked (null).
const stateStages = [
  {stage:'planned', tier:0, test:/^(예정|대기|미착수|신규|접수\s*전)(\s|$|·)/},
  {stage:'active', tier:1, test:/^(진행\s*중?|진행|착수|처리\s*중)(\s|$|·)/},
  {stage:'provisional', tier:2, test:/(잠정|검수\s*수용|증거\s*대조|인증\s*대기)/},
  {stage:'done', tier:3, test:/(완료|종결)/}
];
function stateStage(value) {
  const text = String(value ?? '').replace(/\s+/g,' ').trim();
  if (!text) return null;
  if (/미완료/.test(text)) return null;
  for (const s of stateStages) if (s.test.test(text)) return s;
  return null;
}
// true when writing the incoming state over the stored one would move a row backwards.
// An unranked incoming state may not replace a 잠정 or 완료 row, because that would erase progress.
function isDowngrade(before, after) {
  const b = stateStage(before), a = stateStage(after);
  if (!b) return false;
  if (a) return a.tier < b.tier;
  return b.tier >= 2;
}
function planLedger(grid, changes, options) {
  if (JSON.stringify(grid[0]) !== JSON.stringify(headers)) throw Error('unexpected B6:M6 headers');
  const allowDowngrade = !!(options && options.allowDowngrade === true);
  const rows = new Map(), keys = new Set(), cells = [];
  let last = 6;
  for (let i=1;i<grid.length;i++) {
    const row=grid[i], id=String(row[0] ?? '').trim();
    if (row.some(x => x !== '' && x != null)) last=i+6;
    if (!id) continue;
    if (rows.has(id)) throw Error('duplicate ledger ID '+id);
    rows.set(id,{number:i+6,row});
  }
  for (const patch of changes) {
    const id=patch[headers[0]];
    if (typeof id !== 'string' || !id || id.trim() !== id || keys.has(id)) throw Error('invalid or repeated input ID');
    keys.add(id);
    if (Object.keys(patch).some(k => !headers.includes(k))) throw Error('unknown ledger column');
    const existing=rows.get(id);
    const number=existing?.number ?? ++last, row=existing?.row ?? [];
    for (const [key,value] of Object.entries(patch)) {
      const col=headers.indexOf(key);
      if (typeof value !== 'string' && !(typeof value === 'number' && Number.isFinite(value))) throw Error('use a string or finite number');
      const before = row[col] ?? '';
      if (before === value) continue;
      if (key === headers[3] && !allowDowngrade && isDowngrade(before,value))
        throw Error('ledger state downgrade blocked: '+id+' "'+before+'" -> "'+value+'" (pass {allowDowngrade:true} to overwrite)');
      cells.push({id,row:number,col:col+2,before,value});
    }
  }
  return cells;
}
function syncWith(adapter, changes, dryRun=true, options) {
  const changeset = planLedger(adapter.read(),changes,options);
  if (dryRun === false && changeset.length) adapter.write(changeset);
  return {dryRun:dryRun !== false,cells:changeset};
}
function syncLedger(changes,dryRun=true,options) {
  const lock=LockService.getScriptLock();
  lock.waitLock(15000);
  try {
    const sheet=SpreadsheetApp.openById(bookId).getSheetByName(tabName);
    if (!sheet || sheet.getSheetId() !== 1455266043) throw Error('ledger tab mismatch');
    const adapter={
      read() {
        const range=sheet.getRange(6,2,Math.max(1,sheet.getLastRow()-5),12);
        const values=range.getValues(), formulas=range.getFormulas();
        return values.map((row,i)=>row.map((v,j)=>formulas[i][j] || v));
      },
      write(cells) {
        const sheetId=sheet.getSheetId();
        const requests=[];
        const extra=Math.max(...cells.map(c=>c.row))-sheet.getMaxRows();
        if (extra>0) requests.push({appendDimension:{sheetId,dimension:'ROWS',length:extra}});
        for (const c of cells) {
          const value=typeof c.value === 'number' ? {numberValue:c.value} : {stringValue:c.value};
          requests.push({updateCells:{start:{sheetId,rowIndex:c.row-1,columnIndex:c.col-1},
            rows:[{values:[{userEnteredValue:value}]}],fields:'userEnteredValue'}});
        }
        UrlFetchApp.fetch('https://sheets.googleapis.com/v4/spreadsheets/'+bookId+':batchUpdate',{
          method:'post',contentType:'application/json',headers:{Authorization:'Bearer '+ScriptApp.getOAuthToken()},
          payload:JSON.stringify({requests})});
      }
    };
    return syncWith(adapter,changes,dryRun,options);
  } finally { lock.releaseLock(); }
}
// Apps Script entry point for a rehearsal from the editor: runSyncLedgerDryRun() writes nothing.
// It reads the live sheet, plans each current row back onto itself and must end with 0 cells.
function runSyncLedgerDryRun() {
  const sheet = SpreadsheetApp.openById(bookId).getSheetByName(tabName);
  if (!sheet || sheet.getSheetId() !== 1455266043) throw Error('ledger tab mismatch');
  const values = sheet.getRange(6,2,Math.max(1,sheet.getLastRow()-5),12).getValues();
  const current = values.slice(1).filter(row => String(row[0] ?? '').trim())
    .map(row => ({'업무 ID':String(row[0]).trim(),'상태':String(row[3] ?? ''),'다음 행동 / 결과':String(row[8] ?? '')}));
  const result = syncLedger(current, true);
  Logger.log(JSON.stringify({dryRun:result.dryRun,rows:current.length,plannedCells:result.cells.length}));
  return result;
}
if (typeof module !== 'undefined') module.exports={headers,stateStages,stateStage,isDowngrade,planLedger,syncWith,syncLedger};
