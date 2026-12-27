// What's typed in an account's window: what's wrong with it, and what of it to send.
import type { Person } from "../settings/memberRules";
import {
  type Account,
  canBeChecked,
  type Choice,
  choiceOf,
  fractionOf,
  hasOneOwner,
  holdsParts,
  type Mix,
  mixParts,
  mixProblem,
  noMix,
  type Owner,
  type OwnerChoice,
  ownerOf,
  type OwnerProblem,
  ownerProblem,
  ownersFor,
  type Part,
  percentOf,
  planFor,
  sameMix,
  sameOwners,
  type Sent,
  shareProblem,
  storedMix,
  taxChange,
} from "./accountRules";
import { pickOne } from "./words";

export type Typed = {
  name: string;
  owner: OwnerChoice | "several" | null;
  shares: string[]; // when it's Both, in percent and the adults' order
  tax: Choice | null; // null for a card, a debt or a house: it isn't asked
  mix: Mix;
  asOf: string; // the date on the mix's statement
  opening: string;
  beneficiary: number | null;
};
export type Field = "name" | "owner" | "share" | "mix" | "asOf";
export type Mistakes = Partial<Record<Field, string>>;

export function typedFrom(account: Account, adults: Person[]): Typed {
  const owner = ownerOf(account, adults);
  const share = (id: number) =>
    account.owners.find(({ person_id }) => person_id === id)?.share ?? "0";
  return {
    name: account.name,
    owner,
    shares: owner === "both" ? adults.map(({ id }) => percentOf(share(id))) : ["50", "50"],
    tax: choiceOf(account),
    mix: storedMix(account) ?? noMix,
    asOf: "",
    opening: account.opening_mode,
    beneficiary: account.beneficiary_id,
  };
}

// `start` is what the window opened with, or what Discard put back. What isn't typed isn't sent, so
// what someone else changed meanwhile isn't put back.
function changes(typed: Typed, start: Typed, half: boolean) {
  return {
    name: typed.name.trim() !== start.name.trim(),
    owner:
      typed.owner !== start.owner ||
      (typed.owner === "both" && typed.shares.some((share, i) => share !== start.shares[i])),
    tax: typed.tax !== start.tax,
    mix: typed.tax === "mix" && (half || typed.asOf !== "" || !sameMix(typed.mix, start.mix)),
    opening: typed.opening !== start.opening,
    beneficiary: typed.tax === "529" && typed.beneficiary !== start.beneficiary,
  };
}
export const isChanged = (typed: Typed, start: Typed, half: boolean) =>
  Object.values(changes(typed, start, half)).includes(true);

// Whether the amounts go too: one's typed, or it wasn't this mix before.
const sendsMix = (typed: Typed, start: Typed, half: boolean, account: Account) => {
  const changed = changes(typed, start, half);
  const isNew = changed.tax && typed.tax === "mix" && !holdsParts(account, mixParts(typed.mix));
  return changed.mix || isNew;
};

const problemOf = (tax: Choice | null, owners: number[], people: Person[]) =>
  ownerProblem(tax !== null && hasOneOwner(tax), tax === "529", owners, (id) =>
    people.some((person) => person.id === id && person.is_dependent),
  );

export function ownerWrong(typed: Typed, account: Account, people: Person[]): OwnerProblem {
  const { owner, tax } = typed;
  let owners = typeof owner === "number" ? [owner] : [];
  if (owner === "both") owners = people.filter((one) => !one.is_dependent).map(({ id }) => id);
  if (owner === "several") owners = account.owners.map(({ person_id }) => person_id);
  return problemOf(tax, owners, people);
}

const today = () => {
  const now = new Date();
  const two = (part: number) => String(part).padStart(2, "0");
  return `${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())}`;
};

function dateProblem(asOf: string, half: boolean): string | null {
  if (half) return "Enter the full date.";
  if (!asOf) return "Enter the date on the statement.";
  if (asOf < "1900" || asOf.length > 10) return "Check the year.";
  return asOf > today() ? "The statement's date can't be in the future." : null;
}

export function mistakes(
  typed: Typed,
  start: Typed,
  half: boolean, // the date is only begun
  account: Account,
  people: Person[],
): Mistakes {
  const changed = changes(typed, start, half);
  const adults = people.filter((person) => !person.is_dependent);
  const wrong: Mistakes = {};
  if (changed.name && [...typed.name.trim()].length > 25) {
    wrong.name = "Use 25 characters or fewer.";
  }
  const problem = ownerWrong(typed, account, people);
  if (problem) {
    if (changed.owner || changed.tax) wrong.owner = pickOne(problem, adults);
  } else if (changed.owner && typed.owner === "both") {
    wrong.share = shareProblem(...typed.shares) ?? undefined;
  }
  if (sendsMix(typed, start, half, account)) {
    wrong.mix = mixProblem(typed.mix, storedMix(account)) ?? undefined;
    wrong.asOf = dateProblem(typed.asOf, half) ?? undefined;
  }
  return wrong;
}

// For what has no mistakes. `had` is the plan the account had when the page opened.
export function toSend(
  typed: Typed,
  start: Typed,
  account: Account,
  people: Person[],
  had: string | null,
): Sent {
  const changed = changes(typed, start, false);
  const adults = people.filter((person) => !person.is_dependent);
  const sent: Sent = {};
  const withMix = sendsMix(typed, start, false, account);
  const setsTax = changed.tax || withMix;
  const tax = setsTax ? typed.tax : choiceOf(account); // what it will have
  const canOwn = (owners: Owner[]) =>
    owners.length > 0 && !problemOf(tax, owners.map(({ person_id }) => person_id), people);

  const name = typed.name.trim();
  if (changed.name && !name && account.name_set_by_user) sent.name = null;
  if (changed.name && name && name !== account.name) sent.name = name;

  // The server clears owners the new type can't have, so the one shown here goes with it.
  const owned = changed.owner || (setsTax && !canOwn(account.owners));
  if (owned && typed.owner !== null && typed.owner !== "several") {
    const owners = ownersFor(typed.owner, adults, typed.shares.map(fractionOf));
    if (!sameOwners(owners, account.owners)) sent.owners = owners;
  }

  if (typed.tax === "mix") {
    const parts = mixParts(typed.mix);
    if (setsTax) {
      const plan = planFor(parts.map(({ kind }) => kind as Part), account.plan_type, had);
      if (account.kind !== "retirement" || plan !== account.plan_type) {
        Object.assign(sent, { kind: "retirement", plan_type: plan });
      }
    }
    if (withMix) {
      sent.sources = { sources: parts, source_note: "From a statement", as_of: typed.asOf };
    }
  } else if (changed.tax && typed.tax !== choiceOf(account)) {
    Object.assign(sent, taxChange(account, typed.tax!, had));
  }

  if (changed.opening && typed.opening !== account.opening_mode) sent.opening_mode = typed.opening;
  if (changed.beneficiary && typed.beneficiary !== account.beneficiary_id) {
    sent.beneficiary_id = typed.beneficiary;
  }

  // They've looked at all of it, so what's complete is checked off. That goes by what the account
  // will have: the server refuses the rest too when it can't check it off.
  const complete = canBeChecked(account, tax) && canOwn(sent.owners ?? account.owners);
  if (complete && (account.to_check || !account.mapping_confirmed)) sent.confirmed = true;
  return sent;
}
