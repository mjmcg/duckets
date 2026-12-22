import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router";
import { api, ApiError, pageNavigation, publishAuthChange } from "../api/client";
import { useAuth } from "./AuthGate";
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
  const { refresh, state, user } = useAuth();
  const [invite, setInvite] = useState<Invite | null>(null);
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [writeComplete, setWriteComplete] = useState(false);
  const [signInFirst, setSignInFirst] = useState(false);
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState(false);
  const inFlight = useRef(false);
  const invitePath = `/api/auth/invite/${encodeURIComponent(token)}`;

  // The address moves before React draws, so this also covers a page not drawn yet.
  const stillHere = () => window.location.pathname === pathname;

  async function continueAfterWrite() {
    try {
      await refresh();
      if (stillHere()) navigate("/", { replace: true });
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
    try {
      const body = state.signed_in
        ? {}
        : {
            display_name: displayName,
            password,
          };
      await api.send("POST", invitePath, body);
      setDisplayName("");
      setPassword("");
      setWriteComplete(true);
      if (state.signed_in) {
        await continueAfterWrite();
      } else {
        publishAuthChange();
        // Without a path, the page they've gone to loads again, signed in.
        pageNavigation.load(stillHere() ? "/" : undefined);
      }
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
    if (window.history.length > 1) navigate(-1);
    else navigate("/", { replace: true });
  }

  if (loading) return <p className="p-6">Checking invite…</p>;

  if (writeComplete) {
    return (
      <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
        <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
          <h1 className="text-2xl font-semibold">Invite accepted</h1>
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

  // Signed in, so `sign_in_first` means signed in as someone else.
  const wrongAccount = signInFirst && state.signed_in;

  return (
    <main className="mx-auto flex min-h-dvh max-w-md items-center px-6 py-12">
      <section className="w-full rounded-2xl border border-border bg-surface p-6 shadow-sm">
        <h1 className="text-2xl font-semibold">
          {invite?.role === "admin"
            ? "Join Duckets as an Admin"
            : `Join ${invite?.household_name ?? "this household"}`}
        </h1>

        {invite ? (
          <>
            <dl className="mt-5 space-y-2 rounded-lg bg-subtle p-4 text-sm">
              <div>
                <dt className="font-medium">Invited email</dt>
                <dd className="text-muted">{invite.email}</dd>
              </div>
              <div>
                <dt className="font-medium">Role</dt>
                <dd className="text-muted">{roleName(invite.role)}</dd>
              </div>
            </dl>

            {wrongAccount ? (
              <div className="mt-6 space-y-4">
                <p className="text-sm font-medium" role="alert">
                  This invite is for {invite.email}. You're signed in as {user?.email}.
                </p>
                <SignOutButton
                  className="w-full rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
                  destination={pathname}
                  label="Sign out to accept this invite"
                />
                <button
                  className="w-full rounded-lg border border-border bg-surface px-4 py-2 font-medium"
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
                      <label className="block text-sm font-medium" htmlFor="invite-name">
                        Display name
                      </label>
                      <input
                        id="invite-name"
                        className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
                        autoComplete="name"
                        required
                        value={displayName}
                        onChange={(event) => setDisplayName(event.target.value)}
                      />
                    </div>
                    <div>
                      <label className="block text-sm font-medium" htmlFor="invite-password">
                        Password
                      </label>
                      <input
                        id="invite-password"
                        className="mt-1 w-full rounded-lg border border-border bg-canvas px-3 py-2"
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
                  className="w-full rounded-lg bg-ink px-4 py-2 font-medium text-surface disabled:opacity-60"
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
            <p className="text-sm font-medium" role="alert">
              {error}
            </p>
            {signInFirst && invite ? (
              <Link className="mt-3 inline-block text-sm font-medium underline" to="/sign-in">
                Sign in as {invite.email}
              </Link>
            ) : null}
          </div>
        ) : null}
      </section>
    </main>
  );
}
