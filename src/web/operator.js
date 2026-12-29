import { InteractionRequiredAuthError, PublicClientApplication } from "@azure/msal-browser";
import { normalizeCallerPhone } from "./phone.mjs";

const byId = (id) => document.getElementById(id);
const customerDialog = byId("customer-dialog");
const orderDialog = byId("order-dialog");
const customerForm = byId("customer-form");
const orderForm = byId("order-form");
const customerPhoneInput = customerForm.elements.namedItem("callerPhone");
const customerSelect = orderForm.elements.namedItem("callerPhone");
const orderIdInput = orderForm.elements.namedItem("woId");
const statusSelect = orderForm.elements.namedItem("status");
const statusLabels = new Map([...statusSelect.options].map((option) => [option.value, option.text]));
const VIEWS = ["customers", "work-orders"];
// The record being edited; null while creating one.
let originalPhone = null;
let originalOrder = null;
let customers = [];
let orders = [];
let ready = false;
let auth = null;
let config;

function message(text) {
  byId("message").textContent = text;
}

function errorText(error) {
  return error instanceof Error ? error.message : "Operation failed.";
}

function run(action, report = message) {
  return async (event) => {
    event.preventDefault();
    try {
      await action();
    } catch (error) {
      report(errorText(error));
    }
  };
}

async function token() {
  if (!auth) return null;
  const account = auth.getActiveAccount();
  if (!account) throw new Error("Sign in before using the operator API.");
  try {
    return (await auth.acquireTokenSilent({ account, scopes: [config.scope] })).accessToken;
  } catch (error) {
    if (error instanceof InteractionRequiredAuthError) {
      await auth.acquireTokenRedirect({ account, scopes: [config.scope] });
      throw new Error("Sign-in is required; returning to the identity provider.");
    }
    throw error;
  }
}

async function request(path, method = "GET", data) {
  const accessToken = await token();
  const headers = {};
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  if (data !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method, headers, body: data === undefined ? undefined : JSON.stringify(data), cache: "no-store",
  });
  if (!response.ok) {
    const detail = response.status === 409
      ? "Conflict or maintenance in progress. Retry the same change."
      : response.status === 503
        ? "Storage unavailable or outcome unknown. Retry the same change."
        : response.status === 404
          ? "Record not found. Reload the page."
          : response.status === 401 || response.status === 403
            ? "Access denied. Check your sign-in, role and consent."
            : `Request failed (${response.status}). Check the submitted values.`;
    throw new Error(detail);
  }
  return response.status === 204 ? null : response.json();
}

function formatPhone(phone) {
  const match = /^1(\d{3})(\d{3})(\d{4})$/.exec(phone);
  return match ? `+1 ${match[1]}-${match[2]}-${match[3]}` : `+${phone}`;
}

function formatDate(value) {
  return value
    ? new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })
    : "—";
}

function cell(content, className = "") {
  const element = document.createElement("td");
  element.className = className;
  element.append(content);
  return element;
}

function row(...cells) {
  const element = document.createElement("tr");
  element.append(...cells);
  return element;
}

function button(label, className, action) {
  const element = document.createElement("button");
  element.type = "button";
  element.className = className;
  element.textContent = label;
  element.addEventListener("click", run(action));
  return element;
}

function renderRows(body, rows, emptyText) {
  if (!rows.length) {
    const empty = cell(emptyText, "empty");
    empty.colSpan = body.closest("table").tHead.rows[0].cells.length;
    rows = [row(empty)];
  }
  body.replaceChildren(...rows);
}

function customerName(phone) {
  return customers.find((customer) => customer.callerPhone === phone)?.caller ?? formatPhone(phone);
}

function render() {
  renderRows(byId("customer-rows"), customers.map((customer) => {
    const phone = customer.callerPhone;
    return row(
      cell(button(customer.caller, "link", () => openCustomer(customer))),
      cell(formatPhone(phone), "nowrap"),
      cell(customer.unit),
      cell([customer.streetNumber, customer.streetName].filter(Boolean).join(" ") || "—"),
      cell(customer.municipality || "—"),
      cell(String(orders.filter((order) => order.callerPhone === phone).length)),
      cell(button("Delete", "danger", async () => {
        if (!confirm(`Delete ${customer.caller} and all of their work orders?`)) return;
        await request(`/api/callers/${encodeURIComponent(phone)}`, "DELETE");
        await refresh();
        message("Customer and linked work orders deleted.");
      })),
    );
  }), "No customers yet.");

  const newestFirst = [...orders].sort(
    (a, b) => (b.createdAt ?? "").localeCompare(a.createdAt ?? ""),
  );
  renderRows(byId("order-rows"), newestFirst.map((order) => row(
    cell(button(order.woId, "link", () => openOrder(order)), "nowrap"),
    cell(customerName(order.callerPhone)),
    cell(order.description, "wrap"),
    cell(statusLabels.get(order.status) ?? order.status),
    cell(formatDate(order.createdAt)),
    cell(formatDate(order.updatedAt)),
    cell(order.notes || "—", "wrap"),
    cell(button("Delete", "danger", async () => {
      if (!confirm(`Delete work order ${order.woId}? Its ID cannot be reused.`)) return;
      await request(`/api/work-orders/${encodeURIComponent(order.woId)}`, "DELETE");
      await refresh();
      message("Work order deleted.");
    })),
  )), "No work orders yet.");
}

async function refresh() {
  [customers, orders] = await Promise.all([
    request("/api/callers"), request("/api/work-orders"),
  ]);
  render();
}

function openDialog(dialog, title) {
  dialog.querySelector("h2").textContent = title;
  dialog.querySelector(".error").textContent = "";
  message("");
  dialog.showModal();
}

function openCustomer(customer) {
  originalPhone = customer?.callerPhone ?? null;
  customerForm.reset();
  customerPhoneInput.setCustomValidity("");
  for (const [key, value] of Object.entries(customer ?? {})) {
    const field = customerForm.elements.namedItem(key);
    if (field) field.value = value;
  }
  openDialog(customerDialog, customer ? "Edit customer" : "New customer");
}

function openOrder(order) {
  if (!order && !customers.length) {
    message("Add a customer before creating a work order.");
    return;
  }
  originalOrder = order?.woId ?? null;
  orderForm.reset();
  customerSelect.replaceChildren(...customers.map((customer) => new Option(
    `${customer.caller} — ${formatPhone(customer.callerPhone)} (${customer.unit})`,
    customer.callerPhone,
  )));
  customerSelect.disabled = Boolean(order);
  // Read-only fields skip pattern validation, so older non-8-digit IDs stay editable.
  orderIdInput.readOnly = Boolean(order);
  statusSelect.querySelector("[data-stored]")?.remove();
  if (order) {
    customerSelect.value = order.callerPhone;
    // Keep an unlisted stored status rather than silently changing it on save.
    if (!statusLabels.has(order.status)) {
      const stored = new Option(order.status, order.status);
      stored.dataset.stored = "";
      statusSelect.append(stored);
    }
    for (const key of ["woId", "description", "status", "notes"]) {
      orderForm.elements.namedItem(key).value = order[key];
    }
  } else {
    const [random] = crypto.getRandomValues(new Uint32Array(1));
    orderIdInput.value = String(10_000_000 + (random % 90_000_000));
    statusSelect.value = "RECEPCIONADO";
  }
  openDialog(orderDialog, order ? "Edit work order" : "New work order");
}

function formValues(form) {
  return Object.fromEntries([...new FormData(form)].filter(([, value]) => value !== ""));
}

// A failed save leaves the dialog open so the same change can be retried.
function onSave(form, dialog, success, save) {
  const submit = form.querySelector('[type="submit"]');
  const error = form.querySelector(".error");
  form.addEventListener("submit", run(async () => {
    error.textContent = "";
    submit.disabled = true;
    try {
      await save();
    } finally {
      submit.disabled = false;
    }
    dialog.close();
    await refresh();
    message(success);
  }, (text) => {
    if (dialog.open) error.textContent = text;
    else message(text);
  }));
}

onSave(customerForm, customerDialog, "Customer saved.", async () => {
  const values = formValues(customerForm);
  try {
    values.callerPhone = normalizeCallerPhone(customerPhoneInput.value, originalPhone ?? "");
  } catch (error) {
    customerPhoneInput.setCustomValidity(errorText(error));
    customerPhoneInput.reportValidity();
    throw error;
  }
  await request(
    originalPhone ? `/api/callers/${encodeURIComponent(originalPhone)}` : "/api/callers",
    originalPhone ? "PUT" : "POST", values,
  );
});

onSave(orderForm, orderDialog, "Work order saved.", async () => {
  const data = formValues(orderForm);
  if (originalOrder) {
    await request(`/api/work-orders/${encodeURIComponent(originalOrder)}`, "PUT", {
      description: data.description, status: data.status, notes: data.notes ?? "",
    });
  } else {
    const phone = data.callerPhone;
    delete data.callerPhone;
    await request(`/api/callers/${encodeURIComponent(phone)}/work-orders`, "POST", data);
  }
});

function showView() {
  const current = VIEWS.includes(location.hash.slice(1)) ? location.hash.slice(1) : VIEWS[0];
  for (const view of VIEWS) byId(view).hidden = !ready || view !== current;
  for (const link of document.querySelectorAll("nav a")) {
    if (link.hash === `#${current}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

// Calls create work orders in the background, so reload whenever the operator looks again.
function reload() {
  if (ready) refresh().catch((error) => message(errorText(error)));
}

customerPhoneInput.addEventListener("input", () => customerPhoneInput.setCustomValidity(""));
byId("customer-new").addEventListener("click", () => openCustomer(null));
byId("order-new").addEventListener("click", () => openOrder(null));
for (const close of document.querySelectorAll("[data-close]")) {
  close.addEventListener("click", () => close.closest("dialog").close());
}
window.addEventListener("hashchange", () => {
  message("");
  showView();
  reload();
});
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") reload();
});
byId("signin").addEventListener("click", run(async () => {
  await auth.loginRedirect({ scopes: [config.scope] });
}));
byId("signout").addEventListener("click", run(async () => {
  await auth.logoutRedirect({ account: auth.getActiveAccount() });
}));

async function start() {
  const response = await fetch("/operator/config", { cache: "no-store" });
  if (!response.ok) throw new Error("Operator configuration is unavailable.");
  config = await response.json();
  if (config.authMode === "entra") {
    auth = new PublicClientApplication({
      auth: {
        clientId: config.clientId,
        authority: `https://login.microsoftonline.com/${config.tenantId}`,
        redirectUri: `${location.origin}/operator`,
      },
      cache: { cacheLocation: "sessionStorage" },
    });
    await auth.initialize();
    const result = await auth.handleRedirectPromise();
    const account = result?.account ?? auth.getAllAccounts()[0];
    if (account) auth.setActiveAccount(account);
    byId("signin").hidden = Boolean(account);
    byId("signout").hidden = !account;
    byId("user").textContent = account?.name || account?.username || "";
    if (!account) {
      message("Sign in to manage records.");
      return;
    }
  } else if (config.authMode === "disabled") {
    byId("user").textContent = "Local operator";
  } else {
    throw new Error("Unsupported operator authentication configuration.");
  }
  ready = true;
  showView();
  await refresh();
}

start().catch((error) => message(errorText(error)));
