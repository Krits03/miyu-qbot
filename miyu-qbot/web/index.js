// QQ official bot QR authorization UI for the Miyu web interface.
// Shows a sidebar card (and a home hint while unbound) that starts the QR bind
// flow through the extension's `pair.*` methods and displays the QR code.

const POLL_MS = 1500;
const ACCOUNT_MS = 2000;

export function apply(ctx) {
  const text = (key, vars) => {
    let value = ctx.text(key);
    if (typeof value !== 'string') value = key;
    if (vars) {
      for (const name of Object.keys(vars)) {
        value = value.split(`{${name}}`).join(String(vars[name]));
      }
    }
    return value;
  };

  const call = (method, params) =>
    ctx.core.request('package.call', { package: ctx.id, method, params: params || {} });

  const isProgramDown = (err) => {
    if (!err) return false;
    const reason = (err.data && err.data.reason) || '';
    return reason === 'program_not_running' || /program_not_running/.test(String(err.message || ''));
  };

  const errorText = (err) => {
    if (!err) return '';
    if (typeof err === 'string') return err;
    const data = err.data || {};
    return err.message || data.message || data.reason || data.code || String(err);
  };

  const state = {
    account: null,
    accountError: '',
    info: null,
    phase: 'idle', // idle | starting | waiting | expired | expired_final | completed | cancelled | timeout | error
    error: '',
    programDown: false,
    copied: false,
  };

  const views = new Set();
  let busy = false;
  let pollTimer = 0;
  let accountTimer = 0;
  let resetTimer = 0;

  const redraw = () => {
    for (const draw of views) {
      try {
        draw();
      } catch (err) {
        console.error('miyu-qbot web:', err);
      }
    }
  };

  // ---------------------------------------------------------------- state

  const applyInfo = (info) => {
    state.info = info || null;
    if (info && info.account) state.account = info.account;
    const phaseName = (info && info.state) || 'idle';
    const active = !!(info && info.active);
    if (phaseName === 'waiting' || phaseName === 'starting') {
      state.phase = info && info.qr_svg ? 'waiting' : 'starting';
    } else if (phaseName === 'completed') {
      state.phase = 'completed';
    } else if (phaseName === 'expired') {
      state.phase = active ? 'expired' : 'expired_final';
    } else if (phaseName === 'timeout') {
      state.phase = 'timeout';
    } else if (phaseName === 'error') {
      state.phase = 'error';
      state.error = (info && info.message) || '';
    } else if (phaseName === 'cancelled') {
      state.phase = 'cancelled';
    } else {
      state.phase = 'idle';
    }
  };

  const shouldPoll = () => {
    if (!state.info || !state.info.active) return false;
    return state.phase === 'starting' || state.phase === 'waiting' || state.phase === 'expired';
  };

  const stopPoll = () => {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = 0;
    }
  };

  const ensurePoll = () => {
    if (pollTimer || !shouldPoll()) return;
    pollTimer = setInterval(pollOnce, POLL_MS);
  };

  const stopAccountWatch = () => {
    if (accountTimer) {
      clearTimeout(accountTimer);
      accountTimer = 0;
    }
  };

  const stopReset = () => {
    if (resetTimer) {
      clearTimeout(resetTimer);
      resetTimer = 0;
    }
  };

  // ---------------------------------------------------------------- calls

  const refreshAccount = async () => {
    try {
      state.account = await call('account.status');
      state.accountError = '';
      state.programDown = false;
    } catch (err) {
      if (isProgramDown(err)) state.programDown = true;
      if (!state.account) state.accountError = errorText(err);
    }
    redraw();
    return state.account;
  };

  const watchAccount = (tries) => {
    stopAccountWatch();
    const tick = async (left) => {
      const account = await refreshAccount();
      if (left <= 0 || (account && account.connected)) return;
      accountTimer = setTimeout(() => tick(left - 1), ACCOUNT_MS);
    };
    accountTimer = setTimeout(() => tick(tries), ACCOUNT_MS);
  };

  const finishCompleted = async (info) => {
    stopPoll();
    if (info && info.account) state.account = info.account;
    await refreshAccount();
    watchAccount(8);
    stopReset();
    resetTimer = setTimeout(() => {
      if (state.phase === 'completed') {
        state.phase = 'idle';
        redraw();
      }
    }, 4000);
  };

  const pollOnce = async () => {
    if (!shouldPoll()) {
      stopPoll();
      return;
    }
    try {
      const info = await call('pair.status');
      state.programDown = false;
      applyInfo(info);
      if (state.phase === 'completed') {
        await finishCompleted(info);
      } else if (!shouldPoll()) {
        stopPoll();
      }
    } catch (err) {
      stopPoll();
      state.error = errorText(err);
      if (isProgramDown(err)) state.programDown = true;
      state.phase = 'error';
    }
    redraw();
  };

  const startPair = async () => {
    if (busy) return;
    busy = true;
    stopPoll();
    stopReset();
    state.phase = 'starting';
    state.error = '';
    state.copied = false;
    redraw();
    try {
      const info = await call('pair.start');
      state.programDown = false;
      applyInfo(info);
      if (state.phase === 'completed') {
        await finishCompleted(info);
      } else if (shouldPoll()) {
        ensurePoll();
      }
    } catch (err) {
      if (isProgramDown(err)) state.programDown = true;
      state.phase = 'error';
      state.error = errorText(err);
    } finally {
      busy = false;
    }
    redraw();
  };

  const cancelPair = async () => {
    if (busy) return;
    busy = true;
    stopPoll();
    try {
      const info = await call('pair.cancel');
      applyInfo(info);
      stopPoll();
    } catch (err) {
      if (isProgramDown(err)) state.programDown = true;
      state.phase = 'error';
      state.error = errorText(err);
    } finally {
      busy = false;
    }
    redraw();
  };

  const copyUrl = async () => {
    const url = state.info && state.info.url;
    if (!url) return;
    if (!ctx.host || !ctx.host.clipboard) return;
    try {
      await ctx.host.clipboard.write(url);
    } catch (err) {
      return;
    }
    state.copied = true;
    redraw();
    setTimeout(() => {
      state.copied = false;
      redraw();
    }, 1600);
  };

  const init = async () => {
    await refreshAccount();
    try {
      const info = await call('pair.status');
      state.programDown = false;
      if (info && info.state === 'completed') {
        // A stale completed session from an earlier pairing: just show the account.
        state.info = null;
        state.phase = 'idle';
        await refreshAccount();
      } else {
        applyInfo(info);
        if (shouldPoll()) ensurePoll();
      }
    } catch (err) {
      if (isProgramDown(err)) state.programDown = true;
      if (!state.account) state.accountError = errorText(err);
    }
    redraw();
  };

  // ---------------------------------------------------------------- DOM

  const h = (tag, className, value) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined && value !== null) node.textContent = value;
    return node;
  };

  const btn = (label, kind, handler, disabled) => {
    const node = h('button', 'qbot-btn' + (kind ? ' ' + kind : ''), label);
    node.type = 'button';
    node.disabled = !!disabled;
    node.addEventListener('click', handler);
    return node;
  };

  const pairingNodes = () => {
    const nodes = [];
    const info = state.info || {};
    if (state.phase === 'waiting' && info.qr_svg) {
      const wrap = h('div', 'qbot-qr-wrap');
      const img = document.createElement('img');
      img.className = 'qbot-qr';
      img.alt = text('card.title');
      img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(info.qr_svg);
      wrap.appendChild(img);
      nodes.push(wrap);
    }
    nodes.push(h('div', 'qbot-text', text('card.hint')));
    if (info.url) {
      const row = h('div', 'qbot-url');
      const code = h('code', null, info.url);
      code.title = info.url;
      row.appendChild(code);
      row.appendChild(btn(state.copied ? text('action.copied') : text('action.copy'), null, copyUrl));
      nodes.push(row);
    }
    const statusKey = state.phase === 'starting' ? 'card.starting'
      : state.phase === 'expired' ? 'card.expired'
        : 'card.waiting';
    const tone = state.phase === 'expired' ? 'qbot-text qbot-warn' : 'qbot-text';
    nodes.push(h('div', tone, text(statusKey)));
    const actions = h('div', 'qbot-actions');
    actions.appendChild(btn(text('action.cancel'), null, cancelPair, busy));
    nodes.push(actions);
    return nodes;
  };

  const accountNodes = () => {
    const nodes = [];
    const account = state.account;
    if (!account) return nodes;
    const pairs = h('div', 'qbot-pairs');
    const add = (label, value, cls) => {
      pairs.appendChild(h('div', 'qbot-pair-label', label));
      pairs.appendChild(h('div', 'qbot-pair-value' + (cls ? ' ' + cls : ''), value));
    };
    if (account.app_id) add(text('card.app_id'), account.app_id, 'qbot-mono');
    add(text('card.source'), text('card.sources.' + (account.source || 'none')));
    add(text('card.transport'), account.transport || '-');
    pairs.appendChild(h('div', 'qbot-pair-label', text('card.status')));
    pairs.appendChild(h('div', 'qbot-pair-value ' + (account.connected ? 'qbot-ok' : 'qbot-warn'),
      text(account.connected ? 'card.connected' : 'card.disconnected')));
    nodes.push(pairs);
    return nodes;
  };

  const signature = () => JSON.stringify({
    phase: state.phase,
    url: state.info && state.info.url,
    qr: !!(state.info && state.info.qr_svg),
    account: state.account,
    accountError: state.accountError,
    error: state.error,
    programDown: state.programDown,
    copied: state.copied,
  });

  const drawCard = (box) => {
    const sig = signature();
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    const nodes = [];
    if (state.programDown) {
      nodes.push(h('div', 'qbot-text qbot-error', text('card.not_running')));
      box.replaceChildren(...nodes);
      return;
    }
    const account = state.account;
    const paired = !!(account && account.configured);
    const pairing = state.phase === 'starting' || state.phase === 'waiting' || state.phase === 'expired';

    if (pairing) {
      nodes.push(...pairingNodes());
    } else if (state.phase === 'completed') {
      nodes.push(h('div', 'qbot-text qbot-ok', text('card.completed')));
      nodes.push(...accountNodes());
    } else {
      if (!paired) nodes.push(h('div', 'qbot-text', text('card.unbound')));
      if (state.phase === 'error') {
        nodes.push(h('div', 'qbot-text qbot-error', text('card.error', { message: state.error || '' })));
      }
      if (state.phase === 'timeout') nodes.push(h('div', 'qbot-text qbot-warn', text('card.timeout')));
      if (state.phase === 'expired_final') nodes.push(h('div', 'qbot-text qbot-warn', text('card.expired_final')));
      if (state.phase === 'cancelled') nodes.push(h('div', 'qbot-text qbot-muted', text('card.cancelled')));
      if (paired) {
        nodes.push(h('div', 'qbot-title', text('card.bound')));
        nodes.push(...accountNodes());
      } else if (state.accountError) {
        nodes.push(h('div', 'qbot-text qbot-error', state.accountError));
      }
      const actions = h('div', 'qbot-actions');
      actions.appendChild(btn(text(paired ? 'action.repair' : 'action.pair'), 'qbot-primary', startPair, busy));
      if (paired) actions.appendChild(btn(text('action.refresh'), null, () => refreshAccount()));
      nodes.push(actions);
    }
    box.replaceChildren(...nodes);
  };

  const drawHome = (box) => {
    const sig = signature();
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    const account = state.account;
    const paired = !!(account && account.configured);
    if (paired || state.programDown) {
      box.style.display = 'none';
      return;
    }
    box.style.display = '';
    const nodes = [];
    const pairing = state.phase === 'starting' || state.phase === 'waiting' || state.phase === 'expired';
    if (pairing) {
      nodes.push(h('div', 'qbot-title', text('card.title')));
      nodes.push(...pairingNodes());
      box.replaceChildren(...nodes);
      return;
    }
    nodes.push(h('div', 'qbot-title', text('home.title')));
    nodes.push(h('div', 'qbot-text', text('home.desc')));
    if (state.phase === 'error') {
      nodes.push(h('div', 'qbot-text qbot-error', text('card.error', { message: state.error || '' })));
    }
    if (state.phase === 'timeout') nodes.push(h('div', 'qbot-text qbot-warn', text('card.timeout')));
    if (state.phase === 'expired_final') nodes.push(h('div', 'qbot-text qbot-warn', text('card.expired_final')));
    if (state.phase === 'cancelled') nodes.push(h('div', 'qbot-text qbot-muted', text('card.cancelled')));
    const actions = h('div', 'qbot-actions');
    actions.appendChild(btn(text('home.button'), 'qbot-primary', startPair, busy));
    nodes.push(actions);
    box.replaceChildren(...nodes);
  };

  // ---------------------------------------------------------------- mounts

  ctx.slots.mount('side.cards', {
    id: `${ctx.id}/pair`,
    order: 80,
    name: text('card.title'),
    icon: 'qr-code',
    render(card) {
      card.title(text('card.title'));
      card.icon('qr-code');
      card.fold();
      const box = h('div', 'qbot-card');
      card.body(box);
      card.show(true);
      const draw = () => {
        drawCard(box);
        card.size(box.querySelector('.qbot-qr') ? 12 : 7);
      };
      views.add(draw);
      draw();
      return () => {
        views.delete(draw);
      };
    },
  });

  ctx.slots.mount('stage.home', {
    id: `${ctx.id}/pair-home`,
    order: 120,
    render() {
      const box = h('div', 'qbot-home');
      const draw = () => drawHome(box);
      views.add(draw);
      draw();
      return box;
    },
  });

  ctx.slots.mount('sidebar.more', {
    id: `${ctx.id}/pair-menu`,
    label: text('menu.pair'),
    icon: 'qr-code',
    run: () => {
      startPair();
    },
  });

  ctx.effect(() => () => {
    stopPoll();
    stopAccountWatch();
    stopReset();
    views.clear();
  });

  init();
}
