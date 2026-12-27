import { LoaderCircle, Pencil } from "lucide-react";
import { type KeyboardEvent, useId, useState } from "react";
import { ErrorMessage, ListField } from "../../components/ui/field";
import { formatMoney } from "../../lib/format";
import { NOT_YET } from "../settings/answers";
import type { Person } from "../settings/memberRules";
import {
  type Account,
  type Choice,
  choiceOf,
  offered,
  ownerOf,
  ownerProblem,
  pressOwner,
  pressTax,
  sameNumber,
} from "./accountRules";
import { LeaveMix } from "./LeaveMix";
import { OwnerButtons } from "./OwnerButtons";
import type { AccountSaves } from "./useAccountSaves";
import { pickOne, sharesOf, taxNames, typeName } from "./words";

export function AccountRow({
  account,
  taxed,
  people,
  saves,
  quiet,
  onEdit,
}: {
  account: Account;
  taxed: boolean; // whether it asks how the account is taxed
  people: Person[];
  saves: AccountSaves;
  quiet: boolean; // its window is open, and says how a save went
  onEdit: (asMix: boolean) => void;
}) {
  const id = useId();
  // A mix, for this, with the account as it was when that was asked.
  const [leaving, setLeaving] = useState<{ to: Choice; from: Account } | null>(null);
  const { waiting, late, saved, isStale, failure, had } = saves.of(account);
  const { name, owners } = account;
  const adults = people.filter((person) => !person.is_dependent);
  const choice = choiceOf(account);
  const owner = ownerOf(account, adults);
  const isDependent = (one: number) => people.some((p) => p.id === one && p.is_dependent);

  // The server clears owners that a new type doesn't allow. The ones it had say why.
  const problem = ownerProblem(
    account.one_owner,
    account.kind === "education_529",
    (owners.length > 0 ? owners : had).map(({ person_id }) => person_id),
    isDependent,
  );
  let message = isStale ? "This account has changed. Choose again." : failure;
  if (quiet) message = null;
  if (!message && problem) message = pickOne(problem, adults);
  if (!message && choice === "" && owners.length > 0) {
    message = "Choose how it's taxed to finish checking it.";
  }
  const messageId = message ? `${id}-message` : undefined;

  const isEven = owners.every(({ share }) => sameNumber(share, "0.5"));
  const facts = [
    typeName(account),
    account.value === null ? null : formatMoney(account.value),
    account.source_label === "Snapshot" ? "From a file" : null,
    ...people.filter((p) => p.id === account.beneficiary_id).map((p) => `For ${p.name}`),
    account.is_closed ? "Closed" : null,
    owner === "several" || (owner === "both" && !isEven) ? sharesOf(account, people) : null,
  ].filter(Boolean);

  const send = (picked: Choice, from = account) =>
    void saves.save(from, pressTax(from, picked, saves.planOf(from), isDependent));

  function pick(picked: Choice) {
    if (waiting || picked === choice) return;
    if (picked === "mix") onEdit(true);
    else if (account.sources.length > 1) setLeaving({ to: picked, from: account });
    else send(picked);
  }

  // On a closed list these keys choose, and here choosing saves each one they pass. So they open it.
  function openByKey(event: KeyboardEvent<HTMLSelectElement>) {
    const { key, ctrlKey, altKey, metaKey, currentTarget: list } = event;
    const chooses = /^(Arrow(Up|Down|Left|Right)|Home|End|Page(Up|Down)|\S)$/u.test(key);
    if (!chooses || ctrlKey || altKey || metaKey || !list.showPicker) return;
    event.preventDefault();
    if (!waiting) list.showPicker();
  }

  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-t border-line py-2.5">
      <div className="min-w-0 flex-[1_1_12.5rem] wrap-anywhere">
        <p className="font-semibold">{name}</p>
        <p className="text-small text-ink-muted">{facts.join(" · ")}</p>
      </div>
      {choice === "" || (taxed && choice !== null) ? (
        <div className="w-44 shrink-0 @max-[43rem]:order-2 @max-[43rem]:w-full">
          <ListField
            aria-describedby={messageId}
            aria-disabled={waiting}
            id={`${id}-tax`}
            label={`How ${name} is taxed`}
            labelHidden
            value={choice}
            onChange={(event) => pick(event.target.value as Choice)}
            onKeyDown={openByKey}
          >
            {choice === "" ? <option value="">{taxNames[""]}</option> : null}
            {offered(account).map((each) => (
              <option key={each} value={each}>
                {taxNames[each]}
              </option>
            ))}
          </ListField>
        </div>
      ) : null}
      {adults.length > 0 ? (
        <OwnerButtons
          adults={adults}
          both={!account.one_owner}
          className="w-60 shrink-0 @max-[43rem]:order-3 @max-[43rem]:w-full"
          dependents={people.filter((person) => person.is_dependent && person.id === owner)}
          describedBy={messageId}
          label={`Who owns ${name}`}
          owner={owner}
          waiting={waiting}
          onPress={(picked) => {
            const sent = pressOwner(account, picked, adults);
            if (sent) void saves.save(account, sent);
            else saves.forget(account.id); // it's as they want it, so "Try again" no longer holds
          }}
        />
      ) : null}
      <button
        aria-disabled={waiting}
        aria-label={`Edit ${name}`}
        className="-mr-2 grid min-h-control min-w-control shrink-0 place-items-center rounded-control text-ink-muted hover:bg-sunk hover:text-ink aria-disabled:cursor-progress @max-[43rem]:order-1"
        type="button"
        onClick={() => {
          if (!waiting) onEdit(false);
        }}
      >
        {waiting ? (
          <LoaderCircle
            aria-hidden="true"
            className="motion-safe:animate-spin"
            size={18}
            strokeWidth={1.9}
          />
        ) : (
          <Pencil aria-hidden="true" size={18} strokeWidth={1.9} />
        )}
      </button>
      {message ? (
        <div className="flex basis-full justify-end @max-[43rem]:order-4 @max-[43rem]:justify-start">
          <ErrorMessage id={messageId}>{message}</ErrorMessage>
        </div>
      ) : null}
      {/* Always drawn, so what it says is read out. */}
      <p
        className={
          late && !quiet
            ? "basis-full text-right text-small @max-[43rem]:order-4 @max-[43rem]:text-left"
            : "sr-only"
        }
        role="status"
      >
        {quiet ? null : late ? NOT_YET : waiting ? "Saving…" : saved ? "Saved" : null}
      </p>
      {leaving ? (
        <LeaveMix
          name={name}
          to={leaving.to}
          onChange={() => send(leaving.to, leaving.from)}
          onClose={() => setLeaving(null)}
        />
      ) : null}
    </li>
  );
}
