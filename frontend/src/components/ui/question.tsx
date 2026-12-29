import { X } from "lucide-react";
import { useId, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";

export const questionsId = "questions";

// Shared with ConfirmDialog, which takes this look but keeps its own behavior.
export const questionBackdrop =
  "fixed inset-0 grid place-items-center overflow-y-auto bg-[rgb(var(--tint)/0.35)] p-6";
export const questionCard =
  "w-full max-w-[23.75rem] rounded-card border border-line bg-card p-6 wrap-anywhere shadow-popover";

export function Question({
  title,
  describedBy,
  pending = false,
  closeButton = false,
  returnFocusRef,
  onClose,
  children,
}: {
  title: string;
  describedBy?: string; // the id of what a screen reader reads out after the title
  pending?: boolean;
  closeButton?: boolean; // for a window to fill in: it's wider, with an X beside its title
  returnFocusRef?: RefObject<HTMLElement | null>;
  onClose: () => void;
  children: ReactNode;
}) {
  const titleId = useId();
  const dialogRef = useDialogFocus({ pending, returnFocusRef, onClose });
  // The frame's place for questions, which its phone menu doesn't put out of reach as it does the
  // page. Not `document.body`: "Confirm it's you" has to stay the last dialog in the document.
  const [place] = useState(() => document.getElementById(questionsId));

  const question = (
    <div className={`${questionBackdrop} z-40`}>
      <section
        aria-describedby={describedBy}
        aria-labelledby={titleId}
        aria-modal="true"
        className={`${questionCard} ${closeButton ? "max-w-[30rem]!" : ""}`}
        ref={dialogRef}
        role="dialog"
        tabIndex={-1}
      >
        <div className={closeButton ? "-mt-2 -mr-2.5 mb-2.5 flex items-center gap-2" : ""}>
          <h2 className="min-w-0 flex-1 text-heading font-semibold" id={titleId}>
            {title}
          </h2>
          {closeButton ? (
            <button
              aria-disabled={pending}
              aria-label="Close"
              className="grid min-h-control min-w-control shrink-0 place-items-center rounded-control text-ink-muted hover:bg-sunk hover:text-ink aria-disabled:cursor-not-allowed"
              type="button"
              onClick={() => {
                if (!pending) onClose();
              }}
              // Keeps the cursor in its field: a message shown on leaving that would move this
              // button away before the press ends.
              onMouseDown={(event) => event.preventDefault()}
            >
              <X aria-hidden="true" size={20} strokeWidth={1.9} />
            </button>
          ) : null}
        </div>
        {children}
      </section>
    </div>
  );
  return place ? createPortal(question, place) : question;
}

function useDialogFocus({
  pending,
  returnFocusRef,
  onClose,
}: {
  pending: boolean;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLElement | null>(null);
  // On its way from one control to the next, when nothing has the cursor. That can be drawn.
  const movingRef = useRef(false);
  const onCloseRef = useRef(onClose);
  const pendingRef = useRef(pending);
  onCloseRef.current = onClose;
  pendingRef.current = pending;

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const controls = focusableControls(dialog);
    const initial =
      dialog.querySelector<HTMLElement>("[data-dialog-initial-focus]") ?? controls[0];
    initial?.focus();

    const containFocus = (event: globalThis.KeyboardEvent) => {
      if (!isTopmostDialog(dialog)) return;
      if (event.key === "Escape" && !pendingRef.current) {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      const currentControls = focusableControls(dialog);
      const activeIndex = currentControls.indexOf(document.activeElement as HTMLElement);
      const end = event.shiftKey ? 0 : currentControls.length - 1;
      // Between the ends it's the browser's: it goes through a date's month, day and year.
      if (activeIndex >= 0 && activeIndex !== end) return;
      event.preventDefault();
      (currentControls.at(event.shiftKey ? -1 : 0) ?? dialog).focus();
    };
    document.addEventListener("keydown", containFocus, true);

    // The cursor can still get behind it, coming in from the browser's own buttons.
    let last: HTMLElement = initial ?? dialog;
    const bringBack = (event: FocusEvent) => {
      movingRef.current = false;
      const target = event.target as HTMLElement;
      if (dialog.contains(target)) {
        last = target;
      } else if (isTopmostDialog(dialog)) {
        last.focus();
        if (!dialog.contains(document.activeElement)) dialog.focus(); // it's gone, or off
      }
    };
    document.addEventListener("focusin", bringBack);
    const leave = (event: FocusEvent) => {
      movingRef.current = event.relatedTarget !== null;
    };
    dialog.addEventListener("focusout", leave);

    return () => {
      dialog.removeEventListener("focusout", leave);
      document.removeEventListener("keydown", containFocus, true);
      document.removeEventListener("focusin", bringBack);
      // Read as it closes: the answer can change where the cursor goes.
      const told = returnFocusRef?.current;
      const restoreFocus = told && !told.closest("[inert]") ? told : opener;
      if (restoreFocus?.isConnected) restoreFocus.focus();
    };
  }, [returnFocusRef]);

  // Takes the focus back when none of the topmost dialog's controls has it. It must stay after
  // the effect above, which would otherwise record a control inside the dialog to return to.
  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || !isTopmostDialog(dialog)) return;
    if (movingRef.current) return;
    if (focusableControls(dialog).includes(document.activeElement as HTMLElement)) return;
    const initial = dialog.querySelector<HTMLElement>("[data-dialog-initial-focus]");
    if (initial && !initial.matches(":disabled")) initial.focus();
    else dialog.focus();
  });

  return dialogRef;
}

// In the page's order. One selector, not a list of them: jsdom gives a list's matches one by one.
function focusableControls(dialog: HTMLElement): HTMLElement[] {
  return Array.from(
    dialog.querySelectorAll<HTMLElement>(":is(button, input, select, a[href]):not(:disabled)"),
  );
}

export function isTopmostDialog(dialog: HTMLElement): boolean {
  const dialogs = document.querySelectorAll<HTMLElement>('[role="dialog"][aria-modal="true"]');
  return dialogs.item(dialogs.length - 1) === dialog;
}
