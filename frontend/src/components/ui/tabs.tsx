import { type KeyboardEvent, type ReactNode, type RefObject, useId, useState } from "react";
import { useLocation } from "react-router";

// The tab that's open, and what opens another: the page's `usual` one, or the one the address
// names in `?tab=`. Following a link starts again, also one to the same address: it has a new key.
export function useTab<T extends string>(values: readonly T[], usual: T) {
  const { key, search } = useLocation();
  const asked = new URLSearchParams(search).get("tab");
  const [chosen, setChosen] = useState<{ key: string; value: T } | null>(null);
  const open = chosen?.key === key ? chosen.value : (values.find((each) => each === asked) ?? usual);
  return [open, (value: T) => setChosen({ key, value })] as const;
}

// `children` is the open tab's panel. Each tab's is drawn afresh, so what one said is gone in the next.
export function Tabs<T extends string>({
  name,
  tabs,
  open,
  onOpen,
  openTabRef,
  children,
}: {
  name: string;
  tabs: readonly { value: T; label: string }[];
  open: T;
  onOpen: (value: T) => void;
  openTabRef?: RefObject<HTMLButtonElement | null>; // for a cursor with nowhere else to go
  children: ReactNode;
}) {
  const id = useId();
  const tabId = (value: T) => `${id}-${value}`;

  function move(event: KeyboardEvent<HTMLDivElement>) {
    if (event.altKey || event.ctrlKey || event.metaKey) return; // the browser's own: Back, say
    const at = tabs.findIndex(({ value }) => value === open);
    const next = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: -1 }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    const { value } = tabs.at(next % tabs.length)!;
    onOpen(value);
    document.getElementById(tabId(value))?.focus();
  }

  return (
    <>
      <div
        aria-label={name}
        className="mb-3 flex gap-1 border-b border-line"
        role="tablist"
        onKeyDown={move}
      >
        {tabs.map(({ value, label }) => (
          <button
            aria-controls={value === open ? `${id}-panel` : undefined}
            aria-selected={value === open}
            className={`-mb-px min-h-control rounded-t-thumb border-b-3 px-3 font-semibold ${
              value === open
                ? "border-accent text-ink"
                : "border-transparent text-ink-muted hover:text-ink"
            }`}
            id={tabId(value)}
            key={value}
            ref={value === open ? openTabRef : undefined}
            role="tab"
            tabIndex={value === open ? 0 : -1}
            type="button"
            onClick={() => onOpen(value)}
          >
            {label}
          </button>
        ))}
      </div>
      {/* In the Tab order: some have nothing to press. */}
      <div
        aria-labelledby={tabId(open)}
        id={`${id}-panel`}
        key={open}
        role="tabpanel"
        tabIndex={0}
      >
        {children}
      </div>
    </>
  );
}
