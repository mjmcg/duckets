import { useId, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { Button } from "../../components/ui/button";
import { Choices } from "../../components/ui/choices";
import { TextField } from "../../components/ui/field";
import { Question } from "../../components/ui/question";
import { FormWindow } from "./FormWindow";
import {
  type Field,
  type Half,
  isChanged,
  type Kind,
  type Mistakes,
  mistakes,
  type Row,
  toSend,
  typedFrom,
} from "./memberRules";
import type { MemberSaves } from "./useMembers";

const fields: Field[] = ["name", "birth_date", "planned_retirement", "symbol"]; // as they're drawn

// Adds a member or an employer, or with a row changes or removes that one.
export function EditWindow({
  kind,
  row,
  rows,
  saves: { last, waiting, late, gone, failure, start, forget },
  onClose,
}: {
  kind: Kind;
  row: Row | null;
  rows: Row[]; // the ones there are, for a name that's taken
  saves: MemberSaves;
  onClose: () => void;
}) {
  const [typed, setTyped] = useState(() => typedFrom(row));
  const [half, setHalf] = useState<Half>({});
  const [wrong, setWrong] = useState<Mistakes>({});
  const [asking, setAsking] = useState(false); // about Remove
  const triedRef = useRef(false);
  const formRef = useRef<HTMLFormElement>(null);
  const removeRef = useRef<HTMLButtonElement>(null);
  const kindId = useId();
  const noun = kind === "people" ? "member" : "employer";
  const changed = !gone && isChanged(typed, half, row);
  const removing = waiting && !last?.variables?.sent;

  const input = (field: Field) =>
    formRef.current?.elements.namedItem(field) as HTMLInputElement | null | undefined;
  // Read when it matters: a browser sends no event for a date that's only begun.
  const readHalf = (): Half => ({
    birth_date: input("birth_date")?.validity.badInput === true,
    planned_retirement: input("planned_retirement")?.validity.badInput === true,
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
    readOnly: waiting,
    value: typed[field],
    onBlur: () => leave(field),
    onChange: (event: { target: HTMLInputElement }) => type(field, event.target.value),
    onKeyUp: () => {
      if (Boolean(readHalf()[field]) !== Boolean(half[field])) type(field, input(field)!.value);
    },
  });

  function discard() {
    setTyped(typedFrom(row));
    setHalf({});
    setWrong({});
    forget();
    triedRef.current = false;
  }

  function save() {
    const now = readHalf();
    const found = mistakes(kind, typed, now, row, rows);
    triedRef.current = true;
    setHalf(now);
    setWrong(found);
    const first = fields.find((field) => found[field]);
    if (first) {
      forget();
      input(first)?.focus();
      return;
    }
    start({ kind, row, sent: toSend(kind, typed, row) });
  }

  const hadRetirement = row && "planned_retirement" in row && row.planned_retirement;
  const them = kind === "people" ? "them" : "it";

  // The question is beside the window, not in it: closing both would lose the cursor.
  return (
    <>
      <FormWindow
        changed={changed}
        extra={
          row && !changed && !gone ? (
            <Button
              aria-disabled={waiting}
              className="ml-auto"
              kind="remove"
              ref={removeRef}
              working={removing}
              onClick={() => {
                if (!waiting) setAsking(true);
              }}
            >
              {removing ? "Removing…" : "Remove"}
            </Button>
          ) : null
        }
        failure={failure}
        formRef={formRef}
        late={late}
        saveLabel={row ? "Save" : `Add ${noun}`}
        title={`${row ? "Edit" : "Add"} ${noun}`}
        unsaved={
          row
            ? `You changed “${row.name}” and haven't saved it.`
            : `You started adding ${kind === "people" ? "a member" : "an employer"} and haven't saved it.`
        }
        waiting={waiting}
        working={waiting && !removing && "Saving…"}
        wouldLose={() => !gone && isChanged(typed, readHalf(), row)}
        onClose={onClose}
        onDiscard={discard}
        onSave={save}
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
                  if (waiting) return;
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
      </FormWindow>
      {asking ? (
        <Question
          returnFocusRef={removeRef}
          title={`Remove ${row?.name}?`}
          onClose={() => setAsking(false)}
        >
          <p className="mt-1.5">
            This can't be undone. To have {them} back, you'd add {them} again.
          </p>
          <div className="mt-5 flex flex-wrap gap-2">
            <Button
              kind="danger"
              onClick={() => {
                flushSync(() => setAsking(false)); // first, so the cursor is back in the window
                start({ kind, row, sent: null });
              }}
            >
              Remove
            </Button>
            {/* The cursor starts here: Enter pressed twice removes nobody. */}
            <Button data-dialog-initial-focus onClick={() => setAsking(false)}>
              Cancel
            </Button>
          </div>
        </Question>
      ) : null}
    </>
  );
}
