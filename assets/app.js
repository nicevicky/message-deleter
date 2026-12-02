/* GroupPilot dashboard client.
 * No database keys live here. Authentication is a Telegram-WebApp-verified
 * HMAC session issued by /api/auth/telegram and kept in sessionStorage.
 */
(function () {
  "use strict";

  const TOKEN_KEY = "gp_session";
  const USER_KEY = "gp_user";
  const THEME_KEY = "gp_theme";
  const tg = window.Telegram && window.Telegram.WebApp;

  function token() { return sessionStorage.getItem(TOKEN_KEY) || ""; }
  function user() {
    try { return JSON.parse(sessionStorage.getItem(USER_KEY) || "null"); }
    catch (_) { return null; }
  }

  function toast(message, kind) {
    let stack = document.querySelector(".toast-stack");
    if (!stack) {
      stack = document.createElement("div");
      stack.className = "toast-stack";
      stack.setAttribute("role", "status");
      stack.setAttribute("aria-live", "polite");
      document.body.appendChild(stack);
    }
    const el = document.createElement("div");
    el.className = "toast" + (kind ? " " + kind : "");
    el.textContent = String(message);
    stack.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function api(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    opts.headers = Object.assign({ "Accept": "application/json" }, opts.headers);
    if (opts.body && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const session = token();
    if (session) opts.headers["Authorization"] = "Bearer " + session;
    const response = await fetch(path, opts);
    let data = null;
    try { data = await response.json(); } catch (_) { /* empty body */ }
    if (response.status === 401) {
      sessionStorage.removeItem(TOKEN_KEY);
      sessionStorage.removeItem(USER_KEY);
      throw new Error((data && data.detail) || "Session expired. Reopen the app.");
    }
    if (!response.ok) {
      throw new Error((data && data.detail) || ("Request failed (" + response.status + ")"));
    }
    return data;
  }

  async function login() {
    if (!tg || !tg.initData) {
      throw new Error("Open this dashboard from inside Telegram so your identity can be verified.");
    }
    tg.ready();
    tg.expand();
    const data = await api("/api/auth/telegram", {
      method: "POST",
      body: { initData: tg.initData },
    });
    sessionStorage.setItem(TOKEN_KEY, data.token);
    sessionStorage.setItem(USER_KEY, JSON.stringify(data.user));
    return data.user;
  }

  async function requireAuth() {
    if (token() && user()) return user();
    try {
      return await login();
    } catch (error) {
      sessionStorage.removeItem(TOKEN_KEY);
      sessionStorage.removeItem(USER_KEY);
      throw error;
    }
  }

  function logout() {
    sessionStorage.removeItem(TOKEN_KEY);
    sessionStorage.removeItem(USER_KEY);
    location.href = "index.html";
  }

  function theme() {
    const saved = localStorage.getItem(THEME_KEY);
    const preferred = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", saved || preferred);
  }

  function toggleTheme() {
    const current = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", current);
    localStorage.setItem(THEME_KEY, current);
  }

  function escape(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
      return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch];
    });
  }

  function fmtNumber(value) {
    return new Intl.NumberFormat().format(Number(value || 0));
  }

  function fmtDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (isNaN(date.getTime())) return String(value);
    return date.toLocaleString(undefined, {
      month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
    });
  }

  function skeleton(container, count) {
    if (!container) return;
    container.innerHTML = Array.from({ length: count || 3 })
      .map(() => '<div class="skeleton block"></div>').join("");
  }

  function empty(container, message, mark) {
    if (!container) return;
    container.innerHTML =
      '<div class="empty"><span class="empty-mark">' + (mark || "◌") + "</span>" +
      escape(message || "Nothing here yet") + "</div>";
  }

  function confirmDialog(title, message, confirmLabel) {
    return new Promise(function (resolve) {
      const dialog = document.createElement("dialog");
      dialog.className = "modal";
      dialog.innerHTML =
        '<div class="modal-body"><h2 class="modal-title">' + escape(title) + "</h2>" +
        '<p class="muted small" style="margin:0">' + escape(message) + "</p></div>" +
        '<div class="modal-actions"><button class="btn btn-ghost" data-act="cancel">Cancel</button>' +
        '<button class="btn btn-danger" data-act="ok">' + escape(confirmLabel || "Confirm") + "</button></div>";
      document.body.appendChild(dialog);
      dialog.addEventListener("click", function (event) {
        const act = event.target.getAttribute("data-act");
        if (act === "ok") { dialog.close(); dialog.remove(); resolve(true); }
        if (act === "cancel") { dialog.close(); dialog.remove(); resolve(false); }
      });
      dialog.addEventListener("cancel", function () {
        dialog.remove(); resolve(false);
      });
      dialog.showModal();
    });
  }

  function initShell() {
    theme();
    const path = location.pathname.split("/").pop() || "home.html";
    document.querySelectorAll(".nav a, .mobile-nav a").forEach(function (link) {
      const href = link.getAttribute("href");
      if (href && href.split("?")[0] === path) link.classList.add("active");
    });
    const current = user();
    const displayName = (current && (current.first_name || current.username)) || "Operator";
    document.querySelectorAll("[data-user-name]").forEach(function (el) {
      el.textContent = displayName;
    });
    document.querySelectorAll("[data-user-initial]").forEach(function (el) {
      el.textContent = displayName.slice(0, 2).toUpperCase();
    });
    document.querySelectorAll("[data-theme-toggle]").forEach(function (btn) {
      btn.addEventListener("click", toggleTheme);
    });
    document.querySelectorAll("[data-logout]").forEach(function (btn) {
      btn.addEventListener("click", logout);
    });
    if (tg) { try { tg.ready(); tg.expand(); } catch (_) {} }
  }

  window.GP = {
    api: api,
    login: login,
    logout: logout,
    requireAuth: requireAuth,
    initShell: initShell,
    toast: toast,
    confirm: confirmDialog,
    escape: escape,
    fmtNumber: fmtNumber,
    fmtDate: fmtDate,
    skeleton: skeleton,
    empty: empty,
    token: token,
    user: user,
    theme: theme,
    themeToggle: toggleTheme,
  };
})();
