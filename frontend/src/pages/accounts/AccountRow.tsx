import { useId, useState } from "react";
import { Button } from "../../components/ui/button";
import { ErrorMessage, ListField } from "../../components/ui/field";
import { Question } from "../../components/ui/question";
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
import { OwnerButtons } from "./OwnerButtons";
import type { AccountSaves } from "./useAccountSaves";
import { pickOne, sharesOf, taxNames, typeName } from "./words";

export function AccountRow({
  account,
  taxed,
  plan,
  people,
  saves,
}: {
  account: Account;
  taxed: boolean; // whether it asks how the account is taxed
  plan: string | null; // the one it had when the page opened
  people: Person[];
  saves: AccountSaves;
}) {
  const id = useId();
  const [leaving, setLeaving] = useState<Choice | null>(null); // a mix, for this
  const { waiting, late, saved, failure, had } = saves.of(account);
  const { name, owners } = account;
  const adults = people.filter((person) => !person.is_dependent);
  const isDependent = (one: number) => people.some((p) => p.id === one && p.is_dependent);
  const choice = choiceOf(account);
  const owner = ownerOf(account, adults);
  const dependent = people.filter((person) => person.is_dependent && person.id === owner);

  // The server clears owners that a new type doesn't allow. The ones it had say why.
  const problem = ownerProblem(
    account.one_owner,
    account.kind === "education_529",
    (owners.length > 0 ? owners : had).map(({ person_id }) => person_id),
    isDependent,
  );
  let message = failure;
  if (!message && problem) message = pickOne(problem, adults);
  if (!message && choice === "" && owners.length > 0) {
    message = "Choose how it's taxed to finish checking it.";
  }

  const even = owners.every(({ share }) => sameNumber(share, "0.5"));
  const facts = [
    typeName(account),
    account.value === null ? null : formatMoney(account.value),
    account.source_label === "Snapshot" ? "From a file" : null,
    ...people.filter((p) => p.id === account.beneficiary_id).map((p) => `For ${p.name}`),
    account.is_closed ? "Closed" : null,
    owner === "several" || (owner === "both" && !even) ? sharesOf(account, people) : null,
  ].filter(Boolean);

  const send = (picked: Choice) => void saves.save(account, pressTax(account, picked, plan, isDependent));

  function pick(picked: Choice) {
    if (waiting || picked === choice) return;
    if (picked === "mix") return;
    if (account.sources.length > 1) setLeaving(picked);
    else send(picked);
  }

  return (
    <li className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-t border-line py-2.5">
      <div className="min-w-0 flex-[1_1_12.5rem] wrap-anywhere">
        <p className="font-semibold">{name}</p>
        <p className="text-small text-ink-muted">{facts.join(" · ")}</p>
      </div>
      {(taxed && choice !== null) || choice === "" ? (
        <div className="w-44 shrink-0 @max-[43rem]:order-2 @max-[43rem]:w-full">
          <ListField
            aria-disabled={waiting}
            id={`${id}-tax`}
            label={`How ${name} is taxed`}
            labelHidden
            value={choice}
            onChange={(event) => pick(event.target.value as Choice)}
          >
            {(choice === "" ? (["", ...offered(account)] as const) : offered(account)).map((each) => (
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
          dependents={dependent}
          label={`Who owns ${name}`}
          owner={owner}
          waiting={waiting}
          onPress={(picked) => {
            const sent = pressOwner(account, picked, adults);
            if (sent) void saves.save(account, sent);
          }}
        />
      ) : null}
      {message ? (
        <div className="flex basis-full justify-end @max-[43rem]:order-4 @max-[43rem]:justify-start">
          <ErrorMessage>{message}</ErrorMessage>
        </div>
      ) : null}
      {/* Always drawn, so what it says is read out. */}
      <p
        className={
          late ? "basis-full text-right text-small @max-[43rem]:order-4 @max-[43rem]:text-left" : "sr-only"
        }
        role="status"
      >
        {late ? NOT_YET : waiting ? "Saving…" : saved ? "Saved" : null}
      </p>
      {leaving ? (
        <Question
          title={`Change ${name} to ${taxNames[leaving]}?`}
          onClose={() => setLeaving(null)}
        >
          <p className="mt-1.5">
            Its pre-tax, Roth and after-tax amounts are removed. To get them back, you'd enter them
            again.
          </p>
          <div className="mt-5 flex flex-wrap gap-2">
            <Button
              kind="main"
              onClick={() => {
                setLeaving(null);
                send(leaving);
              }}
            >
              Change
            </Button>
            {/* The cursor starts here: Enter pressed twice removes nothing. */}
            <Button data-dialog-initial-focus onClick={() => setLeaving(null)}>
              Cancel
            </Button>
          </div>
        </Question>
      ) : null}
    </li>
  );
}
