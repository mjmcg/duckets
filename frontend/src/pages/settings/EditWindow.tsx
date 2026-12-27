import { type FormEvent, useEffect, useId, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { ApiError, isPageLeaving } from "../../api/client";
import { Button } from "../../components/ui/button";
import { Choices } from "../../components/ui/choices";
import { ErrorMessage, TextField } from "../../components/ui/field";
import { Question } from "../../components/ui/question";
import {
  type Field,
  type Half,
  inUse,
  isChanged,
  type Kind,
  type Mistakes,
  mistakes,
  type Row,
  toSend,
  typedFrom,
} from "./memberRules";
import { isGone, useChange, whyNot } from "./useMembers";

const fields: Field[] = ["name", "birth_date", "planned_retirement", "symbol"]; // as they're drawn

// Adds a member or an employer, or with a row changes or removes that one.
export function EditWindow({
  kind,
  row,
  rows,
  onClose,
  onSaved,
  onRemoved,
}: {
  kind: Kind;
  row: Row | null;
  rows: Row[]; // the ones there are, for a name that's taken
  onClose: () => void;
  onSaved: (saved: Row) => void;
  onRemoved: (removed: Row) => void;
}) {
  const [typed, setTyped] = useState(() => typedFrom(row));
  const [half, setHalf] = useState<Half>({});
  const [wrong, setWrong] = useState<Mistakes>({});
  const [failure, setFailure] = useState<string | null>(null);
  const [gone, setGone] = useState(false); // someone else has removed it
  const [sending, setSending] = useState<"save" | "remove" | null>(null);
  const [asking, setAsking] = useState<"close" | "remove" | null>(null);
  const [round, setRound] = useState(0); // a new form after Discard, or a half-typed date stays
  const sendingRef = useRef(false);
  const triedRef = useRef(false);
  const formRef = useRef<HTMLFormElement>(null);
  const removeRef = useRef<HTMLButtonElement>(null);
  const kindId = useId();
  const change = useChange();
  const noun = kind === "people" ? "member" : "employer";
  const changed = !gone && isChanged(typed, half, row);

  const input = (field: Field) =>
    formRef.current?.elements.namedItem(field) as HTMLInputElement | null | undefined;
  // Read when it matters: a browser sends no event for a date that's only begun.
  const readHalf = (): Half => ({
    birth_date: input("birth_date")?.validity.badInput === true,
    planned_retirement: input("planned_retirement")?.validity.badInput === true,
  });

  const wouldLose = () => !gone && isChanged(typed, readHalf(), row);

  // The browser's own question. Never when Duckets is leaving by itself: a session that has ended
  // isn't held up.
  useEffect(() => {
    const ask = (event: BeforeUnloadEvent) => {
      if (!isPageLeaving() && wouldLose()) event.preventDefault();
    };
    window.addEventListener("beforeunload", ask);
    return () => window.removeEventListener("beforeunload", ask);
  });

  // The messages of the other fields stay while they're true.
  function type(field: Field, value: string) {
    const next = { ...typed, [field]: value };
    const now = readHalf();
    const still = mistakes(kind, next, now, row, rows);
    setTyped(next);
    setHalf(now);
    setWrong((shown) =>
      Object.fromEntries(
        fields.flatMap((each) =>
          each !== field && shown[each] && still[each] ? [[each, still[each]]] : [],
        ),
      ),
    );
  }

  function leave(field: Field) {
    const now = readHalf();
    setHalf(now);
    if (!typed[field].trim() && !now[field] && !triedRef.current) return;
    setWrong((shown) => ({ ...shown, [field]: mistakes(kind, typed, now, row, rows)[field] }));
  }

  const control = (field: Field) => ({
    autoComplete: "off",
    clearError: () => undefined, // `type` does, with the rest
    error: wrong[field],
    id: `member-${field}`,
    name: field,
    readOnly: sending !== null,
    value: typed[field],
    onBlur: () => leave(field),
    onChange: (event: { target: HTMLInputElement }) => type(field, event.target.value),
    onKeyUp: () => {
      if (Boolean(readHalf()[field]) !== Boolean(half[field])) type(field, input(field)!.value);
    },
  });

  function discard() {
    if (sendingRef.current) return;
    setTyped(typedFrom(row));
    setHalf({});
    setWrong({});
    setFailure(null);
    triedRef.current = false;
    setRound(round + 1);
  }

  async function run(what: "save" | "remove", request: () => Promise<void>) {
    sendingRef.current = true;
    setSending(what);
    setFailure(null);
    try {
      await request();
    } catch (error) {
      if (row && isGone(error)) {
        setGone(true);
        setFailure(`${row.name} has already been removed.`);
      } else {
        const why = error instanceof ApiError && row ? inUse(kind, row.name, error.uses) : null;
        setFailure(why ?? whyNot(error));
      }
      sendingRef.current = false;
      setSending(null);
    }
  }

  async function save(event?: FormEvent) {
    event?.preventDefault();
    if (sendingRef.current || gone) return;
    const now = readHalf();
    if (!isChanged(typed, now, row)) return;
    const found = mistakes(kind, typed, now, row, rows);
    triedRef.current = true;
    setHalf(now);
    setWrong(found);
    const first = fields.find((field) => found[field]);
    if (first) {
      setFailure(null);
      input(first)?.focus();
      return;
    }
    await run("save", async () => onSaved(await change(kind, row, toSend(kind, typed, row))));
  }

  async function remove() {
    if (sendingRef.current || !row) return;
    await run("remove", async () => onRemoved(await change(kind, row, null)));
  }

  const hadRetirement = row && "planned_retirement" in row && row.planned_retirement;
  const editing = (
    <Question
      closeButton
      pending={sending !== null}
      title={`${row ? "Edit" : "Add"} ${noun}`}
      onClose={() => (wouldLose() ? setAsking("close") : onClose())}
    >
      <form
        className="space-y-3.5"
        key={round}
        noValidate
        ref={formRef}
        onMouseDown={(event) => {
          // The cursor stays in its field: a message shown on leaving that would move what's
          // pressed away before the press ends.
          if ((event.target as Element).closest("button, [role=radiogroup]")) {
            event.preventDefault();
          }
        }}
        onSubmit={(event) => void save(event)}
      >
        {kind === "employers" ? (
          <>
            <TextField
              {...control("name")}
              data-dialog-initial-focus
              help="1 to 80 characters."
              label="Name"
            />
            <TextField
              {...control("symbol")}
              help="Leave it empty if the company isn't publicly traded. Up to 12 characters."
              label="Stock ticker"
              optional
            />
          </>
        ) : (
          <>
            <TextField
              {...control("name")}
              data-dialog-initial-focus
              help="What Duckets calls them everywhere. A first name is enough. 1 to 25 characters."
              label="Name"
            />
            <div>
              <p className="mb-1 text-small font-semibold" id={kindId}>
                Adult or dependent
              </p>
              <Choices
                aria-describedby={
                  typed.is_dependent && hadRetirement ? `${kindId}-removes` : undefined
                }
                aria-labelledby={kindId}
                choices={[
                  { value: "adult", label: "Adult" },
                  { value: "dependent", label: "Dependent" },
                ]}
                className="*:flex-1 *:justify-center"
                value={typed.is_dependent ? "dependent" : "adult"}
                onChoose={(choice) => {
                  if (sendingRef.current) return;
                  setTyped({ ...typed, is_dependent: choice === "dependent" });
                  setHalf({ ...readHalf(), planned_retirement: false });
                  setWrong({ ...wrong, planned_retirement: undefined });
                }}
              />
              {typed.is_dependent && hadRetirement ? (
                <p className="mt-1.5 text-small text-ink-muted" id={`${kindId}-removes`}>
                  Dependents don't have a planned retirement date, so saving removes it.
                </p>
              ) : null}
            </div>
            <TextField {...control("birth_date")} label="Birth date" max="9999-12-31" type="date" />
            {typed.is_dependent ? null : (
              <TextField
                {...control("planned_retirement")}
                label="Planned retirement"
                max="9999-12-31"
                optional
                type="date"
              />
            )}
          </>
        )}
        {failure ? <ErrorMessage>{failure}</ErrorMessage> : null}
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <Button
            aria-disabled={!changed || sending !== null}
            kind="main"
            type="submit"
            working={sending === "save"}
          >
            {sending === "save" ? "Saving…" : row ? "Save" : `Add ${noun}`}
          </Button>
          {changed ? (
            <Button aria-disabled={sending !== null} onClick={discard}>
              Discard
            </Button>
          ) : null}
          {row && !changed && !gone ? (
            <Button
              aria-disabled={sending !== null}
              className="ml-auto"
              kind="remove"
              ref={removeRef}
              working={sending === "remove"}
              onClick={() => {
                if (!sendingRef.current) setAsking("remove");
              }}
            >
              {sending === "remove" ? "Removing…" : "Remove"}
            </Button>
          ) : null}
        </div>
      </form>
    </Question>
  );

  // An answer closes its question first: that gives the cursor back to the window, and what's done
  // next may put it on a mistake.
  const answer = (then: () => Promise<void>) => () => {
    flushSync(() => setAsking(null));
    void then();
  };
  const them = kind === "people" ? "them" : "it";

  // Beside the window, not in it: closing both would lose the cursor.
  return (
    <>
      {editing}
      {asking === "remove" ? (
        <Question
          returnFocusRef={removeRef}
          title={`Remove ${row?.name}?`}
          onClose={() => setAsking(null)}
        >
          <p className="mt-1.5">
            This can't be undone. To have {them} back, you'd add {them} again.
          </p>
          <div className="mt-5 flex flex-wrap gap-2">
            <Button kind="danger" onClick={answer(remove)}>
              Remove
            </Button>
            <Button onClick={() => setAsking(null)}>Cancel</Button>
          </div>
        </Question>
      ) : null}
      {asking === "close" ? (
        <Question title="Save your changes?" onClose={() => setAsking(null)}>
          <p className="mt-1.5">
            {row
              ? `You changed “${row.name}” and haven't saved it.`
              : `You started adding ${kind === "people" ? "a member" : "an employer"} and haven't saved it.`}
          </p>
          <div className="mt-5 flex flex-wrap gap-2">
            <Button kind="main" onClick={answer(save)}>
              Save
            </Button>
            <Button onClick={onClose}>Discard</Button>
            <Button onClick={() => setAsking(null)}>Cancel</Button>
          </div>
        </Question>
      ) : null}
    </>
  );
}
