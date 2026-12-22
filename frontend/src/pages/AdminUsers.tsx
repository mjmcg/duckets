import { useQueryClient } from "@tanstack/react-query";
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type FormEvent,
  type RefObject,
} from "react";
import { useAuth } from "../auth/AuthGate";
import { confirmAction } from "../auth/ConfirmDialog";
import { authErrorMessage } from "../auth/messages";
import { api, ApiError, pageNavigation, publishAuthChange } from "../api/client";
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

function adminChangeMessage(
  error: unknown,
  target: AdminUser,
  currentUserId: string,
): string {
  if (error instanceof ApiError && error.code === "households_locked") {
    if (target.id === currentUserId) {
      return "Unlock every household before you stop being a Duckets Admin.";
    }
    if (target.is_admin) {
      return "Unlock every household before removing a Duckets Admin.";
    }
    return "Unlock every household before making a Duckets Admin.";
  }
  return authErrorMessage(error);
}

export function AdminUsers() {
  const { user, refresh } = useAuth();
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
  const [copying, setCopying] = useState(false);
  const [copyMessage, setCopyMessage] = useState<string | null>(null);
  const inFlight = useRef(false);
  const activeRef = useRef(true);
  const inviteButtonRef = useRef<HTMLButtonElement | null>(null);
  const oneTimeReturnFocusRef = useRef<HTMLElement | null>(null);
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

  async function changeAdmin(target: AdminUser) {
    if (inFlight.current || !directoryCurrent) return;
    inFlight.current = true;
    setChangingAdmin(target.id);
    setActionError(null);
    let sent = false;
    let changed = false;
    try {
      await confirmAction(() => {
        sent = true;
        return api.send("PATCH", `/api/admin/users/${encodeURIComponent(target.id)}`, {
          admin: !target.is_admin,
        });
      });
      changed = true;
      if (target.id === currentUserId && target.is_admin) {
        try {
          await refresh();
        } catch {
          // They've stepped down even so: do what the gate does when it learns that.
          publishAuthChange();
          pageNavigation.load(activeRef.current ? "/me/security" : undefined);
        }
      }
    } catch (caught) {
      if (activeRef.current) {
        setActionError(adminChangeMessage(caught, target, currentUserId ?? ""));
      }
    } finally {
      if (
        sent &&
        activeRef.current &&
        !(changed && target.id === currentUserId)
      ) {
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
    let created = false;
    try {
      const response = await confirmAction(() =>
        api.send<OneTimeLink>("POST", "/api/admin/invites", {
          email: inviteEmail,
          admin: true,
        }),
      );
      created = true;
      if (activeRef.current) {
        oneTimeReturnFocusRef.current = inviteButtonRef.current;
        setCopyMessage(null);
        setInviteLink(absoluteOneTimeLink(response.link, "/invite/"));
        setInviteOpen(false);
        setInviteEmail("");
      }
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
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
    let created = false;
    try {
      const response = await confirmAction(() =>
        api.send<OneTimeLink>(
          "POST",
          `/api/admin/users/${encodeURIComponent(target.id)}/reset`,
        ),
      );
      created = true;
      if (activeRef.current) {
        setCopyMessage(null);
        setResetLink(absoluteOneTimeLink(response.link, "/reset/"));
      }
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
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
    try {
      await confirmAction(async () => {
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
        );
      });
    } catch (caught) {
      failure = caught;
    } finally {
      let listCurrent = false;
      if (sent && activeRef.current) {
        setDeleteTarget(null);
        setDeleteEmail("");
        listCurrent = await refetchAfterWrite(
          queryClient,
          adminDirectoryQueryKey,
        );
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

  async function copyLink(link: string) {
    if (copying) return;
    setCopying(true);
    setCopyMessage(null);
    try {
      await navigator.clipboard.writeText(link);
      if (activeRef.current) setCopyMessage("Link copied.");
    } catch {
      if (activeRef.current) {
        setCopyMessage("Couldn't copy. Select the link and copy it.");
      }
    } finally {
      if (activeRef.current) setCopying(false);
    }
  }

  return (
    <div className="mx-auto w-full max-w-5xl space-y-8">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Duckets Admin</h1>
          <p className="mt-2 text-sm text-muted">
            Manage accounts and install-wide Duckets Admin access.
          </p>
          {actionError ? <p role="alert">{actionError}</p> : null}
        </div>
        {directoryCurrent ? (
          <button
            className="rounded-lg bg-ink px-4 py-2 font-medium text-surface"
            ref={inviteButtonRef}
            type="button"
            onClick={() => setInviteOpen(true)}
          >
            Invite Duckets Admin
          </button>
        ) : null}
      </div>

      {users.isPending ? (
        <p className="text-sm text-muted">Loading accounts…</p>
      ) : null}
      {users.isError ? (
        <p role="alert">{authErrorMessage(users.error)}</p>
      ) : null}

      <ul className="divide-y divide-border rounded-xl border border-border bg-surface">
        {listedUsers.map((account) => (
          <li key={account.id} className="space-y-3 p-5">
            <div className="flex items-start justify-between gap-5">
              <div className="min-w-0">
                <div className="flex flex-wrap items-baseline gap-2">
                  <p className="font-medium">{account.display_name}</p>
                  {account.is_admin ? (
                    <span className="rounded-full bg-subtle px-2 py-1 text-xs font-medium">
                      Duckets Admin
                    </span>
                  ) : null}
                </div>
                <p className="break-all text-sm text-muted">{account.email}</p>
                <p className="mt-1 text-sm text-muted">
                  {account.households.length > 0
                    ? account.households.join(", ")
                    : "No households"}
                </p>
              </div>

              {directoryCurrent && account.id === user.id && account.is_admin ? (
                <button
                  className="text-sm font-medium underline disabled:opacity-60"
                  disabled={changingAdmin !== null || resetting !== null}
                  type="button"
                  onClick={() => void changeAdmin(account)}
                >
                  {changingAdmin === account.id
                    ? "Saving…"
                    : "Stop being a Duckets Admin"}
                </button>
              ) : directoryCurrent && account.id !== user.id ? (
                <div className="flex flex-wrap justify-end gap-3">
                  <button
                    className="text-sm font-medium underline disabled:opacity-60"
                    disabled={changingAdmin !== null || resetting !== null}
                    type="button"
                    onClick={() => void changeAdmin(account)}
                  >
                    {changingAdmin === account.id
                      ? "Saving…"
                      : account.is_admin
                        ? `Stop ${account.display_name} being a Duckets Admin`
                        : `Make ${account.display_name} a Duckets Admin`}
                  </button>
                  <button
                    className="text-sm font-medium underline disabled:opacity-60"
                    disabled={changingAdmin !== null || resetting !== null}
                    type="button"
                    onClick={(event) => void resetSignIn(account, event.currentTarget)}
                  >
                    {resetting === account.id
                      ? "Creating…"
                      : `Reset sign-in for ${account.display_name}`}
                  </button>
                  <button
                    className="text-sm font-medium underline disabled:opacity-60"
                    disabled={changingAdmin !== null || resetting !== null}
                    type="button"
                    onClick={() => {
                      setDeleteTarget(account);
                      setDeleteEmail("");
                      setActionError(null);
                    }}
                  >
                    Delete account for {account.display_name}
                  </button>
                </div>
              ) : null}
            </div>
          </li>
        ))}
      </ul>

      {inviteOpen ? (
        <section className="rounded-xl border border-border bg-surface p-5">
          <h2 className="text-lg font-semibold">Invite a Duckets Admin</h2>
          <form className="mt-4 space-y-4" onSubmit={createAdminInvite}>
            <div>
              <label className="block text-sm font-medium" htmlFor="admin-invite-email">
                Admin email
              </label>
              <input
                id="admin-invite-email"
                className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                type="email"
                autoComplete="email"
                disabled={inviting}
                required
                value={inviteEmail}
                onChange={(event) => setInviteEmail(event.target.value)}
              />
            </div>
            <div className="flex gap-3">
              <button
                className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
                disabled={inviting}
                type="submit"
              >
                {inviting ? "Creating…" : "Create Admin invite"}
              </button>
              <button
                className="text-sm font-medium underline disabled:opacity-60"
                disabled={inviting}
                type="button"
                onClick={() => setInviteOpen(false)}
              >
                Cancel
              </button>
            </div>
          </form>
        </section>
      ) : null}

      {deleteTarget ? (
        <DeleteAccountDialog
          deleting={deleting}
          email={deleteEmail}
          target={deleteTarget}
          onClose={() => {
            setDeleteTarget(null);
            setDeleteEmail("");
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
          copying={copying}
          copyMessage={copyMessage}
          returnFocusRef={oneTimeReturnFocusRef}
          onCopy={() => void copyLink(inviteLink)}
          onClose={() => {
            setInviteLink(null);
            setCopyMessage(null);
          }}
        />
      ) : null}

      {resetLink ? (
        <OneTimeDialog
          title="Reset link ready"
          label="Reset link"
          link={resetLink}
          closeLabel="Close reset link"
          copying={copying}
          copyMessage={copyMessage}
          returnFocusRef={oneTimeReturnFocusRef}
          onCopy={() => void copyLink(resetLink)}
          onClose={() => {
            setResetLink(null);
            setCopyMessage(null);
          }}
        />
      ) : null}
    </div>
  );
}

function DeleteAccountDialog({
  target,
  email,
  deleting,
  onEmailChange,
  onSubmit,
  onClose,
}: {
  target: AdminUser;
  email: string;
  deleting: boolean;
  onEmailChange: (email: string) => void;
  onSubmit: (event: FormEvent) => void;
  onClose: () => void;
}) {
  const dialogRef = useDialogFocus({ pending: deleting, onClose });

  return (
    <div className="fixed inset-0 z-40 grid place-items-center bg-ink/40 p-6">
      <section
        aria-labelledby="delete-account-title"
        aria-modal="true"
        className="w-full max-w-lg rounded-2xl border border-border bg-surface p-6 shadow-xl"
        ref={dialogRef}
        role="dialog"
        tabIndex={-1}
      >
        <h2 className="text-xl font-semibold" id="delete-account-title">
          Delete account
        </h2>
        <p className="mt-2 text-sm text-muted">
          Type {target.email} to continue. Deleting an account can't be undone.
        </p>
        <form className="mt-5 space-y-4" onSubmit={onSubmit}>
          <div>
            <label
              className="block text-sm font-medium"
              htmlFor="delete-account-email"
            >
              Type the account email
            </label>
            <input
              id="delete-account-email"
              className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
              autoComplete="off"
              data-dialog-initial-focus
              disabled={deleting}
              value={email}
              onChange={(event) => onEmailChange(event.target.value)}
            />
          </div>
          <div className="flex gap-3">
            <button
              className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
              disabled={deleting || email !== target.email}
              type="submit"
            >
              {deleting ? "Deleting…" : "Confirm deletion"}
            </button>
            <button
              className="text-sm font-medium underline disabled:opacity-60"
              disabled={deleting}
              type="button"
              onClick={onClose}
            >
              Cancel
            </button>
          </div>
        </form>
      </section>
    </div>
  );
}

function OneTimeDialog({
  title,
  label,
  link,
  closeLabel,
  copying,
  copyMessage,
  returnFocusRef,
  onCopy,
  onClose,
}: {
  title: string;
  label: string;
  link: string;
  closeLabel: string;
  copying: boolean;
  copyMessage: string | null;
  returnFocusRef: RefObject<HTMLElement | null>;
  onCopy: () => void;
  onClose: () => void;
}) {
  const dialogRef = useDialogFocus({ onClose, returnFocusRef });

  return (
    <div className="fixed inset-0 z-40 grid place-items-center bg-ink/40 p-6">
      <section
        aria-label={title}
        aria-modal="true"
        className="w-full max-w-lg rounded-2xl border border-border bg-surface p-6 shadow-xl"
        ref={dialogRef}
        role="dialog"
        tabIndex={-1}
      >
        <h2 className="text-xl font-semibold" id={`${label}-title`}>
          {title}
        </h2>
        <p className="mt-2 text-sm text-muted">
          This link is shown here once. Copy it before closing.
        </p>
        <label
          className="mt-5 block text-sm font-medium"
          htmlFor={`${label}-input`}
        >
          {label}
        </label>
        <input
          id={`${label}-input`}
          className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2 font-mono text-sm"
          data-dialog-initial-focus
          readOnly
          value={link}
          onFocus={(event) => event.currentTarget.select()}
        />
        <div className="mt-4 flex gap-3">
          <button
            className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
            disabled={copying}
            type="button"
            onClick={onCopy}
          >
            {copying ? "Copying…" : "Copy"}
          </button>
          <button
            className="text-sm font-medium underline"
            type="button"
            onClick={onClose}
          >
            {closeLabel}
          </button>
        </div>
        {copyMessage ? <p className="mt-3 text-sm">{copyMessage}</p> : null}
      </section>
    </div>
  );
}

function useDialogFocus({
  pending = false,
  returnFocusRef,
  onClose,
}: {
  pending?: boolean;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  const pendingRef = useRef(pending);
  onCloseRef.current = onClose;
  pendingRef.current = pending;

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const restoreFocus =
      returnFocusRef?.current ??
      (document.activeElement instanceof HTMLElement ? document.activeElement : null);
    const controls = focusableControls(dialog);
    const initial =
      dialog.querySelector<HTMLElement>("[data-dialog-initial-focus]") ?? controls[0];
    initial?.focus();

    const containFocus = (event: globalThis.KeyboardEvent) => {
      if (!isTopmostDialog(dialog)) return;
      if (event.key === "Escape" && !pendingRef.current) {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;
      event.preventDefault();
      const currentControls = focusableControls(dialog);
      if (currentControls.length === 0) {
        dialog.focus();
        return;
      }
      const activeIndex = currentControls.indexOf(
        document.activeElement as HTMLElement,
      );
      const nextIndex = event.shiftKey
        ? activeIndex <= 0
          ? currentControls.length - 1
          : activeIndex - 1
        : activeIndex < 0 || activeIndex === currentControls.length - 1
          ? 0
          : activeIndex + 1;
      currentControls[nextIndex]?.focus();
    };
    document.addEventListener("keydown", containFocus, true);

    return () => {
      document.removeEventListener("keydown", containFocus, true);
      if (restoreFocus?.isConnected) restoreFocus.focus();
    };
  }, [returnFocusRef]);

  // Takes the focus back when none of the topmost dialog's controls has it. It must stay after
  // the effect above, which would otherwise record a control inside the dialog to return to.
  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || !isTopmostDialog(dialog)) return;
    if (focusableControls(dialog).includes(document.activeElement as HTMLElement)) return;
    const initial = dialog.querySelector<HTMLElement>("[data-dialog-initial-focus]");
    if (initial && !initial.matches(":disabled")) initial.focus();
    else dialog.focus();
  });

  return dialogRef;
}

function focusableControls(dialog: HTMLElement): HTMLElement[] {
  return Array.from(
    dialog.querySelectorAll<HTMLElement>(
      "button:not(:disabled), input:not(:disabled), select:not(:disabled), a[href]",
    ),
  );
}

function isTopmostDialog(dialog: HTMLElement): boolean {
  const dialogs = document.querySelectorAll<HTMLElement>(
    '[role="dialog"][aria-modal="true"]',
  );
  return dialogs.item(dialogs.length - 1) === dialog;
}
