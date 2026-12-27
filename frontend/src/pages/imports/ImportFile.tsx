import { useQueryClient } from "@tanstack/react-query";
import { Check } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { api, FileMistakes } from "../../api/client";
import { Button, linkClasses } from "../../components/ui/button";
import { ErrorMessage } from "../../components/ui/field";
import { householdKey, useHouseholdId } from "../../households/HouseholdContext";
import { counted, refusalOf, within } from "./reads";

type Counts = { added: number; changed: number; removed: number };
type Look = Counts & { accounts: { name: string; state: "new" | "existing" }[] };
type Imported = Counts & { recalculated: boolean };
type Chosen = { name: string; bytes: ArrayBuffer };

// `lost`: an import of this file went unanswered, so it may have been carried out, or may still be.
type View =
  | { step: "choose"; problem?: string; said?: string; noFigures?: boolean }
  | { step: "looking"; file: Chosen }
  | { step: "look"; file: Chosen; look: Look; lost: boolean; sending?: boolean; problem?: string }
  | { step: "mistakes"; file: Chosen; mistakes: FileMistakes }
  | { step: "refused"; file: Chosen; message: string }
  | { step: "again"; file: Chosen; message: string; lost: boolean };

const mostBytes = 10_485_760;
const answerWithin = 60_000;
const allThere = "Everything in this file is already in Duckets.";

const nothingIn = ({ added, changed, removed }: Counts) => added + changed + removed === 0;

// A proxy's page can say it's fine too.
function checked<T extends Counts>(answer: T): T {
  if (![answer.added, answer.changed, answer.removed].every(Number.isInteger)) {
    throw new Error("Not an answer from Duckets");
  }
  return answer;
}

function whatItDoes({ added, changed, removed }: Counts): string {
  const parts = [
    added > 0 && `adds ${counted(added, "holding")}`,
    changed > 0 &&
      `changes ${added > 0 ? changed.toLocaleString("en-US") : counted(changed, "holding")}`,
    removed > 0 && `replaces ${counted(removed, "old tax lot")}`,
  ].filter((part) => part !== false);
  const sentence = new Intl.ListFormat("en-US").format(parts);
  return `${sentence.charAt(0).toUpperCase()}${sentence.slice(1)}.`;
}

function whatItDid(counts: Counts): string {
  if (nothingIn(counts)) return allThere;
  const { added, changed, removed } = counts;
  const parts = [
    added > 0 && `${counted(added, "holding")} added`,
    changed > 0 &&
      `${added > 0 ? changed.toLocaleString("en-US") : counted(changed, "holding")} changed`,
    removed > 0 && `${counted(removed, "old tax lot")} replaced`,
  ].filter(Boolean);
  return `Imported: ${parts.join(", ")}.`;
}

async function lookAt(householdId: string, file: Chosen, lost: boolean): Promise<View> {
  try {
    const sent = api.household(householdId).upload<Look>("/imports/snapshot", file.bytes);
    const look = checked(await within(sent, answerWithin));
    if (!Array.isArray(look.accounts)) throw new Error("Not an answer from Duckets");
    return { step: "look", file, look, lost };
  } catch (error) {
    if (lost) {
      const message = "Duckets didn't answer, so this may already be imported.";
      return { step: "again", file, message, lost };
    }
    if (error instanceof FileMistakes) return { step: "mistakes", file, mistakes: error };
    const refusal = refusalOf(error);
    if (refusal && [409, 413, 422].includes(refusal.status)) {
      return { step: "refused", file, message: refusal.message };
    }
    const message = refusal?.message ?? "Duckets didn't answer. Try again.";
    return { step: "again", file, message, lost };
  }
}

export function ImportFile() {
  const householdId = useHouseholdId();
  const queryClient = useQueryClient();
  const [view, setView] = useState<View>({ step: "choose" });
  const turn = useRef(0); // an answer counts only if nothing was chosen, discarded or left since
  const moved = useRef(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const chooseRef = useRef<HTMLButtonElement>(null);
  const headRef = useRef<HTMLDivElement>(null);

  useEffect(
    () => () => {
      turn.current += 1;
    },
    [],
  );

  // The button pressed is often gone, so the cursor goes to what the card says now.
  useLayoutEffect(() => {
    if (!moved.current) return;
    moved.current = false;
    if ([document.body, inputRef.current].includes(document.activeElement as HTMLElement)) {
      (headRef.current ?? chooseRef.current)?.focus();
    }
  }, [view]);

  function show(next: View) {
    moved.current = true;
    setView(next);
  }

  async function choose(chosen: File) {
    const mine = ++turn.current;
    if (chosen.size > mostBytes) {
      show({ step: "choose", problem: "This file is over 10 MB, the most Duckets can take." });
      return;
    }
    let bytes: ArrayBuffer;
    try {
      bytes = await chosen.arrayBuffer();
    } catch {
      if (mine === turn.current) {
        show({ step: "choose", problem: "Duckets can't read this file. Choose it again." });
      }
      return;
    }
    if (mine === turn.current) void look({ name: chosen.name, bytes }, false);
  }

  async function look(file: Chosen, lost: boolean) {
    const mine = ++turn.current;
    show({ step: "looking", file });
    const next = await lookAt(householdId, file, lost);
    if (mine === turn.current) show(next);
  }

  const readAgain = () =>
    void queryClient.invalidateQueries({ queryKey: householdKey(householdId) });

  async function put(from: Extract<View, { step: "look" }>) {
    if (from.sending) return;
    const mine = ++turn.current;
    const { file } = from;
    show({ ...from, problem: undefined, sending: true });
    let next: View;
    try {
      const sent = api
        .household(householdId)
        .upload<Imported>("/imports/snapshot?commit=true", file.bytes);
      const done = checked(await within(sent, answerWithin, readAgain));
      next = { step: "choose", said: whatItDid(done), noFigures: done.recalculated === false };
    } catch (error) {
      const refusal = refusalOf(error);
      if (refusal) {
        const after = from.lost ? "This file may already be imported." : "Nothing was changed.";
        next = { ...from, problem: `${refusal.message} ${after}` };
      } else {
        if (mine !== turn.current) return readAgain(); // they've left: no look to show
        next = await lookAt(householdId, file, true);
      }
    }
    readAgain();
    if (mine === turn.current) show(next);
  }

  function discard() {
    turn.current += 1;
    show({ step: "choose" });
  }

  const pick = () => inputRef.current?.click();

  const head = (children: ReactNode) => (
    // A new one each time, so a screen reader reads it when the cursor gets there.
    <div className="rounded-thumb wrap-anywhere" key={view.step} ref={headRef} tabIndex={-1}>
      {children}
    </div>
  );

  const actions = (main: ReactNode, sending = false) => (
    <div className="flex flex-wrap items-center gap-2 pt-2">
      {main}
      <Button aria-disabled={sending || undefined} onClick={() => sending || discard()}>
        Discard
      </Button>
    </div>
  );

  function body(): ReactNode {
    if (view.step === "choose") {
      return (
        <>
          <p className="text-ink-muted">
            For investment accounts Quicken doesn't have. List what each one holds in Duckets'
            template. Duckets can't read files from a bank or brokerage yet.
          </p>
          {view.problem ? head(<ErrorMessage>{view.problem}</ErrorMessage>) : null}
          {view.said
            ? head(
                <p className="flex gap-1.5 font-semibold text-change-up">
                  <Check aria-hidden="true" className="mt-0.5 shrink-0" size={18} />
                  {view.said}
                </p>,
              )
            : null}
          {view.noFigures ? (
            <p>
              Duckets couldn't work out the new figures. It tries again at the next import or sync.
            </p>
          ) : null}
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 pt-2">
            <Button ref={chooseRef} onClick={pick}>
              Choose a file
            </Button>
            <a
              className={linkClasses}
              download="duckets-holdings-template.csv"
              href={`/api/households/${encodeURIComponent(householdId)}/snapshot-template`}
            >
              Get the template
            </a>
          </div>
        </>
      );
    }

    const { file } = view;
    const name = <p className="font-semibold wrap-anywhere">{file.name}</p>;

    if (view.step === "looking") {
      return (
        <>
          {head(name)}
          <p className="text-ink-muted" role="status">
            Looking at the file…
          </p>
          {actions(null)}
        </>
      );
    }

    if (view.step === "mistakes") {
      const { lines, total } = view.mistakes;
      const more = total - lines.length;
      return (
        <>
          {name}
          {head(
            <ErrorMessage>
              {`This file has ${counted(total, "mistake")}, so nothing was imported.`}
            </ErrorMessage>,
          )}
          <ul className="max-w-140 divide-y divide-line border-t border-line">
            {lines.map(({ line, message }, index) => (
              <li className="flex gap-4 py-2" key={index}>
                <span className="min-w-18 shrink-0 font-semibold">Line {line}</span>
                <span className="min-w-0 wrap-anywhere">{message}</span>
              </li>
            ))}
          </ul>
          {more > 0 ? <p>{`and ${more.toLocaleString("en-US")} more.`}</p> : null}
          {actions(
            <Button kind="main" onClick={pick}>
              Choose the fixed file
            </Button>,
          )}
        </>
      );
    }

    if (view.step === "refused") {
      return (
        <>
          {name}
          {head(
            <ErrorMessage>This file can't be used, so nothing was imported.</ErrorMessage>,
          )}
          <p className="wrap-anywhere">{view.message}</p>
          {actions(
            <Button kind="main" onClick={pick}>
              Choose another file
            </Button>,
          )}
        </>
      );
    }

    if (view.step === "again") {
      return (
        <>
          {name}
          {head(<ErrorMessage>{view.message}</ErrorMessage>)}
          {actions(
            <Button kind="main" onClick={() => void look(file, view.lost)}>
              Look again
            </Button>,
          )}
        </>
      );
    }

    const { accounts } = view.look;
    if (nothingIn(view.look)) {
      return (
        <>
          {head(name)}
          <p>{accounts.length > 0 ? allThere : "This file has no holdings."}</p>
          {actions(null)}
        </>
      );
    }

    const fresh = accounts.filter(({ state }) => state === "new").length;
    const which = fresh === 1 ? "that new account" : "one of those new accounts";
    const sending = view.sending === true;
    return (
      <>
        {head(name)}
        {view.lost ? <p>Duckets didn't answer. This is what's left to import.</p> : null}
        <ul className="max-w-140 divide-y divide-line border-t border-line">
          {accounts.map((account, index) => (
            <li className="flex flex-wrap gap-x-3.5 py-2" key={index}>
              <span className="min-w-32.5 font-semibold wrap-anywhere">{account.name}</span>
              <span className="flex-1 basis-50 text-ink-muted">
                {account.state === "new" ? "New account" : "Already in Duckets"}
              </span>
            </li>
          ))}
        </ul>
        <p>{whatItDoes(view.look)}</p>
        <p className="text-small text-ink-muted">
          {fresh > 0
            ? `Already have ${which}? Discard this, and give it the same name in the file as last time. An import can't be undone.`
            : "An import can't be undone."}
        </p>
        {view.problem ? <ErrorMessage>{view.problem}</ErrorMessage> : null}
        {actions(
          <Button
            aria-disabled={sending || undefined}
            kind="main"
            working={sending}
            onClick={() => void put(view)}
          >
            {sending ? "Importing…" : "Import"}
          </Button>,
          sending,
        )}
      </>
    );
  }

  return (
    <section
      aria-labelledby="import-file"
      className="rounded-card border border-line bg-card p-5 shadow-card"
    >
      <h2 className="text-title font-semibold" id="import-file">
        Import a file
      </h2>
      <input
        accept=".csv"
        aria-label="Holdings file"
        className="border border-field-line bg-card"
        hidden
        ref={inputRef}
        type="file"
        onChange={({ currentTarget }) => {
          const chosen = currentTarget.files?.[0];
          if (chosen) void choose(chosen);
          currentTarget.value = ""; // so the same file can be chosen again
        }}
      />
      <div className="mt-2 max-w-2xl space-y-3">{body()}</div>
    </section>
  );
}
