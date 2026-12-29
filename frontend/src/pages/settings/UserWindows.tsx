import { type ReactNode, type RefObject, useId, useRef, useState } from "react";
import { Link } from "react-router";
import { Button, linkClasses } from "../../components/ui/button";
import { ErrorMessage, ListField, TextField } from "../../components/ui/field";
import { Question } from "../../components/ui/question";
import type { AdminDirectoryUser } from "../../households/HouseholdContext";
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

// Makes an invite: to the household that's open, with a role, or as an Admin. It isn't a change to
// save, so closing it doesn't ask.
export function InviteWindow({
  asAdmin,
  changes: { busy, changing, failure, forget },
  off,
  returnFocusRef,
  onInvite,
  onClose,
}: WindowProps & {
  asAdmin: boolean;
  onInvite: (email: string, role: HouseholdRole, until: string) => void;
}) {
  const [email, setEmail] = useState("");
  const [wrong, setWrong] = useState(false);
  const emailRef = useRef<HTMLInputElement>(null);
  const form = useRoleFields({ role: "editor", viewer_until: null });
  const waiting = busy !== null;
  return (
    <FormWindow
      changed={email.trim() !== ""}
      failure={failure?.text}
      off={changing || off}
      returnFocusRef={returnFocusRef}
      saveLabel="Create invite"
      title={asAdmin ? "Invite an Admin" : "Invite someone"}
      waiting={waiting}
      working={waiting && "Creating…"}
      onClose={onClose}
      onSave={() => {
        forget();
        const isEmail = emailRef.current?.validity.typeMismatch !== true;
        setWrong(!isEmail);
        const canSend = form.check(); // both say so; the cursor goes to the first
        if (!isEmail) emailRef.current?.focus();
        else if (canSend) onInvite(email.trim(), form.role, form.until);
      }}
    >
      <TextField
        autoComplete="off"
        clearError={() => setWrong(false)}
        data-dialog-initial-focus
        error={wrong ? "Check the email address." : null}
        help={
          asAdmin
            ? "They'll be able to open every household on this server, and change everything. Duckets doesn't send email. You get a link to pass on."
            : "Duckets doesn't send email. You get a link to pass on."
        }
        id="user-email"
        label="Email"
        readOnly={waiting}
        ref={emailRef}
        type="email"
        value={email}
        onChange={(event) => setEmail(event.target.value)}
      />
      {asAdmin ? null : form.fields(waiting)}
    </FormWindow>
  );
}

const names = new Intl.ListFormat("en-GB"); // "Kim, Lee and Sam"

// What someone has without being an Admin. Not what they can open: a Viewer's last day may have passed,
// and the list doesn't say.
export function whatsLeft({ display_name: name, households }: AdminDirectoryUser): string {
  return households.length === 0
    ? `${name} can't open any household until you invite them.`
    : `${name} goes back to the role${households.length === 1 ? "" : "s"} they had in ${names.format(households)}.`;
}

// What someone can do on the server. Nothing's typed here: each button asks, or opens the next step.
export function AccountWindow({
  account,
  off,
  returnFocusRef,
  onAdmin,
  onReset,
  onDelete,
  onClose,
}: WindowProps & {
  account: AdminDirectoryUser;
  onAdmin: () => void;
  onReset: () => void;
  onDelete: () => void;
}) {
  const { display_name: name, email, is_admin: isAdmin, households } = account;
  const action = (words: string, about: string, act: () => void, kind?: "remove") => (
    <Button
      aria-describedby={about}
      aria-disabled={off}
      kind={kind}
      size="small"
      onClick={() => {
        if (!off) act();
      }}
    >
      {words}
    </Button>
  );
  return (
    <Question closeButton returnFocusRef={returnFocusRef} title={`Edit ${name}`} onClose={onClose}>
      <WindowEmail>{email}</WindowEmail>
      <div className="mt-3 space-y-3">
        {isAdmin ? (
          <WindowRow
            action={action("Stop being an Admin", "user-admin", onAdmin)}
            id="user-admin"
            more={`Without it, ${whatsLeft(account)}`}
            title="Admin"
          >
            Can open every household on this server, and change everything.
          </WindowRow>
        ) : (
          <WindowRow
            action={action("Make an Admin", "user-admin", onAdmin)}
            id="user-admin"
            title="Not an Admin"
          >
            {households.length
              ? `Has a role in ${names.format(households)}.`
              : "Can't open any household yet."}{" "}
            An Admin can open every household on this server, and change everything.
          </WindowRow>
        )}
        <WindowRow
          action={action("Make reset link", "user-reset", onReset)}
          id="user-reset"
          title="Reset how they sign in"
        >
          Makes a link for someone who's locked out. When they use it, their old password, passkeys
          and codes stop working, and they're signed out everywhere.
        </WindowRow>
        <WindowRow
          action={action("Delete account", "user-delete", onDelete, "remove")}
          id="user-delete"
          title="Delete account"
        >
          Removes them from this server.
        </WindowRow>
      </div>
    </Question>
  );
}

export function DeleteWindow({
  account,
  changes: { busy, failure },
  returnFocusRef,
  onDelete,
  onClose,
}: Omit<WindowProps, "off"> & { account: AdminDirectoryUser; onDelete: () => void }) {
  const [typed, setTyped] = useState("");
  const deleting = busy !== null;
  return (
    <Question
      pending={deleting}
      returnFocusRef={returnFocusRef}
      title={`Delete account for ${account.display_name}?`}
      onClose={onClose}
    >
      <p className="mt-2 text-small text-ink-muted">
        Type <Email>{account.email}</Email> to continue. Deleting an account can't be undone.
      </p>
      <form
        className="mt-5 space-y-4"
        onSubmit={(event) => {
          event.preventDefault();
          if (typed === account.email) onDelete();
        }}
      >
        <TextField
          autoComplete="off"
          data-dialog-initial-focus
          disabled={deleting}
          id="delete-account-email"
          label="Type the account email"
          value={typed}
          onChange={(event) => setTyped(event.target.value)}
        />
        {failure ? <ErrorMessage>{failure.text}</ErrorMessage> : null}
        <div className="flex flex-wrap gap-3">
          <Button disabled={deleting} onClick={onClose}>
            Keep account
          </Button>
          <Button
            disabled={deleting || typed !== account.email}
            kind="danger"
            type="submit"
            working={deleting}
          >
            {deleting ? "Deleting…" : "Delete account"}
          </Button>
        </div>
      </form>
    </Question>
  );
}

// A link that's shown once. It's here and nowhere else: when the box closes, it's gone.
export type OneTimeLink = {
  title: string;
  label: string;
  email: string; // who it's for
  works: string; // what it does, and for how long
  url: string;
};

// The server gives its path. Anything else could lead to another site.
export function absoluteLink(path: string, prefix: "/invite/" | "/reset/"): string {
  if (!path.startsWith(prefix) || path.includes("\\")) {
    throw new Error("The link was not usable");
  }
  return new URL(path, window.location.origin).href;
}

export function LinkBox({
  link: { title, label, email, works, url },
  returnFocusRef,
  onClose,
}: {
  link: OneTimeLink;
  returnFocusRef: RefObject<HTMLElement | null>;
  onClose: () => void;
}) {
  // Kept here, so it goes with the box: a late result can't speak for the next link.
  const [copying, setCopying] = useState(false);
  const [copied, setCopied] = useState<string | null>(null);

  async function copy() {
    setCopying(true);
    setCopied(null);
    try {
      await navigator.clipboard.writeText(url);
      setCopied("Link copied.");
    } catch {
      setCopied("Couldn't copy. Select the link and copy it.");
    } finally {
      setCopying(false);
    }
  }

  return (
    // Open until the copy ends: a second link's copy could finish first, and lose to this one.
    <Question pending={copying} returnFocusRef={returnFocusRef} title={title} onClose={onClose}>
      <p className="mt-2 mb-5 text-pretty">
        Send this link to <Email>{email}</Email>. {works} Duckets won't show it again.
      </p>
      <TextField
        data-dialog-initial-focus
        id="user-link"
        label={label}
        readOnly
        value={url}
        onFocus={(event) => event.currentTarget.select()}
      />
      <div className="mt-4 flex flex-wrap gap-2">
        <Button disabled={copying} kind="main" working={copying} onClick={() => void copy()}>
          {copying ? "Copying…" : "Copy link"}
        </Button>
        <Button disabled={copying} onClick={onClose}>
          Done
        </Button>
      </div>
      {/* Always here, so what it says is read out. */}
      <p className="mt-3 text-small" role="status">
        {copied}
      </p>
    </Question>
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
  more,
  children,
}: {
  title: string;
  id: string;
  action: ReactNode;
  more?: string; // what the button would leave
  children: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line pt-3">
      <div className="min-w-0 flex-1 basis-56">
        <p className="font-semibold">{title}</p>
        <div className="space-y-1 text-small text-pretty text-ink-muted" id={id}>
          <p>{children}</p>
          {more ? <p>{more}</p> : null}
        </div>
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
  const about = useId();
  return (
    <Question describedBy={about} returnFocusRef={returnFocusRef} title={title} onClose={onClose}>
      <div id={about}>
        <p className="mt-1 text-small text-ink-muted">
          <Email>{email}</Email>
        </p>
        <p className="mt-1.5 text-pretty">{children}</p>
      </div>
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
