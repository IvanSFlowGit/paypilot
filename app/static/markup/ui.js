(function () {
  "use strict";
  var M = window.FPHMarkup;
  var state = { header: null, rows: null, map: null, analysis: null, name: "invoices" };
  var $ = function (id) { return document.getElementById(id); };
  var LABELS = { invoice: "Invoice number", customer: "Account", balance: "Open balance", total: "Invoice total (optional)", paid: "Amount paid (optional)",
    due: "Due date", currency: "Currency (optional)", status: "Status (optional)", dispute: "Reply or dispute (optional)", notes: "Notes (optional)", promised: "Promised payment date (optional)" };

  function today() {
    var d = new Date(), p = function (n) { return (n < 10 ? "0" : "") + n; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
  }
  $("asof").value = today();

  function showError(msg) { var e = $("error"); e.textContent = msg || ""; e.hidden = !msg; }

  function buildMapping() {
    var g = $("mapgrid"); g.textContent = "";
    M.FIELDS.forEach(function (f) {
      var wrap = document.createElement("div"), lab = document.createElement("label"), sel = document.createElement("select");
      lab.textContent = LABELS[f]; lab.setAttribute("for", "map-" + f); sel.id = "map-" + f;
      var none = document.createElement("option"); none.value = "-1"; none.textContent = "(none)"; sel.appendChild(none);
      state.header.forEach(function (h, i) { var o = document.createElement("option"); o.value = String(i); o.textContent = h || ("Column " + (i + 1)); sel.appendChild(o); });
      sel.value = String(state.map[f]);
      sel.addEventListener("change", function () { state.map[f] = +sel.value; run(); });
      wrap.appendChild(lab); wrap.appendChild(sel); g.appendChild(wrap);
    });
    $("mapping").hidden = false;
  }

  function td(tr, text, cls) { var c = document.createElement("td"); c.textContent = text; if (cls) c.className = cls; tr.appendChild(c); return c; }

  function render() {
    var a = state.analysis, s = a.summary;
    var w = $("warnings"); w.textContent = a.warnings.join(" "); w.hidden = !a.warnings.length;
    $("summary").textContent = state.rows.length + " invoices: " + s.Chase + " to chase, " + s["Check first"] + " to check first, " + s["Leave alone"] + " to leave alone.";
    var t = Object.keys(s.totals).map(function (c) { return c + " " + M.fmt(s.totals[c]); });
    $("totals").textContent = t.length ? "Balance marked Chase, by currency (never added across currencies): " + t.join(" | ") : "";
    var tb = $("rows"); tb.textContent = "";
    var CLS = { "Chase": "chase", "Check first": "check", "Leave alone": "leave" };
    var order = { "Chase": 0, "Check first": 1, "Leave alone": 2 };
    var idx = a.results.map(function (r, i) { return i; }).sort(function (x, y) {
      var rx = a.results[x], ry = a.results[y];
      return order[rx.label] - order[ry.label] || (ry.days === "" ? -1 : ry.days) - (rx.days === "" ? -1 : rx.days);
    });
    idx.slice(0, 2000).forEach(function (i) {
      var r = a.results[i], row = state.rows[i], tr = document.createElement("tr");
      td(tr, String(r.line), "nowrap");
      td(tr, row[state.map.invoice] || "");
      td(tr, row[state.map.customer] || "");
      td(tr, (r.currency ? r.currency + " " : "") + r.balance, "num");
      td(tr, r.days === "" ? "" : String(r.days), "num");
      var c = td(tr, ""), tag = document.createElement("span"); tag.className = "tag " + CLS[r.label]; tag.textContent = r.label; c.appendChild(tag);
      td(tr, r.rule, "nowrap"); td(tr, r.reason);
      tb.appendChild(tr);
    });
    if (idx.length > 2000) { var tr2 = document.createElement("tr"); td(tr2, "Showing the first 2,000 of " + idx.length + ". The download has every row."); tb.appendChild(tr2); }
    $("results").hidden = false;
  }

  function run() {
    if (!state.rows) return;
    showError("");
    try {
      state.analysis = M.analyse(state.header, state.rows, state.map,
        { asOf: $("asof").value || today(), graceDays: +$("grace").value || 0, order: $("order").value });
      render();
    } catch (e) { $("results").hidden = true; showError(e.message); }
  }

  $("file").addEventListener("change", function () {
    var f = this.files && this.files[0]; if (!f) return;
    showError(""); $("results").hidden = true; $("mapping").hidden = true;
    if (f.size > 5000000) { showError("That file is larger than 5 MB. Export fewer rows."); return; }
    state.name = f.name.replace(/\.[^.]*$/, "").replace(/[^A-Za-z0-9_-]+/g, "-").slice(0, 60) || "invoices";
    var rd = new FileReader();
    rd.onerror = function () { showError("The file could not be read."); };
    rd.onload = function () {
      try {
        var p = M.parseCSV(String(rd.result));
        if (p.rows.length < 2) { showError("The file has no data rows."); return; }
        state.header = p.rows[0].map(function (h) { return h.trim(); });
        state.rows = p.rows.slice(1);
        state.map = M.autoMap(state.header);
        buildMapping(); run();
      } catch (e) { showError(e.message); }
    };
    rd.readAsText(f);
  });
  ["asof", "grace", "order"].forEach(function (id) { $(id).addEventListener("change", run); });

  $("download").addEventListener("click", function () {
    if (!state.analysis) return;
    var blob = new Blob([M.toCSV(state.header, state.rows, state.analysis)], { type: "text/csv;charset=utf-8" });
    var url = URL.createObjectURL(blob), a = document.createElement("a");
    a.href = url; a.download = state.name + "-marked-up.csv"; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  });
})();
