import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router";
import { api, ApiError, watchPage } from "../api/client";
import { type SignInAnswer, useAuth } from "./AuthGate";
import { authErrorMessage } from "./messages";
import { SignOutButton } from "./SignOutButton";

type Invite = {
  household_name: string | null;
  email: string;
  role: string;
};

const refreshFailedMessage =
  "Invite accepted, but Duckets couldn't refresh your session. Try again.";

function roleName(role: string): string {
  if (role === "admin") return "Duckets Admin";
  if (role === "owner") return "Owner";
  if (role === "member") return "Member";
  if (role === "view_only") return "View only";
  return "Invited person";
}

export function AcceptInvite() {
  const { token = "" } = useParams();
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const { finishSignIn, refresh, state, user } = useAuth();
  const queryClient = useQueryClient();
  const [invite, setInvite] = useState<Invite | null>(null);
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [writeComplete, setWriteComplete] = useState(false);
  const [signInFirst, setSignInFirst] = useState(false);
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState(false);
  const [signingOut, setSigningOut] = useState(false);
  const inFlight = useRef(false);
  const invitePath = `/api/auth/invite/${encodeURIComponent(token)}`;

  async function continueAfterWrite(stillThere: () => boolean) {
    try {
      await refresh();
      if (stillThere()) navigate("/", { replace: true });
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
      await continueAfterWrite(watchPage());
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    setSignInFirst(false);
    setInvite(null);
    void api
      .get<Invite>(invitePath)
      .then((result) => {
        if (active) setInvite(result);
      })
      .catch((caught: unknown) => {
        if (active) setError(authErrorMessage(caught));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [invitePath]);

  async function accept(event: FormEvent) {
    event.preventDefault();
    if (!invite || inFlight.current) return;
    inFlight.current = true;
    setPending(true);
    setError(null);
    setSignInFirst(false);
    const stillThere = watchPage();
    try {
      const body = state.signed_in
        ? {}
        : {
            display_name: displayName,
            password,
          };
      const answer = await api.send<SignInAnswer>("POST", invitePath, body);
      setDisplayName("");
      setPassword("");
      setWriteComplete(true);
      // A list asked for before the answer may not have this household yet.
      await queryClient.cancelQueries({ queryKey: ["households"] });
      void queryClient.invalidateQueries({ queryKey: ["households"] });
      if (state.signed_in) await continueAfterWrite(stillThere);
      else await finishSignIn(answer?.id, "/", stillThere);
    } catch (caught) {
      setError(authErrorMessage(caught));
      setSignInFirst(caught instanceof ApiError && caught.code === "sign_in_first");
    } finally {
      inFlight.current = false;
      setPending(false);
    }
  }

  // Sends nothing: the invite stays usable and the person stays signed in.
  function cancel() {
    // `history.length` counts later pages too; not every browser has `navigation`.
    const canGoBack =
      (window.navigation as Navigation | undefined)?.canGoBack ?? window.history.length > 1;
    if (canGoBack) navigate(-1);
    else navigate("/", { replace: true });
  }

  if (loading) return <p className="p-6">Checking invite…</p>;

  if (writeComplete) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
          <h1 className="text-headline font-semibold">Invite accepted</h1>
          <p className="mt-2 text-small text-ink-muted">
            Duckets is refreshing your sign-in before it opens.
          </p>
          {error ? (
            <>
              <p className="mt-4 text-small font-medium" role="alert">
                {error}
              </p>
              <button
                className="mt-4 w-full rounded-lg border border-line bg-card px-4 py-2 font-medium disabled:opacity-60"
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

  // Signed in, so `sign_in_first` means signed in as someone else.
  const wrongAccount = signInFirst && state.signed_in;

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-card border border-line bg-card p-6 shadow-card">
        <h1 className="text-headline font-semibold">
          {invite?.role === "admin"
            ? "Join Duckets as an Admin"
            : `Join ${invite?.household_name ?? "this household"}`}
        </h1>

        {invite ? (
          <>
            <dl className="mt-5 space-y-2 rounded-lg bg-sunk p-4 text-small">
              <div>
                <dt className="font-medium">Invited email</dt>
                <dd className="text-ink-muted">{invite.email}</dd>
              </div>
              <div>
                <dt className="font-medium">Role</dt>
                <dd className="text-ink-muted">{roleName(invite.role)}</dd>
              </div>
            </dl>

            {wrongAccount ? (
              <div className="mt-6 space-y-4">
                <p className="text-small font-medium" role="alert">
                  This invite is for {invite.email}. You're signed in as {user?.email}.
                </p>
                <SignOutButton
                  className="w-full rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink disabled:opacity-60"
                  destination={pathname}
                  label="Sign out to accept this invite"
                  onPendingChange={setSigningOut}
                />
                <button
                  className="w-full rounded-lg border border-line bg-card px-4 py-2 font-medium disabled:opacity-60"
                  disabled={signingOut}
                  type="button"
                  onClick={cancel}
                >
                  Cancel
                </button>
              </div>
            ) : (
              <form className="mt-6 space-y-4" onSubmit={accept}>
                {!state.signed_in ? (
                  <>
                    <div>
                      <label className="block text-small font-medium" htmlFor="invite-name">
                        Display name
                      </label>
                      <input
                        id="invite-name"
                        className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                        autoComplete="name"
                        required
                        value={displayName}
                        onChange={(event) => setDisplayName(event.target.value)}
                      />
                    </div>
                    <div>
                      <label className="block text-small font-medium" htmlFor="invite-password">
                        Password
                      </label>
                      <input
                        id="invite-password"
                        className="mt-1 w-full rounded-lg border border-field-line bg-card px-3 py-2"
                        type="password"
                        autoComplete="new-password"
                        required
                        value={password}
                        onChange={(event) => setPassword(event.target.value)}
                      />
                    </div>
                  </>
                ) : null}

                <button
                  className="w-full rounded-lg bg-accent px-4 py-2 font-medium text-accent-ink disabled:opacity-60"
                  disabled={pending}
                  type="submit"
                >
                  {pending ? "Accepting invite…" : "Accept invite"}
                </button>
              </form>
            )}
          </>
        ) : null}

        {error && !wrongAccount ? (
          <div className="mt-4">
            <p className="text-small font-medium" role="alert">
              {error}
            </p>
            {signInFirst && invite ? (
              <Link className="mt-3 inline-block text-small font-medium underline" to="/sign-in">
                Sign in as {invite.email}
              </Link>
            ) : null}
          </div>
        ) : null}
      </section>
    </main>
  );
}
