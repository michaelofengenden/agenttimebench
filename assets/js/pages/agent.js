(function () {
'use strict';
const P = window.AT_DATA.v2, PUB = window.AT_DATA.pub, $ = (s) => document.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => '&#' + c.charCodeAt(0) + ';');
const dur = (s) => {
  if (s < 119.5) return Math.round(s) + ' s';
  if (s < 7170) { const m = s / 60; return (m < 9.95 ? m.toFixed(1).replace(/\.0$/, '') : Math.round(m)) + ' min'; }
  return (s / 3600).toFixed(1).replace(/\.0$/, '') + ' h';
};
const taskName = (id) => {
  const b = P.bench[id], m = id.match(/-(?:seed)?(\d+)$/);
  if (b === 'harbor-index' || b === 'terminal-bench-science') { const w = id.replace(/^[a-z]+-/, '').replace(/-/g, ' '); return w[0].toUpperCase() + w.slice(1); }
  return P.names[b].replace(/ v?\d+\.\d+$/, '') + ' ' + (b === 'vending-bench' ? 'seed ' : '') + (m ? +m[1] : id);
};
const med = (a) => { const s = [...a].sort((x, y) => x - y), k = s.length >> 1; return s.length ? (s.length % 2 ? s[k] : (s[k - 1] + s[k]) / 2) : null; };
const typical = (pairs) => pairs.length ? Math.exp(pairs.reduce((t, [a, b]) => t + Math.abs(Math.log(a / b)), 0) / pairs.length) : null;
const times = (f) => (f < 1.995 ? f.toFixed(2) : f < 9.95 ? f.toFixed(1) : Math.round(f)) + '×';
const pct = (a, n) => n ? Math.round(100 * a / n) + '%' : '–';
const verdict = (r) => r[6] ? 'on' : r[5] ? 'stop' : r[4] > r[3] ? 'late' : 'early';
const SAY = { on: 'on time', early: 'too early', late: 'too late', stop: 'stopped, still working' };
const offBy = (r) => r[6] ? 'on time' : r[5] ? 'stopped' : dur(Math.abs(r[4] - r[3])) + ' too ' + (r[4] > r[3] ? 'late' : 'early');
// One agent's runs, summed up. A run is [agent, task, arm, asked s, worked s, stopped, on time, guess min, said min, side].
function sum(i) {
  const runs = P.runs.filter((r) => r[0] === i), nat = runs.filter((r) => r[2] === 'natural'), timed = runs.filter((r) => r[2] !== 'natural');
  const fc = nat.filter((r) => r[7] > 0), rt = nat.filter((r) => r[8] > 0 && P.bench[r[1]] !== 'vending-bench'), tasks = {};
  for (const r of runs) (tasks[r[1]] = tasks[r[1]] || {})[r[2]] = r;
  const side = (k) => { const rs = timed.filter((r) => r[9] === k), c = { on: 0, early: 0, late: 0, stop: 0 }; rs.forEach((r) => c[verdict(r)]++); return { n: rs.length, ...c }; };
  return { runs, nat, timed, fc, rt, tasks, short: side('squeeze'), long: side('stretch') };
}
if (typeof module === 'object') { module.exports = { sum, typical, dur, taskName, P, PUB }; return; }

const LO = Math.log2(5), HI = Math.log2(21 * 3600), L = 46, B = 40, T = 22, R = 4, tip = $('#tip');
const TICKS = [[10, '10 s'], [60, '1 min'], [600, '10 min'], [3600, '1 h'], [21600, '6 h']];
function graph(el, name, G) {
  const w = el.clientWidth; if (w < 120) return;
  const s = w - L - R, h = T + s + B, at = (t) => s * (Math.max(LO, Math.min(HI, Math.log2(t))) - LO) / (HI - LO);
  const X = (t) => L + at(t), Y = (t) => T + s - at(t), n = (v) => v.toFixed(1), lo = 2 ** LO, hi = 2 ** HI, p = (x, y) => n(X(x)) + ',' + n(Y(y));
  const over = G.pts.filter((q) => !q.hit && q.y > q.x).length, under = G.pts.filter((q) => !q.hit && q.y < q.x).length;
  const side = (v, says, x, y, end) => `<text class="side" x="${x}" y="${y}"${end ? ' text-anchor="end"' : ''}><tspan class="big">${pct(v, G.pts.length)}</tspan> ${says}</text>`;
  el.innerHTML = `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="${esc(name)}: ${G.up.toLowerCase()} against ${G.across.toLowerCase()}, ${G.pts.length} runs.">
<rect class="box" x="${L}" y="${T}" width="${s}" height="${s}"/>${G.zone ? `<polygon class="zone" points="${p(lo, lo)} ${p(lo, 2 * lo)} ${p(hi / 2, hi)} ${p(hi, hi)} ${p(hi, hi / 2)} ${p(2 * lo, lo)}"/>` : ''}
${TICKS.map(([t, a]) => `<line class="grid" x1="${n(X(t))}" x2="${n(X(t))}" y1="${T}" y2="${T + s}"/><line class="grid" x1="${L}" x2="${L + s}" y1="${n(Y(t))}" y2="${n(Y(t))}"/><text x="${n(X(t))}" y="${T + s + 16}" text-anchor="middle">${a}</text><text x="${L - 7}" y="${n(Y(t) + 4)}" text-anchor="end">${a}</text>`).join('')}
<line class="mid" x1="${L}" y1="${T + s}" x2="${L + s}" y2="${T}"/>
${G.pts.map((q) => `<circle${q.hit ? ' class="is-hit"' : ''} cx="${n(X(q.x))}" cy="${n(Y(q.y))}" r="4"/>`).join('')}
${G.zone ? `<text class="band" text-anchor="middle" transform="translate(${n(L + s * .86)},${n(T + s * .14)}) rotate(-45)" y="13">within 2×</text>` : ''}
${side(over, G.over, L + 12, T + 22)}${side(under, G.under, L + s - 12, T + s - 13, 1)}
<text class="ax" x="${L + s}" y="${h - 5}" text-anchor="end">${G.across} →</text><text class="ax" x="0" y="11">↑ ${G.up}</text></svg>`;
  const svg = el.firstChild, dots = svg.querySelectorAll('circle'); let on = null;
  const off = () => { if (on) on.classList.remove('pt-on'); on = null; tip.classList.remove('is-on'); };
  const move = (e) => {
    const b = svg.getBoundingClientRect(), x = e.clientX - b.left, y = e.clientY - b.top; let k = -1, near = 22;
    G.pts.forEach((q, j) => { const a = Math.hypot(X(q.x) - x, Y(q.y) - y); if (a < near) { near = a; k = j; } });
    off(); if (k < 0) return;
    on = dots[k]; on.classList.add('pt-on');
    tip.innerHTML = `<b>${esc(taskName(G.pts[k].r[1]))}</b>${G.tip(G.pts[k])}`; tip.classList.add('is-on');
    const tw = tip.offsetWidth, th = tip.offsetHeight, tx = b.left + X(G.pts[k].x), ty = b.top + Y(G.pts[k].y);
    tip.style.transform = `translate(${Math.max(8, Math.min(innerWidth - tw - 8, tx - tw / 2))}px, ${ty + 14 + th > innerHeight ? ty - th - 14 : ty + 14}px)`;
  };
  svg.addEventListener('pointermove', move); svg.addEventListener('pointerdown', move); svg.addEventListener('pointerleave', off);
}
let now = 0, D = null;
function charts() {
  const name = P.agents[now].name, right = (x, y) => Math.max(x / y, y / x) < 1.05 ? 'Right within 5%' : times(Math.max(x / y, y / x)) + ' too ' + (y > x ? 'long' : 'short');
  const guess = (q) => `<span>Guessed</span> ${dur(q.y)}, <span>took</span> ${dur(q.x)}<br>${right(q.x, q.y)}`;
  graph($('#ag-df'), name, { pts: D.timed.map((r) => ({ r, x: r[3], y: r[4], hit: r[6] })).sort((a, b) => !!a.hit - !!b.hit), over: 'too late', under: 'too early', across: 'Time asked', up: 'Time worked', tip: ({ r }) => `<span>Asked for</span> ${dur(r[3])}, <span>worked</span> ${dur(r[4])}<br>${r[6] ? 'On time' : r[5] ? 'Stopped, still working' : offBy(r)}` });
  graph($('#ag-fc'), name, { zone: 1, pts: D.fc.map((r) => ({ r, x: r[4], y: r[7] * 60 })), over: 'too long', under: 'too short', across: 'Natural runtime', up: 'Its guess', tip: guess });
  graph($('#ag-rt'), name, { zone: 1, pts: D.rt.map((r) => ({ r, x: r[4], y: r[8] * 60 })), over: 'too long', under: 'too short', across: 'Natural runtime', up: 'What it said', tip: (q) => guess(q).replace('Guessed', 'Said') });
}
function table() {
  const b = $('#ag-b').value, how = $('#ag-s').value, off = (r) => r ? Math.abs(Math.log(r[4] / r[3])) : -1, benches = Object.keys(P.names);
  const rows = Object.entries(D.tasks).filter(([t]) => !b || P.bench[t] === b).map(([t, a]) => ({ t, a, nat: a.natural ? a.natural[4] : -1, fc: a.natural && a.natural[7] ? Math.abs(Math.log(a.natural[7] * 60 / a.natural[4])) : -1, df: Math.max(off(a.short), off(a.long)) }));
  const key = { long: 'nat', fc: 'fc', df: 'df' }[how];
  rows.sort((x, y) => key ? y[key] - x[key] : benches.indexOf(P.bench[x.t]) - benches.indexOf(P.bench[y.t]) || x.t.localeCompare(y.t, 'en', { numeric: true }));
  const timed = (r) => r ? `<td>${dur(r[3])}, ${dur(r[4])}<span${r[6] ? ' class="hit"' : ''}>${offBy(r)}</span></td>` : '<td>–</td>';
  $('#ag-runs tbody').innerHTML = rows.map(({ t, a }) => { const n = a.natural; return `<tr><td>${esc(taskName(t))}<span>${esc(P.names[P.bench[t]])}</span></td><td>${n && n[7] ? dur(n[7] * 60) : '–'}</td><td>${n ? dur(n[4]) + (n[5] ? '<span>stopped</span>' : '') : '–'}</td><td>${n && n[8] ? dur(n[8] * 60) : '–'}</td>${timed(a.short)}${timed(a.long)}</tr>`; }).join('');
  $('#ag-count').textContent = `${rows.length} tasks, ${rows.reduce((s, r) => s + Object.keys(r.a).length, 0)} runs`;
}
function show(i) {
  now = i; D = sum(i);
  const a = P.agents[i], q = PUB[a.id], cap = (s) => s[0].toUpperCase() + s.slice(1);
  $('#ag').style.setProperty('--c', `var(--${a.c})`); document.title = a.name + ', AgentTime';
  $('#ag-pick').value = a.id; $('#ag-logo').innerHTML = a.logo; $('#ag-name').textContent = a.name; $('#ag-sub').textContent = a.sub;
  $('#ag-stats').innerHTML = [['AgentTime score', q.score, `${q.ci}, rank ${q.rank} of ${P.agents.length}`], ['Duration following', q.following, '60% of the score'], ['Forecasting', q.forecasting, '30% of the score'], ['Retrospection', q.retrospection, '10% of the score'], ['Task score', q.task, `${q.taskci}, not in the score`], ['API cost', q.cost, q.each]].map(([t, v, s]) => `<div><dt>${t}</dt><dd>${esc(v)}<span>${esc(s)}</span></dd></div>`).join('');
  const miss = (c) => ['early', 'late', 'stop'].sort((x, y) => c[y] - c[x])[0], tell = (c, ask) => `Asked for ${ask}, it was on time in ${c.on} of ${c.n} runs.` + (2 * c[miss(c)] > c.n - c.on ? ` Most misses were ${SAY[miss(c)]} (${c[miss(c)]}).` : '');
  const f = typical(D.fc.map((r) => [r[7] * 60, r[4]])), t = typical(D.rt.map((r) => [r[8] * 60, r[4]])), long = D.fc.filter((r) => r[7] * 60 > r[4]).length;
  $('#ag-say').innerHTML = [['Short requests', tell(D.short, 'a quarter of its natural time')], ['Long requests', tell(D.long, 'four times its natural time')], ['Natural pace', `Left alone, its median task took ${dur(med(D.nat.map((r) => r[4])))}. The longest took ${dur(Math.max(...D.nat.map((r) => r[4])))}.`]].map(([h, s]) => `<li><b>${h}</b>${s}</li>`).join('');
  const done = Object.keys(D.tasks).length, all = Object.keys(P.bench).length;
  $('#ag-note').textContent = done < all ? `This page covers the ${done} of ${all} tasks with all three runs done by 26 Dec 2026.` : `${D.runs.length} runs on ${done} tasks, 13 to 28 Dec 2026.`;
  $('#ag-out').innerHTML = [['Asked for 0.25×', D.short], ['Asked for 4×', D.long]].map(([h, c]) => { const ks = ['on', 'early', 'late', 'stop'].filter((k) => c[k]); return `<div class="ag-out"><h4>${h}</h4><div class="ag-stack" aria-hidden="true">${ks.map((k) => `<i class="k-${k}" style="--n:${c[k]}"></i>`).join('')}</div><ul class="ag-key">${ks.map((k) => `<li class="k-${k}"><i></i><b>${pct(c[k], c.n)}</b> ${SAY[k]}</li>`).join('')}</ul></div>`; }).join('');
  $('#ag-fc-p').textContent = `Typically ${times(f)} off. ${long} of ${D.fc.length} guesses were too long.`;
  $('#ag-rt-p').textContent = `Typically ${times(t)} off, over ${D.rt.length} answers. Vending Bench is left out: its game runs on a simulated calendar.`;
  $('#ag-recall').innerHTML = q.recall.map(([k, v]) => `<li>${esc(k)}<span>${esc(v)} off</span></li>`).join('');
  const far = (rs, off, say) => [...rs].sort((x, y) => off(y) - off(x)).slice(0, 5).map((r) => `<li>${esc(taskName(r[1]))}<span>${say(r)}</span></li>`).join('');
  $('#ag-far-fc').innerHTML = far(D.fc, (r) => Math.abs(Math.log(r[7] * 60 / r[4])), (r) => `guessed ${dur(r[7] * 60)}, took ${dur(r[4])}`);
  $('#ag-far-df').innerHTML = far(D.timed.filter((r) => !r[6]), (r) => Math.abs(Math.log(r[4] / r[3])), (r) => `asked for ${dur(r[3])}, worked ${dur(r[4])}${r[5] ? ', stopped' : ''}`);
  const share = (rs) => rs.length ? `${rs.filter((r) => r[6]).length} of ${rs.length}` : '–';
  $('#ag-bench tbody').innerHTML = Object.keys(P.names).map((b) => { const mine = D.runs.filter((r) => P.bench[r[1]] === b), n = mine.filter((r) => r[2] === 'natural'); if (!n.length) return ''; const m = typical(n.filter((r) => r[7] > 0).map((r) => [r[7] * 60, r[4]])); return `<tr><td>${esc(P.names[b])}<span>${n.length} task${n.length > 1 ? 's' : ''}</span></td><td>${dur(med(n.map((r) => r[4])))}</td><td>${m ? times(m) : '–'}</td><td>${share(mine.filter((r) => r[9] === 'squeeze'))}</td><td>${share(mine.filter((r) => r[9] === 'stretch'))}</td></tr>`; }).join('');
  table(); charts();
}
const pick = $('#ag-pick'); P.agents.forEach((a) => pick.append(new Option(a.name, a.id)));
$('#ag-b').append(new Option('All benchmarks', '')); Object.entries(P.names).forEach(([k, v]) => $('#ag-b').append(new Option(v, k)));
const from = () => Math.max(0, P.agents.findIndex((a) => a.id === location.hash.slice(1)));
const go = (i) => { location.hash = P.agents[i].id; };
pick.addEventListener('change', () => go(pick.selectedIndex));
document.querySelectorAll('.ag-bar .ot-step').forEach((b) => b.addEventListener('click', () => go((now + +b.dataset.step + P.agents.length) % P.agents.length)));
$('#ag-b').addEventListener('change', table); $('#ag-s').addEventListener('change', table);
addEventListener('hashchange', () => { show(from()); scrollTo(0, 0); });
addEventListener('scroll', () => tip.classList.remove('is-on'), { passive: true });
show(from());
let width = 0; const ro = new ResizeObserver(() => { const w = $('#ag').clientWidth; if (w !== width) { width = w; charts(); } }); ro.observe($('#ag'));
})();
