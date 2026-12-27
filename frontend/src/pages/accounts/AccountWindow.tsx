import { type FocusEvent, useEffect, useId, useRef, useState } from "react";
import { ErrorMessage, ListField, TextField } from "../../components/ui/field";
import { FormWindow } from "../settings/FormWindow";
import type { Person } from "../settings/memberRules";
import {
  type Field,
  isChanged,
  mistakes,
  ownerWrong,
  toSend,
  type Typed,
  typedFrom,
} from "./accountForm";
import {
  type Account,
  cardOf,
  type Choice,
  choiceOf,
  hasOneOwner,
  holds,
  offered,
  type Owner,
  type Part,
  sameOwners,
  type Sent,
  storedMix,
  wrongAmounts,
  wrongShares,
} from "./accountRules";
import { LeaveMix } from "./LeaveMix";
import { OwnerButtons } from "./OwnerButtons";
import type { AccountSaves } from "./useAccountSaves";
import { sharesOf, taxHelp, taxNames } from "./words";

const fields: Field[] = ["name", "owner", "share", "mix", "asOf"]; // as they're drawn
// In the order of accountRules' parts, which `wrongAmounts` goes by.
const amounts: { part: Part; label: string }[] = [
  { part: "pre_tax", label: "Pre-tax ($)" },
  { part: "roth", label: "Roth ($)" },
  { part: "after_tax", label: "After-tax ($)" },
];
const openings = [
  {
    value: "full_history",
    label: "Every transaction",
    help: "Duckets works out the tax lots itself. The most complete.",
  },
  {
    value: "quicken_lots",
    label: "Quicken's tax lots today",
    help: "For when old history is missing or wrong.",
  },
];

// What an account's fields said, with its owners themselves: "both" doesn't tell their shares.
type Base = { typed: Typed; owners: Owner[] };
const THEIRS =
  "Someone changed this account's owner or tax type while you had it open. Discard your changes to see what it has now.";

// Everything about one account that isn't the usual quick answer.
export function AccountWindow({
  account,
  asMix,
  plan,
  people: peopleNow,
  saves,
  onClose,
}: {
  account: Account;
  asMix: boolean; // opened by choosing "A mix…"
  plan: string | null; // the one it had when the page opened
  people: Person[];
  saves: AccountSaves;
  onClose: () => void;
}) {
  const id = useId();
  const [people] = useState(peopleNow); // as it opened: shares typed for two can't go to two others
  const adults = people.filter((person) => !person.is_dependent);
  const dependents = people.filter((person) => person.is_dependent);
  // The account as it opened, or as Discard loaded it, or as a lost save of theirs turned out.
  const [base, setBase] = useState<Base>(() => ({
    typed: typedFrom(account, adults),
    owners: account.owners,
  }));
  // The last save nobody answered, and what it would leave.
  const [lost, setLost] = useState<(Base & { sent: Sent }) | null>(null);
  const isStill = ({ typed, owners }: Base) =>
    sameOwners(account.owners, owners) && choiceOf(account) === typed.tax;
  const isLanded = lost !== null && holds(account, lost.sent) && isStill(lost);
  const isTheirs = !isLanded && !isStill(base);
  const start = isLanded ? lost.typed : base.typed;
  const [isStopped, setStopped] = useState(false); // by someone else's change, at the last Save
  const [typed, setTyped] = useState<Typed>({ ...start, ...(asMix ? { tax: "mix" } : {}) });
  const [half, setHalf] = useState(false); // the date is only begun
  const [told, setTold] = useState<Partial<Record<Field, boolean>>>({}); // of what's wrong there
  const [leaving, setLeaving] = useState<Choice | null>(null); // a mix, for this
  const formRef = useRef<HTMLFormElement>(null);
  const openRef = useRef(true);
  useEffect(() => {
    openRef.current = true;
    return () => {
      openRef.current = false;
    };
  }, []);

  const { waiting, late, failure } = saves.of(account);
  const wrong = mistakes(typed, start, half, account, people);
  const shown = (field: Field) => (told[field] ? wrong[field] : null);
  // Of the fields that share a message, those it's about.
  const about: Partial<Record<Field, boolean[]>> = {
    share: wrongShares(typed.shares),
    mix: wrongAmounts(typed.mix, storedMix(account)),
  };
  const { tax } = typed;
  const oneOwner = tax !== null && hasOneOwner(tax);
  const calls = account.source_label === "Quicken" ? "Quicken" : "the file";
  // Once a lost save turns out saved, Save stays on: it sends what's left, if anything, and closes.
  const hasChanges = (half: boolean) => isLanded || isChanged(typed, start, half);

  // Read when it matters: a browser sends no event for a date that's only begun.
  const readHalf = () => {
    const input = formRef.current?.elements.namedItem("asOf") as HTMLInputElement | null;
    return input?.validity.badInput === true;
  };

  // A message is about what was there, so it goes at the first change.
  function type(change: Partial<Typed>, ...about: Field[]) {
    if (waiting) return;
    setTyped((now) => ({ ...now, ...change }));
    setHalf(readHalf());
    setTold((now) => ({ ...now, ...Object.fromEntries(about.map((field) => [field, false])) }));
  }

  // What's wrong shows on leaving a field, or its whole set. One that's empty isn't called wrong
  // until Save.
  const leave = (field: Field, isEmpty: boolean) => (event: FocusEvent<HTMLElement>) => {
    if (event.currentTarget.contains(event.relatedTarget)) return;
    const now = readHalf();
    setHalf(now);
    if (!isEmpty || now) setTold((before) => ({ ...before, [field]: true }));
  };

  function pickTax(picked: Choice) {
    if (waiting) return;
    if (account.sources.length > 1 && picked !== "mix" && (tax === "mix" || tax === "")) {
      setLeaving(picked);
    } else {
      type({ tax: picked }, "share", "mix", "asOf");
    }
  }

  function discard() {
    const now = typedFrom(account, adults);
    setBase({ typed: now, owners: account.owners });
    setLost(null);
    setTyped(now);
    setHalf(false);
    setTold({});
    setStopped(false);
    saves.forget(account.id);
  }

  async function save() {
    setStopped(isTheirs);
    if (isTheirs) return;
    const now = readHalf();
    const found = mistakes(typed, start, now, account, people);
    setHalf(now);
    setTold(Object.fromEntries(fields.map((field) => [field, true])));
    const first = fields.find((field) => found[field]);
    if (first) {
      saves.forget(account.id);
      const inputs = formRef.current?.querySelectorAll<HTMLElement>(
        `[data-first="${first}"] :is(input, button)`,
      );
      inputs?.[about[first]?.indexOf(true) ?? 0]?.focus();
      return;
    }
    const sent = toSend(typed, start, account, people, plan);
    const saved = await saves.save(account, sent);
    if (saved === null) {
      if (isLanded) setBase(lost); // or the one before would be taken for someone else's
      setLost({ typed, sent, owners: sent.owners ?? account.owners });
    }
    if (saved && openRef.current) onClose();
  }

  const help = [
    tax === null ? null : taxHelp[tax],
    tax === ""
      ? `Duckets couldn't tell from ${calls}. The account stays to check until you choose.`
      : null,
    account.sources.length > 1 && tax !== "mix" && tax !== ""
      ? "Saving removes the amounts in its mix."
      : null,
  ].filter(Boolean);
  const isEmptied = typed.name.trim() === "";
  const amountsEmpty = amounts.every(({ part }) => !typed.mix[part].trim());
  // One who's no longer a dependent stays until it's changed.
  const beneficiaries = people.filter(
    (one) => one.is_dependent || one.id === start.beneficiary,
  );

  // The question is beside the window, not in it: closing both would lose the cursor.
  return (
    <>
      <FormWindow
        changed={hasChanges(half)}
        failure={isStopped && isTheirs ? THEIRS : failure}
        formRef={formRef}
        late={late}
        title="Edit account"
        unsaved={`You changed “${account.name}” and haven't saved it.`}
        waiting={waiting}
        working={waiting && "Saving…"}
        wouldLose={() => hasChanges(readHalf())}
        onClose={() => {
          if (!waiting) saves.forget(account.id);
          onClose();
        }}
        onDiscard={discard}
        onSave={() => void save()}
      >
        <div data-first="name">
          <TextField
            autoComplete="off"
            clearError={() => undefined} // `type` does
            data-dialog-initial-focus={asMix ? undefined : true}
            error={shown("name")}
            help={
              isEmptied
                ? `Saving puts back what ${calls} calls it: “${account.imported_name}”.`
                : account.imported_name === account.name
                  ? null
                  : `${calls === "Quicken" ? calls : "The file"} calls it “${account.imported_name}”.`
            }
            id={`${id}-name`}
            label="Name"
            readOnly={waiting}
            value={typed.name}
            onBlur={leave("name", isEmptied)}
            onChange={(event) => type({ name: event.target.value }, "name")}
          />
        </div>

        {adults.length > 0 ? (
          <div data-first="owner">
            <p className="mb-1 text-small font-semibold">Who owns it</p>
            {typed.owner === "several" ? (
              <p className="mb-1.5 wrap-anywhere">{sharesOf(account, people)}</p>
            ) : null}
            <OwnerButtons
              adults={adults}
              both={!oneOwner}
              dependents={tax === "529" ? [] : dependents}
              describedBy={wrong.owner ? `${id}-owner-error` : undefined}
              label="Who owns it"
              owner={typed.owner}
              waiting={waiting}
              onPress={(owner) => type({ owner }, "share")}
            />
            {wrong.owner ? (
              <div className="mt-1.5">
                <ErrorMessage id={`${id}-owner-error`}>{wrong.owner}</ErrorMessage>
              </div>
            ) : null}
          </div>
        ) : null}

        {typed.owner === "both" && !oneOwner && !ownerWrong(typed, account, people) ? (
          <div
            aria-label="Shares"
            className="space-y-1.5"
            data-first="share"
            role="group"
            onBlur={leave("share", typed.shares.every((share) => !share.trim()))}
          >
            <div className="grid grid-cols-2 gap-3">
              {adults.map((adult, i) => (
                <TextField
                  autoComplete="off"
                  errorId={shown("share") && about.share?.[i] ? `${id}-share-error` : undefined}
                  id={`${id}-share-${i}`}
                  inputMode="decimal"
                  key={adult.id}
                  label={`${adult.name}'s share (%)`}
                  readOnly={waiting}
                  value={typed.shares[i]}
                  onChange={({ target }) => {
                    const shares = typed.shares.map((share, at) => (at === i ? target.value : share));
                    type({ shares }, "share");
                  }}
                />
              ))}
            </div>
            {shown("share") ? (
              <ErrorMessage id={`${id}-share-error`}>{shown("share")}</ErrorMessage>
            ) : null}
          </div>
        ) : null}

        {tax !== null ? (
          <ListField
            aria-disabled={waiting}
            help={help.length > 0 ? help.join(" ") : null}
            id={`${id}-tax`}
            label="How it's taxed"
            value={tax}
            onChange={(event) => pickTax(event.target.value as Choice)}
          >
            {(tax === "" || start.tax === ""
              ? (["", ...offered(account)] as const)
              : offered(account)
            ).map((choice) => (
              <option key={choice} value={choice}>
                {taxNames[choice]}
              </option>
            ))}
          </ListField>
        ) : null}

        {tax === "529" ? (
          <ListField
            aria-disabled={waiting}
            help={
              dependents.length > 0
                ? "The dependent this 529 is for."
                : "Add a dependent in Settings, under Household, to pick one."
            }
            id={`${id}-beneficiary`}
            label="Beneficiary"
            optional
            value={typed.beneficiary ?? ""}
            onChange={(event) => type({ beneficiary: Number(event.target.value) || null })}
          >
            <option value="">Not set</option>
            {beneficiaries.map((person) => (
              <option key={person.id} value={person.id}>
                {person.name}
              </option>
            ))}
          </ListField>
        ) : null}

        {tax === "mix" ? (
          <fieldset className="min-w-0 space-y-3">
            <legend className="mb-0 text-small font-semibold">What's in it</legend>
            <p className="mt-1 text-small text-ink-muted">
              Copy these from one statement. Duckets keeps the same split as the balance changes.
            </p>
            <div
              aria-label="Amounts"
              className="space-y-1.5"
              data-first="mix"
              role="group"
              onBlur={leave("mix", amountsEmpty)}
            >
              <div className="grid grid-cols-3 gap-3 max-tablet:grid-cols-1">
                {amounts.map(({ part, label }, i) => (
                  <TextField
                    autoComplete="off"
                    data-dialog-initial-focus={asMix && i === 0 ? true : undefined}
                    errorId={shown("mix") && about.mix?.[i] ? `${id}-mix-error` : undefined}
                    id={`${id}-${part}`}
                    inputMode="decimal"
                    key={part}
                    label={label}
                    readOnly={waiting}
                    value={typed.mix[part]}
                    onChange={(event) =>
                      type({ mix: { ...typed.mix, [part]: event.target.value } }, "mix")
                    }
                  />
                ))}
              </div>
              {shown("mix") ? (
                <ErrorMessage id={`${id}-mix-error`}>{shown("mix")}</ErrorMessage>
              ) : null}
            </div>
            <div data-first="asOf">
              <TextField
                autoComplete="off"
                clearError={() => undefined} // `type` does
                error={shown("asOf")}
                id={`${id}-as-of`}
                label="Statement date"
                max="9999-12-31"
                name="asOf"
                readOnly={waiting}
                type="date"
                value={typed.asOf}
                onBlur={leave("asOf", !typed.asOf)}
                onChange={(event) => type({ asOf: event.target.value }, "asOf")}
                onKeyUp={() => setHalf(readHalf())}
              />
            </div>
          </fieldset>
        ) : null}

        {cardOf(account) === "investing" &&
        account.source_label === "Quicken" &&
        account.tracking_mode === "transactions" ? (
          <fieldset className="min-w-0 space-y-2">
            <legend className="mb-1 text-small font-semibold">Where its history starts</legend>
            {openings.map(({ value, label, help: about }) => (
              <label
                className="relative block cursor-pointer rounded-control border border-field-line bg-card px-3.5 py-2.5 hover:bg-sunk has-checked:border-accent has-checked:bg-row-on has-checked:text-row-ink has-focus-visible:outline-2 has-focus-visible:outline-offset-2 has-focus-visible:outline-focus-ring forced-colors:has-checked:outline-2"
                key={value}
              >
                <input
                  checked={typed.opening === value}
                  className="absolute inset-0 m-0 cursor-pointer opacity-0"
                  name={`${id}-opening`}
                  type="radio"
                  value={value}
                  onChange={() => type({ opening: value })}
                />
                <span className="block font-semibold">{label}</span>
                <span className="block text-small">{about}</span>
              </label>
            ))}
            <p className="text-small text-ink-muted">
              A change takes effect the next time Quicken is read.
            </p>
          </fieldset>
        ) : null}
      </FormWindow>
      {leaving ? (
        <LeaveMix
          name={account.name}
          to={leaving}
          onChange={() => type({ tax: leaving }, "share", "mix", "asOf")}
          onClose={() => setLeaving(null)}
        />
      ) : null}
    </>
  );
}
