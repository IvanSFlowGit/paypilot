/* Invoice mark-up rules. Runs in the browser only: no network call, no storage, no model.
   The same file is loaded by Node for tests (module.exports at the bottom). */
(function (root) {
  "use strict";

  var MAX_CHARS = 5000000;
  var MAX_ROWS = 100000;

  // ---------- CSV ----------
  function sniffDelimiter(text) {
    var head = text.split(/\r\n|\n|\r/, 1)[0] || "";
    var best = ",", bestN = -1;
    [",", ";", "\t"].forEach(function (d) {
      var n = 0, q = false;
      for (var i = 0; i < head.length; i++) {
        var c = head[i];
        if (c === '"') q = !q; else if (!q && c === d) n++;
      }
      if (n > bestN) { best = d; bestN = n; }
    });
    return best;
  }

  function parseCSV(text) {
    if (text.length > MAX_CHARS) throw new Error("File is larger than 5 MB. Export fewer rows.");
    if (text.charCodeAt(0) === 0xFEFF) text = text.slice(1);
    var d = sniffDelimiter(text), rows = [], row = [], cell = "", q = false, i = 0, n = text.length;
    while (i < n) {
      var c = text[i];
      if (q) {
        if (c === '"') { if (text[i + 1] === '"') { cell += '"'; i += 2; continue; } q = false; i++; continue; }
        cell += c; i++; continue;
      }
      if (c === '"' && cell === "") { q = true; i++; continue; }
      if (c === d) { row.push(cell); cell = ""; i++; continue; }
      if (c === "\r" || c === "\n") {
        if (c === "\r" && text[i + 1] === "\n") i++;
        row.push(cell); cell = ""; i++;
        if (row.length > 1 || row[0] !== "") rows.push(row);
        row = [];
        if (rows.length > MAX_ROWS + 1) throw new Error("More than 100,000 rows. Export fewer rows.");
        continue;
      }
      cell += c; i++;
    }
    if (cell !== "" || row.length) { row.push(cell); if (row.length > 1 || row[0] !== "") rows.push(row); }
    return { delimiter: d, rows: rows };
  }

  // ---------- columns ----------
  var ALIASES = {
    invoice: ["invoiceid", "invoiceno", "invoicenumber", "invoicenum", "invoice", "invno", "invnumber", "inv", "documentnumber", "docnumber", "docno", "reference", "ref", "txnno", "number", "id"],
    customer: ["accountcode", "accountname", "account", "customername", "customer", "customerid", "buyer", "client", "stockist", "retailer", "company", "billto", "name"],
    balance: ["openbalance", "balancedue", "amountdue", "outstandingamount", "outstanding", "openamount", "amountremaining", "remaining", "unpaid", "balance", "open"],
    total: ["invoiceamount", "invoicetotal", "totalamount", "grosstotal", "total", "amount", "gross"],
    paid: ["amountpaid", "paidamount", "paymentsreceived", "payments", "paid"],
    due: ["duedate", "paymentduedate", "paymentdue", "datedue", "due"],
    currency: ["currencycode", "currency", "ccy", "curr", "cur"],
    status: ["paymentstatus", "invoicestatus", "financialstatus", "status", "state"],
    dispute: ["replyordispute", "disputeflag", "disputed", "dispute", "deduction", "query", "onhold", "hold"],
    notes: ["notes", "note", "comments", "comment", "memo", "remarks"],
    promised: ["promisedpaymentdate", "promiseddate", "promisedby", "promisedate", "promisetopay", "ptpdate", "ptp"]
  };
  var FIELDS = ["invoice", "customer", "balance", "total", "paid", "due", "currency", "status", "dispute", "notes", "promised"];

  function norm(h) { return String(h).toLowerCase().replace(/[^a-z0-9]/g, ""); }

  function autoMap(header) {
    var normed = header.map(norm), used = {}, map = {};
    FIELDS.forEach(function (f) {
      map[f] = -1;
      for (var a = 0; a < ALIASES[f].length && map[f] < 0; a++) {
        for (var i = 0; i < normed.length; i++) {
          if (normed[i] === ALIASES[f][a] && !used[i]) { map[f] = i; used[i] = true; break; }
        }
      }
    });
    return map;
  }

  // ---------- dates ----------
  var MONTHS = { jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6, jul: 7, aug: 8, sep: 9, sept: 9, oct: 10, nov: 11, dec: 12 };

  function iso(y, m, d) {
    if (y < 1990 || y > 2100 || m < 1 || m > 12 || d < 1 || d > 31) return null;
    var t = new Date(Date.UTC(y, m - 1, d));
    if (t.getUTCFullYear() !== y || t.getUTCMonth() !== m - 1 || t.getUTCDate() !== d) return null;
    return pad(y, 4) + "-" + pad(m, 2) + "-" + pad(d, 2);
  }
  function pad(n, w) { var s = String(n); while (s.length < w) s = "0" + s; return s; }
  function fullYear(y) { return y < 100 ? (y < 70 ? 2000 + y : 1900 + y) : y; }

  // order: "DMY" or "MDY" applies to numeric dates like 01/02/2026 only.
  function parseDate(raw, order) {
    if (raw === null || raw === undefined) return null;
    var s = String(raw).trim();
    if (!s) return null;
    var m;
    if ((m = /^(\d{4})[-\/.](\d{1,2})[-\/.](\d{1,2})(?:[T ].*)?$/.exec(s))) return iso(+m[1], +m[2], +m[3]);
    if ((m = /^(\d{1,2})[-\/. ]+([A-Za-z]{3,9})\.?,?[-\/. ]+(\d{2,4})$/.exec(s))) {
      var mo = MONTHS[m[2].slice(0, 4).toLowerCase()] || MONTHS[m[2].slice(0, 3).toLowerCase()];
      return mo ? iso(fullYear(+m[3]), mo, +m[1]) : null;
    }
    if ((m = /^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{2,4})$/.exec(s))) {
      var mo2 = MONTHS[m[1].slice(0, 4).toLowerCase()] || MONTHS[m[1].slice(0, 3).toLowerCase()];
      return mo2 ? iso(fullYear(+m[3]), mo2, +m[2]) : null;
    }
    if ((m = /^(\d{1,2})[-\/.](\d{1,2})[-\/.](\d{2}|\d{4})$/.exec(s))) {
      var a = +m[1], b = +m[2], y = fullYear(+m[3]);
      return order === "MDY" ? iso(y, a, b) : iso(y, b, a);
    }
    if (/^\d{5}$/.test(s)) {            // spreadsheet serial day number
      var n = +s;
      if (n < 32000 || n > 60000) return null;
      var t = new Date(Date.UTC(1899, 11, 30) + n * 86400000);
      return iso(t.getUTCFullYear(), t.getUTCMonth() + 1, t.getUTCDate());
    }
    return null;
  }

  // Looks only at numeric day/month dates. DMY when a first part exceeds 12, MDY when a second part does.
  function detectOrder(values) {
    var dmy = false, mdy = false;
    values.forEach(function (v) {
      var m = /^\s*(\d{1,2})[-\/.](\d{1,2})[-\/.](\d{2}|\d{4})\s*$/.exec(String(v));
      if (!m) return;
      if (+m[1] > 12) dmy = true;
      if (+m[2] > 12) mdy = true;
    });
    if (dmy && mdy) return "MIXED";
    if (dmy) return "DMY";
    if (mdy) return "MDY";
    return "AMBIGUOUS";
  }

  function daysBetween(fromIso, toIso) {
    var a = fromIso.split("-"), b = toIso.split("-");
    return Math.round((Date.UTC(+b[0], +b[1] - 1, +b[2]) - Date.UTC(+a[0], +a[1] - 1, +a[2])) / 86400000);
  }

  // ---------- amounts ----------
  var SYMBOLS = { "£": "GBP", "€": "EUR", "$": "USD" };
  var CODES = /\b(GBP|EUR|USD|CAD|AUD|NZD|CHF|SEK|NOK|DKK|PLN|CZK|HUF|RON|BGN|ISK|JPY|CNY|HKD|SGD|INR|ZAR|AED|MXN|BRL|TRY)\b/i;

  // Returns {minor, currency} or null. minor is an integer in hundredths, never a float.
  function parseAmount(raw) {
    if (raw === null || raw === undefined) return null;
    var s = String(raw).replace(/[\u00A0\u2009\u202F]/g, " ").trim();
    if (!s) return null;
    var neg = false, currency = "";
    if (/^\(.*\)$/.test(s)) { neg = true; s = s.slice(1, -1); }
    if (/CR$/i.test(s)) { neg = true; s = s.replace(/\s*CR$/i, ""); }
    Object.keys(SYMBOLS).forEach(function (k) { if (s.indexOf(k) >= 0) { currency = SYMBOLS[k]; s = s.split(k).join(" "); } });
    var cm = CODES.exec(s);
    if (cm) { currency = cm[1].toUpperCase(); s = s.replace(CODES, " "); }
    s = s.trim();
    if (/^-/.test(s)) { neg = true; s = s.slice(1); } else if (/^\+/.test(s)) s = s.slice(1);
    if (/-$/.test(s)) { neg = true; s = s.slice(0, -1); }
    s = s.replace(/[' \u2019]/g, "");
    if (!/^[0-9][0-9.,]*$|^[.,][0-9]+$/.test(s)) return null;
    var lastDot = s.lastIndexOf("."), lastComma = s.lastIndexOf(","), dec = "";
    if (lastDot >= 0 && lastComma >= 0) dec = lastDot > lastComma ? "." : ",";
    else if (lastDot >= 0 || lastComma >= 0) {
      var ch = lastDot >= 0 ? "." : ",", parts = s.split(ch);
      if (parts.length > 2) dec = "";
      else if (parts[1].length === 3 && parts[0].length >= 1 && parts[0].length <= 3 && +parts[0] !== 0) dec = "";
      else dec = ch;
    }
    var intPart = s, frac = "";
    if (dec) { var at = s.lastIndexOf(dec); intPart = s.slice(0, at); frac = s.slice(at + 1); }
    intPart = intPart.replace(/[.,]/g, "");
    if (!/^\d*$/.test(intPart) || !/^\d*$/.test(frac) || frac.length > 2 || (intPart === "" && frac === "")) return null;
    while (frac.length < 2) frac += "0";
    var minor = (intPart === "" ? 0 : parseInt(intPart, 10)) * 100 + parseInt(frac, 10);
    if (!isFinite(minor) || minor > 9007199254740 ) return null;
    return { minor: neg ? -minor : minor, currency: currency };
  }

  function fmt(minor) {
    var neg = minor < 0, v = Math.abs(minor), whole = Math.floor(v / 100), f = pad(v % 100, 2);
    return (neg ? "-" : "") + String(whole).replace(/\B(?=(\d{3})+(?!\d))/g, ",") + "." + f;
  }

  // ---------- rules ----------
  var CLOSED = /^(paid|settled|closed|void|voided|cancel+ed|written.?off|credited|complete|completed|refunded)$/i;
  var PARTIAL = /^(part|partial|partially.?paid|part.?paid)$/i;
  var NO = /^(|no|n|false|0|none|nil|-|n\/a|na)$/i;
  var DISPUTE_WORDS = /disput|deduct|short.?pa|\bquery\b|\bclaim|chargeback|not received|damag/i;

  var LEAVE = "Leave alone", CHECK = "Check first", CHASE = "Chase";

  function cellAt(row, idx) { return idx >= 0 && idx < row.length ? row[idx] : ""; }

  // rows: data rows (no header). map: field -> column index or -1.
  // opts: asOf "YYYY-MM-DD" (required), order "DMY"|"MDY"|"AUTO", graceDays (default 0)
  function analyse(header, rows, map, opts) {
    if (!opts || !/^\d{4}-\d{2}-\d{2}$/.test(opts.asOf || "")) throw new Error("asOf date is required");
    var grace = Math.max(0, Math.floor(opts.graceDays || 0));
    var order = opts.order || "AUTO", detected = null, warnings = [];
    if (map.due < 0) throw new Error("No due date column found. Choose which column holds the due date.");
    if (map.balance < 0 && map.total < 0) throw new Error("No amount column found. Choose which column holds the open balance.");
    var dateCols = [map.due, map.promised].filter(function (i) { return i >= 0; });
    if (order === "AUTO") {
      var vals = [];
      rows.forEach(function (r) { dateCols.forEach(function (c) { vals.push(cellAt(r, c)); }); });
      detected = detectOrder(vals);
      if (detected === "DMY" || detected === "MDY") order = detected;
      else {
        order = "DMY";
        warnings.push(detected === "MIXED"
          ? "The dates mix day-first and month-first. Rows that do not read day-first are marked Check first. Fix the export or choose the date order."
          : "Dates like 01/02/2026 could be 1 February or 2 January. They are read day first. Change the date order if your export is month first.");
      }
    }

    var seen = {};
    rows.forEach(function (r) { var k = String(cellAt(r, map.invoice)).trim().toLowerCase(); if (k) seen[k] = (seen[k] || 0) + 1; });

    var out = rows.map(function (r, i) {
      var res = { line: i + 2, label: "", rule: "", reason: "", days: "", balance: "", currency: "", minor: null };
      var invNo = String(cellAt(r, map.invoice)).trim();
      var amt = parseAmount(cellAt(r, map.balance >= 0 ? map.balance : map.total));
      var tot = map.total >= 0 && map.balance >= 0 ? parseAmount(cellAt(r, map.total)) : null;
      var paid = map.paid >= 0 ? parseAmount(cellAt(r, map.paid)) : null;
      var cur = (cellAt(r, map.currency) || "").toString().trim().toUpperCase();
      if (!cur && amt && amt.currency) cur = amt.currency;
      res.currency = cur;
      var status = String(cellAt(r, map.status)).trim();
      var due = parseDate(cellAt(r, map.due), order);
      var dueRaw = String(cellAt(r, map.due)).trim();
      var promisedRaw = String(cellAt(r, map.promised)).trim();
      var promised = promisedRaw ? parseDate(promisedRaw, order) : null;
      var dispute = String(cellAt(r, map.dispute)).trim();
      var notes = String(cellAt(r, map.notes)).trim();
      var days = due ? daysBetween(due, opts.asOf) : null;
      if (days !== null) res.days = days;

      function done(label, rule, reason) { res.label = label; res.rule = rule; res.reason = reason; return res; }

      var balanceMinor = amt ? amt.minor : null;
      if (balanceMinor !== null && map.balance < 0 && paid && map.total >= 0) balanceMinor = amt.minor - paid.minor;
      if (balanceMinor !== null) { res.minor = balanceMinor; res.balance = fmt(balanceMinor); }

      if (status && CLOSED.test(status)) return done(LEAVE, "closed_status", "Status is " + status + ".");
      if (!amt) return done(CHECK, "amount_unreadable", "The amount could not be read. Check the cell.");
      if (balanceMinor < 0) return done(CHECK, "credit_note", "A negative amount, so likely a credit note. Match it before chasing anything.");
      if (balanceMinor === 0) return done(LEAVE, "zero_balance", "Nothing is owed on this line.");
      var key = invNo.toLowerCase();
      if (key && seen[key] > 1) return done(CHECK, "duplicate_invoice", "Invoice number " + invNo + " appears " + seen[key] + " times. Check which line is right.");
      if (!due) return done(CHECK, "due_date_unreadable", dueRaw ? "The due date could not be read." : "There is no due date.");
      if (dispute && !NO.test(dispute)) return done(CHECK, "reply_or_dispute", "Marked: " + dispute + ". Read it before contacting the buyer.");
      if (notes && DISPUTE_WORDS.test(notes)) return done(CHECK, "dispute_in_notes", "The notes mention a dispute, deduction or query. Read them first.");
      if (status && PARTIAL.test(status)) return done(CHECK, "partial_payment", "Status says part paid. Confirm the remaining balance.");
      if (tot && tot.minor > 0 && amt.minor > 0 && amt.minor < tot.minor) return done(CHECK, "partial_payment", "The open balance is less than the invoice total, so part was paid. Confirm the remaining balance.");
      if (paid && paid.minor > 0 && map.total >= 0 && balanceMinor > 0) return done(CHECK, "partial_payment", "A payment is recorded against this invoice. Confirm the remaining balance.");
      if (promisedRaw) {
        if (!promised) return done(CHECK, "promise_unreadable", "A promised payment date is there but could not be read.");
        if (promised >= opts.asOf) return done(LEAVE, "promise_pending", "Payment promised for " + promised + ", not yet reached.");
        return done(CHECK, "promised_not_paid", "Payment was promised for " + promised + " and is still open.");
      }
      if (days <= 0) return done(LEAVE, "not_overdue", days === 0 ? "Due today, not overdue." : "Not overdue, due in " + (-days) + (days === -1 ? " day." : " days."));
      if (days <= grace) return done(LEAVE, "within_grace", days + (days === 1 ? " day" : " days") + " overdue, inside the " + grace + "-day grace period.");
      return done(CHASE, "overdue_no_payment_recorded", days + (days === 1 ? " day" : " days") + " overdue and no payment, dispute or promise is recorded.");
    });

    var summary = { Chase: 0, "Check first": 0, "Leave alone": 0, totals: {} };
    out.forEach(function (r) {
      summary[r.label]++;
      if (r.label === CHASE && r.minor !== null) {
        var c = r.currency || "(no currency)";
        summary.totals[c] = (summary.totals[c] || 0) + r.minor;
      }
    });
    return { results: out, summary: summary, order: order, detectedOrder: detected, warnings: warnings };
  }

  // ---------- output ----------
  // A cell that starts with = + - @ or a control character can run as a formula when the file is
  // opened in a spreadsheet. Numbers and dates are left alone; anything else gets a leading quote.
  function safeCell(v) {
    var s = v === null || v === undefined ? "" : String(v);
    if (/^[=+\-@\t\r]/.test(s) && !/^[+-]?\d[\d,.\s]*$/.test(s) && !/^\(\d[\d,.\s]*\)$/.test(s)) s = "'" + s;
    return s;
  }
  function csvCell(s) { return /[",\n\r;]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; }

  var ADDED = ["fph_recommendation", "fph_rule", "fph_reason", "fph_days_overdue", "fph_balance", "fph_currency"];

  function toCSV(header, rows, analysis) {
    var lines = [header.concat(ADDED).map(function (c) { return csvCell(safeCell(c)); }).join(",")];
    rows.forEach(function (r, i) {
      var a = analysis.results[i], cells = [];
      for (var c = 0; c < header.length; c++) cells.push(safeCell(cellAt(r, c)));
      cells.push(a.label, a.rule, a.reason, a.days === "" ? "" : String(a.days), a.balance, a.currency);
      lines.push(cells.map(csvCell).join(","));
    });
    return "\uFEFF" + lines.join("\r\n") + "\r\n";
  }

  var api = {
    parseCSV: parseCSV, autoMap: autoMap, parseDate: parseDate, detectOrder: detectOrder, parseAmount: parseAmount,
    analyse: analyse, toCSV: toCSV, safeCell: safeCell, fmt: fmt, FIELDS: FIELDS, ADDED: ADDED,
    LABELS: { CHASE: CHASE, CHECK: CHECK, LEAVE: LEAVE }
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api; else root.FPHMarkup = api;
})(typeof window !== "undefined" ? window : this);
