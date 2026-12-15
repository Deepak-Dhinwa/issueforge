// IssueForge dashboard: the only script. No dependencies.
(function () {
  "use strict";

  // ── theme toggle (the initial theme is set inline in <head>) ──────────────
  document.addEventListener("click", function (e) {
    var t = e.target.closest("[data-theme-toggle]");
    if (!t) return;
    var root = document.documentElement;
    var dark = root.dataset.theme
      ? root.dataset.theme === "dark"
      : window.matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    try { localStorage.setItem("issueforge-theme", root.dataset.theme); } catch (_) {}
  });

  // ── whole table rows act as links ─────────────────────────────────────────
  document.addEventListener("click", function (e) {
    var row = e.target.closest("tr[data-href]");
    if (!row || e.target.closest("a, button")) return;
    if (e.metaKey || e.ctrlKey) { window.open(row.dataset.href, "_blank"); return; }
    window.location = row.dataset.href;
  });

  // ── chart tooltips: one per bar column ────────────────────────────────────
  function bindCharts(scope) {
    scope.querySelectorAll(".chart").forEach(function (chart) {
      if (chart.dataset.bound) return;
      chart.dataset.bound = "1";
      var tip = chart.querySelector(".tooltip");
      if (!tip) return;
      chart.querySelectorAll("g.col").forEach(function (col) {
        function show() {
          var box = chart.getBoundingClientRect();
          var r = col.querySelector(".hit").getBoundingClientRect();
          tip.innerHTML = "<b></b>";
          tip.firstChild.textContent = col.dataset.day;
          [["Runs", col.dataset.runs], ["PRs opened", col.dataset.prs], ["Spend", col.dataset.cost]]
            .forEach(function (kv) {
              var row = document.createElement("div");
              row.className = "row";
              var a = document.createElement("span"); a.textContent = kv[0];
              var b = document.createElement("span"); b.textContent = kv[1];
              row.appendChild(a); row.appendChild(b); tip.appendChild(row);
            });
          tip.style.left = (r.left - box.left + r.width / 2) + "px";
          tip.style.top = (r.top - box.top + Number(col.dataset.top || 0)) + "px";
          tip.hidden = false;
        }
        col.addEventListener("mouseenter", show);
        col.addEventListener("focus", show);
        col.addEventListener("mouseleave", function () { tip.hidden = true; });
        col.addEventListener("blur", function () { tip.hidden = true; });
      });
    });
  }
  bindCharts(document);

  // ── live refresh: re-fetch the page's live region while a run is active ───
  var region = document.querySelector("[data-live-region]");
  if (region) {
    var every = Number(region.dataset.interval || 3000);
    var openDetails = function () {
      return Array.prototype.map.call(region.querySelectorAll("details[open][id]"),
        function (d) { return d.id; });
    };
    var tick = function () {
      if (region.dataset.live !== "true") return;
      if (document.hidden) { setTimeout(tick, every); return; }
      var url = new URL(window.location.href);
      url.searchParams.set("partial", "1");
      fetch(url.toString(), { credentials: "same-origin", headers: { "Accept": "text/html" } })
        .then(function (r) {
          if (r.redirected || r.status === 401) { window.location.reload(); return null; }
          return r.ok ? r.text() : null;
        })
        .then(function (html) {
          if (html) {
            var keep = openDetails();
            var tmp = document.createElement("div");
            tmp.innerHTML = html;
            var fresh = tmp.querySelector("[data-live-region]");
            if (fresh) {
              region.innerHTML = fresh.innerHTML;
              region.dataset.live = fresh.dataset.live;
              keep.forEach(function (id) {
                var d = document.getElementById(id); if (d) d.open = true;
              });
              bindCharts(region);
              var stamp = document.querySelector("[data-updated]");
              if (stamp) stamp.textContent = "updated " + new Date().toLocaleTimeString();
              if (fresh.dataset.live !== "true") {
                // The run just finished: reload once so the header updates too.
                window.location.reload();
                return;
              }
            }
          }
          setTimeout(tick, every);
        })
        .catch(function () { setTimeout(tick, every * 2); });
    };
    setTimeout(tick, every);
  }
})();
