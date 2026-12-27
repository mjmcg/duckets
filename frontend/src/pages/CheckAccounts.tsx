import { useId, useState } from "react";
import { Link, useNavigate } from "react-router";
import { Button, linkClasses } from "../components/ui/button";
import { householdPath, useHouseholdId } from "../households/HouseholdContext";
import { type Account, type Card as CardKey, cardOf, type Choice, offered } from "./accounts/accountRules";
import { AccountRow } from "./accounts/AccountRow";
import { AccountWindow } from "./accounts/AccountWindow";
import { PressButton } from "./accounts/OwnerButtons";
import { useAccounts, useAccountSaves } from "./accounts/useAccountSaves";
import { taxHelp, taxNames } from "./accounts/words";
import { counted } from "./imports/reads";
import type { Person } from "./settings/memberRules";
import { Card, Unread } from "./settings/parts";
import { useRows } from "./settings/useMembers";

const cards: { key: CardKey; title: string }[] = [
  { key: "banking", title: "Banking" },
  { key: "investing", title: "Investing" },
  { key: "property", title: "Property & Loans" },
];

// What a row keeps, whatever's chosen on it, until New and All are switched.
type Kept = {
  card: CardKey;
  taxed: boolean; // it asks how the account is taxed
  isNew: boolean; // to check then, or since
  plan: string | null; // kept through a switch too: a wrong press can take it from the account
};

// The same map when there's nothing to add.
function keep(kept: Map<number, Kept>, accounts: Account[], switched = false) {
  const next = new Map(kept);
  let changed = switched;
  for (const account of accounts) {
    const { id, kind, to_check, plan_type } = account;
    const had = kept.get(id);
    const plan = plan_type ?? had?.plan ?? null;
    if (had && !switched) {
      const isNew = had.isNew || to_check;
      if (isNew === had.isNew && plan === had.plan) continue;
      next.set(id, { ...had, isNew, plan });
    } else {
      const card = cardOf(account);
      next.set(id, { card, taxed: card === "investing" || kind === "fsa", isNew: to_check, plan });
    }
    changed = true;
  }
  return changed ? next : kept;
}

export function CheckAccounts() {
  const householdId = useHouseholdId();
  const accountsQuery = useAccounts();
  const peopleQuery = useRows("people");
  const saves = useAccountSaves();
  const [all, setAll] = useState(false);
  const [showClosed, setShowClosed] = useState(false);
  const [keptRows, setKept] = useState<Map<number, Kept>>(new Map());
  const [open, setOpen] = useState<{ account: Account; asMix: boolean } | null>(null);

  const accounts = accountsQuery.data?.accounts;
  const people = peopleQuery.data as Person[] | undefined;
  const kept = keep(keptRows, accounts ?? []);
  if (kept !== keptRows) setKept(kept);

  // One at a time. A list from before may be out of date, so its rows stay but it's said.
  const unread = [
    { query: accountsQuery, what: "the accounts" },
    { query: peopleQuery, what: "the members" },
  ].find(({ query }) => !query.data || query.isError || query.fetchStatus === "paused");
  if (!accounts || !people) return unread ? <Unread {...unread} /> : null;

  const adults = people.filter((person) => !person.is_dependent);
  const toCheck = accounts.filter(({ to_check }) => to_check).length;
  const shown = accounts.filter(({ id, is_closed }) =>
    all ? !is_closed || showClosed : kept.get(id)!.isNew,
  );
  const settings = householdPath(householdId, "/settings/household");

  const show = (showAll: boolean) => {
    if (showAll === all) return;
    setAll(showAll);
    setKept(keep(kept, accounts, true));
  };

  return (
    <div className="space-y-3.5">
      {unread ? <Unread {...unread} /> : null}
      <div className="flex flex-wrap items-center justify-between gap-x-5 gap-y-2">
        <div className="min-w-0 flex-[1_1_18.75rem]">
          {unread ? null : (
            <>
              <h2 className="text-heading font-semibold">
                <span role="status">
                  {toCheck > 0 ? `${counted(toCheck, "account")} to check` : "All accounts are checked"}
                </span>
              </h2>
              <p className="mt-0.5 max-w-[62ch] text-pretty text-ink-muted">
                {toCheck > 0
                  ? `Say who owns ${toCheck > 1 ? "each one" : "it"}. Both means half each. ${
                      toCheck > 1 ? "They already count" : "It already counts"
                    } in your totals.${
                      people.length > adults.length
                        ? " For a dependent's own account, use the pencil."
                        : ""
                    }`
                  : "New ones show up here after a Quicken read or a file upload."}
              </p>
            </>
          )}
        </div>
        <div aria-label="Show" className="flex gap-2" role="group">
          <PressButton className="px-3.5!" pressed={!all} onClick={() => show(false)}>
            New
          </PressButton>
          <PressButton className="px-3.5!" pressed={all} onClick={() => show(true)}>
            All
          </PressButton>
        </div>
      </div>
      {adults.length === 0 ? <NoMembers settings={settings} /> : null}
      {cards.map(({ key, title }) => {
        const rows = shown.filter(({ id }) => kept.get(id)!.card === key);
        if (rows.length === 0) return null;
        return (
          <Card aria-label={title} className="@container pt-2.5! pb-0.5!" key={key}>
            {key === "investing" ? (
              <TaxTypes title={title} withFsa={rows.some((row) => offered(row).includes("fsa"))} />
            ) : (
              <h3 className="flex min-h-9 items-center text-title font-bold">{title}</h3>
            )}
            <ul>
              {rows.map((account) => (
                <AccountRow
                  account={account}
                  key={account.id}
                  people={people}
                  plan={kept.get(account.id)!.plan}
                  quiet={open?.account.id === account.id}
                  saves={saves}
                  taxed={kept.get(account.id)!.taxed}
                  onEdit={(asMix) => {
                    saves.forget(account.id);
                    setOpen({ account, asMix });
                  }}
                />
              ))}
            </ul>
          </Card>
        );
      })}
      {shown.length === 0 ? <p className="text-ink-muted">Nothing new.</p> : null}
      {all && accounts.some(({ is_closed }) => is_closed) ? (
        <ShowClosed on={showClosed} onChange={setShowClosed} />
      ) : null}
      {adults.length > 0 ? (
        <p className="flex flex-wrap items-center gap-x-1.5 text-ink-muted">
          Someone missing?
          <Link className={linkClasses} to={settings}>
            Add them in Settings
          </Link>
        </p>
      ) : null}
      {open ? (
        <AccountWindow
          account={accounts.find(({ id }) => id === open.account.id) ?? open.account}
          asMix={open.asMix}
          people={people}
          plan={kept.get(open.account.id)!.plan}
          saves={saves}
          onClose={() => setOpen(null)}
        />
      ) : null}
    </div>
  );
}

function NoMembers({ settings }: { settings: string }) {
  const navigate = useNavigate();
  return (
    <Card className="flex flex-wrap items-center justify-between gap-x-5 gap-y-2.5 bg-info-subtle!">
      <div className="flex-[1_1_13.75rem]">
        <p className="font-semibold">First, add your household's members</p>
        <p className="mt-0.5 text-ink-muted">Then you can say who owns each account.</p>
      </div>
      <Button kind="main" onClick={() => void navigate(settings)}>
        Add members
      </Button>
    </Card>
  );
}

const explained: Choice[] = ["taxable", "deferred", "roth", "hsa", "fsa", "529", "mix"];

function TaxTypes({ title, withFsa }: { title: string; withFsa: boolean }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <>
      <div className="flex min-h-9 flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <h3 className="text-title font-bold">{title}</h3>
        <Button
          aria-controls={id}
          aria-expanded={open}
          className="-mr-2.5"
          kind="quiet"
          size="small"
          onClick={() => setOpen(!open)}
        >
          What do the tax types mean?
        </Button>
      </div>
      <dl
        className="mt-1 mb-2.5 space-y-1 rounded-control bg-info-subtle px-3 py-2.5 text-small @max-[43rem]:space-y-2"
        hidden={!open}
        id={id}
      >
        {explained
          .filter((choice) => choice !== "fsa" || withFsa)
          .map((choice) => (
            <div className="grid gap-x-3 @min-[43rem]:grid-cols-[8.75rem_minmax(0,1fr)]" key={choice}>
              <dt className="font-semibold">{taxNames[choice].replace("…", "")}</dt>
              <dd>{taxHelp[choice]}</dd>
            </div>
          ))}
      </dl>
    </>
  );
}

function ShowClosed({ on, onChange }: { on: boolean; onChange: (on: boolean) => void }) {
  const id = useId();
  return (
    <div className="flex min-h-11 items-center justify-between gap-3">
      <span className="font-medium" id={id}>
        Show closed accounts
      </span>
      <button
        aria-checked={on}
        aria-labelledby={id}
        className="group flex min-h-control min-w-control shrink-0 cursor-pointer items-center justify-end rounded-control"
        role="switch"
        type="button"
        onClick={() => onChange(!on)}
      >
        <span className="flex h-6 w-10 items-center rounded-pill border border-field-line bg-field-line p-0.5 transition-colors duration-(--duration-fast) group-aria-checked:border-accent group-aria-checked:bg-accent">
          <span className="size-4.5 rounded-pill bg-card transition-transform duration-(--duration-fast) group-aria-checked:translate-x-4 forced-colors:bg-[ButtonText]" />
        </span>
      </button>
    </div>
  );
}
