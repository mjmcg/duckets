import { useRef, useState, type FormEvent } from "react";
import { Link, Navigate, useSearchParams } from "react-router";
import { api, ApiError, watchPage } from "../api/client";
import { type SignInAnswer, useAuth } from "./AuthGate";
import { authErrorMessage } from "./messages";
import { safeNext } from "./navigation";
import { getPasskey, passkeysNeedAName } from "./webauthn";

type PasskeyOptions = Record<string, unknown> & { challenge_id: string };
type CredentialKind = "password" | "code" | "passkey";

// Shown for every name, from the first wrong try, so it doesn't tell whether an account exists.
const lockWarning =
  "After 10 wrong tries, the password is locked until a Duckets Admin resets it. Passkeys still work.";

function passkeysAvailable(): boolean {
  return (
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator.credentials?.get === "function"
  );
}

function destinationFrom(search: URLSearchParams): string {
  return safeNext(search.get("next"), window.location.origin) ?? "/";
}

export function SignIn() {
  const [search] = useSearchParams();
  const { finishSignIn, state } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [ticket, setTicket] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [writeComplete, setWriteComplete] = useState(false);
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);
  const canUsePasskeys = passkeysAvailable();

  async function finish(answer: SignInAnswer, stillThere: () => boolean) {
    setTicket(null);
    setCode("");
    setPassword("");
    setWriteComplete(true);
    setError(null);
    // From the address open now: Back can change `next` while the answer is on its way.
    const destination = destinationFrom(new URLSearchParams(window.location.search));
    await finishSignIn(answer?.id, destination, stillThere);
  }

  async function run(
    action: (stillThere: () => boolean) => Promise<void>,
    credential: CredentialKind,
  ) {
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setError(null);
    try {
      await action(watchPage());
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === "sign_in_failed") {
        if (credential === "passkey") {
          setError("That passkey didn't work. Try again or use your password.");
        } else {
          const refused =
            credential === "code" ? "That code isn't right." : authErrorMessage(caught);
          setError(`${refused} ${lockWarning}`);
        }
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
    await run(async (stillThere) => {
      let answer: SignInAnswer;
      try {
        answer = await api.send<SignInAnswer>("POST", "/api/auth/sign-in", { email, password });
      } catch (caught) {
        if (caught instanceof ApiError && caught.code === "code_needed" && caught.ticket) {
          setTicket(caught.ticket);
          setPassword("");
          return;
        }
        throw caught;
      }
      await finish(answer, stillThere);
    }, "password");
  }

  async function submitCode(event: FormEvent) {
    event.preventDefault();
    if (!ticket) return;
    await run(async (stillThere) => {
      const answer = await api.send<SignInAnswer>("POST", "/api/auth/sign-in/code", {
        ticket,
        code,
      });
      await finish(answer, stillThere);
    }, "code");
  }

  async function signInWithPasskey() {
    await run(async (stillThere) => {
      const options = await api.send<PasskeyOptions>(
        "POST",
        "/api/auth/passkey/sign-in/options",
      );
      const passkey = await getPasskey(options);
      const answer = await api.send<SignInAnswer>("POST", "/api/auth/passkey/sign-in", {
        challenge_id: options.challenge_id,
        passkey,
      });
      await finish(answer, stillThere);
    }, "passkey");
  }

  if (state.setup_needed) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
          <h1 className="text-headline font-semibold">Duckets isn't set up yet.</h1>
          <p className="mt-2 text-small text-ink-muted">Set up the first Duckets Admin to continue.</p>
          <Link className="mt-5 inline-block font-medium underline" to="/setup">
            Set up Duckets
          </Link>
        </section>
      </main>
    );
  }

  // Signed in from elsewhere: this tab did no sign-in and held nobody's data, so no page load.
  if (state.signed_in) return <Navigate to={destinationFrom(search)} replace />;

  if (writeComplete) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
          <h1 className="text-headline font-semibold">Sign-in complete</h1>
          <p className="mt-2 text-small text-ink-muted">
            Duckets is refreshing your sign-in before it opens.
          </p>
        </section>
      </main>
    );
  }

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
        <h1 className="text-headline font-semibold">Sign in</h1>
        <p className="mt-2 text-small text-ink-muted">Sign in to open Duckets.</p>

        {ticket ? (
          <form className="mt-6 space-y-4" onSubmit={submitCode}>
            <div>
              <label className="block text-small font-medium" htmlFor="auth-code">
                Authenticator code
              </label>
              <input
                id="auth-code"
                className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                autoComplete="one-time-code"
                inputMode="numeric"
                autoFocus
                required
                value={code}
                onChange={(event) => setCode(event.target.value)}
              />
            </div>
            <button
              className="w-full rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink disabled:opacity-60"
              disabled={pending}
              type="submit"
            >
              {pending ? "Submitting…" : "Submit code"}
            </button>
            <button
              className="text-small font-medium text-ink-muted underline disabled:opacity-60"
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
              <label className="block text-small font-medium" htmlFor="sign-in-email">
                Email
              </label>
              <input
                id="sign-in-email"
                className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                type="email"
                autoComplete="username"
                required
                value={email}
                onChange={(event) => setEmail(event.target.value)}
              />
            </div>
            <div>
              <label className="block text-small font-medium" htmlFor="sign-in-password">
                Password
              </label>
              <input
                id="sign-in-password"
                className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                type="password"
                autoComplete="current-password"
                required
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
            <button
              className="w-full rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink disabled:opacity-60"
              disabled={pending}
              type="submit"
            >
              {pending ? "Signing in…" : "Sign in"}
            </button>
          </form>
        )}

        {passkeysNeedAName(window.location.hostname) ? (
          <p className="mt-4 text-small text-ink-muted">
            Passkeys need a supported name and port. You can still use a password.
          </p>
        ) : null}

        {canUsePasskeys && !ticket ? (
          <div className="mt-4 border-t border-line pt-4">
            <button
              className="w-full rounded-lg border border-line bg-card px-4 py-2 font-medium disabled:opacity-60"
              disabled={pending}
              type="button"
              onClick={() => void signInWithPasskey()}
            >
              {pending ? "Working…" : "Use a passkey"}
            </button>
          </div>
        ) : null}

        {error ? (
          <p className="mt-4 text-small font-medium" role="alert">
            {error}
          </p>
        ) : null}
      </section>
    </main>
  );
}
