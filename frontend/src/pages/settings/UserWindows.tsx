import { type ReactNode, type RefObject, useRef, useState } from "react";
import { Link } from "react-router";
import { Button, linkClasses } from "../../components/ui/button";
import { ListField, TextField } from "../../components/ui/field";
import { Question } from "../../components/ui/question";
import { type HouseholdRole, type Person, roleName } from "./access";
import { FormWindow } from "./FormWindow";
import { Email } from "./UserCards";
import type { UserChanges } from "./useUserChange";

// What's typed lives in its window, and goes with it.
type WindowProps = {
  changes: UserChanges;
  off: boolean; // its list isn't current
  returnFocusRef: RefObject<HTMLElement | null>;
  onClose: () => void;
};

// Admin isn't one of them: that's given and taken on the Server tab.
const roles: Record<HouseholdRole, string> = {
  editor: "Can change this household's data, such as accounts, imports and transactions.",
  viewer: "Sees everything. Can't change anything.",
};

// A role, and a Viewer's last day.
function useRoleFields(start: { role: HouseholdRole; viewer_until: string | null }) {
  const [role, setRole] = useState(start.role);
  const [day, setDay] = useState(start.viewer_until ?? "");
  const [half, setHalf] = useState(false);
  const [wrong, setWrong] = useState<string | null>(null);
  const dayRef = useRef<HTMLInputElement>(null);
  const until = role === "viewer" ? day : "";
  // Read when it matters: a browser sends no event for a date that's only begun.
  const readHalf = () => dayRef.current?.validity.badInput === true;
  const differs = role !== start.role || until !== (start.viewer_until ?? "");

  // Whether it can be sent. If not it says why, with the cursor there.
  function check(): boolean {
    // The day before, anywhere on Earth: the server knows the household's own.
    const earliest = new Date(Date.now() - 12 * 3_600_000).toISOString().slice(0, 10);
    const mistake = readHalf()
      ? "Enter the full date, or clear it."
      : until && until.length !== earliest.length
        ? "Check the year."
        : until && until < earliest
          ? "The last day can't be in the past."
          : null;
    setWrong(mistake);
    if (mistake) dayRef.current?.focus();
    return !mistake;
  }

  function reset() {
    setRole(start.role);
    setDay(start.viewer_until ?? "");
    setHalf(false);
    setWrong(null);
  }

  const fields = (waiting: boolean, firstField = false) => (
    <>
      <ListField
        aria-disabled={waiting}
        data-dialog-initial-focus={firstField || undefined}
        help={roles[role]}
        id="user-role"
        label="Role"
        value={role}
        onChange={(event) => {
          if (waiting) return;
          setRole(event.target.value as HouseholdRole);
          setHalf(false);
          setWrong(null);
        }}
      >
        {(Object.keys(roles) as HouseholdRole[]).map((each) => (
          <option key={each} value={each}>
            {roleName(each)}
          </option>
        ))}
      </ListField>
      {role === "viewer" ? (
        <TextField
          clearError={() => setWrong(null)}
          error={wrong}
          help="After it, they can't open this household."
          id="user-last-day"
          label="Last day"
          max="9999-12-31"
          optional
          readOnly={waiting}
          ref={dayRef}
          type="date"
          value={day}
          onChange={(event) => {
            setDay(event.target.value);
            setHalf(readHalf());
          }}
          onKeyUp={() => setHalf(readHalf())}
        />
      ) : null}
    </>
  );

  return {
    role,
    until,
    changed: differs || half,
    wouldLose: () => differs || readHalf(),
    check,
    reset,
    fields,
  };
}

// What someone can do in the household. An Admin's has no role to change and nothing to remove.
export function PersonWindow({
  person,
  changes: { busy, changing, failure, forget },
  off,
  returnFocusRef,
  serverTab,
  onSave,
  onRemove,
  onSignOut,
  onServerTab,
  onClose,
}: WindowProps & {
  person: Person; // as the window opened with them
  serverTab: string; // its address
  onSave: (role: HouseholdRole, until: string) => void;
  onRemove: () => void;
  onSignOut: () => void;
  onServerTab: () => void;
}) {
  const { display_name: name, email, role } = person;
  const title = `Edit ${name}`;
  const form = useRoleFields({
    role: role === "editor" ? "editor" : "viewer",
    viewer_until: person.viewer_until,
  });
  const allOff = changing || off;
  const signOut = (
    <WindowRow
      action={
        <Button
          aria-describedby="user-sign-out"
          aria-disabled={allOff}
          aria-label={`Sign out ${name} everywhere`}
          size="small"
          onClick={() => {
            if (!allOff) onSignOut();
          }}
        >
          Sign out
        </Button>
      }
      id="user-sign-out"
      title="Sign out everywhere"
    >
      On every device, in every household. They can sign in again.
    </WindowRow>
  );

  if (role === "admin") {
    return (
      <Question closeButton returnFocusRef={returnFocusRef} title={title} onClose={onClose}>
        <WindowEmail>{email}</WindowEmail>
        <p className="mt-3 text-pretty">
          Admins can open every household on this server. Someone is made an Admin, or stops being
          one, on the{" "}
          <Link className={linkClasses} to={serverTab} onClick={onServerTab}>
            Server tab
          </Link>
          .
        </p>
        <div className="mt-3">{signOut}</div>
      </Question>
    );
  }

  return (
    <FormWindow
      changed={form.changed}
      extra={
        form.changed ? null : (
          <Button
            aria-disabled={allOff}
            className="ml-auto"
            kind="remove"
            onClick={() => {
              if (!allOff) onRemove();
            }}
          >
            Remove
          </Button>
        )
      }
      failure={failure?.text}
      off={allOff}
      returnFocusRef={returnFocusRef}
      title={title}
      unsaved={`You changed “${name}” and haven't saved it.`}
      waiting={busy !== null}
      working={busy !== null && "Saving…"}
      wouldLose={form.wouldLose}
      onClose={onClose}
      onDiscard={() => {
        form.reset();
        forget();
      }}
      onSave={() => {
        forget();
        if (form.check()) onSave(form.role, form.until);
      }}
    >
      <WindowEmail>{email}</WindowEmail>
      {form.fields(busy !== null, true)}
      {/* Not beside a change that isn't saved: signing out would drop it. */}
      {form.changed ? null : signOut}
    </FormWindow>
  );
}

function WindowEmail({ children }: { children: string }) {
  return (
    <p className="-mt-2 text-small text-ink-muted">
      <Email>{children}</Email>
    </p>
  );
}

// Something else a window can do: what it is, what it means, and its button.
function WindowRow({
  title,
  id,
  action,
  children,
}: {
  title: string;
  id: string;
  action: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line pt-3">
      <div className="min-w-0 flex-1 basis-56">
        <p className="font-semibold">{title}</p>
        <p className="text-small text-pretty text-ink-muted" id={id}>
          {children}
        </p>
      </div>
      {action}
    </div>
  );
}

// Asks before something is done, with the cursor on Cancel: Enter pressed twice does nothing.
export function AskFirst({
  title,
  email,
  answer,
  returnFocusRef,
  onAnswer,
  onClose,
  children,
}: {
  title: string;
  email: string; // whose: two people can have one name
  answer: string;
  returnFocusRef: RefObject<HTMLElement | null>;
  onAnswer: () => void;
  onClose: () => void;
  children: ReactNode;
}) {
  return (
    <Question returnFocusRef={returnFocusRef} title={title} onClose={onClose}>
      <p className="mt-1 text-small text-ink-muted">
        <Email>{email}</Email>
      </p>
      <p className="mt-1.5 text-pretty">{children}</p>
      <div className="mt-5 flex flex-wrap gap-2">
        <Button kind="danger" onClick={onAnswer}>
          {answer}
        </Button>
        <Button data-dialog-initial-focus onClick={onClose}>
          Cancel
        </Button>
      </div>
    </Question>
  );
}
