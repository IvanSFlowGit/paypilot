// Fictional data only. Run: node --test tests/markup_tool.test.js
const test = require("node:test");
const assert = require("node:assert/strict");
const M = require("../app/static/markup/markup.js");

function run(csv, opts) {
  const p = M.parseCSV(csv), header = p.rows[0].map((h) => h.trim()), rows = p.rows.slice(1), map = M.autoMap(header);
  return { header, rows, map, a: M.analyse(header, rows, map, Object.assign({ asOf: "2026-12-14" }, opts || {})) };
}
const byInv = (r, inv) => { const i = r.rows.findIndex((x) => x[r.map.invoice] === inv); return r.a.results[i]; };

test("template-shaped file: every rule fires with its id", () => {
  const r = run([
    "invoice_id,account_code,due_date,open_balance,currency,reply_or_dispute,promised_payment_date",
    "A1,ACCT-01,2026-12-01,480.00,EUR,no,",            // chase
    "A2,ACCT-02,2026-12-20,125.00,EUR,no,",            // not overdue
    "A3,ACCT-03,2026-12-02,330.00,EUR,dispute,",       // reply_or_dispute
    "A4,ACCT-04,2026-12-02,90.00,EUR,no,2026-12-30",   // promise pending
    "A5,ACCT-05,2026-12-02,90.00,EUR,no,2026-12-05",   // promised not paid
    "A6,ACCT-06,2026-12-02,0.00,EUR,no,",              // zero
    "A7,ACCT-07,2026-12-02,-50.00,EUR,no,",            // credit note
    "A8,ACCT-08,,75.00,EUR,no,",                       // no due date
    "A9,ACCT-09,2026-12-02,abc,EUR,no,",               // amount unreadable
  ].join("\n"));
  const want = { A1: ["Chase", "overdue_no_payment_recorded"], A2: ["Leave alone", "not_overdue"], A3: ["Check first", "reply_or_dispute"],
    A4: ["Leave alone", "promise_pending"], A5: ["Check first", "promised_not_paid"], A6: ["Leave alone", "zero_balance"],
    A7: ["Check first", "credit_note"], A8: ["Check first", "due_date_unreadable"], A9: ["Check first", "amount_unreadable"] };
  for (const k of Object.keys(want)) { const x = byInv(r, k); assert.deepEqual([x.label, x.rule], want[k], k); }
  assert.equal(byInv(r, "A1").days, 13);
  assert.equal(byInv(r, "A1").balance, "480.00");
});

test("status, partial payment, duplicates and notes", () => {
  const r = run([
    "Invoice No,Customer,Total,Amount Paid,Due,Status,Notes",
    "B1,Birch,1000.00,0,01/12/2026,Open,",
    "B2,Cedar,1000.00,400.00,01/12/2026,Open,",
    "B3,Dune,500.00,0,01/12/2026,Paid,",
    "B4,Elm,500.00,0,01/12/2026,Open,buyer says short paid on delivery",
    "B5,Fir,300.00,0,01/12/2026,Open,",
    "B5,Fir,300.00,0,01/12/2026,Open,",
    "B6,Gum,700.00,0,02/12/2026,Part paid,",
  ].join("\n"));
  assert.equal(byInv(r, "B1").label, "Chase");
  assert.equal(byInv(r, "B2").rule, "partial_payment");
  assert.equal(byInv(r, "B2").balance, "600.00");
  assert.equal(byInv(r, "B3").rule, "closed_status");
  assert.equal(byInv(r, "B4").rule, "dispute_in_notes");
  assert.equal(r.a.results.filter((x) => x.rule === "duplicate_invoice").length, 2);
  assert.equal(byInv(r, "B6").rule, "partial_payment");
});

test("balance column below total marks partial payment", () => {
  const r = run("inv,customer,total,balance due,due\nC1,X,900.00,300.00,2026-12-01\nC2,X,900.00,900.00,2026-12-01");
  assert.equal(byInv(r, "C1").rule, "partial_payment");
  assert.equal(byInv(r, "C2").label, "Chase");
});

test("semicolon file, decimal comma, euro symbol, day-first dates", () => {
  const r = run("\uFEFFInvoice;Customer;Open;Due;Currency\r\nR1;Store North;€ 1.234,50;15.12.2026;EUR\r\nR2;Store South;2.000,00;01.12.2026;EUR\r\n");
  assert.equal(r.a.order, "DMY");
  assert.equal(byInv(r, "R1").label, "Leave alone");
  assert.equal(byInv(r, "R2").label, "Chase");
  assert.equal(byInv(r, "R2").minor, 200000);
  assert.equal(byInv(r, "R1").minor, 123450);
});

test("month-first dates detected from the file", () => {
  const r = run("invoice,customer,balance,due\nD1,X,100.00,12/25/2026\nD2,X,100.00,11/30/2026");
  assert.equal(r.a.order, "MDY");
  assert.equal(byInv(r, "D1").label, "Leave alone");
  assert.equal(byInv(r, "D2").days, 14);
});

test("ambiguous dates are read day first and the user is warned", () => {
  const r = run("invoice,customer,balance,due\nE1,X,100.00,01/12/2026");
  assert.equal(r.a.detectedOrder, "AMBIGUOUS");
  assert.equal(r.a.order, "DMY");
  assert.ok(r.a.warnings.length === 1 && /1 February|day first/.test(r.a.warnings[0]));
  const forced = run("invoice,customer,balance,due\nE1,X,100.00,01/12/2026", { order: "MDY" });
  assert.equal(byInv(forced, "E1").days, 336);
});

test("mixed currencies are kept apart and never summed across", () => {
  const r = run("invoice,customer,balance,due,ccy\nF1,X,100.00,2026-12-01,GBP\nF2,X,200.00,2026-12-01,EUR\nF3,X,50.00,2026-12-01,GBP");
  assert.deepEqual(r.a.summary.totals, { GBP: 15000, EUR: 20000 });
});

test("currency symbol inside the amount is used when there is no currency column", () => {
  const r = run("invoice,customer,balance,due\nG1,X,£1,250.00,2026-12-01".replace("£1,250.00", '"£1,250.00"'));
  assert.equal(byInv(r, "G1").currency, "GBP");
  assert.equal(byInv(r, "G1").minor, 125000);
});

test("date and amount parsers", () => {
  assert.equal(M.parseDate("12 Jan 2026"), "2026-01-12");
  assert.equal(M.parseDate("Jan 12, 2026"), "2026-01-12");
  assert.equal(M.parseDate("12-Jan-26"), "2026-01-12");
  assert.equal(M.parseDate("2026-02-30"), null);
  assert.equal(M.parseDate("46000"), "2025-12-09");
  assert.equal(M.parseDate("nonsense"), null);
  assert.equal(M.parseAmount("(120.00)").minor, -12000);
  assert.equal(M.parseAmount("1,234").minor, 123400);
  assert.equal(M.parseAmount("1,50").minor, 150);
  assert.equal(M.parseAmount("1'234.50").minor, 123450);
  assert.equal(M.parseAmount("1.234.567,89").minor, 123456789);
  assert.equal(M.parseAmount("12.345").minor, 1234500);
  assert.equal(M.parseAmount("1e5"), null);
  assert.equal(M.parseAmount("12.345,678"), null);
  assert.equal(M.parseAmount(""), null);
});

test("quoted cells with commas, quotes and newlines survive", () => {
  const p = M.parseCSV('a,b\r\n"x, y","he said ""hi""\nthere"\r\n');
  assert.deepEqual(p.rows[1], ["x, y", 'he said "hi"\nthere']);
});

test("output CSV: every row kept, new columns added, formula cells defused, numbers untouched", () => {
  const csv = "invoice,customer,balance,due\nH1,=HYPERLINK(\"http://x\"),100.00,2026-12-01\nH2,+cmd|' /C calc'!A0,-5.00,2026-12-01\nH3,Ok,250.00,2026-12-01";
  const r = run(csv);
  const out = M.toCSV(r.header, r.rows, r.a);
  const lines = M.parseCSV(out.replace(/^\uFEFF/, "")).rows;
  assert.equal(lines.length, 4);
  assert.deepEqual(lines[0].slice(-6), M.ADDED);
  assert.equal(lines[1][1][0], "'");
  assert.equal(lines[2][1][0], "'");
  assert.equal(lines[2][2], "-5.00");
  assert.equal(M.safeCell("+44 7000 000000"), "+44 7000 000000");
  assert.equal(M.safeCell("@SUM(A1)"), "'@SUM(A1)");
  assert.equal(lines[3][lines[3].length - 6], "Chase");
});

test("grace days hold back a chase", () => {
  const r = run("invoice,customer,balance,due\nI1,X,10.00,2026-12-12", { graceDays: 3 });
  assert.equal(byInv(r, "I1").rule, "within_grace");
});

test("missing due or amount column is refused, not guessed", () => {
  assert.throws(() => run("invoice,customer,balance\nJ1,X,10.00"), /due date column/);
  assert.throws(() => run("invoice,customer,due\nJ1,X,2026-12-01"), /amount column/);
});

test("size and row limits refuse", () => {
  assert.throws(() => M.parseCSV("a\n" + "x".repeat(5000001)), /5 MB/);
});

test("row accounting: one result per input row, labels partition them", () => {
  const r = run("invoice,customer,balance,due\nK1,X,1.00,2026-12-01\nK2,X,2.00,bad\nK3,X,3.00,2027-01-01");
  const s = r.a.summary;
  assert.equal(r.a.results.length, r.rows.length);
  assert.equal(s.Chase + s["Check first"] + s["Leave alone"], r.rows.length);
});
