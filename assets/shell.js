/* Renders the shared dashboard chrome so every page stays consistent. */
(function () {
  "use strict";
  const page = location.pathname.split("/").pop() || "home.html";
  const title = document.body.getAttribute("data-title") || "Dashboard";
  const subtitle = document.body.getAttribute("data-sub") || "";

  // Layer-friendly line icons; the glass disc behind them gives the 3D look.
  const ICONS = {
    overview: '<path d="M4 10.5 12 4l8 6.5V20a1 1 0 0 1-1 1h-4.5v-6h-5v6H5a1 1 0 0 1-1-1z"/>',
    groups: '<rect x="3.5" y="3.5" width="7" height="7" rx="2"/><rect x="13.5" y="3.5" width="7" height="7" rx="2"/><rect x="3.5" y="13.5" width="7" height="7" rx="2"/><rect x="13.5" y="13.5" width="7" height="7" rx="2"/>',
    channels: '<circle cx="12" cy="12" r="2.2"/><path d="M7.8 7.8a6 6 0 0 0 0 8.4M16.2 7.8a6 6 0 0 1 0 8.4M5 5a10 10 0 0 0 0 14M19 5a10 10 0 0 1 0 14"/>',
    joins: '<path d="M4 13v5a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-5"/><path d="M12 4v10M8 10l4 4 4-4"/>',
    reports: '<path d="M6 21V4M6 4h10l-2 4 2 4H6"/>',
    moderation: '<path d="M12 3 5 6v5c0 4.4 2.9 8.2 7 10 4.1-1.8 7-5.6 7-10V6z"/><path d="m9 12 2 2 4-4"/>',
    audit: '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="4"/><path d="M12 4v2M12 18v2M4 12h2M18 12h2"/>',
    profile: '<circle cx="12" cy="8.5" r="3.5"/><path d="M5 20a7 7 0 0 1 14 0"/>',
  };
  function iconMarkup(name) {
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
      'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" ' +
      'focusable="false">' + (ICONS[name] || ICONS.overview) + "</svg>";
  }

  const nav = [
    { group: "Operations" },
    { href: "home.html", icon: "overview", label: "Overview" },
    { href: "groups.html", icon: "groups", label: "Groups" },
    { href: "channels.html", icon: "channels", label: "Channels" },
    { href: "join-requests.html", icon: "joins", label: "Join requests" },
    { href: "reports.html", icon: "reports", label: "Reports" },
    { group: "Protection" },
    { href: "moderation.html", icon: "moderation", label: "Moderation" },
    { href: "admin.html", icon: "audit", label: "Security audit" },
    { group: "Account" },
    { href: "profile.html", icon: "profile", label: "Profile" },
  ];

  const links = nav.map(function (item) {
    if (item.group) return '<div class="nav-label">' + item.group + "</div>";
    return '<a href="' + item.href + '"><span class="ico" aria-hidden="true">' +
      iconMarkup(item.icon) + "</span><span>" + item.label + "</span></a>";
  }).join("");

  const sidebar = document.getElementById("sidebar");
  if (sidebar) {
    sidebar.innerHTML =
      '<div class="brand"><span class="brand-mark" aria-hidden="true">◈</span>' +
      "<span>GroupPilot</span></div>" +
      '<nav class="nav" aria-label="Primary">' + links + "</nav>" +
      '<div class="sidebar-footer">' +
      '<button class="btn btn-ghost btn-sm" type="button" data-theme-toggle>Toggle theme</button>' +
      '<button class="btn btn-ghost btn-sm" type="button" data-logout>Sign out</button>' +
      '<div class="small muted">Signed in as <span data-user-name>Operator</span></div>' +
      "</div>";
  }

  const topbar = document.getElementById("topbar");
  if (topbar) {
    topbar.innerHTML =
      '<div><h1 class="page-title">' + title + "</h1>" +
      (subtitle ? '<p class="page-sub">' + subtitle + "</p>" : "") + "</div>" +
      '<div class="topbar-actions">' +
      '<span class="badge badge-ok" title="Session verified by Telegram">Secure session</span>' +
      '<div class="avatar" data-user-initial aria-hidden="true">GP</div>' +
      "</div>";
  }

  const mobile = document.getElementById("mobileNav");
  if (mobile) {
    mobile.innerHTML = [
      ["home.html", "overview", "Home"],
      ["groups.html", "groups", "Groups"],
      ["channels.html", "channels", "Channels"],
      ["moderation.html", "moderation", "Mods"],
      ["reports.html", "reports", "Reports"],
      ["profile.html", "profile", "Profile"],
    ].map(function (item) {
      return '<a href="' + item[0] + '"><span class="ico" aria-hidden="true">' +
        iconMarkup(item[1]) + "</span><span>" + item[2] + "</span></a>";
    }).join("");
  }
})();
