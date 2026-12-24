import { InteractionRequiredAuthError, PublicClientApplication } from "@azure/msal-browser";
import { normalizeCallerPhone, normalizeOriginalPhone } from "./phone.mjs";

const byId = (id) => document.getElementById(id);
const callerForm = byId("caller-form");
const orderForm = byId("order-form");
const callerSelect = orderForm.elements.namedItem("callerPhone");
const orderIdInput = orderForm.elements.namedItem("woId");
const originalPhoneInput = callerForm.elements.namedItem("originalPhone");
const callerPhoneInput = callerForm.elements.namedItem("callerPhone");
let originalOrder = null;
let auth = null;
let config;

function message(text) {
  byId("message").textContent = text;
}

function run(action) {
  return async (event) => {
    event.preventDefault();
    try {
      await action();
    } catch (error) {
      message(error instanceof Error ? error.message : "Operation failed.");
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
      ? "Conflict or maintenance in progress. Reconcile or retry the same operation."
      : response.status === 503
        ? "Storage unavailable or outcome unknown. Reconcile before retrying."
        : response.status === 404
          ? "Record not found. Refresh and check your selection."
          : response.status === 401 || response.status === 403
            ? "Access denied. Check your sign-in, role and consent."
            : `Request failed (${response.status}). Check the submitted values.`;
    throw new Error(detail);
  }
  return response.status === 204 ? null : response.json();
}

function button(label, action) {
  const element = document.createElement("button");
  element.type = "button";
  element.textContent = label;
  element.addEventListener("click", run(action));
  return element;
}

function resetCaller() {
  callerForm.reset();
  originalPhoneInput.setCustomValidity("");
  callerPhoneInput.setCustomValidity("");
}

function validPhone(input, normalize) {
  try {
    const value = normalize(input.value);
    input.setCustomValidity("");
    return value;
  } catch (error) {
    input.setCustomValidity(error instanceof Error ? error.message : "Invalid phone number.");
    input.reportValidity();
    throw error;
  }
}

for (const input of [originalPhoneInput, callerPhoneInput]) {
  input.addEventListener("input", () => input.setCustomValidity(""));
}

function resetOrder() {
  originalOrder = null;
  orderForm.reset();
  callerSelect.disabled = false;
  orderIdInput.disabled = false;
  orderIdInput.value = `OP-${crypto.randomUUID()}`;
}

function formValues(form) {
  return Object.fromEntries([...new FormData(form)].filter(([, value]) => value !== ""));
}

async function refresh() {
  const [callers, orders] = await Promise.all([request("/api/callers"), request("/api/work-orders")]);
  const callerList = byId("callers");
  const orderList = byId("orders");
  callerList.replaceChildren();
  orderList.replaceChildren();
  const selected = callerSelect.value;
  callerSelect.replaceChildren();
  for (const caller of callers) {
    const option = document.createElement("option");
    option.value = caller.callerPhone;
    option.textContent = `${caller.caller} — ${caller.callerPhone} (${caller.unit})`;
    callerSelect.append(option);
    const item = document.createElement("li");
    item.append(document.createTextNode(option.textContent));
    item.append(button("Edit", () => {
      resetCaller();
      callerForm.elements.namedItem("originalPhone").value = caller.callerPhone;
      for (const [key, value] of Object.entries(caller)) {
        const field = callerForm.elements.namedItem(key);
        if (field) field.value = value;
      }
      message(`Editing caller ${caller.callerPhone}.`);
    }));
    item.append(button("Delete", async () => {
      if (!confirm("Delete this caller and all linked work orders?")) return;
      await request(`/api/callers/${encodeURIComponent(caller.callerPhone)}`, "DELETE");
      resetCaller();
      await refresh();
      message("Caller and linked work orders deleted.");
    }));
    callerList.append(item);
  }
  if ([...callerSelect.options].some((option) => option.value === selected)) {
    callerSelect.value = selected;
  }
  for (const order of orders) {
    const item = document.createElement("li");
    item.append(document.createTextNode(
      `${order.woId} — ${order.status} — ${order.description} (${order.callerPhone})`,
    ));
    item.append(button("Edit", () => {
      originalOrder = order.woId;
      callerSelect.value = order.callerPhone;
      callerSelect.disabled = true;
      orderIdInput.value = order.woId;
      orderIdInput.disabled = true;
      orderForm.elements.namedItem("description").value = order.description;
      orderForm.elements.namedItem("status").value = order.status;
      message(`Editing work order ${order.woId}.`);
    }));
    item.append(button("Delete", async () => {
      if (!confirm("Delete this work order? Its ID cannot be reused.")) return;
      await request(`/api/work-orders/${encodeURIComponent(order.woId)}`, "DELETE");
      resetOrder();
      await refresh();
      message("Work order deleted.");
    }));
    orderList.append(item);
  }
}

callerForm.addEventListener("submit", run(async () => {
  const values = formValues(callerForm);
  const phone = validPhone(originalPhoneInput, normalizeOriginalPhone);
  values.callerPhone = validPhone(callerPhoneInput, (value) => normalizeCallerPhone(value, phone));
  delete values.originalPhone;
  await request(phone ? `/api/callers/${encodeURIComponent(phone)}` : "/api/callers",
    phone ? "PUT" : "POST", values);
  resetCaller();
  await refresh();
  message("Caller saved.");
}));
orderForm.addEventListener("submit", run(async () => {
  const data = formValues(orderForm);
  if (originalOrder) {
    await request(`/api/work-orders/${encodeURIComponent(originalOrder)}`, "PUT", {
      description: data.description, status: data.status,
    });
  } else {
    const phone = data.callerPhone;
    delete data.callerPhone;
    await request(`/api/callers/${encodeURIComponent(phone)}/work-orders`, "POST", data);
  }
  resetOrder();
  await refresh();
  message("Work order saved.");
}));
byId("caller-new").addEventListener("click", resetCaller);
byId("caller-recover").addEventListener("click", run(async () => {
  const value = prompt("Enter the original stored phone number, including its country code if shown.");
  if (value === null) return;
  const phone = normalizeOriginalPhone(value);
  if (!phone) throw new Error("Enter the original stored phone number to recover an operation.");
  originalPhoneInput.value = phone;
  originalPhoneInput.setCustomValidity("");
  message("Re-enter the same changes and save, or retry deletion.");
}));
byId("caller-delete").addEventListener("click", run(async () => {
  const phone = validPhone(originalPhoneInput, normalizeOriginalPhone);
  if (!phone) throw new Error("Select a caller to delete, or use the recovery action.");
  if (!confirm("Delete this caller and all linked work orders?")) return;
  await request(`/api/callers/${encodeURIComponent(phone)}`, "DELETE");
  resetCaller();
  await refresh();
  message("Caller and linked work orders deleted.");
}));
byId("order-new").addEventListener("click", resetOrder);
byId("refresh").addEventListener("click", run(async () => {
  await refresh();
  message("Records refreshed.");
}));
byId("arm").addEventListener("click", run(async () => {
  if (!confirm("Arm a new session? Do this only after the previous call and requests have ended."))
    return;
  await request("/api/session/arm", "POST", { minutes: 15 });
  message("Session armed for 15 minutes.");
}));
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
    if (!account) {
      message("Sign in to manage records.");
      return;
    }
  } else if (config.authMode === "disabled") {
    byId("signin").hidden = true;
    message("Local-only authentication bypass is active.");
  } else {
    throw new Error("Unsupported operator authentication configuration.");
  }
  resetOrder();
  await refresh();
}

start().catch((error) => message(error instanceof Error ? error.message : "Initialization failed."));
