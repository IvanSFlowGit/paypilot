(function () {
  "use strict";
  var APPROVED_TEXT = "Approved for demo. Nothing sent.";

  // Ten made-up invoices. "late" counts days past the due date, so the demo never looks out of date.
  function inv(id, buyer, amountCents, late, more) {
    var due = new Date();
    due.setHours(12, 0, 0, 0);
    due.setDate(due.getDate() - late);
    return Object.assign({ id: id, buyer: buyer, amountCents: amountCents, late: late, due: due,
      paidCents: 0, claimCents: 0, dispute: "", reportedPaid: false }, more);
  }
  var INVOICES = [
    inv("101", "Alder Supply", 480000, 13),
    inv("102", "Birch Market", 125000, 4),
    inv("103", "Cedar Home", 270000, -5),
    inv("104", "Dune Goods", 98000, 0),
    inv("105", "Elm & Co.", 330000, 12, { paidCents: 330000 }),
    inv("106", "Flint Retail", 560000, 10, { dispute: "missing cartons" }),
    inv("107", "Grove Stores", 720000, 9, { claimCents: 40000 }),
    inv("108", "Harbor Supply", 240000, 7, { paidCents: 100000 }),
    inv("109", "Ivy Trading", 175000, 6, { reportedPaid: true }),
    inv("110", "Juniper Depot", 86000, 5)
  ];

  function owed(i) { return i.amountCents - i.paidCents; }
  function money(cents) { return "$" + (cents / 100).toLocaleString("en-US", { maximumFractionDigits: 2 }); }
  function shortDate(i) { return i.due.toLocaleDateString("en-US", { month: "short", day: "numeric" }); }
  function days(n) { return n + (n === 1 ? " day" : " days"); }

  function assess(i) {
    if (owed(i) === 0) return { label: "Leave alone", reason: "Already paid in full." };
    if (i.late <= 0) {
      return { label: "Leave alone", reason: i.late === 0 ? "Due today, so it isn't late." : "Not due for another " + days(-i.late) + "." };
    }
    var issues = [];
    if (i.dispute) issues.push("Open dispute: " + i.dispute + ". Check the proof of delivery, and ask for the part they don't dispute.");
    if (i.claimCents) issues.push("The buyer is claiming a " + money(i.claimCents) + " deduction. Ask for the " + money(owed(i) - i.claimCents) + " they don't dispute, and check the claim separately.");
    if (i.paidCents) issues.push(money(i.paidCents) + " came in and nobody said why it's short. Ask for the reason before you chase the other " + money(owed(i)) + ".");
    if (i.reportedPaid) issues.push("The buyer says it's paid, but no payment matches. Ask for the date and the payment reference before you chase.");
    if (issues.length) return { label: "Check first", reason: issues.join(" ") };
    return { label: "Chase now", reason: "No payment, dispute or deduction on record." };
  }

  function prefill(i) {
    return {
      subject: "Invoice " + i.id + ": " + money(owed(i)) + " due " + shortDate(i),
      body: "Hello " + i.buyer + " team,\n\n" +
        "A quick follow-up on invoice " + i.id + " for " + money(owed(i)) + ", due " + shortDate(i) + ", " + i.due.getFullYear() + ". We don't have a payment recorded against it yet.\n\n" +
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
    if (assess(i).label !== "Chase now") return;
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

  var GROUPS = [
    { label: "Chase now", key: "chase", about: "Late, and nothing explains why. Send the reminder." },
    { label: "Check first", key: "check", about: "Late, but the buyer has given a reason or paid part of it. Don't send the standard reminder." },
    { label: "Leave alone", key: "leave", about: "Paid, or not late." }
  ];
  var WORDS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"];

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  }
  function count(n) { return n + (n === 1 ? " invoice" : " invoices"); }
  function total(rows) { return rows.reduce(function (sum, r) { return sum + owed(r.i); }, 0); }
  function timing(i) {
    return "Invoice " + i.id + ", due " + shortDate(i) + (i.late > 0 && owed(i) ? ", " + days(i.late) + " late" : "");
  }

  var all = INVOICES.map(function (i) { return { i: i, a: assess(i) }; })
    .sort(function (x, y) { return y.i.late - x.i.late; });
  function inGroup(label) { return all.filter(function (r) { return r.a.label === label; }); }

  var late = inGroup("Chase now").length + inGroup("Check first").length;
  document.getElementById("lead").textContent = WORDS[late] + " of these " + WORDS[all.length].toLowerCase() +
    " are late. Only " + WORDS[inGroup("Chase now").length].toLowerCase() + " should get a reminder today.";

  GROUPS.forEach(function (g) {
    var rows = inGroup(g.label);

    var box = el("a", "total " + g.key);
    box.href = "#" + g.key;
    box.append(el("strong", "", money(total(rows))), el("b", "", g.label), el("span", "", count(rows.length)));
    var item = el("li");
    item.append(box);
    document.getElementById("totals").append(item);

    var section = el("section", "group");
    section.id = g.key;
    var title = el("h2");
    title.append(el("span", "tag " + g.key, g.label), " " + count(rows.length) + ", " + money(total(rows)));
    var list = el("ul", "rows");
    rows.forEach(function (row) {
      var i = row.i;
      var li = el("li", "row");
      li.id = "inv-" + i.id;
      var who = el("div", "who");
      who.append(el("strong", "", i.buyer), el("span", "", timing(i)));
      var amount = el("div", "amount");
      amount.append(el("strong", "", owed(i) ? money(owed(i)) : "Paid"));
      if (i.paidCents) amount.append(el("span", "", (owed(i) ? "left of " : "") + money(i.amountCents)));
      li.append(who, amount, el("p", "why", row.a.reason));
      if (g.key === "chase") {
        var button = el("button", "", "See the reminder");
        button.type = "button";
        button.setAttribute("aria-label", "See the reminder for invoice " + i.id);
        button.addEventListener("click", function () { openDraft(i); });
        li.append(button);
      }
      list.append(li);
    });
    section.append(title, el("p", "about", g.about), list);
    document.getElementById("groups").append(section);
  });

  // A link that ends in an invoice number, such as #107, opens on the answer for that invoice.
  function showAnswer() {
    var hit = all.filter(function (r) { return r.i.id === location.hash.slice(1); })[0];
    if (!hit) return;
    var key = GROUPS.filter(function (g) { return g.label === hit.a.label; })[0].key;
    var line = el("p", "verdict");
    line.append(el("span", "tag " + key, hit.a.label), " ", el("strong", "", hit.i.buyer + ", " + money(hit.i.amountCents)));
    var answer = document.getElementById("answer");
    var ask = el("a", "", "Got one like this? Ask Ivan");
    ask.href = "#ask";
    answer.replaceChildren(line, el("p", "", timing(hit.i) + ". " + hit.a.reason), ask);
    answer.hidden = false;
    document.querySelectorAll(".row.asked").forEach(function (row) { row.classList.remove("asked"); });
    document.getElementById("inv-" + hit.i.id).classList.add("asked");
    window.scrollTo(0, 0);
  }
  window.addEventListener("hashchange", showAnswer);
  showAnswer();
})();
