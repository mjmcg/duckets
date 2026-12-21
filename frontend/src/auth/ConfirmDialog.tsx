import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { api, ApiError, requestConfirmation, type ConfirmationRequest } from "../api/client";
import type { AuthUser } from "./AuthGate";
import { authErrorMessage } from "./messages";
import { getPasskey } from "./webauthn";

type Props = {
  user: AuthUser;
  children: ReactNode;
};

type PasskeyOptions = Record<string, unknown> & { challenge_id: string };

function passkeysAvailable(): boolean {
  return (
    typeof window.PublicKeyCredential !== "undefined" &&
    typeof navigator.credentials?.get === "function"
  );
}

export async function confirmAction<T>(action: () => Promise<T>): Promise<T> {
  await requestConfirmation();
  return action();
}

export function ConfirmationProvider({ user, children }: Props) {
  const [request, setRequest] = useState<ConfirmationRequest | null>(null);
  const requestRef = useRef<ConfirmationRequest | null>(null);
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);
  const canUsePasskey = passkeysAvailable();

  useEffect(() => {
    const open = (event: Event) => {
      const detail = (event as CustomEvent<ConfirmationRequest>).detail;
      detail.handled = true;
      requestRef.current = detail;
      setPassword("");
      setError(null);
      setRequest(detail);
    };
    const discard = () => {
      requestRef.current?.reject(new Error("Confirmation discarded"));
      requestRef.current = null;
      setRequest(null);
    };
    window.addEventListener("duckets:confirm-required", open);
    window.addEventListener("duckets:signed-out", discard);
    return () => {
      window.removeEventListener("duckets:confirm-required", open);
      window.removeEventListener("duckets:signed-out", discard);
      requestRef.current?.reject(new Error("Confirmation discarded"));
      requestRef.current = null;
    };
  }, []);

  function closeResolved() {
    requestRef.current?.resolve();
    requestRef.current = null;
    setRequest(null);
    setPassword("");
    setError(null);
  }

  function cancel() {
    requestRef.current?.reject(new Error("Confirmation cancelled"));
    requestRef.current = null;
    setRequest(null);
    setPassword("");
    setError(null);
  }

  async function confirm(action: () => Promise<void>) {
    if (!requestRef.current || inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setError(null);
    try {
      await action();
      closeResolved();
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401 && caught.code === "signed_out") {
        requestRef.current?.reject(caught);
        requestRef.current = null;
        setRequest(null);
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
    await confirm(() => api.send("POST", "/api/auth/confirm", { password }));
  }

  async function confirmWithPasskey() {
    await confirm(async () => {
      const options = await api.send<PasskeyOptions>("POST", "/api/auth/confirm/options");
      const passkey = await getPasskey(options);
      await api.send("POST", "/api/auth/confirm", {
        challenge_id: options.challenge_id,
        passkey,
      });
    });
  }

  return (
    <>
      {children}
      {request ? (
        <div className="fixed inset-0 z-50 grid place-items-center bg-ink/40 p-6">
          <section
            aria-labelledby="confirm-title"
            aria-modal="true"
            className="w-full max-w-sm rounded-2xl border border-border bg-surface p-6 shadow-xl"
            role="dialog"
          >
            <h2 className="text-xl font-semibold" id="confirm-title">
              Confirm it's you
            </h2>
            <p className="mt-2 text-sm text-muted">
              Confirm before Duckets continues this action.
            </p>

            {user.has_password ? (
              <form className="mt-5 space-y-4" onSubmit={submitPassword}>
                <div>
                  <label className="block text-sm font-medium" htmlFor="confirm-password">
                    Current password
                  </label>
                  <input
                    id="confirm-password"
                    className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                    type="password"
                    autoComplete="current-password"
                    autoFocus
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
                  {pending ? "Confirming…" : "Confirm"}
                </button>
              </form>
            ) : (
              <p className="mt-5 text-sm text-muted">
                Confirm with a passkey for {user.email}.
              </p>
            )}

            {canUsePasskey ? (
              <button
                className="mt-3 w-full rounded-lg border border-border bg-surface px-4 py-2 font-medium disabled:opacity-60"
                disabled={pending}
                type="button"
                onClick={() => void confirmWithPasskey()}
              >
                {pending ? "Confirming…" : "Use a passkey"}
              </button>
            ) : null}

            {error ? (
              <p className="mt-4 text-sm font-medium" role="alert">
                {error}
              </p>
            ) : null}
            <button
              className="mt-4 text-sm font-medium text-muted underline disabled:opacity-60"
              disabled={pending}
              type="button"
              onClick={cancel}
            >
              Cancel
            </button>
          </section>
        </div>
      ) : null}
    </>
  );
}
