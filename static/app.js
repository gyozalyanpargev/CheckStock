"use strict";

/* Все данные выводятся через textContent: разметка из названий и комментариев никогда не исполняется. */

const $ = (id) => document.getElementById(id);

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (name === "class") node.className = value;
    else if (name === "on") for (const [event, handler] of Object.entries(value)) node.addEventListener(event, handler);
    else node.setAttribute(name, value === true ? "" : String(value));
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

const formatQty = (n) => n.toLocaleString("ru-RU");

/** Уникальный ключ подтверждения. getRandomValues доступен и по http в локальной сети. */
function newKey() {
  return [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");
}

const storage = {
  get(key) {
    try {
      return localStorage.getItem(key) || "";
    } catch {
      return "";
    }
  },
  set(key, value) {
    try {
      localStorage.setItem(key, value);
    } catch {
      // без хранилища приложение работает, просто не запоминает настройку
    }
  },
};

const state = {
  overview: null,
  tab: "stock",
  kind: "receipt",
  form: {},
  formKey: newKey(),
  buttonKeys: new Map(), // документ + действие -> ключ подтверждения
  history: [],
  historyNext: null,
  historyRequest: 0,
};

/* ---------- запросы ---------- */

class ApiError extends Error {
  constructor(message, body = {}, status = 0) {
    super(message);
    this.body = body;
    this.status = status;
  }
}

async function api(path, { method = "GET", body, key, headers = {} } = {}) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: {
        ...(body ? { "Content-Type": "application/json" } : {}),
        ...(key ? { "Idempotency-Key": key } : {}),
        ...headers,
      },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new ApiError(
      `Нет ответа от сервера.${key ? " Повторите то же действие: дважды оно не выполнится." : ""}`
    );
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new ApiError(data.detail || `Ошибка сервера (${response.status}).`, data, response.status);
  return data;
}

const actor = () => $("actor").value.trim() || "Оператор";

function toast(message, isError = false) {
  const node = el("div", { class: isError ? "toast toast-error" : "toast" }, message);
  $("toasts").replaceChildren(node); // только последнее уведомление, чтобы не закрывать экран
  setTimeout(() => node.remove(), isError ? 7000 : 3500);
}

function showError(node, message) {
  node.textContent = message || "";
  node.hidden = !message;
}

async function refresh() {
  try {
    state.overview = await api("/api/overview");
    showError($("load-error"), "");
  } catch (error) {
    showError($("load-error"), error.message);
    return;
  }
  renderAll();
  if (state.tab === "history") await loadHistory();
}

function renderAll() {
  renderTotals();
  renderStock();
  renderPending();
  renderForm();
  renderWarehouses();
  renderProductFilter();
}

/* ---------- сводка ---------- */

const TOTALS = [
  ["physical_qty", "Физически на ФФ", "physical"],
  ["available_qty", "Доступно", "available"],
  ["reserved_fbs_qty", "В резерве FBS", "reserved"],
  ["in_transit_ff_qty", "В пути между ФФ", "ff"],
  ["in_transit_fbo_qty", "В пути FBO", "fbo"],
  ["in_transit_fbs_qty", "В пути к клиенту FBS", "fbs"],
];

function renderTotals() {
  const { totals } = state.overview;
  $("totals").replaceChildren(
    ...TOTALS.map(([key, label, color]) =>
      el(
        "div",
        {},
        el("dt", {}, el("span", { class: `dot c-${color}` }), label),
        el("dd", { "data-total": key }, formatQty(totals[key]), el("small", {}, " шт."))
      )
    )
  );
  const parts = TOTALS.slice(1).filter(([key]) => totals[key] > 0);
  $("flowbar").replaceChildren(
    ...parts.map(([key, label, color]) => {
      const segment = el("span", { class: `c-${color}`, title: `${label}: ${formatQty(totals[key])} шт.` });
      segment.style.flexGrow = totals[key];
      return segment;
    })
  );
  $("flowbar").setAttribute(
    "aria-label",
    parts.length ? parts.map(([key, label]) => `${label}: ${totals[key]}`).join(", ") : "Товара нет"
  );
}

/* ---------- остатки ---------- */

function qtyCell(value, extra = "", rowspan) {
  return el("td", { class: `num ${extra}${value ? "" : " zero"}`, rowspan }, formatQty(value));
}

function warehouseLabel(name, isDeleted) {
  return isDeleted ? el("span", { class: "badge badge-deleted" }, `${name} (удалён)`) : name;
}

function renderStock() {
  const query = $("stock-search").value.trim().toLowerCase();
  const products = state.overview.products.filter(
    (p) => !query || p.sku.toLowerCase().includes(query) || p.name.toLowerCase().includes(query)
  );
  const rows = [];
  for (const product of products) {
    const stock = product.stock.length ? product.stock : [null];
    stock.forEach((row, index) => {
      const cells = [];
      if (index === 0) {
        cells.push(
          el(
            "td",
            { class: "product-cell", rowspan: stock.length },
            el("span", { class: "sku" }, product.sku),
            ` ${product.name}`,
            el("span", { class: "muted" }, `на ФФ всего ${formatQty(product.physical_qty)} шт.`)
          )
        );
      }
      if (row) {
        cells.push(
          el(
            "td",
            { class: "wh" },
            el(
              "div",
              { class: "wh-cell" },
              warehouseLabel(row.warehouse_name, row.is_deleted),
              row.is_deleted &&
                row.available_qty > 0 &&
                el(
                  "button",
                  {
                    type: "button",
                    class: "link",
                    on: {
                      click: () =>
                        openAction("transfer", {
                          product_id: product.id,
                          from_warehouse_id: row.warehouse_id,
                          qty: row.available_qty,
                        }),
                    },
                  },
                  "Вывезти"
                )
            )
          ),
          qtyCell(row.physical_qty, "edge on-stock"),
          qtyCell(row.available_qty, "on-stock"),
          qtyCell(row.reserved_fbs_qty, "on-stock")
        );
      } else {
        cells.push(el("td", { class: "muted", colspan: 4 }, "Нет активных ФФ"));
      }
      if (index === 0) {
        cells.push(
          qtyCell(product.in_transit_ff_qty, "edge", stock.length),
          qtyCell(product.in_transit_fbo_qty, "", stock.length),
          qtyCell(product.in_transit_fbs_qty, "", stock.length)
        );
      }
      rows.push(el("tr", { class: row?.is_deleted ? "deleted" : null }, cells));
    });
  }
  if (!rows.length) {
    const message = query ? "По этому запросу товаров нет." : "Товаров пока нет. Оформите первый приход.";
    rows.push(el("tr", {}, el("td", { class: "empty", colspan: 8 }, message)));
  }
  $("stock-body").replaceChildren(...rows);
}

/* ---------- ждут действия ---------- */

const DOCUMENT_ACTIONS = {
  transfer: [["receive", "Принять", "transfers", "Перемещение принято"]],
  fbo: [["receive", "Принять на МП", "fbo", "Поставка FBO принята"]],
  fbs: [
    ["ship", "Отправить", "fbs", "Заказ FBS отправлен"],
    ["cancel", "Отменить", "fbs", "Резерв отменён"],
  ],
};
const KIND_COLORS = { transfer: "ff", fbo: "fbo", fbs: "reserved" };

function renderPending() {
  const documents = state.overview.pending_documents;
  $("pending-count").textContent = String(documents.length);
  $("pending").replaceChildren(
    ...(documents.length
      ? documents.map((doc) =>
          el(
            "li",
            { "data-document": doc.id },
            el("span", { class: "kind" }, el("span", { class: `dot c-${KIND_COLORS[doc.kind]}` }), `${doc.kind_label} №${doc.id}`),
            el(
              "span",
              { class: "what" },
              el("span", { class: "sku" }, doc.sku),
              ` × ${formatQty(doc.qty)}: ${doc.from_label} → ${doc.to_label}`,
              doc.kind === "fbs" && doc.marketplace && el("span", { class: "muted" }, ` ${doc.marketplace}`),
              doc.comment && el("span", { class: "muted" }, ` · ${doc.comment}`)
            ),
            el(
              "span",
              { class: "row-actions" },
              DOCUMENT_ACTIONS[doc.kind].map(([action, label, path, done]) =>
                el(
                  "button",
                  {
                    type: "button",
                    class: `btn btn-small${action === "cancel" ? " btn-quiet" : " btn-primary"}`,
                    on: { click: (event) => runDocumentAction(event.currentTarget, doc, path, action, done) },
                  },
                  label
                )
              )
            )
          )
        )
      : [el("li", { class: "muted" }, "Всё принято и отправлено.")])
  );
}

async function runDocumentAction(button, doc, path, action, doneMessage) {
  const id = `${path}/${doc.id}/${action}`;
  if (!state.buttonKeys.has(id)) state.buttonKeys.set(id, newKey());
  const buttons = button.parentElement.querySelectorAll("button");
  buttons.forEach((b) => (b.disabled = true));
  try {
    await api(`/api/${id}`, { method: "POST", key: state.buttonKeys.get(id), body: { actor: actor() } });
    state.buttonKeys.delete(id);
    toast(`${doneMessage}: ${doc.sku}, ${formatQty(doc.qty)} шт.`);
    await refresh();
  } catch (error) {
    toast(error.message, true);
    buttons.forEach((b) => (b.disabled = false));
    if (error.status) await refresh();
  }
}

/* ---------- форма быстрых действий ---------- */

const ACTIONS = {
  receipt: { path: "/api/receipts", submit: "Оформить приход", done: "Приход оформлен" },
  transfer: { path: "/api/transfers", submit: "Отправить перемещение", done: "Перемещение отправлено" },
  fbs: { path: "/api/fbs", submit: "Зарезервировать под FBS", done: "Товар зарезервирован" },
  fbo: { path: "/api/fbo", submit: "Отправить поставку FBO", done: "Поставка FBO отправлена" },
};
const MARKETPLACES = ["Ozon", "Wildberries", "Яндекс Маркет"];

function openAction(kind, values = {}) {
  state.kind = kind;
  state.form = { ...state.form, sku: "", name: "", newSku: false, ...values };
  state.formKey = newKey();
  switchTab("stock");
  renderForm();
  $("field-qty").focus();
}

function field(label, control, wide = false, aside = null) {
  return el("label", { class: wide ? "field wide" : "field" }, el("span", {}, label, aside), control);
}

function selectField(name, label, options, { wide = false, rerender = false } = {}) {
  const current = String(state.form[name] ?? "");
  const select = el(
    "select",
    { id: `field-${name}`, name },
    options.map(([value, text]) => el("option", { value, selected: String(value) === current }, text))
  );
  // Выбранного варианта больше нет (склад удалили): берём первый.
  state.form[name] = select.value;
  select.addEventListener("change", () => {
    state.form[name] = select.value;
    if (rerender) {
      renderForm();
      $(`field-${name}`).focus();
    }
  });
  return field(label, select, wide);
}

function inputField(name, label, props = {}, wide = false) {
  const input = el("input", { id: `field-${name}`, name, autocomplete: "off", ...props });
  input.value = state.form[name] ?? "";
  input.addEventListener("input", () => (state.form[name] = input.value));
  return field(label, input, wide);
}

function renderForm() {
  const { products, warehouses } = state.overview;
  const { kind, form } = state;
  const active = warehouses.filter((w) => !w.is_deleted);
  const nodes = [];

  document.querySelectorAll("#action-kinds button").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.kind === kind))
  );
  if (!products.length) form.newSku = true;
  const isNewSku = kind === "receipt" && form.newSku;

  if (isNewSku) {
    nodes.push(
      inputField("sku", "Новый артикул", { maxlength: 40, placeholder: "SKU-104" }),
      inputField("name", "Название", { maxlength: 120, placeholder: "Корзинка" })
    );
  } else {
    nodes.push(
      selectField("product_id", "Товар", products.map((p) => [p.id, `${p.sku} · ${p.name}`]), { wide: true, rerender: true })
    );
  }
  if (kind === "receipt" && products.length) {
    nodes.push(
      el(
        "div",
        { class: "wide" },
        el(
          "button",
          {
            type: "button",
            class: "link",
            id: "toggle-new-sku",
            on: {
              click: () => {
                form.newSku = !form.newSku;
                renderForm();
                $(form.newSku ? "field-sku" : "field-product_id").focus();
              },
            },
          },
          isNewSku ? "Выбрать существующий артикул" : "+ Создать новый артикул"
        )
      )
    );
  }

  const product = isNewSku ? null : products.find((p) => String(p.id) === String(form.product_id));
  const availableAt = (id) => product?.stock.find((r) => r.warehouse_id === id)?.available_qty ?? 0;
  const withStock = (w) => [w.id, `${w.display_name} · доступно ${formatQty(availableAt(w.id))}`];

  if (kind === "receipt") {
    nodes.push(selectField("warehouse_id", "На какой ФФ", active.map((w) => [w.id, w.name])));
  } else if (kind === "transfer") {
    // С удалённого ФФ товар можно вывезти, поэтому он доступен как отправитель, но не как получатель.
    const sources = warehouses.filter((w) => !w.is_deleted || availableAt(w.id) > 0);
    nodes.push(selectField("from_warehouse_id", "Откуда", sources.map(withStock), { wide: true, rerender: true }));
    const targets = active.filter((w) => String(w.id) !== String(form.from_warehouse_id));
    nodes.push(selectField("to_warehouse_id", "Куда", targets.map((w) => [w.id, w.name])));
  } else {
    nodes.push(selectField("warehouse_id", "С какого ФФ", active.map(withStock), { wide: true }));
    nodes.push(selectField("marketplace", "Маркетплейс", MARKETPLACES.map((m) => [m, m])));
  }

  nodes.push(
    inputField("qty", "Количество, шт.", { type: "number", min: 1, max: 1000000, step: 1, inputmode: "numeric" }),
    inputField("comment", "Комментарий", { maxlength: 240, placeholder: "Необязательно" }, true),
    el("div", { class: "form-error wide", id: "form-error", role: "alert", hidden: true }),
    el("button", { type: "submit", class: "btn btn-primary wide", id: "form-submit" }, ACTIONS[kind].submit)
  );
  $("action-form").replaceChildren(...nodes);
}

function buildPayload() {
  const { kind, form } = state;
  const id = (name, message) => {
    if (!form[name]) throw new ApiError(message);
    return Number(form[name]);
  };
  const payload = { actor: actor(), comment: (form.comment || "").trim() };
  if (kind === "receipt" && form.newSku) {
    payload.sku = (form.sku || "").trim();
    payload.name = (form.name || "").trim();
    if (!payload.sku || !payload.name) throw new ApiError("Укажите артикул и название нового товара.");
  } else {
    payload.product_id = id("product_id", "Выберите товар.");
  }
  if (kind === "transfer") {
    payload.from_warehouse_id = id("from_warehouse_id", "Выберите, откуда перемещать.");
    payload.to_warehouse_id = id("to_warehouse_id", "Нет второго активного ФФ. Добавьте его на вкладке «Склады и история».");
  } else {
    payload.warehouse_id = id("warehouse_id", "Нет активных ФФ. Добавьте склад на вкладке «Склады и история».");
  }
  if (kind === "fbs" || kind === "fbo") payload.marketplace = form.marketplace;
  const raw = String(form.qty ?? "").trim();
  if (!/^\d+$/.test(raw) || Number(raw) < 1) throw new ApiError("Количество: укажите целое число больше нуля.");
  payload.qty = Number(raw);
  return payload;
}

async function submitForm(event) {
  event.preventDefault();
  const button = $("form-submit");
  if (button.disabled) return;
  const { path, done } = ACTIONS[state.kind];
  showError($("form-error"), "");
  let payload;
  try {
    payload = buildPayload();
  } catch (error) {
    showError($("form-error"), error.message);
    return;
  }
  button.disabled = true;
  try {
    const result = await api(path, { method: "POST", body: payload, key: state.formKey });
    toast(`${done}: ${result.sku}, ${formatQty(result.qty)} шт.`);
    if (payload.sku) state.form = { ...state.form, newSku: false, product_id: result.product_id };
    Object.assign(state.form, { qty: "", comment: "", sku: "", name: "" });
    state.formKey = newKey();
    await refresh();
  } catch (error) {
    if (error.body?.code === "idempotency_key_reused") {
      state.formKey = newKey();
      await refresh();
    }
    renderFormError(error);
  } finally {
    // refresh() мог перерисовать форму, поэтому кнопку ищем заново
    $("form-submit").disabled = false;
  }
}

function renderFormError(error) {
  const box = $("form-error");
  showError(box, error.message);
  const shortage = error.body?.shortage;
  if (!shortage?.suggestions.length) return;
  box.append(
    el(
      "div",
      { class: "hint-buttons" },
      shortage.suggestions.map((s) =>
        el(
          "button",
          {
            type: "button",
            class: "btn btn-small",
            on: {
              click: () =>
                openAction("transfer", {
                  product_id: shortage.product_id,
                  from_warehouse_id: s.from_warehouse_id,
                  to_warehouse_id: s.to_warehouse_id,
                  qty: s.move_qty,
                }),
            },
          },
          `Переместить ${formatQty(s.move_qty)} шт.: ${s.from_warehouse_name} → ${s.to_warehouse_name}`
        )
      )
    )
  );
}

/* ---------- склады ---------- */

function renderWarehouses() {
  const rows = state.overview.warehouses.map((w) =>
    el(
      "tr",
      { "data-warehouse": w.id },
      el("td", { class: "sku" }, w.name),
      el(
        "td",
        {},
        w.is_deleted
          ? el("span", { class: "badge badge-deleted" }, `Удалён ${formatDate(w.deleted_at)}`)
          : el("span", { class: "badge badge-ok" }, "Активен")
      ),
      qtyCell(w.sku_count),
      qtyCell(w.physical_qty),
      qtyCell(w.available_qty),
      qtyCell(w.reserved_fbs_qty),
      el(
        "td",
        {},
        w.is_deleted
          ? w.available_qty > 0 &&
            el(
              "div",
              { class: "row-actions" },
              el("button", { type: "button", class: "btn btn-small btn-quiet", on: { click: () => evacuate(w) } }, "Вывезти")
            )
          : el(
            "div",
            { class: "row-actions" },
            el("button", { type: "button", class: "btn btn-small btn-quiet", on: { click: () => askRename(w) } }, "Переименовать"),
            el("button", { type: "button", class: "btn btn-small btn-quiet", on: { click: () => askDelete(w) } }, "Удалить")
          )
      )
    )
  );
  if (!rows.length) rows.push(el("tr", {}, el("td", { class: "empty", colspan: 7 }, "Складов пока нет.")));
  $("warehouses-body").replaceChildren(...rows);
}

/** Открывает форму перемещения с первым товаром, который ещё доступен на удалённом ФФ. */
function evacuate(warehouse) {
  for (const product of state.overview.products) {
    const row = product.stock.find((r) => r.warehouse_id === warehouse.id && r.available_qty > 0);
    if (row) {
      openAction("transfer", { product_id: product.id, from_warehouse_id: warehouse.id, qty: row.available_qty });
      return;
    }
  }
}

let warehouseKey = newKey();

async function addWarehouse(event) {
  event.preventDefault();
  const button = event.submitter || event.target.querySelector("button");
  const name = $("warehouse-name").value.trim();
  if (!name) return showError($("warehouse-error"), "Введите название ФФ.");
  button.disabled = true;
  try {
    await api("/api/warehouses", { method: "POST", body: { name }, key: warehouseKey });
    warehouseKey = newKey();
    $("warehouse-name").value = "";
    showError($("warehouse-error"), "");
    toast(`ФФ «${name}» добавлен`);
    await refresh();
  } catch (error) {
    if (error.body?.code === "idempotency_key_reused") warehouseKey = newKey();
    showError($("warehouse-error"), error.message);
  } finally {
    button.disabled = false;
  }
}

function askRename(warehouse) {
  openDialog({
    title: `Переименовать ФФ «${warehouse.name}»`,
    text: "Новое название появится в остатках и во всей истории операций.",
    input: warehouse.name,
    ok: "Переименовать",
    async run(name) {
      if (!name) throw new ApiError("Введите название ФФ.");
      await api(`/api/warehouses/${warehouse.id}`, { method: "PATCH", body: { name } });
      toast("ФФ переименован");
    },
  });
}

function askDelete(warehouse) {
  const left = warehouse.physical_qty;
  openDialog({
    title: `Удалить ФФ «${warehouse.name}»?`,
    text: left
      ? `На складе ${formatQty(left)} шт. товара. Остатки и история сохранятся с пометкой «удалён», новые приходы и резервы станут недоступны. Товар можно будет вывезти на активный ФФ.`
      : "Склад пуст. История операций сохранится.",
    ok: "Удалить ФФ",
    danger: true,
    async run() {
      await api(`/api/warehouses/${warehouse.id}`, { method: "DELETE" });
      toast(`ФФ «${warehouse.name}» удалён${left ? ", остатки сохранены" : ""}`);
    },
  });
}

/* ---------- диалог ---------- */

let dialogRun = null;

function openDialog({ title, text, input, ok, danger = false, run }) {
  $("dialog-title").textContent = title;
  $("dialog-text").textContent = text;
  $("dialog-input").hidden = input === undefined;
  $("dialog-input").value = input ?? "";
  $("dialog-ok").textContent = ok;
  $("dialog-ok").className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
  showError($("dialog-error"), "");
  dialogRun = run;
  $("dialog").showModal();
  if (input !== undefined) $("dialog-input").select();
  else $("dialog-cancel").focus();
}

async function submitDialog(event) {
  event.preventDefault();
  const button = $("dialog-ok");
  if (button.disabled) return;
  button.disabled = true;
  try {
    await dialogRun($("dialog-input").value.trim());
    $("dialog").close();
    await refresh();
  } catch (error) {
    showError($("dialog-error"), error.message);
  } finally {
    button.disabled = false;
  }
}

/* ---------- история ---------- */

function formatDate(iso, withTime = false) {
  return new Date(iso).toLocaleString("ru-RU", {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    ...(withTime ? { hour: "2-digit", minute: "2-digit" } : {}),
  });
}

function renderProductFilter() {
  const select = $("filter-product");
  const current = select.value;
  select.replaceChildren(
    el("option", { value: "" }, "Все товары"),
    ...state.overview.products.map((p) => el("option", { value: p.id, selected: String(p.id) === current }, `${p.sku} · ${p.name}`))
  );
}

async function loadHistory(append = false) {
  const request = ++state.historyRequest;
  const params = new URLSearchParams();
  if ($("filter-product").value) params.set("product_id", $("filter-product").value);
  if ($("filter-type").value) params.set("type", $("filter-type").value);
  if (append && state.historyNext) params.set("before_id", state.historyNext);
  try {
    const [page, ledger] = await Promise.all([api(`/api/operations?${params}`), api("/api/ledger/check")]);
    if (request !== state.historyRequest) return; // фильтр успели сменить
    state.history = append ? [...state.history, ...page.items] : page.items;
    state.historyNext = page.next_before_id;
    $("ledger-status").textContent = ledger.balanced ? "✓ Журнал сходится с остатками" : "Журнал не сходится с остатками!";
    $("ledger-status").classList.toggle("bad", !ledger.balanced);
    renderHistory();
  } catch (error) {
    toast(error.message, true);
  }
}

function renderHistory() {
  const rows = state.history.map((op) =>
    el(
      "tr",
      {},
      el("td", {}, formatDate(op.created_at, true)),
      el(
        "td",
        {},
        op.type_label,
        (op.document_label || op.comment) &&
          el("span", { class: "cell-note" }, [op.document_label, op.comment].filter(Boolean).join(" · "))
      ),
      el("td", {}, el("span", { class: "sku" }, op.sku), el("span", { class: "cell-note" }, op.product_name)),
      qtyCell(op.qty),
      el("td", {}, op.from_label),
      el("td", {}, op.to_label),
      el(
        "td",
        {},
        el(
          "span",
          { class: `badge ${{ in_transit: "badge-moving", reserved: "badge-moving", received: "badge-ok" }[op.status] || ""}` },
          op.status_label
        )
      ),
      el("td", {}, op.actor)
    )
  );
  if (!rows.length) rows.push(el("tr", {}, el("td", { class: "empty", colspan: 8 }, "Операций с такими условиями нет.")));
  $("history-body").replaceChildren(...rows);
  $("history-more").hidden = !state.historyNext;
}

/* ---------- запуск ---------- */

function switchTab(name) {
  if (state.tab === name) return;
  state.tab = name;
  document.querySelectorAll(".tab").forEach((tab) => {
    const selected = tab.dataset.tab === name;
    tab.setAttribute("aria-selected", String(selected));
    $(`panel-${tab.dataset.tab}`).hidden = !selected;
  });
  if (name === "history") loadHistory();
}

document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => switchTab(tab.dataset.tab)));
$("action-kinds").addEventListener("click", (event) => {
  const { kind } = event.target.dataset;
  if (!kind || !state.overview) return;
  state.kind = kind;
  state.formKey = newKey();
  renderForm();
});
$("action-form").addEventListener("submit", submitForm);
$("warehouse-form").addEventListener("submit", addWarehouse);
$("dialog-form").addEventListener("submit", submitDialog);
$("dialog-cancel").addEventListener("click", () => $("dialog").close());
$("stock-search").addEventListener("input", () => state.overview && renderStock());
$("filter-product").addEventListener("change", () => loadHistory());
$("filter-type").addEventListener("change", () => loadHistory());
$("history-more").addEventListener("click", () => loadHistory(true));
$("btn-reset").addEventListener("click", () =>
  openDialog({
    title: "Сбросить к тестовым данным?",
    text: "Все товары, склады, остатки и история будут удалены. Вместо них появятся ФФ «Север» и «Юг» с тестовым приходом.",
    ok: "Сбросить данные",
    danger: true,
    async run() {
      await api("/api/reset", { method: "POST", headers: { "X-Requested-With": "CheckStock" } });
      state.form = {};
      state.formKey = newKey();
      state.buttonKeys.clear();
      $("stock-search").value = $("filter-product").value = $("filter-type").value = "";
      toast("Тестовые данные восстановлены");
    },
  })
);
$("btn-theme").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  storage.set("checkstock-theme", next);
});
$("actor").value = storage.get("checkstock-actor");
$("actor").addEventListener("input", () => storage.set("checkstock-actor", $("actor").value.trim()));

refresh();
