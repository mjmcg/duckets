import { useRef, useState, type FormEvent } from "react";
import { Link, Navigate, useSearchParams } from "react-router";
import { api, ApiError, watchPage } from "../api/client";
import { Button, linkClasses } from "../components/ui/button";
import { ErrorMessage, TextField } from "../components/ui/field";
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
  const [codeRefused, setCodeRefused] = useState(false);
  const [writeComplete, setWriteComplete] = useState(false);
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);
  const canUsePasskeys = passkeysAvailable();
  const codeError = codeRefused && ticket ? error : null;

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
      const signInFailed = caught instanceof ApiError && caught.code === "sign_in_failed";
      setCodeRefused(signInFailed && credential === "code");
      if (signInFailed) {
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
          <Link className={`mt-4 ${linkClasses}`} to="/setup">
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
            <TextField
              id="auth-code"
              label="Authenticator code"
              error={codeError}
              clearError={() => setError(null)}
              autoComplete="one-time-code"
              inputMode="numeric"
              autoFocus
              readOnly={pending}
              required
              value={code}
              onChange={(event) => setCode(event.target.value)}
            />
            <Button
              className="w-full"
              disabled={pending}
              kind="main"
              type="submit"
              working={pending}
            >
              {pending ? "Submitting…" : "Submit code"}
            </Button>
            <Button
              className="w-full"
              disabled={pending}
              kind="quiet"
              onClick={() => {
                setTicket(null);
                setCode("");
              }}
            >
              Use password again
            </Button>
          </form>
        ) : (
          <form className="mt-6 space-y-4" onSubmit={submitPassword}>
            <TextField
              id="sign-in-email"
              label="Email"
              type="email"
              autoComplete="username"
              readOnly={pending}
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
            <TextField
              id="sign-in-password"
              label="Password"
              type="password"
              autoComplete="current-password"
              readOnly={pending}
              required
              value={password}
              onChange={(event) => setPassword(event.target.value)}
            />
            <Button
              className="w-full"
              disabled={pending}
              kind="main"
              type="submit"
              working={pending}
            >
              {pending ? "Signing in…" : "Sign in"}
            </Button>
          </form>
        )}

        {passkeysNeedAName(window.location.hostname) ? (
          <p className="mt-4 text-small text-ink-muted">
            Passkeys need a supported name and port. You can still use a password.
          </p>
        ) : null}

        {canUsePasskeys && !ticket ? (
          <div className="mt-4 border-t border-line pt-4">
            <Button
              className="w-full"
              disabled={pending}
              working={pending}
              onClick={() => void signInWithPasskey()}
            >
              {pending ? "Working…" : "Use a passkey"}
            </Button>
          </div>
        ) : null}

        {error && !codeError ? (
          <div className="mt-4">
            <ErrorMessage>{error}</ErrorMessage>
          </div>
        ) : null}
      </section>
    </main>
  );
}
