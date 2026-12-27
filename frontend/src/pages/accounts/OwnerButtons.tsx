import { Check } from "lucide-react";
import type { ComponentProps } from "react";
import type { Person } from "../settings/memberRules";
import type { OwnerChoice } from "./accountRules";

// One of a few, each a button of its own: with radio buttons an arrow key would choose, and here
// choosing saves. They look the same.
export function PressButton({
  pressed,
  className = "",
  children,
  ...button
}: ComponentProps<"button"> & { pressed: boolean }) {
  return (
    <button
      type="button"
      {...button}
      aria-pressed={pressed}
      className={`inline-flex min-h-control max-w-full cursor-pointer items-center justify-center gap-1.5 rounded-control border border-field-line bg-card px-2 py-1 font-medium wrap-anywhere hover:bg-sunk aria-disabled:cursor-progress aria-pressed:border-accent aria-pressed:bg-row-on aria-pressed:font-bold aria-pressed:text-row-ink forced-colors:aria-pressed:outline-2 ${className}`}
    >
      {pressed ? (
        <Check aria-hidden="true" className="shrink-0" size={16} strokeWidth={2.2} />
      ) : null}
      {children}
    </button>
  );
}

export function OwnerButtons({
  label,
  describedBy,
  adults,
  dependents,
  both,
  owner,
  waiting,
  className = "",
  onPress,
}: {
  label: string;
  describedBy?: string;
  adults: Person[];
  dependents: Person[]; // those to offer
  both: boolean; // whether this kind can be joint
  owner: OwnerChoice | "several" | null;
  waiting: boolean;
  className?: string; // for the group's place
  onPress: (owner: OwnerChoice) => void;
}) {
  const choices: { value: OwnerChoice; name: string }[] = [
    ...adults.map(({ id, name }) => ({ value: id, name })),
    ...(both && adults.length === 2 ? [{ value: "both" as const, name: "Both" }] : []),
    ...dependents.map(({ id, name }) => ({ value: id, name })),
  ];
  return (
    <div
      aria-describedby={describedBy}
      aria-label={label}
      className={`flex flex-wrap gap-2 ${className}`}
      role="group"
    >
      {choices.map(({ value, name }) => (
        <PressButton
          aria-disabled={waiting}
          className="min-w-[calc((100%-1.05rem)/3)]"
          key={value}
          pressed={value === owner}
          onClick={() => {
            if (!waiting) onPress(value);
          }}
        >
          {name}
        </PressButton>
      ))}
    </div>
  );
}
