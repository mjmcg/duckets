import { LoaderCircle } from "lucide-react";
import type { ComponentProps } from "react";

const kinds = {
  main: "border-transparent bg-accent text-accent-ink shadow-btn-main",
  standard: "border-btn-edge bg-card text-ink shadow-btn",
  quiet: "border-transparent text-link",
  remove: "border-btn-edge bg-card text-danger shadow-btn",
  // The answer to a question that deletes something.
  danger: "border-transparent bg-danger text-danger-ink",
};

const hovers = {
  main: "hover:bg-[color-mix(in_oklab,var(--accent)_86%,black)]",
  standard: "hover:bg-sunk",
  quiet: "hover:bg-sunk",
  remove: "hover:bg-sunk",
  danger: "hover:bg-[color-mix(in_oklab,var(--danger)_86%,black)]",
};

// `disabled` and `aria-disabled` stay the caller's: one loses the cursor, the other keeps it.
// `working` is only a look, over either. `className` is for the button's place, not its colors.
export function Button({
  kind = "standard",
  size = "normal",
  working = false,
  className = "",
  children,
  ...button
}: ComponentProps<"button"> & {
  kind?: keyof typeof kinds;
  size?: "normal" | "small";
  working?: boolean;
}) {
  const refused =
    button.disabled || button["aria-disabled"] === true || button["aria-disabled"] === "true";
  const look = working
    ? `${kinds[kind]} cursor-progress`
    : refused
      ? "cursor-not-allowed border-line bg-sunk text-ink-muted"
      : `${kinds[kind]} ${hovers[kind]} cursor-pointer motion-safe:active:scale-98`;
  return (
    <button
      type="button"
      {...button}
      className={`inline-flex max-w-full items-center justify-center gap-2 rounded-control border py-1 font-semibold wrap-anywhere transition duration-(--duration-fast) ${
        size === "small" ? "min-h-control-sm px-3 text-small" : "min-h-control px-4"
      } ${look} ${className}`}
    >
      {working && (
        <LoaderCircle aria-hidden="true" className="size-4 shrink-0 motion-safe:animate-spin" />
      )}
      {children}
    </button>
  );
}

// A link that goes somewhere, on a line of its own: a link still, with room to tap.
export const linkClasses =
  "inline-flex min-h-control items-center font-semibold text-link hover:underline focus-visible:underline";
