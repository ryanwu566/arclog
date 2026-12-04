// 手持拍攝的補償：鏡頭跟著球轉的時候，籃框在畫面上會移動，球的軌跡在畫面上也就不是拋物線。
// 做法：每一幀都有籃框的偵測框，把籃框當成錨點，整幀的偵測結果平移（必要時縮放）到「籃框固定不動」的座標裡，
// 之後的自動校正、分球、進球判定就和固定鏡頭一樣。純函式，不碰 DOM。
//
// 限制（寫在 docs/EVAL.md）：
//   - 只補償平移和縮放。鏡頭轉動在畫面上近似平移，轉很大角度時邊緣會有透視變形，沒有修。
//   - 籃框不在畫面裡（鏡頭跟著球轉到看不到籃框）的那幾幀沒有錨點：前後 maxGap 秒內有籃框就內插，否則那幾幀的偵測丟掉。
//   - 畫面裡有兩個以上的籃框時，跟的是「最常出現、最大」的那一個（從它最有把握的一幀開始，往前往後追）。

export const STABILIZE_DEFAULTS = {
  minSpread: 0.06, // 籃框中心的離散（框寬為單位）小於這個值就當成固定鏡頭，不補償（和 autocal 的 stableSpread 相同）
  maxJump: 1.5, // 相鄰兩次看到籃框，中心最多跳幾個框寬（超過就當成別的東西）
  maxJumpPerSec: 6, // 再加上每秒最多移動幾個框寬
  maxGap: 0.6, // 沒看到籃框的時間不超過這麼久才內插（秒）
  smooth: 2, // 中心和寬度各用前後幾個觀測做中位數平滑（偵測框每幀都會抖一兩個像素）
  minFrames: 5,
  scale: true, // 籃框寬度變了（走近、拉遠）時一起縮放
};

function median(a) {
  const s = a.slice().sort((x, y) => x - y);
  const m = s.length >> 1;
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
}

/**
 * 追蹤「我們的籃框」：每一幀最多一個觀測。
 * @returns {{f:number, t:number, cx:number, cy:number, w:number, h:number, conf:number}[]} 依時間排序
 */
export function trackRim(dets, o = STABILIZE_DEFAULTS) {
  const byFrame = new Map();
  for (const d of dets) {
    if (d.cls !== 'rim' || !(d.w > 0)) continue;
    if (!byFrame.has(d.f)) byFrame.set(d.f, []);
    byFrame.get(d.f).push(d);
  }
  const frames = [...byFrame.keys()].sort((a, b) => byFrame.get(a)[0].t - byFrame.get(b)[0].t);
  if (!frames.length) return [];
  // 起點：分數（信心 × 框寬）最高的那一幀的那個框。我們的籃框通常最近（最大）、最清楚。
  let seedI = 0;
  let seed = null;
  frames.forEach((f, i) => {
    for (const d of byFrame.get(f)) {
      if (!seed || d.conf * d.w > seed.conf * seed.w) {
        seed = d;
        seedI = i;
      }
    }
  });
  const pick = new Array(frames.length).fill(null);
  pick[seedI] = seed;
  const walk = (from, step) => {
    let last = seed;
    for (let i = from; i >= 0 && i < frames.length; i += step) {
      let best = null;
      let bestD = Infinity;
      const dt = Math.abs(byFrame.get(frames[i])[0].t - last.t);
      const limit = (o.maxJump + o.maxJumpPerSec * dt) * last.w;
      for (const d of byFrame.get(frames[i])) {
        const dist = Math.hypot(d.x - last.x, d.y - last.y);
        const ratio = d.w / last.w;
        if (dist <= limit && ratio > 0.6 && ratio < 1.7 && dist < bestD) {
          best = d;
          bestD = dist;
        }
      }
      if (best) {
        pick[i] = best;
        last = best;
      }
    }
  };
  walk(seedI + 1, 1);
  walk(seedI - 1, -1);
  const out = [];
  pick.forEach((d) => {
    if (d) out.push({ f: d.f, t: d.t, cx: d.x, cy: d.y, w: d.w, h: d.h, conf: d.conf });
  });
  return out;
}

/**
 * 以籃框為錨點，把所有偵測換到「籃框不動」的座標。
 * @param {{f:number, t:number, cls:string, x:number, y:number, w:number, h:number, conf:number}[]} dets
 * @returns {{dets:object[], applied:boolean, reason?:string, spread:number, ref?:{cx,cy,w}, coverage:number, dropped:number,
 *            at:(t:number)=>({dx:number, dy:number, k:number}|null)}}
 *   dets：補償後的偵測（每個多了 ox、oy＝原本畫面上的座標）；applied=false 時就是原本的 dets
 *   at(t)：某個時間的補償量（畫面座標 = 參考點 + (補償後座標 − 參考點) ÷ k − (dx, dy)），報告疊圖要換回原本畫面時用
 */
export function stabilizeByRim(dets, opts = {}) {
  const o = { ...STABILIZE_DEFAULTS, ...opts };
  const none = (reason, extra = {}) => ({ dets, applied: false, reason, spread: 0, coverage: 0, dropped: 0, at: () => null, ...extra });
  const track = trackRim(dets, o);
  if (track.length < o.minFrames) return none('too_few_rims');
  const ref = { cx: median(track.map((p) => p.cx)), cy: median(track.map((p) => p.cy)), w: median(track.map((p) => p.w)) };
  const mad = (a, m) => median(a.map((x) => Math.abs(x - m)));
  const spread = (1.4826 * Math.max(mad(track.map((p) => p.cx), ref.cx), mad(track.map((p) => p.cy), ref.cy))) / ref.w;
  const range = Math.max(Math.max(...track.map((p) => p.cx)) - Math.min(...track.map((p) => p.cx)), Math.max(...track.map((p) => p.cy)) - Math.min(...track.map((p) => p.cy))) / ref.w;
  if (spread < o.minSpread && range < 6 * o.minSpread) return none('static', { spread, ref });

  // 平滑：每個觀測取前後 smooth 個的中位數
  const sm = track.map((p, i) => {
    const a = Math.max(0, i - o.smooth);
    const b = Math.min(track.length, i + o.smooth + 1);
    const win = track.slice(a, b).filter((q) => Math.abs(q.t - p.t) <= 0.25);
    return { t: p.t, cx: median(win.map((q) => q.cx)), cy: median(win.map((q) => q.cy)), w: median(win.map((q) => q.w)) };
  });
  const at = (t) => {
    // 二分找 t 前後的觀測
    let lo = 0;
    let hi = sm.length - 1;
    if (t <= sm[0].t) return sm[0].t - t <= o.maxGap / 2 ? shiftOf(sm[0]) : null;
    if (t >= sm[hi].t) return t - sm[hi].t <= o.maxGap / 2 ? shiftOf(sm[hi]) : null;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (sm[mid].t <= t) lo = mid;
      else hi = mid;
    }
    const a = sm[lo];
    const b = sm[hi];
    if (b.t - a.t > o.maxGap) return null;
    const u = b.t > a.t ? (t - a.t) / (b.t - a.t) : 0;
    return shiftOf({ cx: a.cx + (b.cx - a.cx) * u, cy: a.cy + (b.cy - a.cy) * u, w: a.w + (b.w - a.w) * u });
  };
  function shiftOf(p) {
    return { dx: ref.cx - p.cx, dy: ref.cy - p.cy, k: o.scale ? ref.w / p.w : 1 };
  }
  const out = [];
  let dropped = 0;
  const seen = new Set();
  const covered = new Set();
  for (const d of dets) {
    seen.add(d.f);
    const s = at(d.t);
    if (!s) {
      dropped++;
      continue;
    }
    covered.add(d.f);
    // 先平移讓籃框回到參考位置，再以參考位置為中心縮放
    const x = ref.cx + (d.x + s.dx - ref.cx) * s.k;
    const y = ref.cy + (d.y + s.dy - ref.cy) * s.k;
    out.push({ ...d, x, y, w: d.w * s.k, h: d.h * s.k, ox: d.x, oy: d.y });
  }
  return { dets: out, applied: true, spread, range, ref, coverage: seen.size ? covered.size / seen.size : 0, dropped, at };
}

/** 補償後的座標換回某個時間的原本畫面座標（報告把軌跡疊回畫面時用）。沒有補償量時回傳 null。 */
export function unstabilize(stab, t, x, y) {
  if (!stab || !stab.applied) return [x, y];
  const s = stab.at(t);
  if (!s) return null;
  return [stab.ref.cx + (x - stab.ref.cx) / s.k - s.dx, stab.ref.cy + (y - stab.ref.cy) / s.k - s.dy];
}
