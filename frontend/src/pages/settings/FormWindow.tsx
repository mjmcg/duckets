import { type FormEvent, type ReactNode, type RefObject, useEffect, useState } from "react";
import { flushSync } from "react-dom";
import { isPageLeaving } from "../../api/client";
import { Button } from "../../components/ui/button";
import { ErrorMessage } from "../../components/ui/field";
import { Question } from "../../components/ui/question";
import { NOT_YET } from "./answers";

// A window to fill in and save. What's typed is its owner's, who puts the fields in it and is
// told when to save, empty them or close it.
export function FormWindow({
  title,
  changed,
  wouldLose = () => changed,
  unsaved,
  waiting = false,
  late = false,
  off = false,
  failure,
  saveLabel = "Save",
  working,
  extra,
  formRef,
  returnFocusRef,
  onSave,
  onDiscard,
  onClose,
  children,
}: {
  title: string;
  changed: boolean; // something's typed, as it's drawn
  wouldLose?: () => boolean; // the same, read when it matters
  // "You changed “Kim” and haven't saved it.", for what closing asks. A window that makes or checks
  // something leaves this out: it just closes, and has no Discard.
  unsaved?: string;
  waiting?: boolean; // for an answer: nothing can be pressed, and it can't be closed
  late?: boolean; // still waiting, but it can be closed
  off?: boolean; // nothing can be saved just now, for another reason
  failure?: string | null;
  saveLabel?: string;
  working?: string | false; // what Save says while that's what it waits for
  extra?: ReactNode; // more buttons, after these
  formRef?: RefObject<HTMLFormElement | null>;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onSave: () => void;
  onDiscard?: () => void;
  onClose: () => void;
  children: ReactNode;
}) {
  const [asking, setAsking] = useState(false);
  const [round, setRound] = useState(0); // a new form after Discard, or a half-typed date stays

  // The browser's own question. Never when Duckets is leaving by itself: a session that has ended
  // isn't held up.
  useEffect(() => {
    if (!unsaved) return;
    const ask = (event: BeforeUnloadEvent) => {
      if (!isPageLeaving() && wouldLose()) event.preventDefault();
    };
    window.addEventListener("beforeunload", ask);
    return () => window.removeEventListener("beforeunload", ask);
  });

  function save(event?: FormEvent) {
    event?.preventDefault();
    if (!waiting && !off && wouldLose()) onSave();
  }

  function discard() {
    if (waiting) return;
    onDiscard?.();
    setRound(round + 1);
  }

  // The question is beside the window, not in it: closing both would lose the cursor.
  return (
    <>
      <Question
        closeButton
        pending={waiting && !late}
        returnFocusRef={returnFocusRef}
        title={title}
        // What's been sent isn't asked about: it may be saved already, and the page says how it went.
        onClose={() => (unsaved && !waiting && wouldLose() ? setAsking(true) : onClose())}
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
          onSubmit={save}
        >
          {children}
          {failure ? <ErrorMessage>{failure}</ErrorMessage> : null}
          {/* Always drawn, so what it says is read out. */}
          <p className={late ? "text-small" : "sr-only"} role="status">
            {late ? NOT_YET : null}
          </p>
          <div className="flex flex-wrap items-center gap-2 pt-1">
            <Button
              aria-disabled={!changed || waiting || off}
              kind="main"
              type="submit"
              working={Boolean(working)}
            >
              {working || saveLabel}
            </Button>
            {unsaved && changed ? (
              <Button aria-disabled={waiting} onClick={discard}>
                Discard
              </Button>
            ) : null}
            {extra}
          </div>
        </form>
      </Question>
      {asking ? (
        <Question title="Save your changes?" onClose={() => setAsking(false)}>
          <p className="mt-1.5">{unsaved}</p>
          <div className="mt-5 flex flex-wrap gap-2">
            <Button
              aria-disabled={waiting || off}
              kind="main"
              onClick={() => {
                if (waiting || off) return;
                // Closed first: that gives the cursor back to the window, and saving may put it on
                // a mistake.
                flushSync(() => setAsking(false));
                save();
              }}
            >
              Save
            </Button>
            <Button
              onClick={() => {
                flushSync(() => setAsking(false)); // first here too, or the cursor is lost with both
                onClose();
              }}
            >
              Discard
            </Button>
            <Button onClick={() => setAsking(false)}>Cancel</Button>
          </div>
        </Question>
      ) : null}
    </>
  );
}
