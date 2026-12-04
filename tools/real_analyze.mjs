#!/usr/bin/env node
// 用網站的自動分析（web/js/core/autoshots.js 的 analyzeAuto，和網站完全同一份程式）跑 tools/real_run.py 存下來的偵測結果。
//
//   node tools/real_analyze.mjs --run arclog-ball-a-coco                 全自動：模型沒有籃框類別時，會停在「找不到籃框」
//   node tools/real_analyze.mjs --run <三類別模型> --no-stabilize           關掉手持補償（比較用，輸出 _analysis.nostab.json）
//   node tools/real_analyze.mjs --run arclog-ball-a-coco --hoop teacher  籃框兩點由老師模型的籃框框代替使用者點兩下
//                                                                        （data/real/_teacher/<影片>.rim.json）
//
// 輸出：data/real/_runs/<模型代號>/_analysis[.hoop-teacher].json（不進版控）。

import { readFileSync, writeFileSync, readdirSync, existsSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { analyzeAuto } from '../web/js/core/autoshots.js';
import { hoopPointsFromBox } from '../web/js/core/autocal.js';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
const opt = (name, dflt = null) => {
  const i = args.indexOf(`--${name}`);
  return i >= 0 ? args[i + 1] : dflt;
};
const run = opt('run');
const hoopMode = opt('hoop', 'auto');
const noStab = args.includes('--no-stabilize'); // 關掉手持補償（比較用）
const root = opt('root', join(ROOT, 'data', 'real'));
if (!run) {
  console.error('用法：node tools/real_analyze.mjs --run <模型代號> [--hoop teacher]');
  process.exit(1);
}
const dir = join(root, '_runs', run);
const files = readdirSync(dir).filter((f) => f.endsWith('.json') && !f.startsWith('_')).sort();
const round = (x, n = 2) => (x == null || !Number.isFinite(x) ? null : Math.round(x * 10 ** n) / 10 ** n);

const out = [];
for (const file of files) {
  const data = JSON.parse(readFileSync(join(dir, file), 'utf8'));
  const key = file.replace(/\.json$/, '');
  const hasRim = data.classes && data.classes.rim != null;
  const rec = { key, path: data.summary.path, model: data.model, width: data.width, height: data.height, fps: round(data.fps), duration: round(data.duration), detections: data.summary.detections, hoop: hoopMode };
  let hoopPoints = null;
  if (hoopMode === 'teacher') {
    const p = join(root, '_teacher', `${key}.rim.json`);
    if (existsSync(p)) {
      const t = JSON.parse(readFileSync(p, 'utf8'));
      if (t.box) hoopPoints = hoopPointsFromBox(t.box, t.rimBox || 'rim');
    }
    if (!hoopPoints) {
      out.push({ ...rec, ok: false, step: '籃框', reason: 'teacher_no_rim', shots: [] });
      continue;
    }
  } else if (!hasRim) {
    // 網站在這裡會停下來請使用者點兩下籃框（autoflow.js）：全自動走不下去
    out.push({ ...rec, ok: false, step: '籃框', reason: 'model_has_no_rim_class', shots: [] });
    continue;
  }
  let res;
  try {
    res = analyzeAuto(data.dets, { width: data.width, height: data.height, hoopPoints, rimBox: data.rimBox || 'rim', drag: true, stabilize: !noStab });
  } catch (err) {
    out.push({ ...rec, ok: false, step: '分析', reason: `exception: ${err.message}`, shots: [] });
    continue;
  }
  if (!res.ok) {
    out.push({ ...rec, ok: false, step: '籃框', reason: res.reason, notes: res.notes, rimCandidates: (res.candidates || []).length, shots: [] });
    continue;
  }
  const shots = res.shots.map((s) => ({
    t: round(s.tCross, 3), angle: s.angle, made: !!s.made, madeBy: s.madeBy, uncertain: !!s.uncertain, points: (s.points || []).length,
    evidence: s.evidence ? Object.fromEntries(Object.entries(s.evidence).map(([k, v]) => [k, typeof v === 'number' ? round(v, 3) : v])) : null,
  }));
  out.push({
    ...rec,
    ok: true,
    step: shots.length ? '完成' : '分球',
    reason: shots.length ? null : 'no_shots',
    mode: res.mode,
    grade: res.view ? res.view.grade : 'unknown',
    devDeg: res.view ? round(res.view.devDeg, 1) : null,
    devRange: res.view && res.view.devRange ? res.view.devRange.map((x) => round(x, 1)) : null,
    viewSource: res.view ? res.view.source : null,
    rollDeg: round(res.rollDeg, 1),
    gRatio: round(res.gRatio),
    notes: res.notes,
    stabilized: !!res.stab,
    rimCoverage: res.stab ? round(res.stab.coverage) : null,
    rimRange: res.stab ? round(res.stab.range, 1) : null,
    hoopLenPx: round(res.hoop2d ? res.hoop2d.len : res.hoop.len, 1),
    rimStable: res.cal ? !!res.cal.stable : null,
    rimSpread: res.cal && res.cal.rim ? round(res.cal.rim.spread, 3) : null,
    rimCandidates: (res.candidates || []).length,
    hasBoard: !!(res.cal && res.cal.board),
    rejected: res.stats ? res.stats.rejected : null,
    trackStats: res.stats ? { detections: res.stats.detections, static: res.stats.static } : null,
    shots,
  });
}
const name = noStab ? '_analysis.nostab.json' : hoopMode === 'auto' ? '_analysis.json' : `_analysis.hoop-${hoopMode}.json`;
writeFileSync(join(dir, name), JSON.stringify(out, null, 1));
const okN = out.filter((r) => r.ok).length;
console.log(`[OK] ${join(dir, name)}：${out.length} 支，分析走得完 ${okN} 支，找到出手的 ${out.filter((r) => r.shots.length).length} 支，共 ${out.reduce((a, r) => a + r.shots.length, 0)} 次出手`);
const reasons = {};
for (const r of out) if (r.reason) reasons[r.reason] = (reasons[r.reason] || 0) + 1;
if (Object.keys(reasons).length) console.log('  卡住的原因：' + Object.entries(reasons).map(([k, v]) => `${k}×${v}`).join('、'));
