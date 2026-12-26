// The launch page's moving parts: the compass, the case study's compass, the seat tabs on small
// screens, the copy buttons and the share bar. The page reads whole without this file; every
// control it needs starts hidden and is shown here.
(function () {
  "use strict";
  function all(selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  }

  // The hero's compass steps through PR #1624. The steps' words are in the HTML.
  function compass() {
    var dial = document.getElementById("hero-dial");
    var steps = all("#dial-steps > li");
    var ticks = document.getElementById("dial-ticks");
    var play = document.getElementById("dial-play");
    var still = window.matchMedia("(prefers-reduced-motion: reduce)");
    var at = 0;
    var running = !still.matches;

    function show(next) {
      at = next % steps.length;
      steps.forEach(function (step, i) { step.hidden = i !== at; });
      all("button", ticks).forEach(function (tick, i) {
        if (i === at) tick.setAttribute("aria-current", "step");
        else tick.removeAttribute("aria-current");
      });
      dial.dataset.seat = steps[at].dataset.seat;
    }

    function run(on) {
      running = on;
      play.textContent = on ? "Pause" : "Play";
    }

    steps.forEach(function (step, i) {
      var tick = document.createElement("button");
      tick.type = "button";
      tick.setAttribute("aria-label", "Step " + (i + 1) + ": " + step.querySelector("strong").textContent);
      tick.addEventListener("click", function () { run(false); show(i); });
      ticks.appendChild(tick);
    });
    play.addEventListener("click", function () { run(!running); });
    still.addEventListener("change", function () { if (still.matches) run(false); });
    setInterval(function () { if (running && !document.hidden) show(at + 1); }, 4200);
    run(running);
    show(0);
    document.getElementById("dial-bar").hidden = false;
  }

  // The case study's compass points at the seat whose entry is at reading height.
  function follow() {
    var dial = document.getElementById("case-dial");
    if (typeof IntersectionObserver === "undefined") return;
    var seen = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) dial.dataset.seat = entry.target.dataset.seat;
      });
    }, { rootMargin: "-38% 0px -61% 0px" });
    all("#case-steps > li").forEach(function (step) { seen.observe(step); });
  }

  function seats() {
    var tabs = document.getElementById("seat-tabs");
    var cards = all("#seats > .seat");
    function show(seat) {
      cards.forEach(function (card) { card.classList.toggle("shown", card.dataset.seat === seat); });
      all("button", tabs).forEach(function (tab) {
        tab.setAttribute("aria-pressed", String(tab.dataset.seat === seat));
      });
    }
    all("button", tabs).forEach(function (tab) {
      tab.addEventListener("click", function () { show(tab.dataset.seat); });
    });
    show(cards[0].dataset.seat);
    document.getElementById("seats").classList.add("one-at-a-time");
    tabs.hidden = false;
  }

  function copies() {
    if (!navigator.clipboard) return;
    all("button[data-copy]").forEach(function (button) {
      var label = button.textContent;
      button.hidden = false;
      button.addEventListener("click", function () {
        var text = document.getElementById(button.dataset.copy).textContent;
        navigator.clipboard.writeText(text).then(function () { return "Copied"; }, function () {
          return "Copy failed";
        }).then(function (said) {
          button.textContent = said;
          setTimeout(function () { button.textContent = label; }, 1800);
        });
      });
    });
  }

  // The bar is the share the page shows, whatever snapshot wrote it.
  function share() {
    var bar = document.getElementById("share-bar");
    var shown = /^(\d+(?:\.\d+)?)%$/.exec(document.querySelector('[data-site="loop_share"]').textContent);
    if (!shown) return;
    bar.firstElementChild.style.width = Math.min(100, Number(shown[1])) + "%";
    bar.hidden = false;
  }

  [compass, follow, seats, copies, share].forEach(function (part) {
    try { part(); } catch (e) { console.error(e); }     // one part's failure leaves the others
  });
}());
