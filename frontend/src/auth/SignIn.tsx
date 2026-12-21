import { useRef, useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { api, ApiError } from "../api/client";
import { useAuth } from "./AuthGate";
import { authErrorMessage } from "./messages";
import { safeNext } from "./navigation";
import { getPasskey, passkeysNeedAName } from "./webauthn";

type PasskeyOptions = Record<string, unknown> & { challenge_id: string };
type CredentialKind = "password" | "code" | "passkey";

const refreshFailedMessage =
  "Sign-in succeeded, but Duckets couldn't refresh your session. Try again.";

function passkeysAvailable(): boolean {
  return (
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator.credentials?.get === "function"
  );
}

export function SignIn() {
  const [search] = useSearchParams();
  const navigate = useNavigate();
  const { refresh, state } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [ticket, setTicket] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [writeComplete, setWriteComplete] = useState(false);
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);
  const destination = safeNext(search.get("next"), window.location.origin) ?? "/";
  const canUsePasskeys = passkeysAvailable();

  async function continueAfterWrite() {
    try {
      await refresh();
      navigate(destination, { replace: true });
    } catch {
      setError(refreshFailedMessage);
    }
  }

  async function finish() {
    setTicket(null);
    setCode("");
    setPassword("");
    setWriteComplete(true);
    setError(null);
    await continueAfterWrite();
  }

  async function retryRefresh() {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setError(null);
    try {
      await continueAfterWrite();
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  async function run(action: () => Promise<void>, credential: CredentialKind) {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setError(null);
    try {
      await action();
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === "sign_in_failed") {
        if (credential === "code") setError("That code isn't right.");
        else if (credential === "passkey") {
          setError("That passkey didn't work. Try again or use your password.");
        } else setError(authErrorMessage(caught));
      } else {
        setError(authErrorMessage(caught));
      }
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  async function submitPassword(event: FormEvent) {
    event.preventDefault();
    await run(async () => {
      try {
        await api.send("POST", "/api/auth/sign-in", { email, password });
      } catch (caught) {
        if (caught instanceof ApiError && caught.code === "code_needed" && caught.ticket) {
          setTicket(caught.ticket);
          setPassword("");
          return;
        }
        throw caught;
      }
      await finish();
    }, "password");
  }

  async function submitCode(event: FormEvent) {
    event.preventDefault();
    if (!ticket) return;
    await run(async () => {
      await api.send("POST", "/api/auth/sign-in/code", { ticket, code });
      await finish();
    }, "code");
  }

  async function signInWithPasskey() {
    await run(async () => {
      const options = await api.send<PasskeyOptions>(
        "POST",
        "/api/auth/passkey/sign-in/options",
      );
      const passkey = await getPasskey(options);
      await api.send("POST", "/api/auth/passkey/sign-in", {
        challenge_id: options.challenge_id,
        passkey,
      });
      await finish();
    }, "passkey");
  }

  if (state.setup_needed) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
          <h1 className="text-2xl font-semibold">Duckets isn't set up yet.</h1>
          <p className="mt-2 text-sm text-muted">Set up the first Duckets Admin to continue.</p>
          <Link className="mt-5 inline-block font-medium underline" to="/setup">
            Set up Duckets
          </Link>
        </section>
      </main>
    );
  }

  if (writeComplete) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
          <h1 className="text-2xl font-semibold">Sign-in complete</h1>
          <p className="mt-2 text-sm text-muted">
            Duckets is refreshing your sign-in before it opens.
          </p>
          {error ? (
            <>
              <p className="mt-4 text-sm font-medium" role="alert">
                {error}
              </p>
              <button
                className="mt-4 w-full rounded-lg border border-border bg-surface px-4 py-2 font-medium disabled:opacity-60"
                disabled={pending}
                type="button"
                onClick={() => void retryRefresh()}
              >
                {pending ? "Refreshing…" : "Try again"}
              </button>
            </>
          ) : null}
        </section>
      </main>
    );
  }

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
        <h1 className="text-2xl font-semibold">Sign in</h1>
        <p className="mt-2 text-sm text-muted">Sign in to open Duckets.</p>

        {ticket ? (
          <form className="mt-6 space-y-4" onSubmit={submitCode}>
            <div>
              <label className="block text-sm font-medium" htmlFor="auth-code">
                Authenticator code
              </label>
              <input
                id="auth-code"
                className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                autoComplete="one-time-code"
                inputMode="numeric"
                autoFocus
                required
                value={code}
                onChange={(event) => setCode(event.target.value)}
              />
            </div>
            <button
              className="w-full rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
              disabled={pending}
              type="submit"
            >
              {pending ? "Submitting…" : "Submit code"}
            </button>
            <button
              className="text-sm font-medium text-muted underline disabled:opacity-60"
              disabled={pending}
              type="button"
              onClick={() => {
                setTicket(null);
                setCode("");
              }}
            >
              Use password again
            </button>
          </form>
        ) : (
          <form className="mt-6 space-y-4" onSubmit={submitPassword}>
            <div>
              <label className="block text-sm font-medium" htmlFor="sign-in-email">
                Email
              </label>
              <input
                id="sign-in-email"
                className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                type="email"
                autoComplete="username"
                required
                value={email}
                onChange={(event) => setEmail(event.target.value)}
              />
            </div>
            <div>
              <label className="block text-sm font-medium" htmlFor="sign-in-password">
                Password
              </label>
              <input
                id="sign-in-password"
                className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                type="password"
                autoComplete="current-password"
                required
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
            <button
              className="w-full rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
              disabled={pending}
              type="submit"
            >
              {pending ? "Signing in…" : "Sign in"}
            </button>
          </form>
        )}

        {passkeysNeedAName(window.location.hostname) ? (
          <p className="mt-4 text-sm text-muted">
            Passkeys need a supported name and port. You can still use a password.
          </p>
        ) : null}

        {canUsePasskeys && !ticket ? (
          <div className="mt-4 border-t border-border pt-4">
            <button
              className="w-full rounded-lg border border-border bg-surface px-4 py-2 font-medium disabled:opacity-60"
              disabled={pending}
              type="button"
              onClick={() => void signInWithPasskey()}
            >
              {pending ? "Working…" : "Use a passkey"}
            </button>
          </div>
        ) : null}

        {error ? (
          <p className="mt-4 text-sm font-medium" role="alert">
            {error}
          </p>
        ) : null}
      </section>
    </main>
  );
}
