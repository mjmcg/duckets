import { useEffect, useRef, useState, type FormEvent } from "react";
import { useParams } from "react-router";
import { api, watchPage } from "../api/client";
import { Button } from "../components/ui/button";
import { ErrorMessage, isNewPasswordError, TextField } from "../components/ui/field";
import { type SignInAnswer, useAuth } from "./AuthGate";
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
  const { finishSignIn } = useAuth();
  const [loading, setLoading] = useState(true);
  const [reset, setReset] = useState<Reset | null>(null);
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [passwordRefused, setPasswordRefused] = useState(false);
  const [pending, setPending] = useState(false);
  const inFlight = useRef<symbol | null>(null);
  const grantRef = useRef(0);
  const activeRef = useRef(true);
  const resetPath = `/api/auth/reset/${encodeURIComponent(token)}`;
  const canUsePasskeys = passkeysAvailable();
  const passwordError = passwordRefused && reset?.path === resetPath ? error : null;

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

  async function run(action: (grant: number, stillThere: () => boolean) => Promise<void>) {
    if (inFlight.current) return;
    const operation = Symbol("reset");
    const grant = grantRef.current;
    inFlight.current = operation;
    setPending(true);
    setError(null);
    try {
      await action(grant, watchPage());
    } catch (caught) {
      if (activeRef.current && grantRef.current === grant) {
        setPasswordRefused(isNewPasswordError(caught));
        setError(authErrorMessage(caught));
      }
    } finally {
      if (inFlight.current === operation) {
        inFlight.current = null;
        if (activeRef.current && grantRef.current === grant) setPending(false);
      }
    }
  }

  async function finish(answer: SignInAnswer, stillThere: () => boolean) {
    // This page stays mounted from one link to the next: the field may be the next link's.
    if (stillThere()) setPassword("");
    await finishSignIn(answer?.id, "/", stillThere);
  }

  async function resetPassword(event: FormEvent) {
    event.preventDefault();
    if (reset?.path !== resetPath) return;
    await run(async (_grant, stillThere) => {
      const answer = await api.send<SignInAnswer>("POST", resetPath, { password });
      await finish(answer, stillThere);
    });
  }

  async function resetWithPasskey() {
    if (reset?.path !== resetPath) return;
    await run(async (grant, stillThere) => {
      const options = await api.send<PasskeyOptions>(
        "POST",
        `${resetPath}/passkey-options`,
      );
      if (!activeRef.current || grantRef.current !== grant) return;
      const passkey = await createPasskey(options);
      if (!activeRef.current || grantRef.current !== grant) return;
      const answer = await api.send<SignInAnswer>("POST", resetPath, {
        challenge_id: options.challenge_id,
        passkey,
      });
      await finish(answer, stillThere);
    });
  }

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
        <h1 className="text-headline font-semibold">Reset sign-in</h1>
        {loading ? <p className="mt-3 text-small text-ink-muted">Checking reset link…</p> : null}
        {reset?.path === resetPath ? (
          <>
            <p className="mt-3 text-small text-ink-muted">Choose a new way to sign in.</p>
            <form className="mt-6 space-y-4" onSubmit={resetPassword}>
              <TextField
                id="reset-new-password"
                label="New password"
                error={passwordError}
                clearError={() => setError(null)}
                type="password"
                autoComplete="new-password"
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
                {pending ? "Resetting…" : "Reset with password"}
              </Button>
            </form>
            {canUsePasskeys ? (
              <Button
                className="mt-3 w-full"
                disabled={pending}
                working={pending}
                onClick={() => void resetWithPasskey()}
              >
                {pending ? "Resetting…" : "Reset with a passkey"}
              </Button>
            ) : null}
          </>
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
