/* Renders the shared dashboard chrome so every page stays consistent. */
(function () {
  "use strict";
  const page = location.pathname.split("/").pop() || "home.html";
  const title = document.body.getAttribute("data-title") || "Dashboard";
  const subtitle = document.body.getAttribute("data-sub") || "";

  const nav = [
    { group: "Operations" },
    { href: "home.html", icon: "◈", label: "Overview" },
    { href: "groups.html", icon: "▤", label: "Groups" },
    { href: "channels.html", icon: "◫", label: "Channels" },
    { href: "join-requests.html", icon: "⇥", label: "Join requests" },
    { href: "reports.html", icon: "⚑", label: "Reports" },
    { group: "Protection" },
    { href: "moderation.html", icon: "⛊", label: "Moderation" },
    { href: "admin.html", icon: "◎", label: "Security audit" },
    { group: "Account" },
    { href: "profile.html", icon: "◉", label: "Profile" },
  ];

  const links = nav.map(function (item) {
    if (item.group) return '<div class="nav-label">' + item.group + "</div>";
    return '<a href="' + item.href + '"><span class="ico" aria-hidden="true">' +
      item.icon + "</span><span>" + item.label + "</span></a>";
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
      ["home.html", "◈", "Home"],
      ["groups.html", "▤", "Groups"],
      ["channels.html", "◫", "Channels"],
      ["moderation.html", "⛊", "Mods"],
      ["reports.html", "⚑", "Reports"],
      ["profile.html", "◉", "Profile"],
    ].map(function (item) {
      return '<a href="' + item[0] + '"><span class="ico" aria-hidden="true">' +
        item[1] + "</span><span>" + item[2] + "</span></a>";
    }).join("");
  }
})();
