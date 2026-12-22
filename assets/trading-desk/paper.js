(() => {
  const base = (document.querySelector('meta[name="desk-base"]')?.content || '').replace(/\/$/, '');
  const token = document.querySelector('meta[name="desk-token"]')?.content || '';
  const $ = id => document.getElementById(id);
  let quote = null;

  function newKey(prefix) {
    const id = (crypto.randomUUID ? crypto.randomUUID().replace(/-/g, '') : String(Math.random()).slice(2, 14)).slice(0, 12);
    return `ui-${prefix}-${Date.now()}-${id}`;
  }

  async function request(path, body) {
    const response = await fetch(base + path, {
      method: body ? 'POST' : 'GET',
      headers: body ? {'Content-Type': 'application/json', 'x-desk-token': token} : {},
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(180000),
    });
    let data = null;
    try { data = await response.json(); } catch (e) { data = {detail: 'Unexpected response'}; }
    if (!response.ok) {
      const detail = data && data.detail !== undefined ? data.detail : 'Request failed';
      throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
    }
    return data;
  }

  function levels() {
    if (!quote) return null;
    const side = $('paper-side').value;
    const stopPoints = Number($('paper-stop-points').value);
    const tpPoints = Number($('paper-tp-points').value);
    if (!(stopPoints > 0) || !(tpPoints > 0)) return null;
    const entry = side === 'long' ? quote.ask : quote.bid;
    const stop = side === 'long' ? entry - stopPoints * 0.00001 : entry + stopPoints * 0.00001;
    const take = side === 'long' ? entry + tpPoints * 0.00001 : entry - tpPoints * 0.00001;
    if (!(stop > 0) || !(take > 0)) return null;
    return {entry, stop: Number(stop.toFixed(5)), take: Number(take.toFixed(5))};
  }

  function renderLevels() {
    const l = levels();
    $('paper-levels').textContent = l
      ? `Indicative entry ${l.entry} · stop loss ${l.stop} · take profit ${l.take}`
      : 'Enter valid distances to preview stop loss and take profit.';
  }

  async function refreshQuote() {
    try {
      quote = await request('/api/paper/quote');
      $('paper-quote').textContent = `Live quote ${quote.symbol}: bid ${quote.bid} / ask ${quote.ask} · source ${quote.source} · age ${quote.age_seconds ?? '?'}s`;
      renderLevels();
    } catch (e) {
      quote = null;
      $('paper-quote').textContent = `Quote unavailable: ${e.message}`;
      $('paper-levels').textContent = 'Stop loss and take profit cannot be computed without a live quote.';
    }
  }

  function buildBody(action) {
    const l = levels();
    if (!l) throw new Error('Refresh a live quote first and check the distances.');
    const volume = Number($('paper-volume').value);
    if (!(volume > 0) || volume > 0.10) throw new Error('Volume must be between 0.01 and 0.10 lots.');
    return {
      symbol: 'EURUSDm', timeframe: '5m', side: $('paper-side').value, volume,
      stop_loss: l.stop, take_profit: l.take, idempotency_key: newKey(action),
    };
  }

  function show(action, payload) {
    const result = payload.result || {};
    const summary = {
      action, run_id: payload.run_id, status: payload.status,
      duplicate: payload.duplicate, ledger_seq: payload.ledger?.seq,
      permit_reasons: result.permit_reasons, position_id: result.position_id,
      fill_price: result.fill_price, exit_price: result.exit_price,
      last_mark: result.last_mark, unrealized_pnl: result.unrealized_pnl,
      realized_pnl: result.realized_pnl, close_reason: result.close_reason,
      error: payload.error,
    };
    $('paper-result').textContent = JSON.stringify(summary, null, 2);
    if (result.position_id) $('paper-position').value = result.position_id;
  }

  function fmtPrice(value) { return (value === null || value === undefined) ? '—' : Number(value).toFixed(5); }
  function fmtPnl(value) { return (value === null || value === undefined) ? '—' : Number(value).toFixed(2); }
  function cell(row, text) { const td = document.createElement('td'); td.textContent = text; row.appendChild(td); }

  function renderRuns(data) {
    const ledger = data.ledger || {};
    $('paper-ledger').textContent = `Ledger entries ${ledger.entries ?? '?'} · chain ${ledger.ok ? 'ok' : 'BROKEN'} · head ${ledger.head ? ledger.head.slice(0, 12) + '…' : '—'}`;
    const host = $('paper-runs');
    host.textContent = '';
    const table = document.createElement('table');
    const head = document.createElement('tr');
    for (const title of ['Seq', 'Time', 'Action', 'Status', 'Side', 'Volume', 'Position', 'Entry / Mark / Exit', 'PnL', 'Reasons', 'Run']) {
      const th = document.createElement('th');
      th.textContent = title;
      head.appendChild(th);
    }
    table.appendChild(head);
    for (const run of data.runs || []) {
      const row = document.createElement('tr');
      cell(row, String(run.seq ?? ''));
      cell(row, run.created_at ? new Date(run.created_at * 1000).toLocaleTimeString() : '—');
      cell(row, run.operation || 'run');
      cell(row, run.status || '—');
      cell(row, run.side || '—');
      cell(row, String(run.volume ?? '—'));
      cell(row, run.position_id || '—');
      const prices = [run.fill_price, run.last_mark, run.exit_price]
        .filter(v => v !== null && v !== undefined).map(fmtPrice).join(' → ');
      cell(row, prices || '—');
      cell(row, run.realized_pnl !== null && run.realized_pnl !== undefined ? fmtPnl(run.realized_pnl) : fmtPnl(run.unrealized_pnl));
      cell(row, Array.isArray(run.permit_reasons) && run.permit_reasons.length ? run.permit_reasons.join('; ') : (run.error?.code || '—'));
      cell(row, run.run_id || '—');
      table.appendChild(row);
    }
    host.appendChild(table);
  }

  function renderDemo(data) {
    const ledger = data.ledger || {};
    $('paper-demo-ledger').textContent = `Demo ledger entries ${ledger.entries ?? '?'} · chain ${ledger.ok ? 'ok' : 'BROKEN'} · head ${ledger.head ? ledger.head.slice(0, 12) + '…' : '—'}`;
    const host = $('paper-demo-executions');
    host.textContent = '';
    const table = document.createElement('table');
    const head = document.createElement('tr');
    for (const title of ['Seq', 'Time', 'Paper position', 'Status', 'Side', 'Volume', 'Ticket', 'Fill', 'Position ticket', 'Readback', 'Execution', 'Close']) {
      const th = document.createElement('th');
      th.textContent = title;
      head.appendChild(th);
    }
    table.appendChild(head);
    for (const row of data.executions || []) {
      const tr = document.createElement('tr');
      cell(tr, String(row.seq ?? ''));
      cell(tr, row.created_at ? new Date(row.created_at * 1000).toLocaleTimeString() : '—');
      cell(tr, row.paper_position_id || '—');
      cell(tr, row.status || '—');
      cell(tr, row.side || '—');
      cell(tr, String(row.volume ?? '—'));
      cell(tr, row.ticket_id || '—');
      cell(tr, row.fill?.price !== undefined ? String(row.fill.price) : '—');
      cell(tr, row.position?.ticket !== undefined ? String(row.position.ticket) : '—');
      cell(tr, row.readback_verified ? `ok (${row.readback_matched_count ?? '?'})` : (row.error?.code || 'not verified'));
      cell(tr, row.execution_id || '—');
      const actionCell = document.createElement('td');
      if (row.status === 'dispatched') {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = 'Close on demo';
        button.addEventListener('click', () => { void closeDemo(row.execution_id); });
        actionCell.appendChild(button);
      }
      tr.appendChild(actionCell);
      table.appendChild(tr);
    }
    host.appendChild(table);
  }

  function renderCloses(data) {
    const ledger = data.ledger || {};
    $('paper-close-ledger').textContent = `Demo close ledger entries ${ledger.entries ?? '?'} · chain ${ledger.ok ? 'ok' : 'BROKEN'} · head ${ledger.head ? ledger.head.slice(0, 12) + '…' : '—'}`;
    const host = $('paper-demo-closes');
    host.textContent = '';
    const table = document.createElement('table');
    const head = document.createElement('tr');
    for (const title of ['Seq', 'Time', 'Position ticket', 'Execution', 'Status', 'Side', 'Volume', 'Price', 'Trace', 'Readback', 'Close']) {
      const th = document.createElement('th');
      th.textContent = title;
      head.appendChild(th);
    }
    table.appendChild(head);
    for (const row of data.closes || []) {
      const tr = document.createElement('tr');
      cell(tr, String(row.seq ?? ''));
      cell(tr, row.created_at ? new Date(row.created_at * 1000).toLocaleTimeString() : '—');
      cell(tr, String(row.position_ticket ?? '—'));
      cell(tr, row.execution_id || '—');
      cell(tr, row.status || '—');
      cell(tr, row.side || '—');
      cell(tr, String(row.volume ?? '—'));
      cell(tr, row.price !== null && row.price !== undefined ? String(row.price) : '—');
      cell(tr, row.trace_id || '—');
      cell(tr, row.readback_verified ? `flat (${row.readback_matched_count ?? '?'})` : (row.error?.code || 'not verified'));
      cell(tr, row.close_id || '—');
      table.appendChild(tr);
    }
    host.appendChild(table);
  }

  async function refreshCloses() {
    try {
      renderCloses(await request('/api/paper/demo-closes?limit=10'));
    } catch (e) {
      $('paper-close-ledger').textContent = `Demo closes unavailable: ${e.message}`;
    }
  }

  async function closeDemo(executionId) {
    $('paper-close-result').textContent = 'Working: demo close…';
    try {
      const data = await request('/api/paper/demo-close', {
        execution_id: executionId, idempotency_key: newKey('democlose'),
      });
      $('paper-close-result').textContent = JSON.stringify({
        action: 'demo-close', status: data.status, duplicate: data.duplicate,
        close_id: data.close_id, position_ticket: data.position_ticket,
        trace_id: data.trace_id, core_approval: data.core_approval,
        fill: data.fill, position_state: data.position_state,
        readback_verified: data.readback_verified, readback: data.readback,
        error: data.error,
      }, null, 2);
    } catch (e) {
      $('paper-close-result').textContent = JSON.stringify({action: 'demo-close', error: e.message}, null, 2);
    }
    await refreshDemo();
    await refreshCloses();
  }


  async function refreshDemo() {
    try {
      renderDemo(await request('/api/paper/demo-executions?limit=10'));
    } catch (e) {
      $('paper-demo-ledger').textContent = `Demo executions unavailable: ${e.message}`;
    }
  }

  async function refreshRuns() {
    try {
      renderRuns(await request('/api/paper/runs?limit=20'));
    } catch (e) {
      $('paper-ledger').textContent = `Paper runs unavailable: ${e.message}`;
    }
  }

  async function act(action, path, payload) {
    $('paper-result').textContent = `Working: ${action}…`;
    try {
      show(action, await request(path, payload));
    } catch (e) {
      $('paper-result').textContent = JSON.stringify({action, error: e.message}, null, 2);
    }
    await refreshRuns();
  }

  function reportFailure(action, e) {
    $('paper-result').textContent = JSON.stringify({action, error: e.message}, null, 2);
  }

  $('paper-side').addEventListener('change', renderLevels);
  $('paper-stop-points').addEventListener('input', renderLevels);
  $('paper-tp-points').addEventListener('input', renderLevels);
  $('paper-refresh').addEventListener('click', () => { void refreshQuote(); void refreshRuns(); });

  $('paper-run').addEventListener('click', async () => {
    try {
      await refreshQuote();
      await act('run', '/api/paper/run', buildBody('run'));
    } catch (e) { reportFailure('run', e); }
  });

  $('paper-open').addEventListener('click', async () => {
    try {
      await refreshQuote();
      await act('open', '/api/paper/open', buildBody('open'));
    } catch (e) { reportFailure('open', e); }
  });

  $('paper-mark').addEventListener('click', async () => {
    const id = $('paper-position').value.trim();
    if (!id) { reportFailure('mark', new Error('Enter a paper position ID first.')); return; }
    await act('mark', `/api/paper/positions/${encodeURIComponent(id)}/mark`, {idempotency_key: newKey('mark')});
  });

  $('paper-close').addEventListener('click', async () => {
    const id = $('paper-position').value.trim();
    if (!id) { reportFailure('close', new Error('Enter a paper position ID first.')); return; }
    await act('close', `/api/paper/positions/${encodeURIComponent(id)}/close`, {idempotency_key: newKey('close')});
  });

  $('paper-demo-execute').addEventListener('click', async () => {
    const id = $('paper-position').value.trim();
    if (!id) {
      $('paper-demo-result').textContent = JSON.stringify({action: 'demo-execute', error: 'Open a paper position first.'}, null, 2);
      return;
    }
    $('paper-demo-result').textContent = 'Working: demo execute…';
    try {
      const data = await request('/api/paper/demo-execute', {
        position_id: id, idempotency_key: newKey('demo'),
      });
      $('paper-demo-result').textContent = JSON.stringify({
        action: 'demo-execute', status: data.status, duplicate: data.duplicate,
        execution_id: data.execution_id, ticket_id: data.ticket_id,
        trace_id: data.trace_id, core_approval: data.core_approval,
        fill: data.fill, position: data.position, protection: data.protection,
        readback_verified: data.readback_verified, readback: data.readback,
        error: data.error,
      }, null, 2);
    } catch (e) {
      $('paper-demo-result').textContent = JSON.stringify({action: 'demo-execute', error: e.message}, null, 2);
    }
    await refreshDemo();
  });

  void refreshQuote();
  void refreshRuns();
  void refreshDemo();
  void refreshCloses();
})();
