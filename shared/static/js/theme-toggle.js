//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

(function () {
  const STORAGE_KEY = "noca-theme";
  const THEME_LIGHT = "light";
  const THEME_DARK = "dark";
  const DEFAULT_THEME = THEME_LIGHT;

  function getTheme() {
    return localStorage.getItem(STORAGE_KEY) || DEFAULT_THEME;
  }

  function setTheme(theme) {
    localStorage.setItem(STORAGE_KEY, theme);
    document.documentElement.setAttribute("data-bs-theme", theme);
    document.documentElement.style.colorScheme = theme;
  }

  function applyTheme() {
    setTheme(getTheme());
  }

  function toggleTheme() {
    const current = getTheme();
    setTheme(current === THEME_LIGHT ? THEME_DARK : THEME_LIGHT);
    updateToggleButton();
  }

  function updateToggleButton() {
    const btn = document.getElementById("theme-toggle-btn");
    if (!btn) return;
    const isDark = getTheme() === THEME_DARK;
    const actionLabel = isDark ? "Switch to light mode" : "Switch to dark mode";
    if (!btn.hasAttribute("data-theme-toggle-static-icons")) {
      btn.innerHTML = isDark
        ? '<i class="material-symbols-outlined" aria-hidden="true">light_mode</i>'
        : '<i class="material-symbols-outlined" aria-hidden="true">dark_mode</i>';
    }
    btn.setAttribute("aria-label", actionLabel);
    btn.setAttribute("title", actionLabel);
  }

  document.addEventListener("DOMContentLoaded", function () {
    applyTheme();
    updateToggleButton();

    const btn = document.getElementById("theme-toggle-btn");
    if (btn) {
      btn.addEventListener("click", toggleTheme);
    }
  });
})();
