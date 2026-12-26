import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link } from "react-router";
import { useAuth } from "../auth/AuthGate";
import { confirmAction, needed } from "../auth/ConfirmDialog";
import { authErrorMessage } from "../auth/messages";
import { createPasskey } from "../auth/webauthn";
import { api, ApiError } from "../api/client";
import { Button, linkClasses } from "../components/ui/button";
import { ErrorMessage, isNewPasswordError, TextField } from "../components/ui/field";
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

// A list that was read before and couldn't be read again still shows what it held.
function listMessage({ data, error }: { data: unknown; error: unknown }): string {
  return data
    ? "Duckets couldn't refresh this list. It may be out of date."
    : authErrorMessage(error);
}

export function MySecurity() {
  const { user, refresh } = useAuth();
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
  // The field that message is about, if it's about one.
  const [errorField, setErrorField] = useState<"password" | "code" | null>(null);
  const [saved, setSaved] = useState(false);
  const savedMessage = useRef<HTMLParagraphElement>(null);
  // One change at a time: true from the press until the page has been read again.
  const [changing, setChanging] = useState(false);
  const inFlight = useRef(false);
  const activeRef = useRef(true);
  const supportsPasskeys = canCreatePasskeys();
  const passkeys = useQuery({
    queryKey: ["security", "passkeys"],
    queryFn: () => api.get<{ passkeys: Passkey[] }>("/api/auth/passkeys"),
    // Offline or out of view, a read fails at once, so the list can say it may be out of date.
    retry: false,
    networkMode: "always",
    refetchOnReconnect: true,
  });
  const sessions = useQuery({
    queryKey: ["security", "sessions"],
    queryFn: () => api.get<{ sessions: AuthSession[] }>("/api/auth/sessions"),
    retry: false,
    networkMode: "always",
    refetchOnReconnect: true,
  });
  const admins = useAdminDirectory();

  useEffect(() => {
    if (!saved) return;
    // Not pointerdown: a touch that turns into a scroll sends that, but never pointerup.
    const onPointerUp = (event: PointerEvent) => {
      if (!savedMessage.current?.contains(event.target as Node)) setSaved(false);
    };
    document.addEventListener("pointerup", onPointerUp);
    return () => document.removeEventListener("pointerup", onPointerUp);
  }, [saved]);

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
  const passwordError = errorField === "password" ? actionError : null;
  const codeError = errorField === "code" && enrollment && !user.totp_on ? actionError : null;

  function startChange() {
    inFlight.current = true;
    setChanging(true);
    setActionError(null);
    setErrorField(null);
    setSaved(false);
  }

  function endChange() {
    inFlight.current = false;
    setChanging(false);
  }

  // What can't be read again says so itself: each list, and the gate's notice for the account.
  async function reconcileCredentialState(options: {
    account?: boolean;
    passkeys?: boolean;
  } = {}): Promise<void> {
    if (options.account !== false) await refresh().catch(() => undefined);
    if (activeRef.current) {
      await refetchAfterWrite(queryClient, ["security", "sessions"]);
    }
    if (options.passkeys && activeRef.current) {
      await refetchAfterWrite(queryClient, ["security", "passkeys"]);
    }
  }

  async function changePassword(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    startChange();
    setSavingPassword(true);
    let sent = false;
    let completed = false;
    let failure: unknown = null;
    const what = hasPassword ? needed`change your password` : needed`set a password`;
    try {
      await confirmAction(what, async () => {
        sent = true;
        await api.send("POST", "/api/auth/password", {
          ...(hasPassword ? { current: currentPassword } : {}),
          new: newPassword,
        });
      });
      completed = true;
      setSaved(true);
    } catch (caught) {
      failure = caught;
    } finally {
      if (activeRef.current) {
        setSavingPassword(false);
        if (sent && failure !== null) setActionError(authErrorMessage(failure));
        if (isNewPasswordError(failure)) setErrorField("password");
      }
      if (sent && activeRef.current) {
        if (completed || outcomeMayHaveCommitted(failure)) {
          setCurrentPassword("");
          setNewPassword("");
        }
        await reconcileCredentialState();
      }
      endChange();
    }
  }

  async function startTotp() {
    if (inFlight.current) return;
    startChange();
    setStartingTotp(true);
    let sent = false;
    try {
      const next = await confirmAction(needed`turn on authenticator codes`, () => {
        sent = true;
        return api.send<TotpEnrollment>("POST", "/api/auth/totp/start");
      });
      if (activeRef.current) setEnrollment(next);
    } catch (caught) {
      if (sent && activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) setStartingTotp(false);
      endChange();
    }
  }

  async function verifyTotp(event: FormEvent) {
    event.preventDefault();
    if (!enrollment || inFlight.current) return;
    startChange();
    setVerifyingTotp(true);
    let sent = false;
    let completed = false;
    let failure: unknown = null;
    try {
      await confirmAction(needed`turn on authenticator codes`, async () => {
        sent = true;
        await api.send("POST", "/api/auth/totp/finish", { code: totpCode });
      });
      completed = true;
      setSaved(true);
    } catch (caught) {
      failure = caught;
    } finally {
      if (activeRef.current) {
        setVerifyingTotp(false);
        if (sent && failure !== null) setActionError(authErrorMessage(failure));
        if (failure instanceof ApiError && failure.code === "code_failed") setErrorField("code");
      }
      if (sent && activeRef.current) {
        if (completed || outcomeMayHaveCommitted(failure)) {
          setEnrollment(null);
          setTotpCode("");
        }
        await reconcileCredentialState();
      }
      endChange();
    }
  }

  async function turnOffTotp() {
    if (inFlight.current) return;
    startChange();
    setTurningOffTotp(true);
    let sent = false;
    let completed = false;
    let failure: unknown = null;
    try {
      await confirmAction(needed`turn off authenticator codes`, async () => {
        sent = true;
        await api.send("DELETE", "/api/auth/totp");
      });
      completed = true;
      setSaved(true);
    } catch (caught) {
      failure = caught;
    } finally {
      if (activeRef.current) {
        setTurningOffTotp(false);
        if (sent && failure !== null) setActionError(authErrorMessage(failure));
      }
      if (sent && activeRef.current) {
        if (completed || outcomeMayHaveCommitted(failure)) {
          setEnrollment(null);
          setTotpCode("");
        }
        await reconcileCredentialState();
      }
      endChange();
    }
  }

  async function removePassword() {
    if (inFlight.current) return;
    startChange();
    setRemovingPassword(true);
    let sent = false;
    let completed = false;
    let failure: unknown = null;
    try {
      await confirmAction(needed`remove your password`, async () => {
        sent = true;
        await api.send("DELETE", "/api/auth/password");
      });
      completed = true;
      setSaved(true);
    } catch (caught) {
      failure = caught;
    } finally {
      if (activeRef.current) {
        setRemovingPassword(false);
        if (sent && failure !== null) setActionError(authErrorMessage(failure));
      }
      if (sent && activeRef.current) {
        if (completed || outcomeMayHaveCommitted(failure)) {
          setEnrollment(null);
          setTotpCode("");
          setCurrentPassword("");
        }
        await reconcileCredentialState({ passkeys: true });
      }
      endChange();
    }
  }

  async function removePasskey(passkey: Passkey) {
    if (inFlight.current) return;
    startChange();
    setRemovingPasskey(passkey.id);
    let sent = false;
    let failure: unknown = null;
    try {
      await confirmAction(needed`remove the passkey "${passkey.name}"`, async () => {
        sent = true;
        await api.send(
          "DELETE",
          `/api/auth/passkeys/${encodeURIComponent(passkey.id)}`,
        );
      });
      setSaved(true);
    } catch (caught) {
      failure = caught;
    } finally {
      if (activeRef.current) {
        setRemovingPasskey(null);
        if (sent && failure !== null) setActionError(authErrorMessage(failure));
      }
      if (sent && activeRef.current) {
        await reconcileCredentialState({
          account: false,
          passkeys: true,
        });
      }
      endChange();
    }
  }

  async function addPasskey(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    startChange();
    setSavingPasskey(true);
    let confirmed = false;
    let sent = false;
    try {
      await confirmAction(needed`add a passkey`, async () => {
        confirmed = true;
        const options = await api.send<PasskeyOptions>(
          "POST",
          "/api/auth/passkeys/options",
        );
        if (!activeRef.current) return;
        const passkey = await createPasskey(options);
        if (!activeRef.current) return;
        sent = true;
        await api.send("POST", "/api/auth/passkeys", {
          challenge_id: options.challenge_id,
          name: passkeyName,
          passkey,
        });
      });
      if (activeRef.current) {
        setSaved(true);
        setAddingPasskey(false);
        setPasskeyName("");
      }
    } catch (caught) {
      if (confirmed && activeRef.current) {
        // A browser gives this one answer for a prompt that's cancelled, refused or timed out.
        setActionError(
          caught instanceof DOMException && caught.name === "NotAllowedError"
            ? "No passkey was added."
            : authErrorMessage(caught),
        );
      }
    } finally {
      if (activeRef.current) {
        setSavingPasskey(false);
        if (sent) await refetchAfterWrite(queryClient, ["security", "passkeys"]);
      }
      endChange();
    }
  }

  async function renamePasskey(event: FormEvent) {
    event.preventDefault();
    if (!renamingPasskey || inFlight.current) return;
    const passkey = renamingPasskey;
    startChange();
    setSavingRename(true);
    try {
      await api.send(
        "PATCH",
        `/api/auth/passkeys/${encodeURIComponent(passkey.id)}`,
        { name: renameName },
      );
      setSaved(true);
      if (activeRef.current) setRenamingPasskey(null);
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) {
        setSavingRename(false);
        await refetchAfterWrite(queryClient, ["security", "passkeys"]);
      }
      endChange();
    }
  }

  async function endSession(session: AuthSession) {
    if (inFlight.current) return;
    startChange();
    setEndingSession(session.id);
    try {
      await api.send("DELETE", `/api/auth/sessions/${encodeURIComponent(session.id)}`);
      setSaved(true);
    } catch (caught) {
      if (activeRef.current) setActionError(authErrorMessage(caught));
    } finally {
      if (activeRef.current) {
        setEndingSession(null);
        await refetchAfterWrite(queryClient, ["security", "sessions"]);
      }
      endChange();
    }
  }

  return (
    <div className="mx-auto w-full max-w-3xl space-y-8">
      {/* Always here, so what it says is read out. Only the box itself takes clicks. */}
      <div
        className="pointer-events-none fixed inset-x-0 top-4 z-30 flex justify-center"
        role="status"
      >
        {saved ? (
          <p
            ref={savedMessage}
            className="pointer-events-auto rounded-lg border border-line bg-card px-4 py-2 text-small font-medium shadow-popover"
          >
            Save successful
          </p>
        ) : null}
      </div>
      <div>
        <h1 className="text-headline font-semibold tracking-tight">My security</h1>
        <p className="mt-2 text-small text-ink-muted">
          Manage the ways you sign in and the devices with access.
        </p>
        {actionError && !passwordError && !codeError ? (
          <ErrorMessage>{actionError}</ErrorMessage>
        ) : null}
      </div>

      <section className="space-y-4 rounded-card border border-line bg-card p-5">
        <div>
          <h2 className="text-title font-semibold">Password and authenticator code</h2>
          {user.has_password ? (
            <p className="mt-1 text-small text-ink-muted">A password is set for your account.</p>
          ) : (
            <p className="mt-1 text-small text-ink-muted">No password is set for your account.</p>
          )}
        </div>
        {user.has_password && !user.totp_on ? (
          <p className="rounded-lg bg-sunk p-3 text-small">
            With only a password, anyone who learns it can get in. Add an authenticator
            code below to stop that.
          </p>
        ) : null}
        <form className="space-y-4" onSubmit={changePassword}>
          {user.has_password ? (
            <TextField
              id="security-current-password"
              label="Current password for this change"
              type="password"
              autoComplete="current-password"
              readOnly={savingPassword}
              required
              value={currentPassword}
              onChange={(event) => setCurrentPassword(event.target.value)}
            />
          ) : null}
          <TextField
            id="security-new-password"
            label="New password"
            error={passwordError}
            clearError={() => setActionError(null)}
            type="password"
            autoComplete="new-password"
            readOnly={savingPassword}
            required
            value={newPassword}
            onChange={(event) => setNewPassword(event.target.value)}
          />
          <Button aria-disabled={changing} kind="main" type="submit" working={savingPassword}>
            {savingPassword
              ? "Saving…"
              : user.has_password
                ? "Change password"
                : "Set password"}
          </Button>
        </form>
        {user.has_password ? (
          <div className="space-y-2">
            {user.totp_on ? (
                <p className="text-small text-ink-muted">
                  Removing your password also turns off authenticator codes.
                </p>
            ) : null}
            <Button
              aria-disabled={changing}
              kind="remove"
              working={removingPassword}
              onClick={() => void removePassword()}
            >
              {removingPassword ? "Removing…" : "Remove password"}
            </Button>
          </div>
        ) : null}
        {user.totp_on ? (
          <div className="space-y-2">
            <p className="text-small text-ink-muted">Authenticator codes are on.</p>
            <Button
              aria-disabled={changing}
              working={turningOffTotp}
              onClick={() => void turnOffTotp()}
            >
              {turningOffTotp
                ? "Turning off…"
                : "Turn off authenticator code"}
            </Button>
          </div>
        ) : enrollment ? (
          <div className="space-y-3 rounded-lg bg-sunk p-4">
            <p className="text-small font-medium">
              Add this secret to your authenticator app, then verify a code.
            </p>
            <p className="break-all font-mono text-small">{enrollment.secret}</p>
            <a className={linkClasses} href={enrollment.otpauth_uri}>
              Open authenticator app
            </a>
            <form className="space-y-3" onSubmit={verifyTotp}>
              <TextField
                id="totp-verification-code"
                label="Authenticator code"
                error={codeError}
                clearError={() => setActionError(null)}
                autoComplete="one-time-code"
                autoFocus
                inputMode="numeric"
                readOnly={verifyingTotp}
                required
                value={totpCode}
                onChange={(event) => setTotpCode(event.target.value)}
              />
              <Button aria-disabled={changing} kind="main" type="submit" working={verifyingTotp}>
                {verifyingTotp ? "Verifying…" : "Verify code"}
              </Button>
            </form>
            <Button
              disabled={startingTotp}
              onClick={() => {
                setEnrollment(null);
                setTotpCode("");
              }}
            >
              Close enrollment
            </Button>
          </div>
        ) : (
          <Button
            aria-disabled={changing}
            working={startingTotp}
            onClick={() => void startTotp()}
          >
            {startingTotp ? "Starting…" : "Turn on authenticator code"}
          </Button>
        )}
      </section>

      <section className="space-y-4 rounded-card border border-line bg-card p-5">
        <h2 className="text-title font-semibold">Passkeys</h2>
        {passkeys.isPending ? <p className="text-small text-ink-muted">Loading passkeys…</p> : null}
        {passkeys.isError ? (
          <ErrorMessage>{listMessage(passkeys)}</ErrorMessage>
        ) : null}
        {passkeys.data?.passkeys.length === 0 ? (
          <p className="text-small text-ink-muted">No passkeys are registered.</p>
        ) : null}
        <ul className="divide-y divide-line">
          {passkeys.data?.passkeys.map((passkey) => (
            <li
              key={passkey.id}
              className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3"
            >
              {renamingPasskey?.id === passkey.id ? (
                <form className="flex w-full flex-wrap items-end gap-3" onSubmit={renamePasskey}>
                  <div className="min-w-0 grow basis-48">
                    <TextField
                      id={`passkey-rename-${passkey.id}`}
                      label={`New name for ${passkey.name}`}
                      readOnly={savingRename}
                      required
                      value={renameName}
                      onChange={(event) => setRenameName(event.target.value)}
                    />
                  </div>
                  <Button aria-disabled={changing} kind="main" type="submit" working={savingRename}>
                    {savingRename ? "Saving…" : "Save name"}
                  </Button>
                  <Button disabled={savingRename} onClick={() => setRenamingPasskey(null)}>
                    Cancel
                  </Button>
                </form>
              ) : (
                <>
                  <p className="min-w-0 font-medium wrap-anywhere">{passkey.name}</p>
                  <div className="flex flex-wrap gap-2">
                    <Button
                      aria-disabled={changing}
                      size="small"
                      onClick={() => {
                        if (inFlight.current) return;
                        setRenamingPasskey(passkey);
                        setRenameName(passkey.name);
                      }}
                    >
                      Rename {passkey.name}
                    </Button>
                    <Button
                      aria-disabled={changing}
                      kind="remove"
                      size="small"
                      working={removingPasskey === passkey.id}
                      onClick={() => void removePasskey(passkey)}
                    >
                      {removingPasskey === passkey.id
                        ? "Removing…"
                        : `Remove ${passkey.name}`}
                    </Button>
                  </div>
                </>
              )}
            </li>
          ))}
        </ul>
        {addingPasskey ? (
          <form className="space-y-3 rounded-lg bg-sunk p-4" onSubmit={addPasskey}>
            <TextField
              id="new-passkey-name"
              label="Passkey name"
              readOnly={savingPasskey}
              required
              value={passkeyName}
              onChange={(event) => setPasskeyName(event.target.value)}
            />
            <div className="flex flex-wrap gap-3">
              <Button aria-disabled={changing} kind="main" type="submit" working={savingPasskey}>
                {savingPasskey ? "Adding…" : "Save passkey"}
              </Button>
              <Button
                disabled={savingPasskey}
                onClick={() => {
                  setAddingPasskey(false);
                  setPasskeyName("");
                }}
              >
                Cancel
              </Button>
            </div>
          </form>
        ) : supportsPasskeys ? (
          <Button
            aria-disabled={changing}
            onClick={() => {
              if (!inFlight.current) setAddingPasskey(true);
            }}
          >
            Add passkey
          </Button>
        ) : (
          <p className="text-small text-ink-muted">
            This browser can't create passkeys on this page.
          </p>
        )}
      </section>

      <section className="space-y-4 rounded-card border border-line bg-card p-5">
        <div>
          <h2 className="text-title font-semibold">Signed-in sessions</h2>
          <p className="mt-1 text-small text-ink-muted">
            Signing out a session ends access for that device in every household.
          </p>
        </div>
        {sessions.isPending ? <p className="text-small text-ink-muted">Loading sessions…</p> : null}
        {sessions.isError ? (
          <ErrorMessage>{listMessage(sessions)}</ErrorMessage>
        ) : null}
        <ul className="divide-y divide-line">
          {sessions.data?.sessions.map((session) => (
            <li
              key={session.id}
              className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3"
            >
              <div className="min-w-0">
                <p className="font-medium">{session.device}</p>
                {session.current ? (
                  <p className="text-small text-ink-muted">This device</p>
                ) : (
                  <p className="text-small text-ink-muted">{session.kind}</p>
                )}
                <p className="text-small text-ink-muted">
                  Started {formatDateTime(session.started_at)} · Last used{" "}
                  {formatDateTime(session.last_used_at)}
                </p>
              </div>
              {!session.current ? (
                <Button
                  aria-label={
                    endingSession === session.id
                      ? undefined
                      : `Sign out ${session.device}, started ${formatDateTime(session.started_at)}`
                  }
                  aria-disabled={changing}
                  size="small"
                  working={endingSession === session.id}
                  onClick={() => void endSession(session)}
                >
                  {endingSession === session.id ? "Signing out…" : `Sign out ${session.device}`}
                </Button>
              ) : null}
            </li>
          ))}
        </ul>
      </section>

      {loneAdmin ? (
        <section className="rounded-card border border-line bg-card p-5">
          <p className="text-small">
            You're the only Duckets Admin. If you lose your way in, you can only reset it on the
            computer that runs Duckets, with the command duckets reset-admin.
          </p>
          <Link className={linkClasses} to="/admin/users">
            Add a second Admin.
          </Link>
        </section>
      ) : null}
    </div>
  );
}
