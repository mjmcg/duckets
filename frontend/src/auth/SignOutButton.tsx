import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router";
import { api, beginAuthTransition } from "../api/client";
import { authErrorMessage } from "./messages";

type Props = {
  className?: string;
};

export function SignOutButton({
  className = "mt-2 text-sm font-medium text-muted underline disabled:opacity-60",
}: Props) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function signOut() {
    if (pending) return;
    setPending(true);
    setError(null);
    try {
      await api.send<void>("POST", "/api/auth/sign-out");
      beginAuthTransition();
      window.dispatchEvent(new CustomEvent("duckets:signed-out"));
      queryClient.clear();
      navigate("/sign-in", { replace: true });
    } catch (caught) {
      setError(authErrorMessage(caught));
    } finally {
      setPending(false);
    }
  }

  return (
    <>
      <button
        className={className}
        disabled={pending}
        type="button"
        onClick={() => void signOut()}
      >
        {pending ? "Signing out…" : "Sign out"}
      </button>
      {error ? (
        <p className="mt-2 text-xs font-medium" role="alert">
          {error}
        </p>
      ) : null}
    </>
  );
}
