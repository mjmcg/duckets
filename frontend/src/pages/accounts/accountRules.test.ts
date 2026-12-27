import { describe, expect, test } from "vitest";
import {
  type Account,
  cardOf,
  type Choice,
  choiceOf,
  fractionOf,
  holds,
  mixParts,
  mixProblem,
  offered,
  ownerOf,
  percentOf,
  planFor,
  pressOwner,
  pressTax,
  shareProblem,
  storedMix,
  taxChange,
} from "./accountRules";

const base: Account = {
  id: 1,
  name: "Test",
  account_type: "BROKERAGENORMAL",
  tracking_mode: "transactions",
  opening_mode: "full_history",
  is_closed: false,
  mapping_confirmed: false,
  owners: [],
  sources: [{ id: 1, kind: "whole", bucket_key: "taxable", balance: null }],
  imported_name: "Test",
  name_set_by_user: false,
  value: "1000",
  source_label: "Quicken",
  kind: "brokerage",
  plan_type: null,
  beneficiary_id: null,
  one_owner: false,
  to_check: true,
  holds_investments: false,
};
const part = (kind: string, balance: string | null = null) => ({
  id: 1,
  kind,
  bucket_key: { pre_tax: "tax_deferred", after_tax: "tax_deferred", roth: "tax_free" }[kind]!,
  balance,
});
const retirement = (plan_type: string | null, ...kinds: string[]): Partial<Account> => ({
  kind: "retirement",
  plan_type,
  one_owner: true,
  sources: kinds.map((kind) => part(kind, "100")),
});
const made = (change: Partial<Account>): Account => ({ ...base, ...change });

const [alex, sam, kim, emma] = [
  { id: 1, is_dependent: false },
  { id: 2, is_dependent: false },
  { id: 3, is_dependent: false },
  { id: 9, is_dependent: true },
];
const owns = (...ids: number[]) =>
  ids.map((person_id) => ({ person_id, share: ids.length === 1 ? "1" : "0.5" }));

describe("how it's taxed", () => {
  test.each<[string, Partial<Account>, Choice | null]>([
    ["a bank account", { kind: "bank" }, "taxable"],
    ["a bank account with investments", { kind: "bank", holds_investments: true }, ""],
    ["a brokerage account", { kind: "brokerage", holds_investments: true }, "taxable"],
    ["pre-tax alone", retirement("401k", "pre_tax"), "deferred"],
    ["Roth alone", retirement("roth_ira", "roth"), "roth"],
    ["after-tax alone", retirement(null, "after_tax"), "after"],
    ["two parts", retirement("401k", "pre_tax", "roth"), "mix"],
    ["three parts", retirement(null, "pre_tax", "roth", "after_tax"), "mix"],
    ["an HSA", { kind: "hsa" }, "hsa"],
    ["an FSA", { kind: "fsa" }, "fsa"],
    ["an FSA with investments", { kind: "fsa", holds_investments: true }, ""],
    ["a 529", { kind: "education_529" }, "529"],
    ["no kind", { kind: null }, ""],
    ["a retirement account with no part", { ...retirement(null), sources: [] }, ""],
    ["a card", { kind: "credit_card" }, null],
    ["a house", { kind: "asset" }, null],
  ])("%s shows it", (_name, change, expected) => {
    expect(choiceOf(made(change))).toBe(expected);
  });

  test.each<[Choice, Partial<Account>, object]>([
    ["taxable", { account_type: "CHECKING" }, { kind: "bank" }],
    ["taxable", { account_type: "SAVINGS" }, { kind: "bank" }],
    ["taxable", { account_type: "cash" }, { kind: "bank" }],
    ["taxable", { account_type: "CHECKING", holds_investments: true }, { kind: "brokerage" }],
    ["taxable", { account_type: "RETIREMENT401K" }, { kind: "brokerage" }],
    ["deferred", {}, { kind: "retirement", tax_part: "pre_tax", plan_type: null }],
    ["roth", {}, { kind: "retirement", tax_part: "roth", plan_type: null }],
    ["hsa", {}, { kind: "hsa" }],
    ["fsa", {}, { kind: "fsa" }],
    ["529", {}, { kind: "education_529" }],
    // The plan it has goes along where it allows the part, and never where it doesn't.
    ["roth", retirement("401k", "pre_tax"), { kind: "retirement", tax_part: "roth", plan_type: "401k" }],
    ["roth", retirement("traditional_ira", "pre_tax"), { kind: "retirement", tax_part: "roth", plan_type: null }],
    ["roth", retirement("sep", "pre_tax"), { kind: "retirement", tax_part: "roth", plan_type: null }],
    ["roth", retirement("409a", "pre_tax"), { kind: "retirement", tax_part: "roth", plan_type: null }],
    ["deferred", retirement("roth_ira", "roth"), { kind: "retirement", tax_part: "pre_tax", plan_type: null }],
    ["deferred", retirement("403b", "roth"), { kind: "retirement", tax_part: "pre_tax", plan_type: "403b" }],
    ["deferred", retirement("keogh", "roth"), { kind: "retirement", tax_part: "pre_tax", plan_type: "keogh" }],
  ])("%s, for %o, sends %o", (choice, change, sent) => {
    expect(taxChange(made(change), choice, null)).toEqual(sent);
  });

  test("the plan it had when the page opened comes back, if it fits", () => {
    const bank = made({ kind: "brokerage" });
    expect(taxChange(bank, "deferred", "401k")).toMatchObject({ plan_type: "401k" });
    expect(taxChange(bank, "deferred", "409a")).toMatchObject({ plan_type: "409a" });
    expect(taxChange(bank, "roth", "409a")).toMatchObject({ plan_type: null });
    // An FSA's plan isn't a retirement plan.
    expect(taxChange(bank, "deferred", "health_care")).toMatchObject({ plan_type: null });
    expect(taxChange(bank, "hsa", "401k")).toEqual({ kind: "hsa" });
  });

  // As in src/duckets/account_kinds.py.
  test.each<[string, string[]]>([
    ["401k", ["pre_tax", "roth", "after_tax"]],
    ["403b", ["pre_tax", "roth", "after_tax"]],
    ["keogh", ["pre_tax", "roth", "after_tax"]],
    ["traditional_ira", ["pre_tax", "after_tax"]],
    ["sep", ["pre_tax", "after_tax"]],
    ["roth_ira", ["roth"]],
    ["409a", ["pre_tax"]],
  ])("a %s allows %o and nothing else", (plan, allowed) => {
    for (const each of ["pre_tax", "roth", "after_tax"] as const) {
      expect(planFor([each], plan)).toBe(allowed.includes(each) ? plan : null);
    }
    expect(planFor(["pre_tax", "after_tax"], plan)).toBe(
      allowed.includes("after_tax") ? plan : null,
    );
    expect(planFor(["pre_tax", "roth"], plan)).toBe(allowed.length === 3 ? plan : null);
  });

  test("an FSA isn't offered for an account with investments; after-tax only where it is", () => {
    const usual = ["taxable", "deferred", "roth", "hsa", "fsa", "529", "mix"];
    expect(offered(base)).toEqual(usual);
    expect(offered(made({ holds_investments: true }))).toEqual(usual.filter((c) => c !== "fsa"));
    expect(offered(made({ kind: "fsa", holds_investments: true }))).not.toContain("fsa");
    expect(offered(made(retirement(null, "after_tax")))).toEqual([...usual, "after"]);
  });

  test.each<[string | null, boolean, string]>([
    ["bank", false, "banking"],
    ["bank", true, "investing"],
    ["credit_card", false, "banking"],
    ["fsa", false, "banking"],
    ["fsa", true, "investing"],
    ["mortgage", false, "property"],
    ["loan", false, "property"],
    ["asset", false, "property"],
    ["brokerage", true, "investing"],
    ["retirement", false, "investing"],
    ["hsa", false, "investing"],
    ["education_529", false, "investing"],
    [null, false, "investing"],
  ])("kind %s, with investments: %s, is under %s", (kind, holds_investments, card) => {
    expect(cardOf(made({ kind, holds_investments }))).toBe(card);
  });
});

describe("choosing how a row is taxed", () => {
  const dependent = (id: number) => id === emma.id;
  test.each<[string, Partial<Account>, Choice, boolean]>([
    ["it had a kind", { owners: owns(1) }, "hsa", false],
    ["no kind and no owner", { kind: null }, "deferred", false],
    ["no kind, an owner that fits", { kind: null, owners: owns(1) }, "deferred", true],
    ["no kind, both, and one that can be joint", { kind: null, owners: owns(1, 2) }, "taxable", true],
    ["no kind, both, then a one-owner kind", { kind: null, owners: owns(1, 2) }, "roth", false],
    ["no kind, a dependent, then a 529", { kind: null, owners: owns(9) }, "529", false],
    ["no kind, a dependent, then Roth", { kind: null, owners: owns(9) }, "roth", true],
    [
      "a bank account with investments, and an owner",
      { kind: "bank", holds_investments: true, owners: owns(1) },
      "taxable",
      true,
    ],
  ])("%s: checks it off: see the last column", (_name, change, choice, checks) => {
    const account = made(change);
    expect(pressTax(account, choice, null, dependent)).toEqual({
      ...taxChange(account, choice, null),
      ...(checks ? { confirmed: true } : {}),
    });
  });
});

describe("pressing an owner", () => {
  const adults = [alex, sam];
  test.each<[string, Partial<Account>, number | "both", object | null]>([
    ["one", {}, 1, { owners: [{ person_id: 1, share: "1" }], confirmed: true }],
    ["both", {}, "both", { owners: owns(1, 2), confirmed: true }],
    ["no kind yet", { kind: null }, 1, { owners: owns(1) }],
    ["a bank account with investments", { kind: "bank", holds_investments: true }, 1, { owners: owns(1) }],
    ["the pressed one, to check", { owners: owns(1) }, 1, { confirmed: true }],
    ["the pressed one, checked", { owners: owns(1), to_check: false }, 1, null],
    ["the pressed one, with no kind", { kind: null, owners: owns(1) }, 1, null],
    [
      "both, 60 and 40, to check",
      { owners: [{ person_id: 1, share: "0.6" }, { person_id: 2, share: "0.4" }] },
      "both",
      { confirmed: true },
    ],
    [
      "both, 60 and 40, checked",
      { to_check: false, owners: [{ person_id: 1, share: "0.6" }, { person_id: 2, share: "0.4" }] },
      "both",
      null,
    ],
    ["a card's", { kind: "credit_card" }, 1, { owners: owns(1), confirmed: true }],
    ["a card's, with investments", { kind: "credit_card", holds_investments: true }, 1, { owners: owns(1) }],
    [
      "the pressed one of a house with investments",
      { kind: "asset", holds_investments: true, owners: owns(1) },
      1,
      null,
    ],
  ])("%s", (_name, change, owner, sent) => {
    expect(pressOwner(made(change), owner, adults)).toEqual(sent);
  });

  test("who owns it, as the buttons say it", () => {
    const by = (...ids: number[]) => made({ owners: owns(...ids) });
    expect(ownerOf(by(), adults)).toBeNull();
    expect(ownerOf(by(2), adults)).toBe(2);
    expect(ownerOf(by(9), adults)).toBe(9);
    expect(ownerOf(by(1, 2), adults)).toBe("both");
    expect(ownerOf(by(1, 9), adults)).toBe("several");
    expect(ownerOf(by(1, 2, 3), adults)).toBe("several");
    expect(ownerOf(by(1, 2), [...adults, kim])).toBe("several");
  });
});

describe("shares", () => {
  test.each([
    ["1", "100"],
    ["0.5", "50"],
    ["0.50", "50"],
    ["0.3333", "33.33"],
    ["0.055", "5.5"],
    ["0.005", "0.5"],
    ["0.3333333333", "33.33333333"],
  ])("%s is %s%", (share, percent) => {
    expect(percentOf(share)).toBe(percent);
  });

  test.each([
    ["33.33", "0.3333"],
    ["66.67", "0.6667"],
    ["50", "0.5"],
    ["5", "0.05"],
    ["0.01", "0.0001"],
    ["99.99", "0.9999"],
    ["57.3", "0.573"],
  ])("%s% is sent as %s", (percent, fraction) => {
    expect(fractionOf(percent)).toBe(fraction);
  });

  const number = "Enter both shares as numbers above zero, like 50.";
  test.each([
    ["50", "50", null],
    [" 33.33 ", "66.67", null],
    ["50", "49.99", "The shares add up to 99.99%. They need to add up to 100%."],
    ["60", "60.5", "The shares add up to 120.5%. They need to add up to 100%."],
    ["0", "100", number],
    ["abc", "50", number],
    ["", "100", number],
    ["-10", "110", number],
    ["5e1", "50", number],
    ["33.333", "66.667", "Enter each share with up to two decimals, like 33.33."],
  ])("%j and %j: %s", (a, b, problem) => {
    expect(shareProblem(a, b)).toBe(problem);
  });
});

describe("a mix", () => {
  const amounts = (pre_tax: string, roth: string, after_tax: string) => ({ pre_tax, roth, after_tax });
  const two = "Enter at least two amounts. If it's all one kind, pick that kind above.";
  const number = "Enter amounts in numbers, like 1,250.00.";
  test.each([
    [amounts("100", "", ""), two],
    [amounts("100", "0", "0.00"), two],
    [amounts("", "", ""), two],
    [amounts("100", "abc", "5"), number],
    [amounts("-1", "5", "5"), number],
    [amounts("1,00", "5", ""), number],
    [amounts("1.234", "5", ""), number],
    [amounts("$1,250.00", "5", ""), null],
    [amounts("1250.5", "", "0.01"), null],
  ])("%o: %s", (typed, problem) => {
    expect(mixProblem(typed, null)).toBe(problem);
  });

  test("an amount it has with more decimals is no mistake while it's left alone", () => {
    const stored = amounts("100.1234", "50", "");
    expect(mixProblem({ ...stored, roth: "60" }, stored)).toBeNull();
    expect(mixProblem({ ...stored, pre_tax: "100.123" }, stored)).toBe(number);
  });

  test("sends the parts above zero, as decimal text", () => {
    expect(mixParts(amounts("$1,250.00", "0", " 5 "))).toEqual([
      { kind: "pre_tax", bucket_key: "tax_deferred", balance: "1250.00" },
      { kind: "after_tax", bucket_key: "tax_deferred", balance: "5" },
    ]);
    expect(mixParts(amounts("", "7", ""))).toEqual([
      { kind: "roth", bucket_key: "tax_free", balance: "7" },
    ]);
  });

  test("the amounts it has: only for two parts or more", () => {
    expect(storedMix(made(retirement(null, "pre_tax")))).toBeNull();
    expect(storedMix(made({ sources: [part("pre_tax", "70000"), part("roth")] }))).toEqual(
      amounts("70000", "", ""),
    );
    // Two parts, but not a mix's.
    expect(storedMix(made({ sources: [part("pre_tax", "1"), part("whole", "2")] }))).toBeNull();
  });
});

test("whether an account holds what was sent, as the server keeps it", () => {
  const saved = made({
    ...retirement("401k", "roth"),
    name: "Work",
    name_set_by_user: true,
    owners: [{ person_id: 2, share: "0.40" }, { person_id: 1, share: "0.6" }],
    mapping_confirmed: true,
    to_check: false,
  });
  const owners = [{ person_id: 1, share: "0.6" }, { person_id: 2, share: "0.4" }];
  expect(holds(saved, { owners, confirmed: true, name: "Work" })).toBe(true);
  expect(holds(saved, { kind: "retirement", plan_type: "401k", tax_part: "roth" })).toBe(true);
  expect(holds(saved, { tax_part: "pre_tax" })).toBe(false);
  expect(holds(saved, { plan_type: null })).toBe(false);
  expect(holds(saved, { name: null })).toBe(false);
  expect(holds(saved, { owners: owners.slice(0, 1) })).toBe(false);
  expect(holds(saved, { owners: [{ ...owners[0], share: "0.5" }, owners[1]] })).toBe(false);
  expect(holds({ ...saved, mapping_confirmed: false }, { confirmed: true })).toBe(false);
  expect(holds({ ...saved, to_check: true }, { confirmed: true })).toBe(false); // confirmed once
  expect(holds({ ...saved, to_check: true }, { name: "Work" })).toBe(true);
  const mix = (balance: string) => {
    const { id: _id, ...roth } = part("roth", balance);
    return { sources: { sources: [roth], source_note: "x", as_of: "2026-12-01" } };
  };
  const mixed = { ...saved, sources: [part("roth", "30.00")] };
  expect(holds(mixed, { name: "Work", ...mix("30") })).toBe(true);
  expect(holds(mixed, mix("40"))).toBe(false);
  expect(holds(saved, { opening_mode: "quicken_lots" })).toBe(false);
  expect(holds(saved, { beneficiary_id: null })).toBe(true);
});
