import { type Account, type Choice, type OwnerProblem, percentOf } from "./accountRules";
import type { Person } from "../settings/memberRules";

export const taxNames: Record<Choice, string> = {
  "": "Choose…",
  taxable: "Taxable",
  deferred: "Tax-deferred",
  roth: "Roth",
  hsa: "HSA",
  fsa: "FSA",
  "529": "529",
  mix: "A mix…",
  after: "After-tax",
};

export const taxHelp: Partial<Record<Choice, string>> = {
  taxable:
    "You pay tax each year on dividends, and on gains when you sell. Ordinary brokerage and bank accounts.",
  deferred:
    "Taxed when the money comes out. Traditional 401(k), 403(b) and IRA, and 409A deferred pay.",
  roth: "Already taxed going in. Roth 401(k) and Roth IRA.",
  hsa: "Tax-free when it's spent on medical costs. What's left stays yours year after year.",
  fsa: "Tax-free when it's spent on medical or dependent care costs, usually by the end of the plan's year.",
  "529": "Grows tax-free when it's spent on education.",
  mix: "One account with more than one of these, such as a 401(k) with pre-tax and Roth money.",
};

const bankTypes: Record<string, string> = {
  CHECKING: "Checking",
  SAVINGS: "Savings",
  CASH: "Cash",
  MONEYMRKT: "Money market",
};
const kindNames: Record<string, string> = {
  credit_card: "Credit card",
  mortgage: "Mortgage",
  loan: "Loan",
  asset: "Asset",
  brokerage: "Brokerage",
  retirement: "Retirement",
  hsa: "HSA",
  fsa: "FSA",
  education_529: "529",
};
export const typeName = ({ kind, account_type }: Account): string | undefined =>
  kind === "bank" ? (bankTypes[account_type.toUpperCase()] ?? "Bank") : kindNames[kind ?? ""];

// "Alex 60%, Sam 40%"
export const sharesOf = ({ owners }: Account, people: Person[]) =>
  owners
    .map(({ person_id, share }) => {
      const name = people.find(({ id }) => id === person_id)?.name ?? "Someone";
      return `${name} ${percentOf(share)}%`;
    })
    .join(", ");

const anyOf = new Intl.ListFormat("en-US", { type: "disjunction" });
export const pickOne = (problem: NonNullable<OwnerProblem>, adults: Person[]) =>
  [
    problem === "joint" ? "This kind of account can't be joint." : "A 529 belongs to an adult.",
    adults.length > 0 ? `Pick ${anyOf.format(adults.map(({ name }) => name))}.` : "",
  ]
    .join(" ")
    .trim();
