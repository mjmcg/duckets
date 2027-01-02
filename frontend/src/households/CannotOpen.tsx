import { useId, useRef, useState } from "react";
import { useNavigate } from "react-router";
import { Button } from "../components/ui/button";
import { ErrorMessage } from "../components/ui/field";
import { Popup } from "../components/ui/popup";
import { useHouseholds } from "./HouseholdContext";
import { HouseholdRows } from "./HouseholdRows";

// What's shown for a household that can't be opened: its data is damaged, or its file is gone.
// Only an Admin is told which one, and what to do: anyone else's access to it can't be checked.
export function CannotOpen({ name }: { name?: string }) {
  const query = useHouseholds();
  const several = (query.data?.households.length ?? 0) > 1;
  const [stillShut, setStillShut] = useState(false);
  const [open, setOpen] = useState(false);
  const switchRef = useRef<HTMLButtonElement>(null);
  const navigate = useNavigate();
  const headingId = useId();

  // A household that opens now takes this card away.
  async function tryAgain() {
    setStillShut(false);
    await query.refetch();
    setStillShut(true);
  }

  return (
    <section
      aria-labelledby={headingId}
      className="max-w-[40rem] rounded-card border border-line bg-card p-3.5 shadow-card"
    >
      <h2 className="text-title font-bold wrap-anywhere" id={headingId}>
        {name === undefined
          ? "Your household can't be opened right now"
          : `Duckets can't open ${name}`}
      </h2>
      {name === undefined ? (
        <p className="mt-0.5 text-ink-muted">
          Ask an Admin to look at it. Nothing you can do here will fix it or make it worse.
        </p>
      ) : (
        <>
          <p className="mt-0.5 text-ink-muted">
            Its data may be damaged, or its file may be missing.
            {several ? " Your other households aren't affected." : ""}
          </p>
          {stillShut ? (
            <div className="mt-2.5">
              <ErrorMessage>It still can't be opened.</ErrorMessage>
            </div>
          ) : null}
          <ol className="mt-3 list-decimal space-y-1.5 pl-[22px]">
            <li>Restart Duckets, then try again.</li>
            <li>
              If that doesn't help, restore it from a backup. It goes back to how it was that day.
            </li>
          </ol>
        </>
      )}
      <div className="mt-3.5 flex flex-wrap gap-2">
        <Button kind="main" onClick={() => void tryAgain()}>
          Try again
        </Button>
        {name === undefined ? null : (
          <Button onClick={() => void navigate("/admin/backup")}>Open Backup</Button>
        )}
        {name !== undefined && several ? (
          <Popup
            as={Button}
            button={{ children: "Switch household" }}
            buttonRef={switchRef}
            label="Households"
            open={open}
            place="top-full left-0 mt-1.5 origin-top-left"
            onOpenChange={setOpen}
          >
            <HouseholdRows
              from="card"
              onChoose={() => {
                setOpen(false);
                switchRef.current?.focus();
              }}
            />
          </Popup>
        ) : null}
      </div>
    </section>
  );
}
