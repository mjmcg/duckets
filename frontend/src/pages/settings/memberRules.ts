// The rules for members and employers: what's typed, what's wrong with it and what's sent.

export type Kind = "people" | "employers"; // as in the addresses
export type Person = {
  id: number;
  name: string;
  birth_date: string;
  planned_retirement: string | null;
  is_dependent: boolean;
};
export type Employer = { id: number; name: string; symbol: string | null };
export type Row = Person | Employer;

export type Field = "name" | "birth_date" | "planned_retirement" | "symbol";
export type Typed = Record<Field, string> & { is_dependent: boolean };
// Dates begun and not finished. Their value is empty, so only the field itself knows.
export type Half = Partial<Record<Field, boolean>>;
export type Mistakes = Partial<Record<Field, string>>;
export type Sent = Omit<Person, "id"> | { name: string; symbol?: string | null };

export function typedFrom(row: Row | null): Typed {
  const has: Partial<Person & Employer> = row ?? {};
  return {
    name: has.name ?? "",
    birth_date: has.birth_date ?? "",
    planned_retirement: has.planned_retirement ?? "",
    symbol: has.symbol ?? "",
    is_dependent: has.is_dependent ?? false,
  };
}

export function isChanged(typed: Typed, half: Half, row: Row | null): boolean {
  const start = typedFrom(row);
  return (
    typed.name !== start.name ||
    typed.birth_date !== start.birth_date ||
    typed.symbol !== start.symbol ||
    typed.is_dependent !== start.is_dependent ||
    (!typed.is_dependent && typed.planned_retirement !== start.planned_retirement) ||
    Object.values(half).includes(true)
  );
}

// A name that wasn't changed goes back exactly as it's stored: the server then lets it be.
// A ticker that wasn't changed isn't sent: the server would look its stock up again.
export function toSend(kind: Kind, typed: Typed, row: Row | null): Sent {
  const name = typed.name === row?.name ? typed.name : typed.name.trim();
  if (kind === "employers") {
    const capitals = (ticker: string) => ticker.trim().toUpperCase(); // as the server looks it up
    const same = row && capitals(typed.symbol) === capitals(typedFrom(row).symbol);
    return same ? { name } : { name, symbol: typed.symbol.trim() || null };
  }
  return {
    name,
    birth_date: typed.birth_date,
    planned_retirement: (!typed.is_dependent && typed.planned_retirement) || null,
    is_dependent: typed.is_dependent,
  };
}

// Whether a row holds what was sent, as the server keeps it.
export function holds(row: Row, sent: Sent): boolean {
  const has = row as Record<string, unknown>;
  return Object.entries(sent).every(
    ([name, value]) =>
      has[name] === (name === "symbol" && value ? String(value).toUpperCase() : value),
  );
}

const longerThan = (text: string, most: number) => [...text.trim()].length > most;
const plain = (name: string) => name.trim().toLowerCase();
const outside = (date: string, first: string, last: string) =>
  date.length !== 10 || date < first || date > last; // a year of five digits is longer

export function mistakes(
  kind: Kind,
  typed: Typed,
  half: Half,
  row: Row | null,
  rows: Row[],
): Mistakes {
  const wrong: Mistakes = {};
  const name = typed.name.trim();

  if (kind === "employers") {
    if (!name) wrong.name = "Enter the employer's name.";
    else if (longerThan(name, 80)) wrong.name = "Enter a name of 1 to 80 characters.";
    if (longerThan(typed.symbol, 12)) wrong.symbol = "Enter a ticker of up to 12 characters.";
    return wrong;
  }

  const taken = rows.some((other) => other.id !== row?.id && plain(other.name) === plain(name));
  if (!name) wrong.name = "Enter a name.";
  else if (longerThan(name, 25)) wrong.name = "Enter a name of 1 to 25 characters.";
  else if (taken && typed.name !== row?.name) {
    wrong.name = `There's already someone called ${name}. Use a different name.`;
  }

  const { birth_date: born, planned_retirement: retires } = typed;
  const today = new Date().toLocaleDateString("sv-SE"); // here, as year-month-day
  if (half.birth_date) wrong.birth_date = "Enter the full date.";
  else if (!born) wrong.birth_date = "Enter a full birth date.";
  else if (outside(born, "1900-01-01", "9999-12-31")) wrong.birth_date = "Check the year.";
  else if (born > today) wrong.birth_date = "The birth date can't be in the future.";

  if (typed.is_dependent) return wrong;
  if (half.planned_retirement) wrong.planned_retirement = "Enter the full date.";
  else if (retires && outside(retires, "0001-01-01", "2200-12-31")) {
    wrong.planned_retirement = "Check the year.";
  } else if (retires && born && retires <= born) {
    wrong.planned_retirement = "This has to be after the birth date.";
  }
  return wrong;
}

const count = (n: number, thing: string) => `${n} ${thing}${n === 1 ? "" : "s"}`;
const held = [
  ["grants", "stock grant"],
  ["deferred_comp", "deferred comp plan"],
  ["income_streams", "income stream"],
  ["key_dates", "key date"],
] as const;
const known: string[] = ["accounts", "beneficiary_accounts", ...held.map(([use]) => use)];

// What stops them being removed, one sentence for each. Null when there's something it can't name.
export function inUse(
  kind: Kind,
  name: string,
  uses: Readonly<Record<string, number>>,
): string | null {
  const found = Object.keys(uses);
  if (found.length === 0 || found.some((use) => !known.includes(use))) return null;
  const { accounts, beneficiary_accounts: left } = uses;
  const said: string[] = [];
  if (accounts && kind === "employers") {
    const are = accounts === 1 ? "is" : "are";
    said.push(
      `${count(accounts, "account")} ${are} from this employer, so it can't be removed.`,
    );
  } else if (accounts) {
    const them = accounts === 1 ? "it" : "them";
    said.push(`${name} owns ${count(accounts, "account")}. Give ${them} another owner first.`);
  }
  if (left) {
    const those = left === 1 ? "that" : "those";
    said.push(`${name} is the beneficiary of ${count(left, "account")}. Change ${those} first.`);
  }
  const has = held.flatMap(([use, thing]) => (uses[use] ? [count(uses[use], thing)] : []));
  if (has.length > 0) {
    const list = new Intl.ListFormat("en-GB").format(has); // no comma before "and"
    const they = kind === "employers" ? "it" : "they";
    said.push(`${name} still has ${list}, so ${they} can't be removed.`);
  }
  return said.join(" ");
}
