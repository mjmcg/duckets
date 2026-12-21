import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useAuth } from "../auth/AuthGate";
import { confirmAction } from "../auth/ConfirmDialog";
import { authErrorMessage } from "../auth/messages";
import { api, ApiError } from "../api/client";

type AdminUser = {
  id: string;
  email: string;
  display_name: string;
  is_admin: boolean;
  households: string[];
};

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

function deletedMessage(error: unknown): string {
  return `${authErrorMessage(error)} Nothing was deleted.`;
}

function adminChangeMessage(error: unknown): string {
  if (error instanceof ApiError && error.code === "households_locked") {
    return "Unlock every household before making a Duckets Admin.";
  }
  return authErrorMessage(error);
}

export function AdminUsers() {
  const { user } = useAuth();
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
  const users = useQuery({
    queryKey: ["admin", "users"],
    queryFn: () => api.get<{ users: AdminUser[] }>("/api/admin/users"),
  });

  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, []);

  if (!user) return null;

  async function changeAdmin(target: AdminUser) {
    if (inFlight.current) return;
    inFlight.current = true;
    setChangingAdmin(target.id);
    setActionError(null);
    try {
      await confirmAction(() =>
        api.send("PATCH", `/api/admin/users/${encodeURIComponent(target.id)}`, {
          admin: !target.is_admin,
        }),
      );
    } catch (caught) {
      if (activeRef.current) setActionError(adminChangeMessage(caught));
    } finally {
      if (activeRef.current) await users.refetch({ cancelRefetch: false });
      inFlight.current = false;
      if (activeRef.current) setChangingAdmin(null);
    }
  }

  async function createAdminInvite(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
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
        setInviteLink(absoluteOneTimeLink(response.link, "/invite/"));
        setInviteOpen(false);
        setInviteEmail("");
      }
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (!created && activeRef.current) {
        await users.refetch({ cancelRefetch: false });
      }
      inFlight.current = false;
      if (activeRef.current) setInviting(false);
    }
  }

  async function resetSignIn(target: AdminUser) {
    if (inFlight.current) return;
    inFlight.current = true;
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
        setResetLink(absoluteOneTimeLink(response.link, "/reset/"));
      }
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (!created && activeRef.current) {
        await users.refetch({ cancelRefetch: false });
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
    try {
      await confirmAction(() =>
        api.send("DELETE", `/api/admin/users/${encodeURIComponent(target.id)}`),
      );
    } catch (caught) {
      if (activeRef.current) setActionError(deletedMessage(caught));
    } finally {
      if (activeRef.current) {
        setDeleteTarget(null);
        setDeleteEmail("");
        await users.refetch({ cancelRefetch: false });
      }
      inFlight.current = false;
      if (activeRef.current) setDeleting(false);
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
        {user.is_admin ? (
          <button
            className="rounded-lg bg-ink px-4 py-2 font-medium text-surface"
            type="button"
            onClick={() => setInviteOpen(true)}
          >
            Invite Duckets Admin
          </button>
        ) : null}
      </div>

      {users.isPending ? <p className="text-sm text-muted">Loading accounts…</p> : null}
      {users.isError ? (
        <p role="alert">{authErrorMessage(users.error)}</p>
      ) : null}

      <ul className="divide-y divide-border rounded-xl border border-border bg-surface">
        {users.data?.users.map((account) => (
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

              {account.id !== user.id ? (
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
                    onClick={() => void resetSignIn(account)}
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
        <div className="fixed inset-0 z-40 grid place-items-center bg-ink/40 p-6">
          <section
            aria-labelledby="delete-account-title"
            aria-modal="true"
            className="w-full max-w-lg rounded-2xl border border-border bg-surface p-6 shadow-xl"
            role="dialog"
          >
            <h2 className="text-xl font-semibold" id="delete-account-title">
              Delete account
            </h2>
            <p className="mt-2 text-sm text-muted">
              Type {deleteTarget.email} to continue. Deleting an account can't be undone.
            </p>
            <form className="mt-5 space-y-4" onSubmit={deleteAccount}>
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
                  disabled={deleting}
                  value={deleteEmail}
                  onChange={(event) => setDeleteEmail(event.target.value)}
                />
              </div>
              <div className="flex gap-3">
                <button
                  className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
                  disabled={deleting || deleteEmail !== deleteTarget.email}
                  type="submit"
                >
                  {deleting ? "Deleting…" : "Confirm deletion"}
                </button>
                <button
                  className="text-sm font-medium underline disabled:opacity-60"
                  disabled={deleting}
                  type="button"
                  onClick={() => {
                    setDeleteTarget(null);
                    setDeleteEmail("");
                  }}
                >
                  Cancel
                </button>
              </div>
            </form>
          </section>
        </div>
      ) : null}

      {inviteLink ? (
        <OneTimeDialog
          title="Admin invite ready"
          label="Admin invite link"
          link={inviteLink}
          closeLabel="Close invite"
          copying={copying}
          copyMessage={copyMessage}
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

function OneTimeDialog({
  title,
  label,
  link,
  closeLabel,
  copying,
  copyMessage,
  onCopy,
  onClose,
}: {
  title: string;
  label: string;
  link: string;
  closeLabel: string;
  copying: boolean;
  copyMessage: string | null;
  onCopy: () => void;
  onClose: () => void;
}) {
  return (
    <div className="fixed inset-0 z-40 grid place-items-center bg-ink/40 p-6">
      <section
        aria-label={title}
        aria-modal="true"
        className="w-full max-w-lg rounded-2xl border border-border bg-surface p-6 shadow-xl"
        role="dialog"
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
