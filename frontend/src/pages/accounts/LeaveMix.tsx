import { Button } from "../../components/ui/button";
import { Question } from "../../components/ui/question";
import type { Choice } from "./accountRules";
import { taxNames } from "./words";

// Asked before one tax type takes the place of a mix's amounts.
export function LeaveMix({
  name,
  to,
  onChange,
  onClose,
}: {
  name: string;
  to: Choice;
  onChange: () => void;
  onClose: () => void;
}) {
  return (
    <Question title={`Change ${name} to ${taxNames[to]}?`} onClose={onClose}>
      <p className="mt-1.5">
        Its pre-tax, Roth and after-tax amounts are removed. To get them back, you'd enter them
        again.
      </p>
      <div className="mt-5 flex flex-wrap gap-2">
        <Button
          kind="main"
          onClick={() => {
            onClose();
            onChange();
          }}
        >
          Change
        </Button>
        {/* The cursor starts here: Enter pressed twice removes nothing. */}
        <Button data-dialog-initial-focus onClick={onClose}>
          Cancel
        </Button>
      </div>
    </Question>
  );
}
