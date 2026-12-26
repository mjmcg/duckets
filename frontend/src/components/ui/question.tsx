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
  pending = false,
  returnFocusRef,
  onClose,
  children,
}: {
  title: string;
  pending?: boolean;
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
        aria-labelledby={titleId}
        aria-modal="true"
        className={questionCard}
        ref={dialogRef}
        role="dialog"
        tabIndex={-1}
      >
        <h2 className="text-heading font-semibold" id={titleId}>
          {title}
        </h2>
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
      event.preventDefault();
      const currentControls = focusableControls(dialog);
      if (currentControls.length === 0) {
        dialog.focus();
        return;
      }
      const activeIndex = currentControls.indexOf(document.activeElement as HTMLElement);
      const nextIndex = event.shiftKey
        ? activeIndex <= 0
          ? currentControls.length - 1
          : activeIndex - 1
        : activeIndex < 0 || activeIndex === currentControls.length - 1
          ? 0
          : activeIndex + 1;
      currentControls[nextIndex]?.focus();
    };
    document.addEventListener("keydown", containFocus, true);

    return () => {
      document.removeEventListener("keydown", containFocus, true);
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
    if (focusableControls(dialog).includes(document.activeElement as HTMLElement)) return;
    const initial = dialog.querySelector<HTMLElement>("[data-dialog-initial-focus]");
    if (initial && !initial.matches(":disabled")) initial.focus();
    else dialog.focus();
  });

  return dialogRef;
}

function focusableControls(dialog: HTMLElement): HTMLElement[] {
  return Array.from(
    dialog.querySelectorAll<HTMLElement>(
      "button:not(:disabled), input:not(:disabled), select:not(:disabled), a[href]",
    ),
  );
}

export function isTopmostDialog(dialog: HTMLElement): boolean {
  const dialogs = document.querySelectorAll<HTMLElement>('[role="dialog"][aria-modal="true"]');
  return dialogs.item(dialogs.length - 1) === dialog;
}
