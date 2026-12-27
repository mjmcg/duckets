// The rules for checking accounts: which choice shows an account as it is, and what each one sends.
// The server checks every change itself.

export type Owner = { person_id: number; share: string };
type Source = { kind: string; bucket_key: string; balance: string | null };
export type Account = {
  id: number;
  name: string;
  account_type: string; // Quicken's
  tracking_mode: string;
  opening_mode: string;
  is_closed: boolean;
  mapping_confirmed: boolean;
  owners: Owner[];
  sources: (Source & { id: number })[];
  imported_name: string;
  name_set_by_user: boolean;
  value: string | null;
  source_label: string;
  kind: string | null;
  plan_type: string | null;
  beneficiary_id: number | null;
  one_owner: boolean;
  to_check: boolean;
  holds_investments: boolean;
};

export type Sent = Partial<{
  name: string | null;
  owners: Owner[];
  opening_mode: string;
  kind: string;
  plan_type: string | null;
  tax_part: Part;
  sources: { sources: Source[]; source_note: string; as_of: string }; // a mix's amounts
  beneficiary_id: number | null;
  confirmed: true;
}>;

export type Part = "pre_tax" | "roth" | "after_tax";
const parts: Part[] = ["pre_tax", "roth", "after_tax"];
const bucketOf = { pre_tax: "tax_deferred", roth: "tax_free", after_tax: "tax_deferred" };

// "" is "Choose…": nobody has said yet, or it can't be what it says.
export type Choice = "taxable" | "deferred" | "roth" | "hsa" | "fsa" | "529" | "mix" | "after" | "";

// The parts each retirement plan allows: a copy of KINDS["retirement"] in
// src/duckets/account_kinds.py. The server refuses what doesn't fit, whatever this says.
const planParts: Record<string, Part[]> = {
  "401k": parts,
  "403b": parts,
  keogh: parts,
  traditional_ira: ["pre_tax", "after_tax"],
  sep: ["pre_tax", "after_tax"],
  roth_ira: ["roth"],
  "409a": ["pre_tax"],
};

// The plan it has, or else the one it had, if that allows every part.
export function planFor(chosen: Part[], ...plans: (string | null)[]): string | null {
  const fits = (plan: string) => chosen.every((part) => planParts[plan]?.includes(part));
  return plans.find((plan) => plan !== null && fits(plan)) ?? null;
}

// A bank account or an FSA can't hold investments, so one that does isn't that.
const isMistyped = ({ kind, holds_investments }: Account) =>
  holds_investments && (kind === "bank" || kind === "fsa");

// How it's taxed, as the list shows it. Null for a card, a debt or a house: it has no such list.
export function choiceOf(account: Account): Choice | null {
  if (account.kind === null || isMistyped(account)) return "";
  switch (account.kind) {
    case "bank":
    case "brokerage":
      return "taxable";
    case "hsa":
    case "fsa":
      return account.kind;
    case "education_529":
      return "529";
    case "retirement": {
      if (account.sources.length > 1) return "mix";
      const part = account.sources[0]?.kind;
      return part === "pre_tax" ? "deferred" : part === "roth" ? "roth" : part === "after_tax" ? "after" : "";
    }
    default:
      return null;
  }
}

// Whether its type lets it be checked off. A card, a debt or a house that holds investments is
// mistyped too, and has no list here to put that right: its other changes go without the check.
export const canBeChecked = (account: Account, choice: Choice | null) =>
  choice !== "" && !(choice === null && account.holds_investments);

export function offered(account: Account): Choice[] {
  return [
    "taxable",
    "deferred",
    "roth",
    "hsa",
    ...(account.holds_investments ? [] : (["fsa"] as const)),
    "529",
    "mix",
    ...(choiceOf(account) === "after" ? (["after"] as const) : []),
  ];
}

export type Card = "banking" | "investing" | "property";
export function cardOf(account: Account): Card {
  if (isMistyped(account)) return "investing";
  if (["bank", "credit_card", "fsa"].includes(account.kind ?? "")) return "banking";
  return ["mortgage", "loan", "asset"].includes(account.kind ?? "") ? "property" : "investing";
}

// What a choice other than a mix sends. `had` is the plan the account had when the page opened.
export function taxChange(account: Account, choice: Choice, had: string | null): Sent {
  const retirement = (part: Part): Sent => ({
    kind: "retirement",
    tax_part: part,
    plan_type: planFor([part], account.plan_type, had),
  });
  switch (choice) {
    case "taxable": {
      const banks = ["CHECKING", "SAVINGS", "CASH"].includes(account.account_type.toUpperCase());
      return { kind: banks && !account.holds_investments ? "bank" : "brokerage" };
    }
    case "deferred":
      return retirement("pre_tax");
    case "roth":
      return retirement("roth");
    case "hsa":
    case "fsa":
      return { kind: choice };
    case "529":
      return { kind: "education_529" };
    default:
      return {}; // a mix has amounts to send too, and the others are never picked
  }
}

export const hasOneOwner = (choice: Choice) => choice !== "taxable" && choice !== "";

export type OwnerProblem = "joint" | "dependent" | null;
export function ownerProblem(
  oneOwner: boolean,
  is529: boolean,
  owners: number[],
  isDependent: (id: number) => boolean,
): OwnerProblem {
  if (oneOwner && owners.length > 1) return "joint";
  return is529 && owners.some(isDependent) ? "dependent" : null;
}

// How a row is taxed checks nothing off, unless that was all that was missing.
export function pressTax(
  account: Account,
  choice: Choice,
  had: string | null,
  isDependent: (id: number) => boolean,
): Sent {
  const owners = account.owners.map(({ person_id }) => person_id);
  const finishes =
    choiceOf(account) === "" &&
    owners.length > 0 &&
    !ownerProblem(hasOneOwner(choice), choice === "529", owners, isDependent);
  return { ...taxChange(account, choice, had), ...(finishes ? { confirmed: true } : {}) };
}

type HasId = { id: number };
export type OwnerChoice = number | "both";

// "several" is what no button says: three owners, or an adult and a dependent.
export function ownerOf(account: Account, adults: HasId[]): OwnerChoice | "several" | null {
  const { owners } = account;
  if (owners.length < 2) return owners[0]?.person_id ?? null;
  const both =
    adults.length === 2 &&
    owners.length === 2 &&
    adults.every(({ id }) => owners.some(({ person_id }) => person_id === id));
  return both ? "both" : "several";
}

export const ownersFor = (choice: OwnerChoice, adults: HasId[], shares = ["0.5", "0.5"]): Owner[] =>
  choice === "both"
    ? adults.map(({ id }, i) => ({ person_id: id, share: shares[i] }))
    : [{ person_id: choice, share: "1" }];

// Null when there's nothing to send.
export function pressOwner(account: Account, choice: OwnerChoice, adults: HasId[]): Sent | null {
  const confirmed: Sent = canBeChecked(account, choiceOf(account)) ? { confirmed: true } : {};
  if (choice !== ownerOf(account, adults)) {
    return { owners: ownersFor(choice, adults), ...confirmed };
  }
  return account.to_check && confirmed.confirmed ? confirmed : null;
}

// ---- Shares. Worked out on the digits, never as a fraction. ----

const trimmed = (decimals: string) => decimals.replace(/0+$/, "");
const joined = (whole: string, decimals: string) =>
  `${whole.replace(/^0+(?=\d)/, "")}${decimals && "."}${decimals}`;

export function percentOf(share: string): string {
  const [whole, decimals = ""] = share.split(".");
  const digits = decimals.padEnd(2, "0");
  return joined(whole + digits.slice(0, 2), trimmed(digits.slice(2)));
}

// "33.33" is 3333, or null when it isn't a number of up to two decimals.
function hundredths(percent: string): number | null {
  const [, whole, decimals = ""] = /^(\d{1,9})(?:\.(\d{1,2}))?$/.exec(percent.trim()) ?? [];
  return whole === undefined ? null : Number(whole + decimals.padEnd(2, "0"));
}

const dividedBy100 = (whole: number): string => {
  const digits = String(whole).padStart(3, "0");
  return joined(digits.slice(0, -2), trimmed(digits.slice(-2)));
};

export function fractionOf(percent: string): string {
  const digits = String(hundredths(percent) ?? 0).padStart(5, "0");
  return joined(digits.slice(0, -4), trimmed(digits.slice(-4)));
}

// Which of them a problem is about: what's wrong by itself, or else all of them together.
const about = (wrong: boolean[]) => (wrong.includes(true) ? wrong : wrong.map(() => true));
export const wrongShares = (shares: string[]) => about(shares.map((share) => !hundredths(share)));

export function shareProblem(...shares: string[]): string | null {
  if (shares.some((share) => /^\d+\.\d{3,}$/.test(share.trim()))) {
    return "Enter each share with up to two decimals, like 33.33.";
  }
  const [a, b] = shares.map(hundredths);
  if (!a || !b) return "Enter both shares as numbers above zero, like 50.";
  if (a + b === 10_000) return null;
  return `The shares add up to ${dividedBy100(a + b)}%. They need to add up to 100%.`;
}

// ---- A mix's amounts ----

export type Mix = Record<Part, string>;
export const noMix: Mix = { pre_tax: "", roth: "", after_tax: "" };

// The amounts of an account that has two parts or more, all of them a mix's.
export function storedMix({ sources }: Account): Mix | null {
  if (sources.length < 2) return null;
  const mix = { ...noMix };
  for (const { kind, bucket_key, balance } of sources) {
    const part = parts.find((each) => each === kind && bucketOf[each] === bucket_key);
    if (!part) return null;
    mix[part] = balance ?? "";
  }
  return mix;
}

// Empty is none. Null when it isn't an amount.
function amountOf(typed: string): string | null {
  const text = typed.trim();
  if (!text) return "0";
  const isAmount = /^\$?\s*(\d{1,3}(,\d{3})+|\d+)(\.\d{1,2})?$/.test(text);
  return isAmount ? text.replace(/[$,\s]/g, "") : null;
}
const isAboveZero = (amount: string) => /[1-9]/.test(amount);

const amountsOf = (typed: Mix, stored: Mix | null) =>
  parts.map((part) =>
    typed[part] && typed[part] === stored?.[part] ? typed[part] : amountOf(typed[part]),
  );
export const wrongAmounts = (typed: Mix, stored: Mix | null) =>
  about(amountsOf(typed, stored).map((amount) => amount === null));

export function mixProblem(typed: Mix, stored: Mix | null): string | null {
  const amounts = amountsOf(typed, stored);
  if (amounts.includes(null)) return "Enter amounts in numbers, like 1,250.00.";
  if (amounts.filter((amount) => isAboveZero(amount!)).length > 1) return null;
  return "Enter at least two amounts. If it's all one kind, pick that kind above.";
}

export function mixParts(typed: Mix): Source[] {
  return parts
    .map((part) => ({
      kind: part,
      bucket_key: bucketOf[part],
      balance: amountOf(typed[part]) ?? typed[part],
    }))
    .filter(({ balance }) => isAboveZero(balance));
}

// ---- What the server has ----

const plain = (number: string) => {
  const [whole, decimals = ""] = number.split(".");
  return joined(whole, trimmed(decimals));
};
export const sameNumber = (a: string, b: string) => plain(a) === plain(b);

export const sameMix = (a: Mix, b: Mix) =>
  parts.every((part) => {
    const [one, other] = [amountOf(a[part]), amountOf(b[part])];
    return a[part] === b[part] || (one !== null && other !== null && sameNumber(one, other));
  });

export const sameOwners = (a: Owner[], b: Owner[]) =>
  a.length === b.length &&
  a.every((owner) =>
    b.some((other) => other.person_id === owner.person_id && sameNumber(other.share, owner.share)),
  );

export function holdsParts(account: Account, sent: Source[]): boolean {
  return (
    account.sources.length === sent.length &&
    sent.every(({ kind, balance }) =>
      account.sources.some(
        (source) => source.kind === kind && sameNumber(source.balance ?? "", balance ?? ""),
      ),
    )
  );
}

// Whether an account is as a change would leave it, except for a mix's date: the list has none.
export function holds(account: Account, sent: Sent): boolean {
  const { owners, sources, confirmed, tax_part: part, name, ...rest } = sent;
  return (
    (!owners || sameOwners(account.owners, owners)) &&
    (!sources || holdsParts(account, sources.sources)) &&
    // One that was confirmed before can be to check again.
    (!confirmed || (account.mapping_confirmed && !account.to_check)) &&
    (!part || (account.sources.length === 1 && account.sources[0].kind === part)) &&
    (name === undefined || (name === null ? !account.name_set_by_user : account.name === name)) &&
    Object.entries(rest).every(([field, value]) => account[field as keyof Account] === value)
  );
}
