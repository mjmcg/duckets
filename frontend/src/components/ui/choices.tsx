import { Check } from "lucide-react";
import { useId, type ReactNode } from "react";

export type Choice<Value extends string> = {
  value: Value;
  label: string;
  picture?: ReactNode; // before the name, always. Without one, the chosen one has a tick
};

// A few choices side by side, one of them chosen. They're radio buttons, each under its label. One
// that doesn't fit with its words whole goes on the next row.
export function Choices<Value extends string>({
  choices,
  value,
  onChoose,
  className = "",
  ...group
}: {
  choices: Choice<Value>[];
  value: Value;
  onChoose: (value: Value) => void;
  className?: string; // for the group's place
  "aria-labelledby": string;
  "aria-describedby"?: string;
}) {
  const name = useId();
  return (
    <div {...group} className={`flex flex-wrap gap-2 ${className}`} role="radiogroup">
      {choices.map((choice) => (
        <label
          className="relative inline-flex min-h-control cursor-pointer items-center gap-2 rounded-control border border-field-line bg-card px-3.5 py-1 font-medium wrap-break-word hover:bg-sunk has-checked:border-accent has-checked:bg-row-on has-checked:font-bold has-checked:text-row-ink has-focus-visible:outline-2 has-focus-visible:outline-offset-2 has-focus-visible:outline-focus-ring forced-colors:has-checked:outline-2 max-tablet:justify-center max-tablet:px-2"
          key={choice.value}
        >
          <input
            checked={choice.value === value}
            className="absolute inset-0 m-0 cursor-pointer opacity-0"
            name={name}
            type="radio"
            value={choice.value}
            onChange={() => onChoose(choice.value)}
          />
          {choice.picture ??
            (choice.value === value ? (
              <Check aria-hidden="true" className="shrink-0" size={16} strokeWidth={2.2} />
            ) : null)}
          {choice.label}
        </label>
      ))}
    </div>
  );
}
