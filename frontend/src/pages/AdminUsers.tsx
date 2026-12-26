import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type FormEvent, type RefObject } from "react";
import { Link } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { confirmAction, needed } from "../auth/ConfirmDialog";
import { authErrorMessage } from "../auth/messages";
import { api, ApiError } from "../api/client";
import { Button, linkClasses } from "../components/ui/button";
import { ErrorMessage, TextField } from "../components/ui/field";
import { Question } from "../components/ui/question";
import {
  adminDirectoryQueryKey,
  refetchAfterWrite,
  useAdminDirectory,
  type AdminDirectoryUser,
} from "../households/HouseholdContext";

type AdminUser = AdminDirectoryUser;

type OneTimeLink = {
  link: string;
  expires_at: string;
};

function absoluteOneTimeLink(path: string, prefix: string): string {
  if (!path.startsWith(prefix) || path.includes("\\")) {
    throw new Error("The generated link was not usable");
  }
  return new URL(path, window.location.origin).href;
}

const definiteDeleteRefusalCodes = new Set([
  "not_allowed",
  "unknown_user",
  "cannot_delete_self",
  "household_busy",
]);

function deletedMessage(error: unknown, listCurrent: boolean): string {
  if (error instanceof ApiError && definiteDeleteRefusalCodes.has(error.code)) {
    return `${authErrorMessage(error)} Nothing was deleted.`;
  }
  if (!listCurrent) {
    return "Duckets couldn't finish deleting this account. It may have been removed from some households. The list couldn't be refreshed.";
  }
  return "Duckets couldn't finish deleting this account. It may have been removed from some households. The list below is current.";
}

export function AdminUsers() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [actionError, setActionError] = useState<string | null>(null);
  const [changingAdmin, setChangingAdmin] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<AdminUser | null>(null);
  const [deleteEmail, setDeleteEmail] = useState("");
  const [deleting, setDeleting] = useState(false);
  const [inviteOpen, setInviteOpen] = useState(false);
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviting, setInviting] = useState(false);
  const [inviteLink, setInviteLink] = useState<string | null>(null);
  const [resetting, setResetting] = useState<string | null>(null);
  const [resetLink, setResetLink] = useState<string | null>(null);
  const inFlight = useRef(false);
  const activeRef = useRef(true);
  const inviteButtonRef = useRef<HTMLButtonElement | null>(null);
  const oneTimeReturnFocusRef = useRef<HTMLElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const deleteReturnFocusRef = useRef<HTMLElement | null>(null);
  const users = useAdminDirectory();

  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, []);

  if (!user) return null;

  const directoryCurrent =
    users.isSuccess &&
    users.fetchStatus === "idle";
  const listedUsers = users.data?.users ?? [];
  const currentUserId = user?.id;
  const rowOff =
    !directoryCurrent || inviting || changingAdmin !== null || resetting !== null;

  async function changeAdmin(target: AdminUser) {
    if (inFlight.current || !directoryCurrent) return;
    inFlight.current = true;
    setChangingAdmin(target.id);
    setActionError(null);
    const admin = !target.is_admin;
    const { email, display_name: name } = target; // the email first: anyone can pick any name
    const what = admin
      ? needed`make ${email} (${name}) an Admin, who can open every household on this server`
      : needed`stop ${email} (${name}) being an Admin`;
    let sent = false;
    try {
      await confirmAction(what, () => {
        sent = true;
        const path = `/api/admin/users/${encodeURIComponent(target.id)}`;
        return api.send("PATCH", path, { admin }, what);
      });
    } catch (caught) {
      if (sent && activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (sent && activeRef.current) {
        await refetchAfterWrite(queryClient, adminDirectoryQueryKey);
      }
      inFlight.current = false;
      if (activeRef.current) setChangingAdmin(null);
    }
  }

  async function createAdminInvite(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current || !directoryCurrent) return;
    inFlight.current = true;
    setInviting(true);
    setActionError(null);
    const what = needed`invite ${inviteEmail} as an Admin, who can open every household on this server`;
    let confirmed = false;
    let created = false;
    try {
      const response = await confirmAction(what, () => {
        confirmed = true;
        const body = { email: inviteEmail, admin: true };
        return api.send<OneTimeLink>("POST", "/api/admin/invites", body, what);
      });
      created = true;
      if (activeRef.current) {
        oneTimeReturnFocusRef.current = inviteButtonRef.current;
        setInviteLink(absoluteOneTimeLink(response.link, "/invite/"));
        setInviteOpen(false);
        setInviteEmail("");
      }
    } catch (caught) {
      if (confirmed && activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (!created && activeRef.current) {
        await refetchAfterWrite(queryClient, adminDirectoryQueryKey);
      }
      inFlight.current = false;
      if (activeRef.current) setInviting(false);
    }
  }

  async function resetSignIn(target: AdminUser, returnFocus: HTMLElement) {
    if (inFlight.current || !directoryCurrent) return;
    inFlight.current = true;
    oneTimeReturnFocusRef.current = returnFocus;
    setResetting(target.id);
    setActionError(null);
    const what = needed`make a link that resets sign-in for ${target.email} (${target.display_name})`;
    let confirmed = false;
    let created = false;
    try {
      const response = await confirmAction(what, () => {
        confirmed = true;
        return api.send<OneTimeLink>(
          "POST",
          `/api/admin/users/${encodeURIComponent(target.id)}/reset`,
          undefined,
          what,
        );
      });
      created = true;
      if (activeRef.current) setResetLink(absoluteOneTimeLink(response.link, "/reset/"));
    } catch (caught) {
      if (confirmed && activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (!created && activeRef.current) {
        await refetchAfterWrite(queryClient, adminDirectoryQueryKey);
      }
      inFlight.current = false;
      if (activeRef.current) setResetting(null);
    }
  }

  async function deleteAccount(event: FormEvent) {
    event.preventDefault();
    if (
      !deleteTarget ||
      deleteEmail !== deleteTarget.email ||
      inFlight.current
    ) {
      return;
    }
    const target = deleteTarget;
    inFlight.current = true;
    setDeleting(true);
    setActionError(null);
    let sent = false;
    let revalidated = false;
    let accessChanged = false;
    let failure: unknown = null;
    const gone = () =>
      !queryClient
        .getQueryData<{ users: AdminUser[] }>(adminDirectoryQueryKey)
        ?.users.some(({ id }) => id === target.id);
    const what = needed`delete the account for ${target.email} (${target.display_name})`;
    try {
      await confirmAction(what, async () => {
        revalidated = true;
        const refreshed = await users.refetch({ cancelRefetch: true });
        const freshUsers = refreshed.data?.users;
        if (!refreshed.isSuccess || !freshUsers) {
          throw refreshed.error ?? new Error("The account list couldn't be refreshed");
        }
        const currentAdmin = freshUsers.find(({ id }) => id === currentUserId);
        const freshTarget = freshUsers.find(({ id }) => id === target.id);
        if (
          currentAdmin?.is_admin !== true ||
          !freshTarget ||
          freshTarget.id === currentUserId ||
          freshTarget.email !== target.email
        ) {
          accessChanged = true;
          return;
        }
        if (!activeRef.current) return;
        sent = true;
        await api.send(
          "DELETE",
          `/api/admin/users/${encodeURIComponent(freshTarget.id)}`,
          undefined,
          what,
        );
      });
    } catch (caught) {
      failure = caught;
    } finally {
      let listCurrent = false;
      const button = deleteReturnFocusRef.current;
      // The button goes with its row, so the cursor goes to the heading.
      if ((sent && failure === null) || gone()) deleteReturnFocusRef.current = headingRef.current;
      if (sent && activeRef.current) {
        setDeleteTarget(null);
        setDeleteEmail("");
        listCurrent = await refetchAfterWrite(
          queryClient,
          adminDirectoryQueryKey,
        );
        // The answer was an error, but the row has gone. A cursor they've moved since stays put.
        if (gone()) {
          deleteReturnFocusRef.current = headingRef.current;
          if ([button, document.body].includes(document.activeElement as HTMLElement)) {
            headingRef.current?.focus();
          }
        }
      } else if (accessChanged && activeRef.current) {
        setDeleteTarget(null);
        setDeleteEmail("");
      }
      inFlight.current = false;
      if (activeRef.current) {
        setDeleting(false);
        if (accessChanged) {
          setActionError("This person's access changed. Nothing was sent.");
        } else if (sent && failure !== null) {
          setActionError(deletedMessage(failure, listCurrent));
        } else if (revalidated && failure !== null) {
          setActionError(authErrorMessage(failure));
        }
      }
    }
  }

  return (
    <div className="mx-auto w-full max-w-5xl space-y-8">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1
            className="text-headline font-semibold tracking-tight"
            ref={headingRef}
            tabIndex={-1}
          >
            Duckets Admin
          </h1>
          <p className="mt-2 text-small text-ink-muted">
            Manage accounts and install-wide Admin access.
          </p>
          <p className="mt-1">
            <Link className={linkClasses} to="/admin/log">
              Sign-in log
            </Link>
          </p>
          {actionError && !deleteTarget ? <ErrorMessage>{actionError}</ErrorMessage> : null}
        </div>
        {users.data ? (
          <Button
            aria-disabled={!directoryCurrent}
            kind="main"
            ref={inviteButtonRef}
            onClick={() => {
              if (directoryCurrent) setInviteOpen(true);
            }}
          >
            Invite Admin
          </Button>
        ) : null}
      </div>

      {users.isPending ? (
        <p className="text-small text-ink-muted">Loading accounts…</p>
      ) : null}
      {/* While Delete account shows a failure, it isn't said here too. */}
      {users.isError && !(deleteTarget && actionError) ? (
        <ErrorMessage>{authErrorMessage(users.error)}</ErrorMessage>
      ) : null}

      <ul className="divide-y divide-line rounded-card border border-line bg-card">
        {listedUsers.map((account) => (
          <li key={account.id} className="space-y-3 p-5 wrap-anywhere">
            <div className="flex flex-wrap items-start justify-between gap-x-5 gap-y-3">
              <div className="min-w-0">
                <div className="flex flex-wrap items-baseline gap-2">
                  <p className="font-medium">{account.display_name}</p>
                  {account.is_admin ? (
                    <span className="rounded-full bg-sunk px-2 py-1 text-micro font-medium">
                      Admin
                    </span>
                  ) : null}
                </div>
                <p className="break-all text-small text-ink-muted">{account.email}</p>
                <p className="mt-1 text-small text-ink-muted">
                  {account.households.length > 0
                    ? account.households.join(", ")
                    : "No households"}
                </p>
              </div>

              {account.id !== user.id ? (
                <div className="flex flex-wrap gap-2">
                  <Button
                    aria-disabled={rowOff}
                    size="small"
                    working={changingAdmin === account.id}
                    onClick={() => void changeAdmin(account)}
                  >
                    {changingAdmin === account.id
                      ? "Saving…"
                      : account.is_admin
                        ? `Stop ${account.display_name} being an Admin`
                        : `Make ${account.display_name} an Admin`}
                  </Button>
                  <Button
                    aria-disabled={rowOff}
                    size="small"
                    working={resetting === account.id}
                    onClick={(event) => void resetSignIn(account, event.currentTarget)}
                  >
                    {resetting === account.id
                      ? "Creating…"
                      : `Reset sign-in for ${account.display_name}`}
                  </Button>
                  <Button
                    aria-disabled={rowOff}
                    kind="remove"
                    size="small"
                    onClick={(event) => {
                      if (inFlight.current || !directoryCurrent) return;
                      deleteReturnFocusRef.current = event.currentTarget;
                      setDeleteTarget(account);
                      setDeleteEmail("");
                      setActionError(null);
                    }}
                  >
                    Delete account for {account.display_name}
                  </Button>
                </div>
              ) : null}
            </div>
          </li>
        ))}
      </ul>

      {inviteOpen ? (
        <section className="rounded-card border border-line bg-card p-5">
          <h2 className="text-title font-semibold">Invite an Admin</h2>
          <form className="mt-4 space-y-4" onSubmit={createAdminInvite}>
            <TextField
              id="admin-invite-email"
              label="Admin email"
              type="email"
              autoComplete="email"
              readOnly={inviting}
              required
              value={inviteEmail}
              onChange={(event) => setInviteEmail(event.target.value)}
            />
            <div className="flex flex-wrap gap-3">
              <Button aria-disabled={rowOff} kind="main" type="submit" working={inviting}>
                {inviting ? "Creating…" : "Create Admin invite"}
              </Button>
              <Button disabled={inviting} onClick={() => setInviteOpen(false)}>
                Cancel
              </Button>
            </div>
          </form>
        </section>
      ) : null}

      {deleteTarget ? (
        <DeleteAccountDialog
          deleting={deleting}
          email={deleteEmail}
          error={actionError}
          returnFocusRef={deleteReturnFocusRef}
          target={deleteTarget}
          onClose={() => {
            setDeleteTarget(null);
            setDeleteEmail("");
            setActionError(null);
          }}
          onEmailChange={setDeleteEmail}
          onSubmit={deleteAccount}
        />
      ) : null}

      {inviteLink ? (
        <OneTimeDialog
          title="Admin invite ready"
          label="Admin invite link"
          link={inviteLink}
          closeLabel="Close invite"
          returnFocusRef={oneTimeReturnFocusRef}
          onClose={() => setInviteLink(null)}
        />
      ) : null}

      {resetLink ? (
        <OneTimeDialog
          title="Reset link ready"
          label="Reset link"
          link={resetLink}
          closeLabel="Close reset link"
          returnFocusRef={oneTimeReturnFocusRef}
          onClose={() => setResetLink(null)}
        />
      ) : null}
    </div>
  );
}

function DeleteAccountDialog({
  target,
  email,
  error,
  deleting,
  returnFocusRef,
  onEmailChange,
  onSubmit,
  onClose,
}: {
  target: AdminUser;
  email: string;
  error: string | null;
  deleting: boolean;
  returnFocusRef: RefObject<HTMLElement | null>;
  onEmailChange: (email: string) => void;
  onSubmit: (event: FormEvent) => void;
  onClose: () => void;
}) {
  return (
    <Question
      pending={deleting}
      returnFocusRef={returnFocusRef}
      title={`Delete account for ${target.display_name}?`}
      onClose={onClose}
    >
      <p className="mt-2 text-small text-ink-muted">
        Type {target.email} to continue. Deleting an account can't be undone.
      </p>
      <form className="mt-5 space-y-4" onSubmit={onSubmit}>
        <TextField
          id="delete-account-email"
          label="Type the account email"
          autoComplete="off"
          data-dialog-initial-focus
          disabled={deleting}
          value={email}
          onChange={(event) => onEmailChange(event.target.value)}
        />
        {error ? <ErrorMessage>{error}</ErrorMessage> : null}
        <div className="flex flex-wrap gap-3">
          <Button disabled={deleting} onClick={onClose}>
            Keep account
          </Button>
          <Button
            disabled={deleting || email !== target.email}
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

export function OneTimeDialog({
  title,
  label,
  link,
  closeLabel,
  returnFocusRef,
  onClose,
}: {
  title: string;
  label: string;
  link: string;
  closeLabel: string;
  returnFocusRef: RefObject<HTMLElement | null>;
  onClose: () => void;
}) {
  // Kept here, so it goes with the box: a late result can't speak for the next link.
  const [copying, setCopying] = useState(false);
  const [copyMessage, setCopyMessage] = useState<string | null>(null);

  async function copy() {
    setCopying(true);
    setCopyMessage(null);
    try {
      await navigator.clipboard.writeText(link);
      setCopyMessage("Link copied.");
    } catch {
      setCopyMessage("Couldn't copy. Select the link and copy it.");
    } finally {
      setCopying(false);
    }
  }

  return (
    // Open until the copy ends: a second link's copy could finish first, and lose to this one.
    <Question pending={copying} returnFocusRef={returnFocusRef} title={title} onClose={onClose}>
      <p className="mt-2 mb-5 text-small text-ink-muted">
        This link is shown here once. Copy it before closing.
      </p>
      <TextField
        id={useId()}
        label={label}
        data-dialog-initial-focus
        readOnly
        value={link}
        onFocus={(event) => event.currentTarget.select()}
      />
      <div className="mt-4 flex flex-wrap gap-3">
        <Button disabled={copying} kind="main" working={copying} onClick={() => void copy()}>
          {copying ? "Copying…" : "Copy"}
        </Button>
        <Button disabled={copying} onClick={onClose}>
          {closeLabel}
        </Button>
      </div>
      {/* Always here, so what it says is read out. */}
      <p className="mt-3 text-small" role="status">
        {copyMessage}
      </p>
    </Question>
  );
}
