import { useRef, useState, type FormEvent } from "react";
import { Link } from "react-router";
import { api, watchPage } from "../api/client";
import { Button, linkClasses } from "../components/ui/button";
import { ErrorMessage, isNewPasswordError, TextField } from "../components/ui/field";
import { type SignInAnswer, useAuth } from "./AuthGate";
import { authErrorMessage } from "./messages";
import { createPasskey, passkeysNeedAName } from "./webauthn";

type Method = "passkey" | "password";
type PasskeyOptions = Record<string, unknown> & { challenge_id: string };

function normalizeSetupCode(value: string): string {
  return value.replace(/[-\s]/gu, "").toUpperCase();
}

function passkeysAvailable(): boolean {
  return (
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator.credentials?.create === "function"
  );
}

export function Setup() {
  const { finishSignIn, state } = useAuth();
  const available = passkeysAvailable();
  const [method, setMethod] = useState<Method>(available ? "passkey" : "password");
  const [code, setCode] = useState("");
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [passwordRefused, setPasswordRefused] = useState(false);
  const [writeComplete, setWriteComplete] = useState(false);
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);
  const passwordError = passwordRefused && method === "password" ? error : null;

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setError(null);
    const stillThere = watchPage();
    try {
      let answer: SignInAnswer;
      const normalizedCode = normalizeSetupCode(code);
      const common = {
        code: normalizedCode,
        email,
        display_name: displayName,
      };
      if (method === "password") {
        answer = await api.send<SignInAnswer>("POST", "/api/auth/setup", { ...common, password });
      } else {
        const options = await api.send<PasskeyOptions>(
          "POST",
          "/api/auth/setup/passkey-options",
          { code: normalizedCode },
        );
        const passkey = await createPasskey(options);
        answer = await api.send<SignInAnswer>("POST", "/api/auth/setup", {
          ...common,
          challenge_id: options.challenge_id,
          passkey,
        });
      }
      setCode("");
      setPassword("");
      setWriteComplete(true);
      await finishSignIn(answer?.id, "/", stillThere);
    } catch (caught) {
      setPasswordRefused(isNewPasswordError(caught));
      setError(authErrorMessage(caught));
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  if (writeComplete) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
          <h1 className="text-headline font-semibold">Setup complete</h1>
          <p className="mt-2 text-small text-ink-muted">
            Duckets is refreshing your sign-in before it opens.
          </p>
        </section>
      </main>
    );
  }

  if (!state.setup_needed) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
          <h1 className="text-headline font-semibold">Duckets is already set up.</h1>
          <p className="mt-2 text-small text-ink-muted">Use your Duckets sign-in to continue.</p>
          <Link className={`mt-4 ${linkClasses}`} to="/sign-in">
            Sign in
          </Link>
        </section>
      </main>
    );
  }

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
        <h1 className="text-headline font-semibold">Set up Duckets</h1>
        <p className="mt-2 text-small text-ink-muted">
          Create the first Duckets Admin. A passkey is recommended; a password is available too.
        </p>
        {passkeysNeedAName(window.location.hostname) ? (
          <p className="mt-2 text-small text-ink-muted">
            Passkeys need a supported name and port. You can still use a password.
          </p>
        ) : null}

        <form className="mt-6 space-y-4" onSubmit={submit}>
          <TextField
            id="setup-code"
            label="Setup code"
            help="Use the printed code shown when Duckets started."
            autoCapitalize="characters"
            autoComplete="off"
            readOnly={pending}
            required
            value={code}
            onChange={(event) => setCode(event.target.value)}
          />
          <TextField
            id="setup-email"
            label="Email"
            type="email"
            autoComplete="email"
            readOnly={pending}
            required
            value={email}
            onChange={(event) => setEmail(event.target.value)}
          />
          <TextField
            id="setup-name"
            label="Display name"
            autoComplete="name"
            readOnly={pending}
            required
            value={displayName}
            onChange={(event) => setDisplayName(event.target.value)}
          />

          {method === "password" ? (
            <>
              <TextField
                id="setup-password"
                label="Password"
                error={passwordError}
                clearError={() => setError(null)}
                type="password"
                autoComplete="new-password"
                readOnly={pending}
                required
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
              <p className="text-small text-ink-muted">
                With only a password, anyone who learns it can get in. Add an authenticator code
                on your security page to stop that.
              </p>
            </>
          ) : (
            <div className="rounded-lg bg-sunk p-3 text-small text-ink-muted">
              <p>This browser will ask you to create a passkey for this Duckets install.</p>
            </div>
          )}

          <Button
            className="w-full"
            disabled={pending}
            kind="main"
            type="submit"
            working={pending}
          >
            {pending
              ? "Setting up…"
              : method === "passkey"
                ? "Set up with a passkey"
                : "Set up Duckets"}
          </Button>
        </form>

        {available ? (
          <Button
            className="mt-4 w-full"
            disabled={pending}
            kind="quiet"
            onClick={() => setMethod((current) =>
              current === "passkey" ? "password" : "passkey"
            )}
          >
            {method === "passkey" ? "Use a password instead" : "Use a passkey instead"}
          </Button>
        ) : null}

        {error && !passwordError ? (
          <div className="mt-4">
            <ErrorMessage>{error}</ErrorMessage>
          </div>
        ) : null}
      </section>
    </main>
  );
}
