import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { confirmAction } from "../auth/ConfirmDialog";
import { authErrorMessage } from "../auth/messages";
import { createPasskey } from "../auth/webauthn";
import { api, ApiError } from "../api/client";
import {
  refetchAfterWrite,
  useAdminDirectory,
} from "../households/HouseholdContext";
import { formatDateTime } from "../lib/format";

type Passkey = {
  id: string;
  name: string;
  created_at: string;
  last_used_at: string | null;
};

type AuthSession = {
  id: string;
  kind: string;
  device: string;
  started_at: string;
  last_used_at: string;
  confirmed_at: string | null;
  current: boolean;
};

type TotpEnrollment = {
  secret: string;
  otpauth_uri: string;
};

type PasskeyOptions = Record<string, unknown> & { challenge_id: string };

function canCreatePasskeys(): boolean {
  return (
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator.credentials?.create === "function"
  );
}

function outcomeMayHaveCommitted(error: unknown): boolean {
  return !(error instanceof ApiError && error.status >= 400 && error.status < 500);
}

const savedNotRefreshed = "Your change was saved, but Duckets couldn't refresh this page.";

// With no failed change to report, the change was saved and only the refresh after it failed.
function changeMessage(failure: unknown): string {
  return failure === null ? savedNotRefreshed : authErrorMessage(failure);
}

export function MySecurity() {
  const { user, checkFailed, refresh } = useAuth();
  const queryClient = useQueryClient();
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [savingPassword, setSavingPassword] = useState(false);
  const [removingPassword, setRemovingPassword] = useState(false);
  const [enrollment, setEnrollment] = useState<TotpEnrollment | null>(null);
  const [startingTotp, setStartingTotp] = useState(false);
  const [totpCode, setTotpCode] = useState("");
  const [verifyingTotp, setVerifyingTotp] = useState(false);
  const [turningOffTotp, setTurningOffTotp] = useState(false);
  const [removingPasskey, setRemovingPasskey] = useState<string | null>(null);
  const [addingPasskey, setAddingPasskey] = useState(false);
  const [passkeyName, setPasskeyName] = useState("");
  const [savingPasskey, setSavingPasskey] = useState(false);
  const [renamingPasskey, setRenamingPasskey] = useState<Passkey | null>(null);
  const [renameName, setRenameName] = useState("");
  const [savingRename, setSavingRename] = useState(false);
  const [endingSession, setEndingSession] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const inFlight = useRef(false);
  const activeRef = useRef(true);
  const supportsPasskeys = canCreatePasskeys();
  const passkeys = useQuery({
    queryKey: ["security", "passkeys"],
    queryFn: () => api.get<{ passkeys: Passkey[] }>("/api/auth/passkeys"),
    // Offline, a read fails instead of waiting, so a saved change can say the page is behind.
    networkMode: "always",
    refetchOnReconnect: true,
  });
  const sessions = useQuery({
    queryKey: ["security", "sessions"],
    queryFn: () => api.get<{ sessions: AuthSession[] }>("/api/auth/sessions"),
    networkMode: "always",
    refetchOnReconnect: true,
  });
  const admins = useAdminDirectory();
  const behind = checkFailed || passkeys.isError || sessions.isError;

  useEffect(() => {
    // The message can be drawn just before the gate says its check failed; the cache already knows.
    const checkFailing =
      queryClient.getQueryState(["auth", "snapshot"])?.status === "error";
    if (!behind && !checkFailing && actionError === savedNotRefreshed) setActionError(null);
  }, [actionError, behind, queryClient]);

  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (user?.has_password === false) setCurrentPassword("");
    if (enrollment && (user?.has_password === false || user?.totp_on === true)) {
      setEnrollment(null);
      setTotpCode("");
    }
  }, [enrollment, user?.has_password, user?.totp_on]);

  if (!user) return null;

  const listedAdmins =
    user.is_admin && admins.isSuccess
      ? admins.data.users.filter(({ is_admin }) => is_admin)
      : [];
  const loneAdmin =
    listedAdmins.length === 1 && listedAdmins[0].id === user.id;
  const hasPassword = user.has_password;

  // Says whether the page now shows what the server has.
  async function reconcileCredentialState(options: {
    account?: boolean;
    passkeys?: boolean;
  } = {}): Promise<boolean> {
    let current = true;
    if (options.account !== false) {
      try {
        await refresh();
      } catch {
        current = false;
      }
    }
    if (activeRef.current) {
      current = (await refetchAfterWrite(queryClient, ["security", "sessions"])) && current;
    }
    if (options.passkeys && activeRef.current) {
      current = (await refetchAfterWrite(queryClient, ["security", "passkeys"])) && current;
    }
    return current;
  }

  async function refreshList(list: "passkeys" | "sessions", saved: boolean) {
    if (!activeRef.current) return;
    const current = await refetchAfterWrite(queryClient, ["security", list]);
    if (saved && !current && activeRef.current) setActionError(changeMessage(null));
  }

  async function changePassword(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true;
    setSavingPassword(true);
    setActionError(null);
    let sent = false;
    let completed = false;
    let failure: unknown = null;
    try {
      await confirmAction(async () => {
        sent = true;
        await api.send("POST", "/api/auth/password", {
          ...(hasPassword ? { current: currentPassword } : {}),
          new: newPassword,
        });
      });
      completed = true;
    } catch (caught) {
      failure = caught;
    } finally {
      let current = true;
      if (sent && activeRef.current) {
        if (completed || outcomeMayHaveCommitted(failure)) {
          setCurrentPassword("");
          setNewPassword("");
        }
        current = await reconcileCredentialState();
      }
      inFlight.current = false;
      if (activeRef.current) {
        setSavingPassword(false);
        if ((sent && failure !== null) || !current) {
          setActionError(changeMessage(failure));
        }
      }
    }
  }

  async function startTotp() {
    if (inFlight.current) return;
    inFlight.current = true;
    setStartingTotp(true);
    setActionError(null);
    try {
      const next = await confirmAction(() =>
        api.send<TotpEnrollment>("POST", "/api/auth/totp/start"),
      );
      if (activeRef.current) setEnrollment(next);
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      inFlight.current = false;
      if (activeRef.current) setStartingTotp(false);
    }
  }

  async function verifyTotp(event: FormEvent) {
    event.preventDefault();
    if (!enrollment || inFlight.current) return;
    inFlight.current = true;
    setVerifyingTotp(true);
    setActionError(null);
    let sent = false;
    let completed = false;
    let failure: unknown = null;
    try {
      await confirmAction(async () => {
        sent = true;
        await api.send("POST", "/api/auth/totp/finish", { code: totpCode });
      });
      completed = true;
    } catch (caught) {
      failure = caught;
    } finally {
      let current = true;
      if (sent && activeRef.current) {
        if (completed || outcomeMayHaveCommitted(failure)) {
          setEnrollment(null);
          setTotpCode("");
        }
        current = await reconcileCredentialState();
      }
      inFlight.current = false;
      if (activeRef.current) {
        setVerifyingTotp(false);
        if ((sent && failure !== null) || !current) {
          setActionError(changeMessage(failure));
        }
      }
    }
  }

  async function turnOffTotp() {
    if (inFlight.current) return;
    inFlight.current = true;
    setTurningOffTotp(true);
    setActionError(null);
    let sent = false;
    let completed = false;
    let failure: unknown = null;
    try {
      await confirmAction(async () => {
        sent = true;
        await api.send("DELETE", "/api/auth/totp");
      });
      completed = true;
    } catch (caught) {
      failure = caught;
    } finally {
      let current = true;
      if (sent && activeRef.current) {
        if (completed || outcomeMayHaveCommitted(failure)) {
          setEnrollment(null);
          setTotpCode("");
        }
        current = await reconcileCredentialState();
      }
      inFlight.current = false;
      if (activeRef.current) {
        setTurningOffTotp(false);
        if ((sent && failure !== null) || !current) {
          setActionError(changeMessage(failure));
        }
      }
    }
  }

  async function removePassword() {
    if (inFlight.current) return;
    inFlight.current = true;
    setRemovingPassword(true);
    setActionError(null);
    let sent = false;
    let completed = false;
    let failure: unknown = null;
    try {
      await confirmAction(async () => {
        sent = true;
        await api.send("DELETE", "/api/auth/password");
      });
      completed = true;
    } catch (caught) {
      failure = caught;
    } finally {
      let current = true;
      if (sent && activeRef.current) {
        if (completed || outcomeMayHaveCommitted(failure)) {
          setEnrollment(null);
          setTotpCode("");
          setCurrentPassword("");
          setNewPassword("");
        }
        current = await reconcileCredentialState({ passkeys: true });
      }
      inFlight.current = false;
      if (activeRef.current) {
        setRemovingPassword(false);
        if ((sent && failure !== null) || !current) {
          setActionError(changeMessage(failure));
        }
      }
    }
  }

  async function removePasskey(passkey: Passkey) {
    if (inFlight.current) return;
    inFlight.current = true;
    setRemovingPasskey(passkey.id);
    setActionError(null);
    let sent = false;
    let failure: unknown = null;
    try {
      await confirmAction(async () => {
        sent = true;
        await api.send(
          "DELETE",
          `/api/auth/passkeys/${encodeURIComponent(passkey.id)}`,
        );
      });
    } catch (caught) {
      failure = caught;
    } finally {
      let current = true;
      if (sent && activeRef.current) {
        current = await reconcileCredentialState({
          account: false,
          passkeys: true,
        });
      }
      inFlight.current = false;
      if (activeRef.current) {
        setRemovingPasskey(null);
        if ((sent && failure !== null) || !current) {
          setActionError(changeMessage(failure));
        }
      }
    }
  }

  async function addPasskey(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true;
    setSavingPasskey(true);
    setActionError(null);
    let saved = false;
    try {
      await confirmAction(async () => {
        const options = await api.send<PasskeyOptions>(
          "POST",
          "/api/auth/passkeys/options",
        );
        if (!activeRef.current) return;
        const passkey = await createPasskey(options);
        if (!activeRef.current) return;
        await api.send("POST", "/api/auth/passkeys", {
          challenge_id: options.challenge_id,
          name: passkeyName,
          passkey,
        });
        saved = true;
      });
      if (activeRef.current) {
        setAddingPasskey(false);
        setPasskeyName("");
      }
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      await refreshList("passkeys", saved);
      inFlight.current = false;
      if (activeRef.current) setSavingPasskey(false);
    }
  }

  async function renamePasskey(event: FormEvent) {
    event.preventDefault();
    if (!renamingPasskey || inFlight.current) return;
    const passkey = renamingPasskey;
    inFlight.current = true;
    setSavingRename(true);
    setActionError(null);
    let saved = false;
    try {
      await api.send(
        "PATCH",
        `/api/auth/passkeys/${encodeURIComponent(passkey.id)}`,
        { name: renameName },
      );
      saved = true;
      if (activeRef.current) setRenamingPasskey(null);
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      await refreshList("passkeys", saved);
      inFlight.current = false;
      if (activeRef.current) setSavingRename(false);
    }
  }

  async function endSession(session: AuthSession) {
    if (inFlight.current) return;
    inFlight.current = true;
    setEndingSession(session.id);
    setActionError(null);
    let saved = false;
    try {
      await api.send("DELETE", `/api/auth/sessions/${encodeURIComponent(session.id)}`);
      saved = true;
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      await refreshList("sessions", saved);
      inFlight.current = false;
      if (activeRef.current) setEndingSession(null);
    }
  }

  return (
    <div className="mx-auto w-full max-w-3xl space-y-8">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">My security</h1>
        <p className="mt-2 text-sm text-muted">
          Manage the ways you sign in and the devices with access.
        </p>
        {actionError ? <p role="alert">{actionError}</p> : null}
      </div>

      <section className="space-y-4 rounded-xl border border-border bg-surface p-5">
        <div>
          <h2 className="text-lg font-semibold">Password and authenticator code</h2>
          {user.has_password ? (
            <p className="mt-1 text-sm text-muted">A password is set for your account.</p>
          ) : (
            <p className="mt-1 text-sm text-muted">No password is set for your account.</p>
          )}
        </div>
        {user.has_password && !user.totp_on ? (
          <p className="rounded-lg bg-subtle p-3 text-sm">
            With only a password, anyone who learns it can get in. Add an authenticator
            code on your security page to stop that.
          </p>
        ) : null}
        <form className="space-y-4" onSubmit={changePassword}>
          {user.has_password ? (
            <div>
              <label
                className="block text-sm font-medium"
                htmlFor="security-current-password"
              >
                Current password for this change
              </label>
              <input
                id="security-current-password"
                className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                type="password"
                autoComplete="current-password"
                disabled={savingPassword}
                required
                value={currentPassword}
                onChange={(event) => setCurrentPassword(event.target.value)}
              />
            </div>
          ) : null}
          <div>
            <label
              className="block text-sm font-medium"
              htmlFor="security-new-password"
            >
              New password
            </label>
            <input
              id="security-new-password"
              className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
              type="password"
              autoComplete="new-password"
              disabled={savingPassword}
              required
              value={newPassword}
              onChange={(event) => setNewPassword(event.target.value)}
            />
          </div>
          <button
            className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
            disabled={savingPassword}
            type="submit"
          >
            {savingPassword
              ? "Saving…"
              : user.has_password
                ? "Change password"
                : "Set password"}
          </button>
        </form>
        {user.has_password ? (
          <div className="space-y-2">
            {user.totp_on ? (
                <p className="text-sm text-muted">
                  Removing your password also turns off authenticator codes.
                </p>
            ) : null}
            <button
                className="text-sm font-medium underline disabled:opacity-60"
                disabled={removingPassword}
                type="button"
                onClick={() => void removePassword()}
            >
                {removingPassword ? "Removing…" : "Remove password"}
            </button>
          </div>
        ) : null}
        {user.totp_on ? (
          <div className="space-y-2">
            <p className="text-sm text-muted">Authenticator codes are on.</p>
            <button
              className="text-sm font-medium underline disabled:opacity-60"
              disabled={turningOffTotp}
              type="button"
              onClick={() => void turnOffTotp()}
            >
              {turningOffTotp
                ? "Turning off…"
                : "Turn off authenticator code"}
            </button>
          </div>
        ) : enrollment ? (
          <div className="space-y-3 rounded-lg bg-subtle p-4">
            <p className="text-sm font-medium">
              Add this secret to your authenticator app, then verify a code.
            </p>
            <p className="break-all font-mono text-sm">{enrollment.secret}</p>
            <a className="inline-block text-sm font-medium underline" href={enrollment.otpauth_uri}>
              Open authenticator app
            </a>
            <form className="space-y-3" onSubmit={verifyTotp}>
              <div>
                <label
                  className="block text-sm font-medium"
                  htmlFor="totp-verification-code"
                >
                  Authenticator code
                </label>
                <input
                  id="totp-verification-code"
                  className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                  autoComplete="one-time-code"
                  inputMode="numeric"
                  disabled={verifyingTotp}
                  required
                  value={totpCode}
                  onChange={(event) => setTotpCode(event.target.value)}
                />
              </div>
              <button
                className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
                disabled={verifyingTotp}
                type="submit"
              >
                {verifyingTotp ? "Verifying…" : "Verify code"}
              </button>
            </form>
            <button
              className="block text-sm font-medium underline disabled:opacity-60"
              disabled={startingTotp}
              type="button"
              onClick={() => {
                setEnrollment(null);
                setTotpCode("");
              }}
            >
              Close enrollment
            </button>
          </div>
        ) : (
          <button
            className="rounded-lg border border-border bg-surface px-4 py-2 font-medium disabled:opacity-60"
            disabled={startingTotp}
            type="button"
            onClick={() => void startTotp()}
          >
            {startingTotp ? "Starting…" : "Turn on authenticator code"}
          </button>
        )}
      </section>

      <section className="space-y-4 rounded-xl border border-border bg-surface p-5">
        <h2 className="text-lg font-semibold">Passkeys</h2>
        {passkeys.isPending ? <p className="text-sm text-muted">Loading passkeys…</p> : null}
        {passkeys.isError ? (
          <p role="alert">{authErrorMessage(passkeys.error)}</p>
        ) : null}
        {passkeys.data?.passkeys.length === 0 ? (
          <p className="text-sm text-muted">No passkeys are registered.</p>
        ) : null}
        <ul className="divide-y divide-border">
          {passkeys.data?.passkeys.map((passkey) => (
            <li
              key={passkey.id}
              className="flex items-center justify-between gap-4 py-3"
            >
              {renamingPasskey?.id === passkey.id ? (
                <form className="flex w-full items-end gap-3" onSubmit={renamePasskey}>
                  <div className="min-w-0 flex-1">
                    <label
                      className="block text-sm font-medium"
                      htmlFor={`passkey-rename-${passkey.id}`}
                    >
                      New name for {passkey.name}
                    </label>
                    <input
                      id={`passkey-rename-${passkey.id}`}
                      className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                      disabled={savingRename}
                      required
                      value={renameName}
                      onChange={(event) => setRenameName(event.target.value)}
                    />
                  </div>
                  <button
                    className="rounded-lg bg-ink px-3 py-2 text-sm font-medium text-surface disabled:opacity-60"
                    disabled={savingRename}
                    type="submit"
                  >
                    {savingRename ? "Saving…" : "Save name"}
                  </button>
                  <button
                    className="text-sm font-medium underline disabled:opacity-60"
                    disabled={savingRename}
                    type="button"
                    onClick={() => setRenamingPasskey(null)}
                  >
                    Cancel
                  </button>
                </form>
              ) : (
                <>
                  <p className="font-medium">{passkey.name}</p>
                  <div className="flex gap-3">
                    <button
                      className="text-sm font-medium underline disabled:opacity-60"
                      disabled={removingPasskey !== null || savingRename}
                      type="button"
                      onClick={() => {
                        setRenamingPasskey(passkey);
                        setRenameName(passkey.name);
                      }}
                    >
                      Rename {passkey.name}
                    </button>
                    <button
                      className="text-sm font-medium underline disabled:opacity-60"
                      disabled={removingPasskey !== null || savingRename}
                      type="button"
                      onClick={() => void removePasskey(passkey)}
                    >
                      {removingPasskey === passkey.id
                        ? "Removing…"
                        : `Remove ${passkey.name}`}
                    </button>
                  </div>
                </>
              )}
            </li>
          ))}
        </ul>
        {addingPasskey ? (
          <form className="space-y-3 rounded-lg bg-subtle p-4" onSubmit={addPasskey}>
            <div>
              <label className="block text-sm font-medium" htmlFor="new-passkey-name">
                Passkey name
              </label>
              <input
                id="new-passkey-name"
                className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                disabled={savingPasskey}
                required
                value={passkeyName}
                onChange={(event) => setPasskeyName(event.target.value)}
              />
            </div>
            <div className="flex gap-3">
              <button
                className="rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
                disabled={savingPasskey}
                type="submit"
              >
                {savingPasskey ? "Adding…" : "Save passkey"}
              </button>
              <button
                className="text-sm font-medium underline disabled:opacity-60"
                disabled={savingPasskey}
                type="button"
                onClick={() => {
                  setAddingPasskey(false);
                  setPasskeyName("");
                }}
              >
                Cancel
              </button>
            </div>
          </form>
        ) : supportsPasskeys ? (
          <button
            className="rounded-lg border border-border bg-surface px-4 py-2 font-medium"
            type="button"
            onClick={() => setAddingPasskey(true)}
          >
            Add passkey
          </button>
        ) : (
          <p className="text-sm text-muted">
            This browser can't create passkeys on this page.
          </p>
        )}
      </section>

      <section className="space-y-4 rounded-xl border border-border bg-surface p-5">
        <div>
          <h2 className="text-lg font-semibold">Signed-in sessions</h2>
          <p className="mt-1 text-sm text-muted">
            Signing out a session ends access for that device in every household.
          </p>
        </div>
        {sessions.isPending ? <p className="text-sm text-muted">Loading sessions…</p> : null}
        {sessions.isError ? (
          <p role="alert">{authErrorMessage(sessions.error)}</p>
        ) : null}
        <ul className="divide-y divide-border">
          {sessions.data?.sessions.map((session) => (
            <li key={session.id} className="flex items-center justify-between gap-4 py-3">
              <div>
                <p className="font-medium">{session.device}</p>
                {session.current ? (
                  <p className="text-sm text-muted">This device</p>
                ) : (
                  <p className="text-sm text-muted">{session.kind}</p>
                )}
                <p className="text-sm text-muted">
                  Started {formatDateTime(session.started_at)} · Last used{" "}
                  {formatDateTime(session.last_used_at)}
                </p>
              </div>
              {!session.current ? (
                <button
                  aria-label={
                    endingSession === session.id
                      ? undefined
                      : `Sign out ${session.device}, started ${formatDateTime(session.started_at)}`
                  }
                  className="text-sm font-medium underline disabled:opacity-60"
                  disabled={endingSession !== null}
                  type="button"
                  onClick={() => void endSession(session)}
                >
                  {endingSession === session.id ? "Signing out…" : `Sign out ${session.device}`}
                </button>
              ) : null}
            </li>
          ))}
        </ul>
      </section>

      {loneAdmin ? (
        <section className="rounded-xl border border-border bg-surface p-5">
          <p className="text-sm">
            You're the only Duckets Admin. If you lose your way in, no one can reset it.{" "}
            <Link className="font-medium underline" to="/admin/users">
              Add a second Admin.
            </Link>
          </p>
        </section>
      ) : null}
    </div>
  );
}
