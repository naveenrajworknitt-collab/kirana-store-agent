const FALLBACK_SVG = `
  <div class="media-fallback" aria-hidden="true">
    <svg width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6">
      <path d="M6 2L3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z" />
      <line x1="3" y1="6" x2="21" y2="6" />
      <path d="M16 10a4 4 0 0 1-8 0" />
    </svg>
    <span>Fresh Grocery</span>
  </div>`;

function emptyState(catalog = [], categories = []) {
  return {
    catalog,
    categories,
    bag: { items: [], item_count: 0, total_amount: 0 },
    assistant: { messages: [], status: 'ready', clarification: null, substitute: null },
    order_confirmation: null,
  };
}

let appState = emptyState();
let activeCategory = 'all';
let searchQuery = '';
let isAssistantBusy = false;
let isBagBusy = false;
let lastFocusedBeforeModal = null;
let lastBagTrigger = null;
let checkoutKey = null;
try { checkoutKey = sessionStorage.getItem('kirana-checkout-key'); } catch {}
let legacyDemo = false;
let customer = null;
let registering = false;
let returnToOrders = false;
let accountGeneration = 0;
let orderView = 0;

const element = id => document.getElementById(id);
const accountButton = element('customerAccountBtn');
const authDialog = element('customerAuthDialog');
const accountDialog = element('customerAccountDialog');
const authForm = element('customerAuthForm');
const authAlert = element('customerAuthAlert');
const ordersStatus = element('customerOrdersStatus');
const ordersList = element('customerOrdersList');
const moreOrders = element('customerOrdersMore');
const jsonHeaders = { 'Content-Type': 'application/json', 'X-Kirana-Request': '1' };
const customerSessionChannel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('kirana-customer-session') : null;

customerSessionChannel?.addEventListener('message', () => {
  clearCustomer();
  window.location.reload();
});

function setAuthMode(next) {
  registering = next;
  element('customerAuthTitle').textContent = next ? 'Create an account' : 'Sign in to Apna Kirana';
  element('customerAuthSubmit').textContent = next ? 'Create account' : 'Sign in';
  element('customerAuthToggle').textContent = next ? 'Already have an account? Sign in' : 'Create an account';
  authForm.elements.password.autocomplete = next ? 'new-password' : 'current-password';
  if (next) authForm.elements.password.minLength = 12;
  else authForm.elements.password.removeAttribute('minlength');
  authAlert.hidden = true;
}

function showSignIn(message = '') {
  if (!authDialog.open) {
    setAuthMode(false);
    authDialog.showModal();
  }
  authAlert.textContent = message;
  authAlert.hidden = !message;
}

function canShop() {
  if (customer || legacyDemo) return true;
  showSignIn();
  return false;
}

function clearCustomer() {
  accountGeneration += 1;
  orderView += 1;
  customer = null;
  returnToOrders = false;
  accountButton.textContent = 'Sign in';
  accountDialog.close();
  if (!element('receiptBackdrop').hidden) closeReceiptModal();
  if (!element('assistantBackdrop').hidden) closeAssistant();
  if (!element('bagBackdrop').hidden) closeBag();
  ordersList.replaceChildren();
  moreOrders.hidden = true;
  element('customerAccountEmail').textContent = '';
  element('receiptOrderMeta').textContent = '';
  element('receiptModalBody').replaceChildren();
  element('chatInput').value = '';
  showBagAlert('');
  forgetCheckoutKey();
  applyState(emptyState(appState.catalog, appState.categories));
}

async function customerFetch(url, options) {
  const generation = accountGeneration;
  const res = await fetch(url, options);
  if (generation !== accountGeneration) return null;
  if (res.status === 401 && !legacyDemo) {
    clearCustomer();
    showSignIn('Your session has ended. Please sign in again.');
    return null;
  }
  return res;
}

async function loadPortal() {
  const response = await fetch('/api/auth/session');
  if (!response.ok) throw new Error('Unable to load customer account.');
  const state = await response.json();
  legacyDemo = state.legacy_demo === true;
  customer = state.user?.role === 'customer' ? state.user : null;
  accountButton.hidden = legacyDemo;
  accountButton.textContent = customer ? 'Your account' : 'Sign in';
  if (customer || legacyDemo) {
    await fetchState();
  } else {
    forgetCheckoutKey();
    const catalog = await fetch('/api/catalog');
    if (!catalog.ok) throw new Error('Unable to load store catalog.');
    const data = await catalog.json();
    applyState(emptyState(data.items, data.categories));
  }
}

async function submitAuth(event) {
  event.preventDefault();
  const submit = element('customerAuthSubmit');
  if (submit.disabled) return;
  submit.disabled = true;
  authAlert.hidden = true;
  try {
    const response = await fetch(registering ? '/api/auth/register' : '/api/auth/login', {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({
        email: authForm.elements.email.value,
        password: authForm.elements.password.value,
      }),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      showSignIn(data.error || 'Unable to sign in. Please check your details.');
      return;
    }
    forgetCheckoutKey();
    authForm.reset();
    customerSessionChannel?.postMessage('changed');
    window.location.reload();
  } catch {
    showSignIn('Unable to connect. Please try again.');
  } finally {
    authForm.elements.password.value = '';
    submit.disabled = false;
  }
}

async function showOrders() {
  if (!customer) return showSignIn();
  orderView += 1;
  element('customerAccountEmail').textContent = customer.email;
  ordersList.replaceChildren();
  moreOrders.hidden = true;
  accountDialog.showModal();
  await loadOrdersPage(0);
}

async function loadOrdersPage(offset) {
  const view = orderView;
  ordersStatus.textContent = 'Loading your orders…';
  moreOrders.disabled = true;
  try {
    const response = await customerFetch(`/api/customer/orders?offset=${encodeURIComponent(offset)}`);
    if (!response) return;
    if (!response.ok) throw new Error();
    const { orders, next_offset: nextOffset } = await response.json();
    if (!accountDialog.open || view !== orderView) return;
    ordersStatus.textContent = orders.length || offset ? '' : 'You have no orders yet.';
    ordersList.append(...orders.map(order => {
      const item = document.createElement('li');
      const details = document.createElement('span');
      details.textContent = `Order #${order.order_id} · ${formatINR(order.total_amount)}`;
      const invoice = document.createElement('button');
      invoice.type = 'button';
      invoice.className = 'btn-outline';
      invoice.textContent = 'View invoice';
      invoice.setAttribute('aria-label', `View invoice for order ${order.order_id}`);
      invoice.addEventListener('click', () => showInvoice(order.order_id, invoice));
      item.append(details, invoice);
      return item;
    }));
    moreOrders.hidden = nextOffset == null;
    moreOrders.dataset.offset = nextOffset ?? '';
  } catch {
    if (view === orderView) ordersStatus.textContent = 'Unable to load your orders. Please try again.';
  } finally {
    if (view === orderView) moreOrders.disabled = false;
  }
}

async function showInvoice(orderId, button) {
  button.disabled = true;
  try {
    const response = await customerFetch(`/api/customer/orders/${encodeURIComponent(orderId)}/invoice`);
    if (!response) return;
    if (!response.ok) throw new Error();
    const { order } = await response.json();
    if (!accountDialog.open) return;
    accountDialog.close();
    returnToOrders = true;
    openReceiptModal(order, 'Invoice');
  } catch {
    ordersStatus.textContent = 'Unable to open this invoice. Please try again.';
  } finally {
    button.disabled = false;
  }
}

async function signOutCustomer() {
  const button = element('customerLogoutBtn');
  button.disabled = true;
  try {
    const response = await fetch('/api/auth/logout', {
      method: 'POST', headers: jsonHeaders, body: '{}',
    });
    if (!response.ok && response.status !== 401) throw new Error();
    clearCustomer();
    customerSessionChannel?.postMessage('changed');
    window.location.reload();
  } catch {
    ordersStatus.textContent = 'Could not confirm sign out. Please try again.';
  } finally {
    button.disabled = false;
  }
}

function formatINR(val) {
  return '\u20B9' + Number(val || 0).toFixed(2);
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function handleImageFallback(imgEl) {
  const parent = imgEl.parentElement;
  if (!parent) return;
  imgEl.remove();
  if (!parent.querySelector('.media-fallback')) {
    parent.insertAdjacentHTML('beforeend', FALLBACK_SVG);
  }
}

function mediaMarkup(imageUrl, altText) {
  if (!imageUrl || !/^\/(static\/images|product-photos)\/[A-Za-z0-9_.-]+$/.test(imageUrl)) return FALLBACK_SVG;
  return `<img src="${escapeHtml(imageUrl)}" alt="${escapeHtml(altText)}" loading="lazy" />`;
}

function bagQtyMap() {
  const map = new Map();
  (appState.bag.items || []).forEach(item => map.set(item.sku, item.quantity));
  return map;
}

function visibleBagButton() {
  const mobileBtn = document.getElementById('mobileViewBagBtn');
  const headerBtn = document.getElementById('headerBagBtn');
  if (mobileBtn && mobileBtn.getBoundingClientRect().width > 0 && getComputedStyle(document.getElementById('mobileBagBar')).display !== 'none') {
    return mobileBtn;
  }
  return headerBtn;
}

function prefersReducedMotion() {
  return Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
}

function triggerBagBounce(targetBtn) {
  if (!targetBtn || prefersReducedMotion()) return;
  targetBtn.classList.remove('bag-bounce');
  void targetBtn.offsetWidth;
  targetBtn.classList.add('bag-bounce');
  window.setTimeout(() => targetBtn.classList.remove('bag-bounce'), 300);
}

function animatePhotoToBag(sourceSnapshot) {
  if (!sourceSnapshot || prefersReducedMotion()) return;
  const targetBtn = visibleBagButton();
  if (!targetBtn) return;

  const targetRect = targetBtn.getBoundingClientRect();
  if (targetRect.width === 0 || targetRect.height === 0) return;

  const clone = document.createElement('div');
  clone.className = 'fly-clone';
  clone.setAttribute('aria-hidden', 'true');
  clone.dataset.sku = sourceSnapshot.sku;
  if (sourceSnapshot.src) {
    const img = document.createElement('img');
    img.src = sourceSnapshot.src;
    img.alt = '';
    clone.appendChild(img);
  } else {
    clone.innerHTML = FALLBACK_SVG;
  }
  document.body.appendChild(clone);

  const cloneSize = 52;
  const startX = sourceSnapshot.rect.left + sourceSnapshot.rect.width / 2 - cloneSize / 2;
  const startY = sourceSnapshot.rect.top + sourceSnapshot.rect.height / 2 - cloneSize / 2;
  const endX = targetRect.left + targetRect.width / 2 - cloneSize / 2;
  const endY = targetRect.top + targetRect.height / 2 - cloneSize / 2;
  const ctrlX = (startX + endX) / 2;
  const ctrlY = Math.min(startY, endY) - 90;

  const duration = 400;
  const startTs = performance.now();

  function step(now) {
    const rawT = Math.min(1, (now - startTs) / duration);
    const t = 1 - Math.pow(1 - rawT, 2);
    const inv = 1 - t;
    const x = inv * inv * startX + 2 * inv * t * ctrlX + t * t * endX;
    const y = inv * inv * startY + 2 * inv * t * ctrlY + t * t * endY;
    const scale = 1 - 0.72 * t;
    const opacity = 1 - 0.15 * t;

    clone.style.transform = `translate3d(${x.toFixed(1)}px, ${y.toFixed(1)}px, 0) scale(${scale.toFixed(3)})`;
    clone.style.opacity = opacity.toFixed(2);

    if (rawT < 1) {
      requestAnimationFrame(step);
    } else {
      clone.remove();
      triggerBagBounce(targetBtn);
    }
  }

  clone.style.transform = `translate3d(${startX.toFixed(1)}px, ${startY.toFixed(1)}px, 0) scale(1)`;
  requestAnimationFrame(step);
}

function captureCardSnapshot(sku) {
  const card = document.querySelector(`.product-card[data-sku="${CSS.escape(sku)}"]`);
  if (!card) return null;
  const media = card.querySelector('.product-media');
  if (!media) return null;
  const img = media.querySelector('img');
  return {
    sku,
    src: img ? img.currentSrc || img.src : null,
    rect: media.getBoundingClientRect(),
  };
}

function filteredCatalog() {
  const q = searchQuery.trim().toLowerCase();
  const tokens = q ? q.split(/\s+/) : [];
  return (appState.catalog || []).filter(item => {
    if (activeCategory !== 'all' && item.category !== activeCategory) return false;
    if (!tokens.length) return true;
    const hay = [item.sku, item.name, item.brand, item.pack_size, item.category_label, ...(item.aliases || [])].join(' ').toLowerCase();
    return tokens.every(tok => hay.includes(tok));
  });
}

function renderCategories() {
  const bar = document.getElementById('categoryBar');
  bar.innerHTML = (appState.categories || []).map(cat => `
    <button type="button" class="cat-pill" aria-pressed="${activeCategory === cat.id}" data-category="${escapeHtml(cat.id)}">
      ${escapeHtml(cat.label)}
    </button>`).join('');
}

function renderCatalog() {
  const grid = document.getElementById('productGrid');
  const items = filteredCatalog();
  const qtyBySku = bagQtyMap();
  document.getElementById('resultsCount').textContent = `${items.length} ${items.length === 1 ? 'item' : 'items'}`;

  if (!items.length) {
    grid.innerHTML = `
      <div class="empty-catalog" style="grid-column:1/-1;">
        <strong>No matching groceries found.</strong>
        <div style="margin-top:6px;font-size:0.86rem;">Try searching for Maggi, doodh, biscuits, or clear filters.</div>
      </div>`;
    return;
  }

  grid.innerHTML = items.map(item => {
    const qty = qtyBySku.get(item.sku) || 0;
    let actionHtml = '';
    if (!item.in_stock) {
      actionHtml = `<button type="button" class="add-btn sold-out-btn" disabled>Sold out</button>`;
    } else if (qty > 0) {
      actionHtml = `
        <div class="stepper" role="group" aria-label="Quantity for ${escapeHtml(item.name)}">
          <button type="button" aria-label="Decrease ${escapeHtml(item.name)} quantity" data-delta="-1">&minus;</button>
          <span>${escapeHtml(qty)}</span>
          <button type="button" aria-label="Increase ${escapeHtml(item.name)} quantity" data-delta="1">+</button>
        </div>`;
    } else {
      actionHtml = `<button type="button" class="add-btn" aria-label="Add ${escapeHtml(item.name)} to bag" data-delta="1" data-animate>Add</button>`;
    }

    return `
      <article class="product-card" data-sku="${escapeHtml(item.sku)}">
        <div class="product-media">
          ${mediaMarkup(item.image_url, item.name)}
          ${item.in_stock ? '' : '<span class="sold-out-pill">Sold out</span>'}
        </div>
        <div class="product-body">
          <div class="product-brand">${escapeHtml(item.brand)}</div>
          <h3 class="product-name">${escapeHtml(item.name)}</h3>
          <div class="product-pack">Pack: ${escapeHtml(item.pack_size)}</div>
          <div class="product-footer">
            <span class="price-tag">${formatINR(item.price)}</span>
            ${actionHtml}
          </div>
        </div>
      </article>`;
  }).join('');
}

function renderBag() {
  const bag = appState.bag || { items: [], item_count: 0, total_amount: 0 };
  const count = bag.item_count || 0;
  const totalStr = formatINR(bag.total_amount || 0);

  // Closed bag controls show ONLY the item count
  document.getElementById('headerBagCount').textContent = String(count);
  document.getElementById('mobileBagCount').textContent = String(count);

  // Drawer contents (rendered for when shopper clicks View bag)
  document.getElementById('bagCountBadge').textContent = String(count);
  document.getElementById('bagTotalAmount').textContent = totalStr;

  const itemsEl = document.getElementById('bagItems');
  const summaryEl = document.getElementById('bagSummary');
  const items = bag.items || [];

  if (!items.length) {
    itemsEl.innerHTML = `<p style="margin:4px 0;color:var(--muted);font-size:0.9rem;">Your bag is empty. Add groceries from the shop or ask in Hinglish.</p>`;
    summaryEl.hidden = true;
  } else {
    summaryEl.hidden = false;
    itemsEl.innerHTML = items.map(item => `
      <div class="bag-row" data-bag-sku="${escapeHtml(item.sku)}">
        <div class="bag-thumb">${mediaMarkup(item.image_url, item.name)}</div>
        <div class="bag-item-info">
          <div class="bag-item-name">${escapeHtml(item.name)}</div>
          <div class="bag-item-sub">${escapeHtml(item.pack_size)} &middot; ${formatINR(item.unit_price)} each</div>
        </div>
        <div class="bag-item-controls">
          <span class="bag-line-total">${formatINR(item.line_total)}</span>
          <div class="bag-mini-actions">
            <div class="stepper mini" role="group" aria-label="Bag quantity for ${escapeHtml(item.name)}">
              <button type="button" aria-label="Decrease ${escapeHtml(item.name)}" data-delta="-1">&minus;</button>
              <span>${escapeHtml(item.quantity)}</span>
              <button type="button" aria-label="Increase ${escapeHtml(item.name)}" data-delta="1">+</button>
            </div>
            <button type="button" class="remove-link" aria-label="Remove ${escapeHtml(item.name)}" data-remove>Remove</button>
          </div>
        </div>
      </div>`).join('');
  }

  const confBox = document.getElementById('orderConfirmedBox');
  const order = appState.order_confirmation;
  if (order) {
    confBox.hidden = false;
    document.getElementById('orderConfirmedTitle').textContent = order.already_processed
      ? `Order confirmed (#${order.order_id} already placed)`
      : 'Order confirmed';
    document.getElementById('orderConfirmedSub').textContent =
      `Order #${order.order_id} \u00b7 Total ${formatINR(order.total_amount)}`;
  } else {
    confBox.hidden = true;
  }
}

function renderAssistant() {
  const assistant = appState.assistant || { messages: [], clarification: null, substitute: null };
  const msgEl = document.getElementById('chatMessages');
  const msgs = assistant.messages || [];

  if (!msgs.length) {
    msgEl.innerHTML = `<div class="bubble assistant">Namaste! Tell me what groceries you need (for example: "ek doodh, aur woh wala biscuit jo pichli baar liya tha").</div>`;
  } else {
    msgEl.innerHTML = msgs.map(m =>
      `<div class="bubble ${m.role === 'user' ? 'user' : 'assistant'}">${escapeHtml(m.text)}</div>`
    ).join('');
  }

  const choicesEl = document.getElementById('assistantChoices');
  choicesEl.innerHTML = '';

  if (assistant.clarification && assistant.clarification.options && assistant.clarification.options.length) {
    const box = document.createElement('div');
    box.className = 'assistant-choices';
    box.innerHTML = `<div class="choice-heading">Choose a product to add to your bag:</div>`;
    assistant.clarification.options.forEach(opt => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = opt.in_stock ? 'tappable-card' : 'tappable-card sold-out';
      btn.disabled = !opt.in_stock || isAssistantBusy;
      btn.innerHTML = `
        <div class="bag-thumb">${mediaMarkup(opt.image_url, opt.name)}</div>
        <div>
          <div style="font-weight:700;font-size:0.9rem;">${escapeHtml(opt.name)}</div>
          <div style="font-size:0.78rem;color:var(--muted);">Pack: ${escapeHtml(opt.pack_size)}${opt.in_stock ? '' : ' &middot; Sold out'}</div>
        </div>
        <span class="tappable-card-price">${formatINR(opt.price)}</span>`;
      btn.addEventListener('click', () => sendAssistantMessage(opt.reply_value));
      box.appendChild(btn);
    });
    choicesEl.appendChild(box);
  } else if (assistant.substitute) {
    const sub = assistant.substitute;
    const box = document.createElement('div');
    box.className = 'assistant-choices';
    box.innerHTML = `
      <div class="sold-out-callout">
        <span>${escapeHtml(sub.requested_name)} is sold out</span>
        <span>Unavailable</span>
      </div>
      <div class="choice-heading">Available substitute &mdash; tap to add or skip:</div>
      <button type="button" class="tappable-card" id="subAcceptCard">
        <div class="bag-thumb">${mediaMarkup(sub.substitute_image_url, sub.substitute_name)}</div>
        <div>
          <div style="font-weight:700;font-size:0.9rem;">${escapeHtml(sub.substitute_name)}</div>
          <div style="font-size:0.78rem;color:var(--muted);">Pack: ${escapeHtml(sub.substitute_pack_size)} &middot; Tap to add</div>
        </div>
        <span class="tappable-card-price">${formatINR(sub.substitute_price)}</span>
      </button>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button type="button" class="btn-primary" id="subAcceptBtn">Add substitute (${formatINR(sub.substitute_price)})</button>
        <button type="button" class="btn-outline" id="subDeclineBtn">No thanks, skip</button>
      </div>`;
    choicesEl.appendChild(box);
    document.getElementById('subAcceptCard').addEventListener('click', () => sendAssistantMessage('Haan, Good Day de do'));
    document.getElementById('subAcceptBtn').addEventListener('click', () => sendAssistantMessage('Haan, Good Day de do'));
    document.getElementById('subDeclineBtn').addEventListener('click', () => sendAssistantMessage('Nahi, rehne do'));
  }

  const body = document.getElementById('assistantBody');
  body.scrollTop = body.scrollHeight;
}

function applyState(next) {
  appState = next;
  renderCategories();
  renderCatalog();
  renderBag();
  renderAssistant();
}

async function fetchState() {
  const headers = checkoutKey ? { 'X-Checkout-Retry': checkoutKey } : {};
  const res = await customerFetch('/api/state', { headers });
  if (!res) return;
  if (!res.ok) throw new Error('Unable to load store catalog.');
  const data = await res.json();
  applyState(data);
}

function selectCategory(catId) {
  activeCategory = catId;
  renderCategories();
  renderCatalog();
}

function onSearchInput() {
  const input = document.getElementById('searchInput');
  searchQuery = input.value;
  document.getElementById('clearSearchBtn').hidden = !searchQuery;
  renderCatalog();
}

function clearSearch() {
  const input = document.getElementById('searchInput');
  input.value = '';
  searchQuery = '';
  document.getElementById('clearSearchBtn').hidden = true;
  renderCatalog();
  input.focus();
}

function showBagAlert(msg) {
  const el = document.getElementById('bagAlert');
  const catEl = document.getElementById('catalogAlert');
  if (msg) {
    el.textContent = msg;
    el.hidden = false;
    catEl.textContent = msg;
    catEl.hidden = false;
  } else {
    el.hidden = true;
    catEl.hidden = true;
  }
}

function forgetCheckoutKey() {
  checkoutKey = null;
  try { sessionStorage.removeItem('kirana-checkout-key'); } catch {}
}

async function changeBagQty(sku, delta, animateOnAdd) {
  if (isBagBusy || !canShop()) return;
  isBagBusy = true;
  showBagAlert('');
  const snapshot = animateOnAdd && delta > 0 ? captureCardSnapshot(sku) : null;
  try {
    const res = await customerFetch('/api/bag/item', {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ sku, delta }),
    });
    if (!res) return;
    const data = await res.json();
    if (!res.ok) {
      showBagAlert(data.error || 'Could not update bag.');
      return;
    }
    forgetCheckoutKey();
    applyState(data);
    if (snapshot) {
      animatePhotoToBag(snapshot);
    }
  } catch (err) {
    showBagAlert('Could not update bag right now.');
  } finally {
    isBagBusy = false;
  }
}

async function removeBagItem(sku) {
  if (isBagBusy || !canShop()) return;
  isBagBusy = true;
  showBagAlert('');
  try {
    const res = await customerFetch('/api/bag/item', {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ sku, quantity: 0 }),
    });
    if (!res) return;
    const data = await res.json();
    if (!res.ok) {
      showBagAlert(data.error || 'Could not remove item.');
      return;
    }
    forgetCheckoutKey();
    applyState(data);
  } catch (err) {
    showBagAlert('Could not remove item right now.');
  } finally {
    isBagBusy = false;
  }
}

async function placeOrder() {
  if (isBagBusy || !canShop()) return;
  isBagBusy = true;
  showBagAlert('');
  const btn = document.getElementById('placeOrderBtn');
  btn.disabled = true;
  btn.textContent = 'Placing order...';
  try {
    if (!checkoutKey) {
      checkoutKey = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        value => value.toString(16).padStart(2, '0')).join('');
      try { sessionStorage.setItem('kirana-checkout-key', checkoutKey); } catch {}
    }
    const res = await customerFetch('/api/bag/checkout', {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ idempotency_key: checkoutKey }),
    });
    if (!res) return;
    const data = await res.json();
    if (!res.ok) {
      showBagAlert(data.error || 'Could not place order.');
      if (data.state) applyState(data.state);
      return;
    }
    applyState(data.state);
  } catch (err) {
    showBagAlert('Unable to place order right now. Please try again.');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Place order';
    isBagBusy = false;
  }
}

function openBag(triggerEl) {
  if (!canShop()) return;
  lastBagTrigger = triggerEl || visibleBagButton();
  document.getElementById('bagBackdrop').hidden = false;
  document.getElementById('headerBagBtn').setAttribute('aria-expanded', 'true');
  document.getElementById('mobileViewBagBtn').setAttribute('aria-expanded', 'true');
  renderBag();
  document.getElementById('closeBagBtn').focus();
}

function closeBag() {
  document.getElementById('bagBackdrop').hidden = true;
  document.getElementById('headerBagBtn').setAttribute('aria-expanded', 'false');
  document.getElementById('mobileViewBagBtn').setAttribute('aria-expanded', 'false');
  const target = visibleBagButton() || lastBagTrigger;
  if (target && typeof target.focus === 'function') {
    target.focus();
  }
}

function openReceiptModal(order = appState.order_confirmation, title = 'Order receipt') {
  if (!order) return;
  lastFocusedBeforeModal = document.activeElement;
  element('receiptModalTitle').textContent = title;
  document.getElementById('receiptOrderMeta').textContent =
    `Order #${order.order_id} \u00b7 ${order.created_at || (order.already_processed ? 'Already confirmed' : 'Confirmed')}`;
  const rows = (order.items || []).map(item => `
    <tr>
        <td><strong>${escapeHtml(item.name || item.product_name)}</strong><br/><span style="font-size:0.76rem;color:var(--muted);">${escapeHtml(item.pack_size || item.sku)}</span></td>
        <td class="num">${escapeHtml(item.quantity)}</td>
      <td class="num">${formatINR(item.unit_price)}</td>
      <td class="num"><strong>${formatINR(item.line_total)}</strong></td>
    </tr>`).join('');
  document.getElementById('receiptModalBody').innerHTML = `
    <table class="receipt-table">
      <thead><tr><th>Item</th><th class="num">Qty</th><th class="num">Rate</th><th class="num">Amount</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <div style="display:flex;justify-content:space-between;align-items:baseline;padding-top:12px;margin-top:10px;border-top:1.5px dashed var(--border);font-weight:800;font-size:1.08rem;">
      <span>Order total</span>
      <span style="color:var(--primary);font-size:1.25rem;">${formatINR(order.total_amount)}</span>
    </div>`;
  document.getElementById('receiptBackdrop').hidden = false;
  document.getElementById('closeReceiptBtn').focus();
}

function closeReceiptModal() {
  document.getElementById('receiptBackdrop').hidden = true;
  if (returnToOrders && customer) {
    returnToOrders = false;
    accountDialog.showModal();
  } else if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === 'function') {
    lastFocusedBeforeModal.focus();
  }
}

function openAssistant() {
  if (!canShop()) return;
  lastFocusedBeforeModal = document.activeElement;
  document.getElementById('assistantBackdrop').hidden = false;
  renderAssistant();
  document.getElementById('chatInput').focus();
}

function closeAssistant() {
  document.getElementById('assistantBackdrop').hidden = true;
  if (lastFocusedBeforeModal && typeof lastFocusedBeforeModal.focus === 'function') {
    lastFocusedBeforeModal.focus();
  }
}

function fillChatSample(text) {
  const input = document.getElementById('chatInput');
  input.value = text;
  input.focus();
}

function setAssistantBusy(busy) {
  isAssistantBusy = busy;
  document.getElementById('assistantStatus').hidden = !busy;
  document.getElementById('chatSendBtn').disabled = busy;
  document.querySelectorAll('#assistantChoices button').forEach(b => { b.disabled = busy; });
}

async function sendAssistantMessage(text) {
  const trimmed = String(text || '').trim();
  if (!trimmed || isAssistantBusy || !canShop()) return;
  const errEl = document.getElementById('assistantError');
  errEl.hidden = true;
  appState.assistant.messages.push({ role: 'user', text: trimmed });
  renderAssistant();
  setAssistantBusy(true);

  try {
    const res = await customerFetch('/api/chat', {
      method: 'POST',
      headers: jsonHeaders,
      body: JSON.stringify({ message: trimmed }),
    });
    if (!res) return;
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.error || 'Assistant unavailable.');
    }
    const contents = bag => JSON.stringify(bag.items.map(({sku, quantity}) => [sku, quantity]));
    if (contents(data.state.bag) !== contents(appState.bag)) forgetCheckoutKey();
    applyState(data.state);
  } catch (err) {
    errEl.textContent = err.message || 'Unable to check availability right now.';
    errEl.hidden = false;
  } finally {
    setAssistantBusy(false);
    document.getElementById('chatInput').focus();
  }
}

function submitChat(e) {
  e.preventDefault();
  const input = document.getElementById('chatInput');
  const val = input.value;
  if (!val.trim() || isAssistantBusy) return;
  input.value = '';
  sendAssistantMessage(val);
}

accountButton.addEventListener('click', showOrders);
element('closeCustomerAuthBtn').addEventListener('click', () => authDialog.close());
element('closeCustomerAccountBtn').addEventListener('click', () => accountDialog.close());
element('customerLogoutBtn').addEventListener('click', signOutCustomer);
moreOrders.addEventListener('click', () => loadOrdersPage(Number(moreOrders.dataset.offset)));
element('customerAuthToggle').addEventListener('click', () => setAuthMode(!registering));
authForm.addEventListener('submit', submitAuth);
authDialog.addEventListener('close', () => { authForm.elements.password.value = ''; });
element('askGroceriesBtn').addEventListener('click', openAssistant);
element('closeAssistantBtn').addEventListener('click', closeAssistant);
element('searchInput').addEventListener('input', onSearchInput);
element('clearSearchBtn').addEventListener('click', clearSearch);
for (const id of ['headerBagBtn', 'mobileViewBagBtn']) {
  element(id).addEventListener('click', event => openBag(event.currentTarget));
}
element('closeBagBtn').addEventListener('click', closeBag);
element('placeOrderBtn').addEventListener('click', placeOrder);
element('viewReceiptBtn').addEventListener('click', () => openReceiptModal());
element('closeReceiptBtn').addEventListener('click', closeReceiptModal);
for (const [id, close] of [
  ['bagBackdrop', closeBag], ['assistantBackdrop', closeAssistant], ['receiptBackdrop', closeReceiptModal],
]) {
  element(id).addEventListener('click', event => {
    if (event.target === event.currentTarget) close();
  });
}
for (const button of document.querySelectorAll('.sample-chip')) {
  button.addEventListener('click', () => fillChatSample(button.textContent));
}
element('chatForm').addEventListener('submit', submitChat);
element('categoryBar').addEventListener('click', event => {
  const button = event.target.closest('button[data-category]');
  if (button) selectCategory(button.dataset.category);
});
for (const id of ['productGrid', 'bagItems']) {
  element(id).addEventListener('click', event => {
    const button = event.target.closest('button');
    const row = button?.closest('[data-sku], [data-bag-sku]');
    if (!row) return;
    const sku = row.dataset.sku || row.dataset.bagSku;
    if (Object.hasOwn(button.dataset, 'remove')) removeBagItem(sku);
    else if (button.dataset.delta) changeBagQty(sku, Number(button.dataset.delta), Object.hasOwn(button.dataset, 'animate'));
  });
}
document.addEventListener('error', event => {
  if (event.target instanceof HTMLImageElement) handleImageFallback(event.target);
}, true);
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    if (authDialog.open || accountDialog.open) return;
    if (!document.getElementById('receiptBackdrop').hidden) closeReceiptModal();
    else if (!document.getElementById('assistantBackdrop').hidden) closeAssistant();
    else if (!document.getElementById('bagBackdrop').hidden) closeBag();
  }
});

window.addEventListener('pageshow', event => {
  if (event.persisted) window.location.reload();
});
document.addEventListener('visibilitychange', async () => {
  if (document.hidden || !customer) return;
  try {
    const response = await fetch('/api/auth/session');
    if (!response.ok) return;
    const { user } = await response.json();
    if (user?.email !== customer?.email || user?.role !== 'customer') {
      clearCustomer();
      window.location.reload();
    }
  } catch {
    // Protected requests still check the server session before returning private data.
  }
});

loadPortal().catch(() => {
  showBagAlert('Unable to load groceries right now. Please refresh.');
});
