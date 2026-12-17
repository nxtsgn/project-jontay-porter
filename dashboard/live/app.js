{
  window.jp = (function () {
    const tz = new Intl.DateTimeFormat('en-US', { timeZone: 'America/Phoenix', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    const parse = (s) => (s ? new Date(String(s).replace(/(\.\d+)?Z?$/, 'Z')) : null);
    const when = (s) => { const d = parse(s); return d && !isNaN(d) ? tz.format(d) : '—'; };
    const none = (v) => v === null || v === undefined || v === '' || !isFinite(+v);
    const money = (v) => { if (none(v)) return '—'; const n = +v, s = '$' + Math.abs(n).toFixed(2); return n < 0 ? '−' + s : s; };
    const signed = (v) => { if (none(v)) return '—'; const n = +v; return (n > 0 ? '+' : n < 0 ? '−' : '') + '$' + Math.abs(n).toFixed(2); };
    const count = (v) => (none(v) ? '—' : (+v).toLocaleString('en-US'));
    const cents = (v) => (none(v) ? '—' : (+(+v * 100).toFixed(1)) + '¢');
    const tone = (el, n) => { el.classList.toggle('good', n > 0); el.classList.toggle('badc', n < 0); };
    const rows = (id) => { const g = dash.data(id); return g.status === 'ok' ? g.data : null; };
    const cell = (tr, text, cls) => { const td = document.createElement('td'); td.textContent = text; if (cls) td.className = cls; tr.appendChild(td); return td; };
    const pill = (el, text, kind) => { el.textContent = ''; const s = document.createElement('span'); s.className = 'pill ' + (kind || ''); s.textContent = text; el.appendChild(s); };
    const table = (name, id, cols, empty, fill, max) => dash.draw(name, (tb) => {
      const g = dash.data(id);
      tb.replaceChildren();
      const say = (t) => { const tr = document.createElement('tr'); cell(tr, t, 'empty').colSpan = cols; tb.appendChild(tr); };
      if (g.status === 'error') return say('This table failed to load.');
      if (g.status !== 'ok') return;
      if (!g.data.length) return say(empty);
      g.data.slice(0, max || 1000).forEach((r) => { const tr = document.createElement('tr'); fill(tr, r); tb.appendChild(tr); });
    });
    return { when, parse, none, money, signed, count, cents, tone, rows, cell, pill, table };
  })();
}
{
  // single numbers: name, field, format, colour by sign
  const one = (id, pick) => (name, field, fmt, colour) => dash.draw(name, (el) => {
    const rs = jp.rows(id), r = rs && pick(rs);
    if (!r) { el.textContent = '—'; return; }
    el.textContent = fmt(r[field]);
    if (colour) jp.tone(el, +r[field]);
  });
  const L = one('live_summary', (rs) => rs[0]);
  L('went', 'went_live', jp.when); L('bot-at', 'bot_at', jp.when); L('tr-last', 'trader_last_run', jp.when);
  L('h-orders', 'orders_sent', jp.count); L('h-fills', 'fills', jp.count); L('h-result', 'result', jp.signed, true);
  L('result', 'result', jp.signed, true); L('locked', 'locked', jp.signed, true); L('risk', 'open_risk', jp.money);
  L('resting', 'resting', jp.count); L('speed', 'median_seconds_to_hedge', (v) => (jp.none(v) ? '—' : +v + ' s'));
  L('t-hedged', 'fills_hedged', jp.count); L('t-unh', 'unhedged_contracts', jp.count); L('t-rcost', 'resting_cost', jp.money);
  L('l-side', 'max_per_side', jp.money); L('l-scale', 'bet_scale', (v) => (+v).toFixed(1) + '×'); L('l-unh', 'max_unhedged', jp.money);
  const secs = (v) => (jp.none(v) ? '—' : +(+v).toFixed(2) + ' s');
  L('l-secs', 'max_unhedged_seconds', secs); L('t-slow', 'slowest_hedge', secs);
  L('l-today', 'today', jp.signed); L('l-below', 'below_high', jp.money);
  dash.draw('basis', () => {
    const rs = jp.rows('live_summary'), from = rs && rs[0] ? rs[0].limits_from : '';
    document.querySelectorAll('[data-basis]').forEach((e) => { e.hidden = e.dataset.basis !== from; });
  });
  L('l-day', 'daily_loss_stop', jp.money); L('l-dd', 'drawdown_kill', jp.money);
  L('tr-looked', 'trader_looked_at', jp.count); L('tr-runs', 'trader_runs', jp.count); L('tr-picked', 'trader_picked', jp.count);
  const P = one('paper_summary', (rs) => rs.find((r) => r.view === 'within_rules'));
  P('p-total', 'conservative_total', jp.signed); P('p-days', 'days', (v) => (+v).toFixed(0)); P('p-fills', 'fills', jp.count);
  P('p-plans', 'plans_checked', jp.count); P('p-locked', 'locked_30d', jp.signed); P('p-30', 'ret_30d', jp.signed);
  const M = one('postmortem', (rs) => rs[0]);
  M('pm-day', 'day', String); M('pm-lesson', 'lesson', (v) => v || '—');

  dash.draw('pill', (el) => {
    const rs = jp.rows('live_summary'), r = rs && rs[0];
    if (!r) { el.textContent = '—'; return; }
    const s = { live: ['Live, real money', 'ok'], stopped: ['Stopped', 'bad'] }[r.state] || ['Not sending real orders', 'warn'];
    jp.pill(el, s[0], s[1]);
  });
  dash.draw('killed', (el) => {
    const rs = jp.rows('live_summary'), r = rs && rs[0];
    el.textContent = r && r.killed_reason ? 'The bot stopped itself: ' + r.killed_reason : '';
  });
}
{
  const C = jp.cell;
  jp.table('orders', 'live_orders', 10, 'No orders sent yet.', (tr, r) => {
    tr.setAttribute('data-key', encodeURIComponent(r.order_id));
    C(tr, jp.when(r.sent_at)); C(tr, r.who); C(tr, r.market); C(tr, String(r.side).toUpperCase());
    C(tr, jp.cents(r.price), 'r'); C(tr, jp.count(r.contracts), 'r'); C(tr, jp.money(r.cost), 'r'); C(tr, jp.count(r.filled), 'r');
    const s = String(r.state);
    jp.pill(C(tr, ''), s, s === 'Refused' ? 'bad' : /illed/.test(s) ? 'ok' : s === 'Resting' ? 'warn' : '');
    C(tr, r.why || '', 'wrap');
  }, 60);
  jp.table('fills', 'live_fills', 12, 'No fills yet. Most resting orders never fill, so this can stay empty for days.', (tr, r) => {
    tr.setAttribute('data-key', encodeURIComponent(r.fill_id));
    C(tr, jp.when(r.fill_time)); C(tr, r.who); C(tr, r.market);
    jp.pill(C(tr, ''), r.status, r.status === 'Hedged' ? 'ok' : 'bad');
    C(tr, String(r.side).toUpperCase()); C(tr, jp.cents(r.fill_price), 'r'); C(tr, jp.count(r.filled), 'r'); C(tr, jp.cents(r.hedge_price), 'r');
    C(tr, jp.count(r.unhedged), 'r'); C(tr, jp.count(r.seconds_to_hedge), 'r'); C(tr, jp.money(r.fees), 'r');
    jp.tone(C(tr, jp.signed(r.counted_as), 'r'), +r.counted_as);
  });
  jp.table('accounts', 'accounts', 4, 'No snapshot saved.', (tr, r) => {
    C(tr, r.venue); C(tr, r.pocket); C(tr, jp.money(r.amount), 'r'); C(tr, r.note || '', 'wrap');
  });
  const c2 = (v) => ((+v > 0 ? '+' : +v < 0 ? '−' : '') + Math.abs(+v).toFixed(2) + '¢');
  jp.table('learning', 'learning', 7, 'Nothing learned yet.', (tr, r) => {
    tr.setAttribute('data-key', encodeURIComponent(r.group));
    const name = r.group.replace(/^maker/, 'Resting orders').replace(/^taker/, 'Instant hedges').split('|').join(' › ');
    C(tr, name).style.paddingLeft = (8 + 14 * +r.level) + 'px';
    C(tr, jp.count(r.n), 'r'); C(tr, (+r.hit_rate * 100).toFixed(2) + '%', 'r');
    jp.tone(C(tr, c2(r.learned_cents), 'r'), +r.learned_cents); C(tr, c2(r.low_cents), 'r'); C(tr, c2(r.high_cents), 'r');
    jp.pill(C(tr, ''), r.action === 'skip' ? 'Skipped' : 'Normal', r.action === 'skip' ? 'bad' : '');
  });
  jp.table('postmortem', 'postmortem', 6, 'The first post-mortem is written at 9:30 in the morning, Arizona time.', (tr, r) => {
    C(tr, r.day); jp.tone(C(tr, jp.signed(r.taken_usd), 'r'), +r.taken_usd); C(tr, jp.signed(r.skipped_usd), 'r'); C(tr, jp.signed(r.hindsight_usd), 'r');
    C(tr, jp.count(r.hedger_fills), 'r'); C(tr, jp.none(r.hedger_median_s) ? '—' : (+r.hedger_median_s).toFixed(0), 'r');
  }, 14);

  const bars = (id, empty) => dash.draw(id.replace('live_', ''), (el) => {
    const g = dash.data(id);
    el.replaceChildren();
    if (g.status !== 'ok') { el.textContent = g.status === 'error' ? 'Failed to load.' : '—'; return; }
    if (!g.data.length) { el.textContent = empty; return; }
    const max = d3.max(g.data, (r) => +r.count) || 1;
    g.data.forEach((r) => {
      const row = document.createElement('div'); row.className = 'barrow';
      const lab = document.createElement('span'); lab.textContent = r.reason;
      const tr = document.createElement('div'); tr.className = 'track';
      const f = document.createElement('div'); f.className = 'fill'; f.style.width = (+r.count / max * 100) + '%'; f.style.background = dash.colors[0];
      tr.appendChild(f);
      const n = document.createElement('span'); n.className = 'num'; n.textContent = jp.count(r.count);
      n.setAttribute('data-source', id); n.setAttribute('data-field', 'count'); n.setAttribute('data-where', 'reason=' + encodeURIComponent(r.reason));
      row.append(lab, tr, n); el.appendChild(row);
    });
  });
  bars('live_skips', 'None so far.');
  bars('live_rejections', 'None since going live.');
}
{
  dash.draw('curve', (el) => {
    const g = dash.data('live_equity');
    if (g.status !== 'ok') { el.textContent = g.status === 'error' ? 'Failed to load.' : '—'; return; }
    const rows = g.data.map((r) => ({ t: jp.parse(r.time), v: +r.result })).filter((r) => r.t && !isNaN(r.t));
    el.replaceChildren();
    if (rows.length < 3) { const p = document.createElement('p'); p.className = 'empty'; p.textContent = 'The line starts with the first fill.'; el.appendChild(p); return; }
    const W = el.clientWidth || 600, H = 220;
    const svg = d3.select(el).append('svg').attr('width', '100%').attr('viewBox', `0 0 ${W} ${H}`)
      .attr('role', 'img').attr('aria-label', 'Running real-money result since going live, now ' + jp.signed(rows[rows.length - 1].v));
    const y = d3.scaleLinear().domain([Math.min(-0.5, d3.min(rows, (r) => r.v)), Math.max(0.5, d3.max(rows, (r) => r.v))]).nice().range([H - 24, 8]);
    const ya = svg.append('g').call(d3.axisLeft(y).ticks(5).tickFormat((v) => jp.money(v)));
    let ml = 0; ya.selectAll('text').each(function () { ml = Math.max(ml, this.getComputedTextLength()); });
    ml += 14; ya.attr('transform', `translate(${ml},0)`);
    const x = d3.scaleTime().domain(d3.extent(rows, (r) => r.t)).range([ml + 4, W - 8]);
    svg.selectAll('.domain, .tick line').style('stroke', 'var(--cds-chart-axis)');
    svg.append('g').selectAll('line').data(y.ticks(5)).join('line').attr('x1', ml + 4).attr('x2', W - 8).attr('y1', (v) => y(v)).attr('y2', (v) => y(v))
      .style('stroke', (v) => (v === 0 ? 'var(--cds-chart-reference)' : 'var(--cds-chart-grid)'));
    svg.append('path').datum(rows).attr('fill', 'none').style('stroke', dash.colors[0]).attr('stroke-width', 2)
      .attr('d', d3.line().curve(d3.curveStepAfter).x((r) => x(r.t)).y((r) => y(r.v)));
    svg.append('text').attr('x', ml + 4).attr('y', H - 6).text(jp.when(rows[0].t.toISOString()));
    svg.append('text').attr('x', W - 4).attr('y', H - 6).attr('text-anchor', 'end').text(jp.when(rows[rows.length - 1].t.toISOString()));
    const tip = document.createElement('div'); tip.className = 'tip'; tip.hidden = true; el.appendChild(tip);
    svg.append('rect').attr('x', ml).attr('width', W - ml).attr('height', H - 24).style('fill', 'transparent')
      .on('pointermove', (ev) => {
        const r = rows[Math.max(0, d3.bisector((q) => q.t).right(rows, x.invert(d3.pointer(ev)[0])) - 1)];
        tip.hidden = false; tip.textContent = jp.when(r.t.toISOString()) + ' · ' + jp.signed(r.v);
        const w = el.clientWidth || W;
        tip.style.left = Math.min(Math.max(0, x(r.t) * w / W - tip.offsetWidth / 2), w - tip.offsetWidth) + 'px'; tip.style.top = '0px';
      }).on('pointerleave', () => { tip.hidden = true; });
  });
}
{
  (function () {
    const item = (parts) => {
      const e = document.createElement('span'); e.className = 'it';
      parts.forEach(([text, cls], i) => {
        if (i) { const d = document.createElement('span'); d.className = 'dot'; d.textContent = '·'; e.append(d); }
        const s = document.createElement(i ? 'span' : 'b'); s.textContent = text; if (cls) s.className = cls; e.append(s);
      });
      return e;
    };
    const seg = (name, items) => {
      const s = document.createElement('span'); s.className = 'seg';
      const t = document.createElement('span'); t.className = 'tag'; t.textContent = name; s.append(t, ...items); return s;
    };
    const tone = (n) => (n > 0 ? 'up' : n < 0 ? 'down' : '');
    dash.draw('ticker', (el) => {
      const sm = jp.rows('live_summary'), os = jp.rows('live_orders') || [], fs = jp.rows('live_fills') || [];
      el.replaceChildren();
      if (!sm || !sm[0]) { el.textContent = '—'; return; }
      const r = sm[0], rest = os.filter((o) => String(o.state).startsWith('Resting')).slice(0, 12);
      const segs = [
        seg('Real money', [item([['Result'], [jp.signed(r.result), tone(+r.result)]]), item([['Open risk'], [jp.money(r.open_risk), +r.open_risk > 0 ? 'down' : '']]),
          item([['Orders sent'], [jp.count(r.orders_sent)]]), item([['Fills'], [jp.count(r.fills)]])]),
        seg('Resting', rest.length ? rest.map((o) => item([[o.who], [o.market], [String(o.side).toUpperCase() + ' ' + jp.cents(o.price) + ' ×' + jp.count(o.contracts)]])) : [item([['No resting orders']])]),
        seg('Latest fills', fs.length ? fs.slice(0, 6).map((f) => item([[f.who], [f.status, f.status === 'Hedged' ? 'up' : 'down'], [jp.signed(f.counted_as), tone(+f.counted_as)]])) : [item([['No fills yet']])]),
        seg('Status', [item([[r.state === 'live' ? 'Live' : r.state === 'stopped' ? 'Stopped' : 'Not sending real orders', r.state === 'live' ? 'up' : 'down'], ['Reported ' + jp.when(r.bot_at)]])]),
      ];
      const track = document.createElement('div'); track.className = 'track';
      const a = document.createElement('span'); a.append(...segs);
      const b = a.cloneNode(true); b.setAttribute('aria-hidden', 'true');
      track.append(a, b); el.append(track);
      requestAnimationFrame(() => { const w = a.getBoundingClientRect().width; if (w > 0) { track.style.animationDuration = Math.max(20, w / 70) + 's'; track.classList.add('run'); } });
    });
  })();
}
{
  // full screen toggle: hides the claude.ai bar and the dashboard toolbar until Esc or the button
  (function () {
    const root = document.querySelector('.jp');
    const fsEl = () => document.fullscreenElement || document.webkitFullscreenElement;
    const sync = () => {
      const on = !!fsEl();
      document.querySelectorAll('.fs-on').forEach((e) => { e.hidden = on; });
      document.querySelectorAll('.fs-off').forEach((e) => { e.hidden = !on; });
    };
    const blocked = () => document.querySelectorAll('#fs-blocked').forEach((e) => { e.hidden = false; });
    document.querySelectorAll('#fullscreen').forEach((btn) => btn.addEventListener('click', () => {
      try {
        if (fsEl()) { (document.exitFullscreen || document.webkitExitFullscreen).call(document); return; }
        const req = root && (root.requestFullscreen || root.webkitRequestFullscreen);
        if (!req) return blocked();
        const p = req.call(root);
        if (p && p.catch) p.catch(blocked);
      } catch (e) { blocked(); }
    }));
    document.addEventListener('fullscreenchange', sync);
    document.addEventListener('webkitfullscreenchange', sync);
  })();
}
