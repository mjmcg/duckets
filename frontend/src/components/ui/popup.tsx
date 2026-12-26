import {
  type ComponentProps,
  type ElementType,
  type MouseEvent,
  type ReactNode,
  type RefObject,
  useEffect,
  useRef,
  useState,
} from "react";

// A link or button on a line of its own in a popup.
export const popupRow =
  "flex min-h-control w-full items-center gap-2.5 rounded-thumb px-2.5 py-1 text-left hover:bg-sunk";

// A button and the small panel it opens. What's in the panel is ordinary buttons and links.
export function Popup({
  as: Opener = "button",
  button,
  buttonRef,
  busy = false,
  label,
  open,
  place,
  onOpenChange,
  children,
}: {
  as?: ElementType<ComponentProps<"button">>; // `Button`, for its look
  button: Omit<ComponentProps<"button">, "ref" | "onClick">;
  buttonRef: RefObject<HTMLButtonElement | null>;
  busy?: boolean; // what's in it is working, so nothing closes it
  label: string;
  open: boolean;
  place: string; // classes: which side of the button it's on, and where it grows from
  onOpenChange: (open: boolean) => void;
  children: ReactNode;
}) {
  const rootRef = useRef<HTMLDivElement>(null);
  const [still, setStill] = useState(false); // from the keyboard, it opens and closes at once

  function change(next: boolean, fromKeyboard: boolean) {
    if (busy && !next) return;
    setStill(fromKeyboard);
    onOpenChange(next);
  }
  const changeRef = useRef(change);
  changeRef.current = change;

  // A question asked over it isn't outside: the cursor comes back here once it's answered.
  function isOutside(target: Element) {
    const root = rootRef.current;
    const question = target.closest('[aria-modal="true"]');
    return !root?.contains(target) && (!question || question.contains(root));
  }

  useEffect(() => {
    if (!open) return;
    const pressed = (event: PointerEvent) => {
      if (isOutside(event.target as Element)) changeRef.current(false, false);
    };
    document.addEventListener("pointerdown", pressed, true);
    return () => document.removeEventListener("pointerdown", pressed, true);
  }, [open]);

  return (
    <div
      className="relative"
      ref={rootRef}
      onBlur={({ relatedTarget }) => {
        if (open && relatedTarget && isOutside(relatedTarget)) change(false, true);
      }}
      onKeyDown={(event) => {
        if (event.key !== "Escape" || !open) return;
        event.stopPropagation();
        if (busy) return;
        change(false, true);
        buttonRef.current?.focus();
      }}
    >
      <Opener
        type="button"
        {...button}
        aria-expanded={open}
        ref={buttonRef}
        onClick={(event: MouseEvent<HTMLButtonElement>) => {
          // Safari doesn't move the cursor to a clicked button, and Escape needs it here.
          event.currentTarget.focus();
          change(!open, event.detail === 0);
        }}
      />
      <div
        aria-label={label}
        className={`absolute z-10 max-h-[60dvh] w-60 max-w-[calc(100vw-1.5rem)] overflow-y-auto rounded-control border border-line bg-card p-1.5 text-ink shadow-popover outline-none transition-[opacity,scale,display] transition-discrete ease-out ${
          open
            ? "duration-(--duration-fast) starting:scale-97 starting:opacity-0"
            : "scale-97 opacity-0 duration-(--duration-leave)"
        } ${still ? "transition-none" : ""} ${place}`}
        hidden={!open}
        role="group"
        tabIndex={-1}
      >
        {children}
      </div>
    </div>
  );
}
