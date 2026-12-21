import { useRef, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router";
import { api } from "../api/client";
import { useAuth } from "./AuthGate";
import { authErrorMessage } from "./messages";
import { createPasskey, passkeysNeedAName } from "./webauthn";

type Method = "passkey" | "password";
type PasskeyOptions = Record<string, unknown> & { challenge_id: string };

const refreshFailedMessage =
  "Setup succeeded, but Duckets couldn't refresh your session. Try again.";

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
  const navigate = useNavigate();
  const { refresh, state } = useAuth();
  const available = passkeysAvailable();
  const [method, setMethod] = useState<Method>(available ? "passkey" : "password");
  const [code, setCode] = useState("");
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [writeComplete, setWriteComplete] = useState(false);
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);

  async function continueAfterWrite() {
    try {
      await refresh();
      navigate("/", { replace: true });
    } catch {
      setError(refreshFailedMessage);
    }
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

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setError(null);
    try {
      const normalizedCode = normalizeSetupCode(code);
      const common = {
        code: normalizedCode,
        email,
        display_name: displayName,
      };
      if (method === "password") {
        await api.send("POST", "/api/auth/setup", { ...common, password });
      } else {
        const options = await api.send<PasskeyOptions>(
          "POST",
          "/api/auth/setup/passkey-options",
          { code: normalizedCode },
        );
        const passkey = await createPasskey(options);
        await api.send("POST", "/api/auth/setup", {
          ...common,
          challenge_id: options.challenge_id,
          passkey,
        });
      }
      setCode("");
      setPassword("");
      setWriteComplete(true);
      await continueAfterWrite();
    } catch (caught) {
      setError(authErrorMessage(caught));
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  if (writeComplete) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
          <h1 className="text-2xl font-semibold">Setup complete</h1>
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

  if (!state.setup_needed) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
          <h1 className="text-2xl font-semibold">Duckets is already set up.</h1>
          <p className="mt-2 text-sm text-muted">Use your Duckets sign-in to continue.</p>
          <Link className="mt-5 inline-block font-medium underline" to="/sign-in">
            Sign in
          </Link>
        </section>
      </main>
    );
  }

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
        <h1 className="text-2xl font-semibold">Set up Duckets</h1>
        <p className="mt-2 text-sm text-muted">
          Create the first Duckets Admin. A passkey is recommended; a password is available too.
        </p>
        {passkeysNeedAName(window.location.hostname) ? (
          <p className="mt-2 text-sm text-muted">
            Passkeys need a supported name and port. You can still use a password.
          </p>
        ) : null}

        <form className="mt-6 space-y-4" onSubmit={submit}>
          <div>
            <label className="block text-sm font-medium" htmlFor="setup-code">
              Setup code
            </label>
            <input
              id="setup-code"
              className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
              autoCapitalize="characters"
              autoComplete="off"
              required
              value={code}
              onChange={(event) => setCode(event.target.value)}
            />
            <p className="mt-1 text-xs text-muted">
              Use the printed code shown when Duckets started.
            </p>
          </div>
          <div>
            <label className="block text-sm font-medium" htmlFor="setup-email">
              Email
            </label>
            <input
              id="setup-email"
              className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
              type="email"
              autoComplete="email"
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
            />
          </div>
          <div>
            <label className="block text-sm font-medium" htmlFor="setup-name">
              Display name
            </label>
            <input
              id="setup-name"
              className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
              autoComplete="name"
              required
              value={displayName}
              onChange={(event) => setDisplayName(event.target.value)}
            />
          </div>

          {method === "password" ? (
            <>
              <div>
                <label className="block text-sm font-medium" htmlFor="setup-password">
                  Password
                </label>
                <input
                  id="setup-password"
                  className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                  type="password"
                  autoComplete="new-password"
                  required
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                />
              </div>
              <p className="text-sm text-muted">
                With only a password, anyone who learns it can get in. Add an authenticator code
                on your security page to stop that.
              </p>
            </>
          ) : (
            <div className="rounded-lg bg-subtle p-3 text-sm text-muted">
              <p>This browser will ask you to create a passkey for this Duckets install.</p>
            </div>
          )}

          <button
            className="w-full rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
            disabled={pending}
            type="submit"
          >
            {pending
              ? "Setting up…"
              : method === "passkey"
                ? "Set up with a passkey"
                : "Set up Duckets"}
          </button>
        </form>

        {available ? (
          <button
            className="mt-4 text-sm font-medium text-muted underline disabled:opacity-60"
            disabled={pending}
            type="button"
            onClick={() => setMethod((current) =>
              current === "passkey" ? "password" : "passkey"
            )}
          >
            {method === "passkey" ? "Use a password instead" : "Use a passkey instead"}
          </button>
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
