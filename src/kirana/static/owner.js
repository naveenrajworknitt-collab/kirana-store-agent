const loginSection = document.getElementById('owner-login-section');
const dashSection = document.getElementById('owner-dashboard-section');
const loginForm = document.getElementById('login-form');
const emailInput = document.getElementById('owner-email-input');
const passwordInput = document.getElementById('owner-password-input');
const passwordLabel = document.getElementById('owner-password-label');
const loginSubmit = document.getElementById('login-submit-btn');
const loginError = document.getElementById('login-error');
const refreshBtn = document.getElementById('refresh-btn');
const demoBtn = document.getElementById('demo-history-btn');
const logoutBtn = document.getElementById('logout-btn');
const banner = document.getElementById('status-banner');
const demoBanner = document.getElementById('demo-label-banner');
const tabs = [...dashSection.querySelectorAll('[role="tab"]')];
const photoProductSelect = document.getElementById('photo-product-sku');
const priceProductSelect = document.getElementById('price-product-sku');
const salesStatus = document.getElementById('sales-status');
const salesOrders = document.getElementById('sales-orders');
const salesInvoice = document.getElementById('sales-invoice');
const moreSales = document.getElementById('sales-more');
let legacyDemo = false;
let salesView = 0;
const ownerSessionChannel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('kirana-owner-session') : null;

ownerSessionChannel?.addEventListener('message', () => {
  setAuthenticatedUI(false);
  window.location.reload();
});

function selectOwnerTab(selected) {
  for (const tab of tabs) {
    const active = tab === selected;
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    document.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
  }
  if (selected.id === 'sales-tab') loadSales();
}

tabs.forEach((tab, index) => {
  tab.addEventListener('click', () => selectOwnerTab(tab));
  tab.addEventListener('keydown', (event) => {
    const indices = { ArrowLeft: (index + tabs.length - 1) % tabs.length,
      ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1 };
    if (!Object.hasOwn(indices, event.key)) return;
    event.preventDefault();
    const selected = tabs[indices[event.key]];
    selectOwnerTab(selected);
    selected.focus();
  });
});

function esc(str) {
  return String(str ?? '').replace(/[&<>"']/g, s => ({
    '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
  }[s]));
}

function showBanner(msg, kind = 'info') {
  banner.textContent = msg;
  banner.className = 'banner ' + (kind === 'error' ? 'banner-error' : 'banner-info');
  banner.classList.remove('hidden');
}

function setAuthenticatedUI(isAuthed) {
  loginSection.classList.toggle('hidden', isAuthed);
  dashSection.classList.toggle('hidden', !isAuthed);
  refreshBtn.classList.toggle('hidden', !isAuthed);
  demoBtn.classList.toggle('hidden', !isAuthed || !legacyDemo);
  logoutBtn.classList.toggle('hidden', !isAuthed);
  if (!isAuthed) {
    salesView += 1;
    salesOrders.replaceChildren();
    moreSales.hidden = true;
    salesInvoice.replaceChildren();
    salesInvoice.hidden = true;
    for (const id of ['kpi-grid', 'sku-metrics-body', 'slow-moving-list', 'drafts-body', 'movements-body', 'trace-pre']) {
      document.getElementById(id).replaceChildren();
    }
    photoProductSelect.replaceChildren();
    priceProductSelect.replaceChildren();
  }
}

async function apiJson(url, options = {}) {
  const headers = { 'Content-Type': 'application/json', 'X-Kirana-Request': '1', ...options.headers };
  const res = await fetch(url, { ...options, headers });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && url !== '/api/owner/login') setAuthenticatedUI(false);
  return { ok: res.ok, status: res.status, data };
}

async function loadOwnerPortal() {
  const result = await apiJson('/api/owner/session');
  if (!result.ok) throw new Error('Cannot verify owner session.');
  legacyDemo = result.data.legacy_demo === true;
  emailInput.required = !legacyDemo;
  emailInput.disabled = legacyDemo;
  emailInput.hidden = legacyDemo;
  document.getElementById('owner-email-label').hidden = legacyDemo;
  passwordLabel.textContent = legacyDemo ? 'Demo owner token' : 'Password';
  passwordInput.autocomplete = legacyDemo ? 'off' : 'current-password';
  await loadDashboard();
}

function currency(value) {
  return `₹${Number(value).toFixed(2)}`;
}

async function loadSales(offset = 0) {
  const view = offset ? salesView : ++salesView;
  salesStatus.textContent = 'Loading store sales…';
  moreSales.disabled = true;
  if (!offset) {
    salesOrders.replaceChildren();
    moreSales.hidden = true;
    salesInvoice.hidden = true;
    salesInvoice.replaceChildren();
  }
  try {
    const result = await apiJson(`/api/owner/sales?offset=${encodeURIComponent(offset)}`);
    if (view !== salesView) return;
    if (!result.ok) throw new Error(result.data.error || 'Unable to load store sales.');
    const { orders, next_offset: nextOffset } = result.data;
    salesStatus.textContent = orders.length || offset ? '' : 'No sales yet.';
    salesOrders.insertAdjacentHTML('beforeend', orders.map(order => `
      <tr>
        <td>${esc(order.order_id)}</td><td>${esc(order.created_at)}</td>
        <td>${esc(order.status)}</td><td>${currency(order.total_amount)}</td>
        <td><button class="btn" type="button" data-sale="${esc(order.order_id)}"
          aria-label="View invoice for order ${esc(order.order_id)}">View invoice</button></td>
      </tr>`).join(''));
    moreSales.hidden = nextOffset == null;
    moreSales.dataset.offset = nextOffset ?? '';
  } catch (error) {
    if (view === salesView) salesStatus.textContent = error.message || 'Unable to load store sales.';
  } finally {
    if (view === salesView) moreSales.disabled = false;
  }
}
moreSales.addEventListener('click', () => loadSales(Number(moreSales.dataset.offset)));

salesOrders.addEventListener('click', async event => {
  const button = event.target.closest('button[data-sale]');
  if (!button || button.disabled) return;
  const view = salesView;
  button.disabled = true;
  try {
    const result = await apiJson(`/api/owner/sales/${encodeURIComponent(button.dataset.sale)}`);
    if (view !== salesView) return;
    if (!result.ok) throw new Error(result.data.error || 'Unable to open invoice.');
    const { order } = result.data;
    const rows = order.items.map(item => `
      <tr><td>${esc(item.product_name)}</td><td>${esc(item.quantity)}</td>
        <td>${currency(item.unit_price)}</td><td>${currency(item.line_total)}</td></tr>`).join('');
    salesInvoice.innerHTML = `
      <h2>Invoice for order #${esc(order.order_id)}</h2>
      <div class="table-wrap"><table>
        <thead><tr><th>Product</th><th>Quantity</th><th>Rate</th><th>Amount</th></tr></thead>
        <tbody>${rows}</tbody><tfoot><tr><th colspan="3">Total</th><td>${currency(order.total_amount)}</td></tr></tfoot>
      </table></div>`;
    salesInvoice.hidden = false;
  } catch (error) {
    salesStatus.textContent = error.message || 'Unable to open invoice.';
  } finally {
    button.disabled = false;
  }
});

function renderDashboard(d) {
  setAuthenticatedUI(true);
  demoBanner.classList.toggle('hidden', !d.demo_history_active);

  const analytics = d.analytics || { items: [], candidates: [], slow_moving_items: [] };
  const items = analytics.items || [];
  for (const select of [photoProductSelect, priceProductSelect]) {
    const selectedSku = select.value;
    select.replaceChildren(new Option('Choose a product', ''),
      ...items.map(item => new Option(`${item.name} (${item.sku})`, item.sku)));
    if (items.some(item => item.sku === selectedSku)) select.value = selectedSku;
  }
  const incomingTotal = items.reduce((acc, x) => acc + (x.confirmed_incoming || 0), 0);
  const stockoutCount = items.filter(x => x.stockout_warning).length;

  document.getElementById('kpi-grid').innerHTML = `
    <div class="kpi"><div class="kpi-label">Tracked SKUs</div><div class="kpi-value">${items.length}</div></div>
    <div class="kpi"><div class="kpi-label">Reorder Candidates</div><div class="kpi-value">${esc(analytics.candidate_count || 0)}</div></div>
    <div class="kpi"><div class="kpi-label">Confirmed Incoming</div><div class="kpi-value">${incomingTotal}</div></div>
    <div class="kpi"><div class="kpi-label">Stockout Warnings</div><div class="kpi-value">${stockoutCount}</div></div>
    <div class="kpi"><div class="kpi-label">Slow-Moving SKUs</div><div class="kpi-value">${esc(analytics.slow_moving_count || 0)}</div></div>
  `;

  document.getElementById('sku-metrics-body').innerHTML = items.map(item => {
    const rateText = item.daily_sales_rate === null ? '—' : `${esc(item.daily_sales_rate)}/day`;
    const demandBadge = item.demand_source === 'configured_fallback'
      ? '<span class="badge badge-warn">Configured fallback (sparse)</span>'
      : item.demand_source === 'observed_zero_sales'
      ? '<span class="badge">Zero sales tracked</span>'
      : '<span class="badge badge-ok">28d observed demand</span>';
    const stockoutBadge = item.stockout_warning
      ? `<span class="badge badge-danger">Stockout ${esc(item.stockout_days)}d</span>`
      : '';
    const ltBadge = item.lead_time_source === 'observed'
      ? `<span class="badge badge-info">Observed (${esc(item.lead_time_samples)} rcpts)</span>`
      : '<span class="badge">Configured default</span>';

    const reorderBtn = item.recommended_reorder_qty > 0
      ? `<button class="btn btn-primary" type="button" data-draft-sku="${esc(item.sku)}" data-target="${esc(item.target_stock)}" data-quantity="${esc(item.recommended_reorder_qty)}">${item.active_draft ? 'Reuse Draft' : 'Create Draft'} (${esc(item.recommended_reorder_qty)})</button>`
      : (item.confirmed_incoming > 0
        ? `<span class="badge badge-info">Incoming ${esc(item.confirmed_incoming)} covers ROP</span>`
        : '<span class="badge badge-ok">Healthy</span>');

    return `
      <tr>
        <td><strong>${esc(item.name)}</strong><br><span class="muted">${esc(item.sku)} · Pack ${esc(item.pack_size_qty)}</span></td>
        <td><strong>${rateText}</strong><br>${demandBadge} ${stockoutBadge}</td>
        <td><strong>${esc(item.effective_lead_time_days)}d</strong> (+${esc(item.safety_buffer_days)}d buf / ${esc(item.review_interval_days)}d rev)<br>${ltBadge}</td>
        <td>On hand: <strong>${esc(item.on_hand)}</strong><br>Incoming: <strong>${esc(item.confirmed_incoming)}</strong><br><span class="muted">Position: ${esc(item.inventory_position)}</span></td>
        <td>ROP: <strong>${esc(item.reorder_point)}</strong><br>Target: <strong>${esc(item.target_stock)}</strong></td>
        <td>${item.days_of_stock_left === null ? '—' : esc(item.days_of_stock_left) + 'd'}</td>
        <td>${reorderBtn}</td>
        <td>
          <form class="inline-form" data-adjust-sku="${esc(item.sku)}">
            <input type="number" name="delta" value="1" step="1" aria-label="Stock delta for ${esc(item.sku)}" />
            <button type="submit" class="btn">Adjust</button>
          </form>
        </td>
      </tr>
    `;
  }).join('');

  const slowList = analytics.slow_moving_items || [];
  document.getElementById('slow-moving-list').innerHTML = slowList.length
    ? slowList.map(s => `<span class="badge badge-warn" style="margin-right:6px;">${esc(s.name)} (On hand: ${esc(s.on_hand)}, Available: ${esc(s.available_days)}d, Rate: ${esc(s.daily_sales_rate)}/day)</span>`).join('')
    : '<span class="muted">No slow-moving items in the current 28-day window.</span>';

  const drafts = d.supplier_drafts || [];
  document.getElementById('drafts-body').innerHTML = drafts.length ? drafts.map(dr => {
    const badgeClass = dr.status === 'received' ? 'badge-ok'
      : dr.status === 'ordered' ? 'badge-info' : 'badge-warn';
    let actionHtml = '<span class="muted">Completed</span>';
    if (dr.status === 'draft' || dr.status === 'draft_pending_approval') {
      actionHtml = `
        <form class="inline-form" data-order-draft="${esc(dr.draft_id)}">
          <input type="number" min="1" name="qty" value="${esc(dr.suggested_qty)}" />
          <button type="submit" class="btn btn-primary">Mark Ordered</button>
        </form>
        ${dr.inventree_line_id ? '' : `<button type="button" class="btn" data-inventree-draft="${esc(dr.draft_id)}">${dr.inventree_reference ? 'Retry InvenTree Export' : 'Export to InvenTree'}</button>`}`;
    } else if (dr.status === 'ordered') {
      actionHtml = `
        <form class="inline-form" data-receive-draft="${esc(dr.draft_id)}">
          <input type="number" min="1" name="qty" value="${esc(dr.ordered_qty)}" />
          <button type="submit" class="btn btn-primary">Receive Stock</button>
        </form>`;
    }
    const exportDetails = dr.inventree_reference
      ? `<br><span class="muted">InvenTree ${esc(dr.inventree_reference)}${dr.inventree_order_id ? ` · PO #${esc(dr.inventree_order_id)}` : ''}
         · ${dr.inventree_line_id ? `Qty ${esc(dr.inventree_quantity)}` : 'Export incomplete'}</span>`
      : '';
    return `
      <tr>
        <td><strong>${esc(dr.draft_id)}</strong><br><span class="muted">${esc(dr.created_at)}</span></td>
        <td>${esc(dr.product_name)}<br><span class="muted">${esc(dr.sku)}</span></td>
        <td>Sug: ${esc(dr.suggested_qty)} / Ord: ${esc(dr.ordered_qty)} / Rec: ${esc(dr.received_qty)}</td>
        <td><span class="badge ${badgeClass}">${dr.status === 'draft_pending_approval' || dr.status === 'draft' ? 'Draft' : esc(dr.status)}</span>${exportDetails}</td>
        <td><span class="muted">${esc((dr.message || '').slice(0, 110))}</span></td>
        <td>${actionHtml}</td>
      </tr>
    `;
  }).join('') : '<tr><td colspan="6" class="muted">No supplier drafts or orders yet.</td></tr>';

  const movs = d.stock_movements || [];
  document.getElementById('movements-body').innerHTML = movs.length ? movs.map(m => `
    <tr>
      <td><span class="badge">${esc(m.movement_type)}</span></td>
      <td>${esc(m.product_name)} <span class="muted">(${esc(m.sku)})</span></td>
      <td><strong>${esc(m.qty_delta > 0 ? '+' + m.qty_delta : m.qty_delta)}</strong></td>
      <td>${esc(m.stock_before)} → <strong>${esc(m.stock_after)}</strong></td>
      <td>${esc(m.source_ref)} <span class="muted">${esc(m.notes)}</span></td>
      <td class="muted">${esc(m.created_at)}</td>
    </tr>
  `).join('') : '<tr><td colspan="6" class="muted">No recorded stock movements yet.</td></tr>';

  document.getElementById('trace-pre').textContent = JSON.stringify(d.mcp_trace || [], null, 2);
}

async function loadDashboard() {
  const res = await apiJson('/api/owner/dashboard');
  if (res.status === 401) {
    setAuthenticatedUI(false);
    return;
  }
  if (!res.ok) {
    showBanner(res.data.error || 'Failed to load owner dashboard.', 'error');
    return;
  }
  renderDashboard(res.data);
}

async function saveProduct(event, errorId, replacingPhoto = false) {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector('[type="submit"]');
  const error = document.getElementById(errorId);
  const invalid = form.querySelector('[aria-invalid="true"]');
  invalid?.removeAttribute('aria-invalid');
  invalid?.removeAttribute('aria-errormessage');
  error.hidden = true;

  function showError(message, fieldName) {
    const field = fieldName && form.elements.namedItem(fieldName);
    error.textContent = message;
    error.hidden = false;
    if (field instanceof HTMLElement) {
      const details = field.closest('details');
      if (details) details.open = true;
      field.setAttribute('aria-invalid', 'true');
      field.setAttribute('aria-errormessage', errorId);
      field.focus();
    }
  }

  const data = new FormData(form);
  if (data.get('photo')?.size > 5 * 1024 * 1024) {
    showError('Upload a photo up to 5 MB.', 'photo');
    return;
  }
  const url = replacingPhoto
    ? `/api/owner/products/${encodeURIComponent(data.get('sku'))}/photo`
    : '/api/owner/products';
  if (replacingPhoto) data.delete('sku');
  button.disabled = true;
  try {
    const response = await fetch(url, { method: 'POST', headers: { 'X-Kirana-Request': '1' }, body: data });
    const result = await response.json();
    if (!response.ok) {
      if (response.status === 401) setAuthenticatedUI(false);
      else showError(result.message || 'Could not save the product.', result.field);
      return;
    }
    form.reset();
    renderDashboard(result.dashboard);
    if (replacingPhoto) photoProductSelect.value = result.product.sku;
    showBanner(replacingPhoto ? 'Product photo saved.' : 'Product added to the shop.');
  } catch {
    showError('Could not confirm the save. Refresh the dashboard to check.');
  } finally {
    button.disabled = false;
  }
}

document.getElementById('add-product-form').addEventListener('submit',
  event => saveProduct(event, 'add-product-error'));
document.getElementById('product-photo-form').addEventListener('submit',
  event => saveProduct(event, 'product-photo-error', true));

document.getElementById('drafts-body').addEventListener('click', async (event) => {
  const button = event.target.closest('button[data-inventree-draft]');
  if (!button || button.disabled) return;
  button.disabled = true;
  try {
    const draftId = encodeURIComponent(button.dataset.inventreeDraft);
    const res = await apiJson(`/api/owner/orders/${draftId}/export`, { method: 'POST' });
    if (!res.ok) {
      await loadDashboard();
      if (res.status !== 401) showBanner(res.data.message || 'InvenTree export failed. Try again.', 'error');
      return;
    }
    renderDashboard(res.data.dashboard);
    showBanner(`Exported pending InvenTree PO #${res.data.export.inventree_order_id} (${res.data.export.inventree_reference}).`);
  } catch {
    showBanner('Could not confirm the InvenTree export. Retry to check its status.', 'error');
  } finally {
    button.disabled = false;
  }
});

loginForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  if (loginSubmit.disabled) return;
  loginSubmit.disabled = true;
  loginError.textContent = '';
  try {
    const credentials = legacyDemo ? { token: passwordInput.value.trim() }
      : { email: emailInput.value, password: passwordInput.value };
    const res = await apiJson('/api/owner/login', { method: 'POST', body: JSON.stringify(credentials) });
    if (!res.ok) {
      loginError.textContent = res.data.error || 'Unable to sign in as owner.';
      return;
    }
    ownerSessionChannel?.postMessage('changed');
    await loadDashboard();
  } catch {
    loginError.textContent = 'Could not reach the owner console. Please try again.';
  } finally {
    passwordInput.value = '';
    loginSubmit.disabled = false;
  }
});

logoutBtn.addEventListener('click', async () => {
  try {
    const result = await apiJson('/api/owner/logout', { method: 'POST', body: '{}' });
    if (!result.ok && result.status !== 401) throw new Error();
    setAuthenticatedUI(false);
    ownerSessionChannel?.postMessage('changed');
    window.location.reload();
  } catch {
    showBanner('Could not confirm sign out. Please try again.', 'error');
  }
});

refreshBtn.addEventListener('click', async () => {
  await loadDashboard();
  if (!document.getElementById('sales-panel').hidden && !dashSection.classList.contains('hidden')) await loadSales();
});

document.getElementById('product-price-form').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector('[type=submit]');
  submit.disabled = true;
  try {
    const sku = priceProductSelect.value;
    const result = await apiJson(`/api/owner/products/${encodeURIComponent(sku)}/price`, {
      method: 'POST', body: JSON.stringify({ unit_price: Number(form.elements.unit_price.value) }),
    });
    if (!result.ok) throw new Error(result.data.error || result.data.message || 'Could not update price.');
    form.elements.unit_price.value = '';
    showBanner(`Updated selling price for ${sku}.`);
  } catch (error) {
    showBanner(error.message || 'Could not update price.', 'error');
  } finally {
    submit.disabled = false;
  }
});

demoBtn.addEventListener('click', async () => {
  const res = await apiJson('/api/owner/demo-history', { method: 'POST', body: '{}' });
  if (!res.ok) {
    showBanner(res.data.error || 'Failed to load demo history.', 'error');
    return;
  }
  renderDashboard(res.data.dashboard);
  showBanner('Loaded synthetic 28-day demo history.', 'info');
});

async function createDraft(sku, targetStock, suggestedQty) {
  const res = await apiJson('/api/owner/drafts', {
    method: 'POST',
    body: JSON.stringify({ sku, target_stock: targetStock, suggested_qty: suggestedQty }),
  });
  if (!res.ok) {
    showBanner(res.data.error || 'Could not create draft.', 'error');
    return;
  }
  renderDashboard(res.data.dashboard);
  const reused = res.data.draft.reused_existing ? 'Reused pending draft' : 'Created draft';
  showBanner(`${reused} ${res.data.draft.draft_id} for ${sku}.`, 'info');
}

async function markOrdered(e, draftId) {
  e.preventDefault();
  const qty = Number(e.target.qty.value);
  const res = await apiJson(`/api/owner/orders/${encodeURIComponent(draftId)}/order`, {
    method: 'POST',
    body: JSON.stringify({ ordered_qty: qty }),
  });
  if (!res.ok) {
    showBanner(res.data.error || 'Could not mark order placed.', 'error');
    return false;
  }
  renderDashboard(res.data.dashboard);
  showBanner(`Marked ${draftId} ordered (${qty} units incoming).`, 'info');
  return false;
}

async function receiveOrder(e, draftId) {
  e.preventDefault();
  const qty = Number(e.target.qty.value);
  const res = await apiJson(`/api/owner/orders/${encodeURIComponent(draftId)}/receive`, {
    method: 'POST',
    body: JSON.stringify({ received_qty: qty, idempotency_key: `ui-rcpt-${draftId}` }),
  });
  if (!res.ok) {
    showBanner(res.data.error || 'Could not receive order.', 'error');
    return false;
  }
  renderDashboard(res.data.dashboard);
  showBanner(`Received delivery for ${draftId}. On-hand updated cleanly.`, 'info');
  return false;
}

async function adjustStock(e, sku) {
  e.preventDefault();
  const delta = Number(e.target.delta.value);
  const res = await apiJson('/api/owner/adjust', {
    method: 'POST',
    body: JSON.stringify({ sku, qty_delta: delta, reason: 'Owner dashboard adjustment' }),
  });
  if (!res.ok) {
    showBanner(res.data.error || 'Adjustment failed.', 'error');
    return false;
  }
  renderDashboard(res.data.dashboard);
  showBanner(`Adjusted ${sku} stock by ${delta > 0 ? '+' + delta : delta}.`, 'info');
  return false;
}

document.getElementById('sku-metrics-body').addEventListener('click', event => {
  const button = event.target.closest('button[data-draft-sku]');
  if (!button) return;
  createDraft(button.dataset.draftSku, Number(button.dataset.target), Number(button.dataset.quantity))
    .catch(() => showBanner('Could not create draft. Please try again.', 'error'));
});
document.getElementById('sku-metrics-body').addEventListener('submit', event => {
  if (!event.target.dataset.adjustSku) return;
  adjustStock(event, event.target.dataset.adjustSku)
    .catch(() => showBanner('Adjustment failed. Please try again.', 'error'));
});
document.getElementById('drafts-body').addEventListener('submit', event => {
  const { orderDraft, receiveDraft } = event.target.dataset;
  const action = orderDraft ? markOrdered(event, orderDraft) : receiveDraft ? receiveOrder(event, receiveDraft) : null;
  action?.catch(() => showBanner('Could not update supplier order. Please try again.', 'error'));
});
window.addEventListener('pageshow', event => {
  if (event.persisted) window.location.reload();
});

loadOwnerPortal().catch(error => { loginError.textContent = error.message; });
