// The light/dark button. The system's setting decides until the reader presses it; the choice is
// kept in this browser when it allows that. Loaded in <head>, before the page paints.
(function () {
  "use strict";
  var KEY = "diaktoros-theme";
  var root = document.documentElement;
  var system = window.matchMedia("(prefers-color-scheme: dark)");

  function saved() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }

  function dark() {
    return root.dataset.theme ? root.dataset.theme === "dark" : system.matches;
  }

  // A <picture> follows the system only, so a chosen theme rewrites its dark source's media.
  function show() {
    document.querySelectorAll("picture source[data-dark]").forEach(function (source) {
      source.media = !root.dataset.theme ? "(prefers-color-scheme: dark)" : dark() ? "all" : "not all";
    });
    var button = document.getElementById("theme-toggle");
    if (!button) return;
    button.hidden = false;
    button.setAttribute("aria-label", dark() ? "Switch to light theme" : "Switch to dark theme");
  }

  var choice = saved();
  if (choice === "light" || choice === "dark") root.dataset.theme = choice;

  document.addEventListener("DOMContentLoaded", function () {
    show();
    system.addEventListener("change", show);
    var button = document.getElementById("theme-toggle");
    if (button) button.addEventListener("click", function () {
      root.dataset.theme = dark() ? "light" : "dark";
      try { localStorage.setItem(KEY, root.dataset.theme); } catch (e) { /* this visit only */ }
      show();
    });
  });
}());
