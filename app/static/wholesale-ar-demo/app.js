(function () {
  "use strict";
  var TODAY = "2026-12-14";
  var APPROVED_TEXT = "Approved for demo. Nothing sent.";

  function inv(id, buyer, amountCents, dueDate, paymentEvidence, exception, note) {
    return { id: id, buyer: buyer, amountCents: amountCents, dueDate: dueDate,
      paymentEvidence: paymentEvidence || "none", exception: exception || "none", note: note || "" };
  }
  var INVOICES = [
    inv("101", "Alder Supply", 480000, "2026-12-01"),
    inv("102", "Birch Market", 125000, "2026-12-10"),
    inv("103", "Cedar Home", 270000, "2026-12-19"),
    inv("104", "Dune Goods", 98000, "2026-12-14"),
    inv("105", "Elm & Co.", 330000, "2026-12-02", "confirmed full"),
    inv("106", "Flint Retail", 560000, "2026-12-04", "none", "dispute", "Open dispute: missing cartons"),
    inv("107", "Grove Stores", 720000, "2026-12-05", "none", "deduction", "$400 deduction claimed, not reconciled"),
    inv("108", "Harbor Supply", 240000, "2026-12-07", "confirmed partial", "none", "$1,000 partial payment confirmed"),
    inv("109", "Ivy Trading", 175000, "2026-12-08", "reported/unverified", "none", "Buyer reports a transfer; no matching payment"),
    inv("110", "Juniper Depot", 86000, "2026-12-13")
  ];

  function utc(date) { var p = date.split("-"); return Date.UTC(+p[0], +p[1] - 1, +p[2]); }
  function daysOverdue(i) { return Math.round((utc(TODAY) - utc(i.dueDate)) / 86400000); }
  function money(cents) { return "$" + (cents / 100).toLocaleString("en-US", { maximumFractionDigits: 2 }); }
  function shortDate(date) { return new Date(utc(date)).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" }); }
  function days(n) { return n + (n === 1 ? " day" : " days"); }

  function assess(i) {
    var late = daysOverdue(i);
    if (i.paymentEvidence === "confirmed full") return { label: "Leave alone", reason: "Payment confirmed." };
    if (late <= 0) {
      return { label: "Leave alone", reason: late === 0 ? "Due today, not overdue." : "Not overdue, due in " + days(-late) + "." };
    }
    var issues = [];
    if (i.exception === "dispute") issues.push((i.note || "Open dispute") + ". Verify what was delivered before asking for payment.");
    if (i.exception === "deduction") issues.push((i.note || "Deduction claimed") + ". Verify the claim and the balance still owed.");
    if (i.paymentEvidence === "confirmed partial") issues.push((i.note || "Partial payment confirmed") + ". Verify the remaining balance.");
    if (i.paymentEvidence === "reported/unverified") issues.push((i.note || "Payment reported, unverified") + ". Verify against the bank record.");
    if (issues.length) return { label: "Check first", reason: days(late) + " overdue. " + issues.join(" ") };
    return { label: "Chase", reason: days(late) + " overdue and no payment is recorded." };
  }

  function prefill(i) {
    return {
      subject: "Invoice " + i.id + ": " + money(i.amountCents) + " due " + shortDate(i.dueDate),
      body: "Hello " + i.buyer + " team,\n\n" +
        "A quick follow-up on invoice " + i.id + " for " + money(i.amountCents) + ", due " + shortDate(i.dueDate) + ", 2026. We don't have a payment recorded against it yet.\n\n" +
        "Could you let us know when to expect payment? If it has already been paid, please send the remittance details so we can match it.\n\n" +
        "Thank you"
    };
  }

  var approved = {};
  var openId = null;

  var panel = document.getElementById("panel");
  var subject = document.getElementById("subject");
  var body = document.getElementById("body");
  var statusEl = document.getElementById("status");

  function openDraft(i) {
    if (assess(i).label !== "Chase") return;
    openId = i.id;
    var draft = approved[i.id] || prefill(i);
    document.getElementById("panel-title").textContent = "Follow-up: " + i.buyer + ", invoice " + i.id;
    subject.value = draft.subject;
    body.value = draft.body;
    statusEl.textContent = approved[i.id] ? APPROVED_TEXT : "";
    panel.showModal();
    subject.focus();
  }

  function closeDraft() {
    panel.close();
  }

  function onEdit() {
    var a = approved[openId];
    var same = a && a.subject === subject.value && a.body === body.value;
    statusEl.textContent = same ? APPROVED_TEXT : (a ? "Edited since approval. Not approved." : "");
  }

  subject.addEventListener("input", onEdit);
  body.addEventListener("input", onEdit);
  document.getElementById("approve").addEventListener("click", function () {
    if (openId === null) return;
    approved[openId] = { subject: subject.value, body: body.value };
    statusEl.textContent = APPROVED_TEXT;
  });
  document.getElementById("close").addEventListener("click", closeDraft);
  panel.addEventListener("close", function () { openId = null; });

  var ORDER = { "Chase": 0, "Check first": 1, "Leave alone": 2 };
  var CLASS = { "Chase": "chase", "Check first": "check", "Leave alone": "leave" };
  var rows = INVOICES.map(function (i) { return { i: i, a: assess(i) }; })
    .sort(function (x, y) { return ORDER[x.a.label] - ORDER[y.a.label] || daysOverdue(y.i) - daysOverdue(x.i); });

  var counts = { "Chase": 0, "Check first": 0, "Leave alone": 0 };
  var tbody = document.getElementById("rows");

  var LABELS = ["Invoice", "Buyer", "Amount", "Due", "Payment evidence", "Dispute / deduction", "Recommendation", "Why", ""];

  function cell(tr, text, className) {
    var td = document.createElement("td");
    td.dataset.label = LABELS[tr.children.length];
    td.textContent = text;
    if (className) td.className = className;
    tr.appendChild(td);
    return td;
  }

  rows.forEach(function (row) {
    var i = row.i, a = row.a;
    counts[a.label]++;
    var tr = document.createElement("tr");
    tr.dataset.id = i.id;
    cell(tr, i.id);
    cell(tr, i.buyer, "nowrap");
    cell(tr, money(i.amountCents), "num");
    cell(tr, shortDate(i.dueDate), "nowrap");
    var evidence = cell(tr, i.paymentEvidence);
    var exception = cell(tr, i.exception);
    if (i.note) {
      var note = document.createElement("span");
      note.className = "note";
      note.textContent = i.note;
      (i.exception !== "none" ? exception : evidence).appendChild(note);
    }
    var tag = document.createElement("span");
    tag.className = "tag " + CLASS[a.label];
    tag.textContent = a.label;
    cell(tr, "").appendChild(tag);
    cell(tr, a.reason);
    var action = cell(tr, "");
    if (a.label === "Chase") {
      var button = document.createElement("button");
      button.type = "button";
      button.textContent = "Draft";
      button.setAttribute("aria-label", "Draft follow-up for invoice " + i.id);
      button.addEventListener("click", function () { openDraft(i); });
      action.appendChild(button);
    }
    tbody.appendChild(tr);
  });

  document.getElementById("summary").textContent = "All invoices Net 30. " +
    counts["Chase"] + " to chase, " + counts["Check first"] + " to check first, " + counts["Leave alone"] + " to leave alone.";
})();
