import { useEffect, useRef, useState, type FormEvent } from "react";
import { useParams } from "react-router";
import { api, pageNavigation, publishAuthChange } from "../api/client";
import { authErrorMessage } from "./messages";
import { createPasskey } from "./webauthn";

type Reset = { expires_at: string; path: string };
type PasskeyOptions = Record<string, unknown> & { challenge_id: string };

function passkeysAvailable(): boolean {
  return (
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator.credentials?.create === "function"
  );
}

export function ResetSignIn() {
  const { token = "" } = useParams();
  const [loading, setLoading] = useState(true);
  const [reset, setReset] = useState<Reset | null>(null);
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const inFlight = useRef<symbol | null>(null);
  const grantRef = useRef(0);
  const activeRef = useRef(true);
  const resetPath = `/api/auth/reset/${encodeURIComponent(token)}`;
  const canUsePasskeys = passkeysAvailable();

  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    const grant = grantRef.current + 1;
    grantRef.current = grant;
    inFlight.current = null;
    setLoading(true);
    setReset(null);
    setPassword("");
    setError(null);
    setPending(false);
    void api
      .get<Omit<Reset, "path">>(resetPath)
      .then((result) => {
        if (active && grantRef.current === grant) {
          setReset({ ...result, path: resetPath });
        }
      })
      .catch((caught: unknown) => {
        if (active && grantRef.current === grant) {
          setError(authErrorMessage(caught));
        }
      })
      .finally(() => {
        if (active && grantRef.current === grant) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [resetPath]);

  async function run(action: (grant: number) => Promise<void>) {
    if (inFlight.current) return;
    const operation = Symbol("reset");
    const grant = grantRef.current;
    inFlight.current = operation;
    setPending(true);
    setError(null);
    try {
      await action(grant);
    } catch (caught) {
      if (activeRef.current && grantRef.current === grant) {
        setError(authErrorMessage(caught));
      }
    } finally {
      if (inFlight.current === operation) {
        inFlight.current = null;
        if (activeRef.current && grantRef.current === grant) setPending(false);
      }
    }
  }

  function finish() {
    if (activeRef.current) setPassword("");
    publishAuthChange();
    pageNavigation.load("/");
  }

  async function resetPassword(event: FormEvent) {
    event.preventDefault();
    if (reset?.path !== resetPath) return;
    await run(async () => {
      await api.send("POST", resetPath, { password });
      finish();
    });
  }

  async function resetWithPasskey() {
    if (reset?.path !== resetPath) return;
    await run(async (grant) => {
      const options = await api.send<PasskeyOptions>(
        "POST",
        `${resetPath}/passkey-options`,
      );
      if (!activeRef.current || grantRef.current !== grant) return;
      const passkey = await createPasskey(options);
      if (!activeRef.current || grantRef.current !== grant) return;
      await api.send("POST", resetPath, {
        challenge_id: options.challenge_id,
        passkey,
      });
      finish();
    });
  }

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
        <h1 className="text-2xl font-semibold">Reset sign-in</h1>
        {loading ? <p className="mt-3 text-sm text-muted">Checking reset link…</p> : null}
        {reset?.path === resetPath ? (
          <>
            <p className="mt-3 text-sm text-muted">Choose a new way to sign in.</p>
            <form className="mt-6 space-y-4" onSubmit={resetPassword}>
              <div>
                <label
                  className="block text-sm font-medium"
                  htmlFor="reset-new-password"
                >
                  New password
                </label>
                <input
                  id="reset-new-password"
                  className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                  type="password"
                  autoComplete="new-password"
                  disabled={pending}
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
                {pending ? "Resetting…" : "Reset with password"}
              </button>
            </form>
            {canUsePasskeys ? (
              <button
                className="mt-3 w-full rounded-lg border border-border bg-surface px-4 py-2 font-medium disabled:opacity-60"
                disabled={pending}
                type="button"
                onClick={() => void resetWithPasskey()}
              >
                {pending ? "Resetting…" : "Reset with a passkey"}
              </button>
            ) : null}
          </>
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
