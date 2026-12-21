import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Navigate } from "react-router";
import { api } from "../api/client";
import { SignOutButton } from "../auth/SignOutButton";
import { householdPath, useHouseholds } from "../households/HouseholdContext";

function storedHouseholdId(): string | null {
  try {
    return localStorage.getItem("duckets.lastHousehold");
  } catch {
    return null;
  }
}

export function ChooseHousehold() {
  const query = useHouseholds();
  const queryClient = useQueryClient();
  const cachedUser = queryClient.getQueryData<{ is_admin: boolean }>(["auth", "me"]);
  const me = useQuery({
    queryKey: ["auth", "me"],
    queryFn: () => api.get<{ is_admin: boolean }>("/api/auth/me"),
    initialData: cachedUser,
    staleTime: Number.POSITIVE_INFINITY,
  });

  if (query.isPending) return <p>Loading…</p>;

  if (query.isError && !query.data) {
    return (
      <div>
        <p>Duckets can't read the household list.</p>
        <button type="button" onClick={() => void query.refetch()}>
          Try again
        </button>
      </div>
    );
  }

  const households = query.data?.households ?? [];
  if (households.length === 0) {
    if (me.isPending) return <p>Loading…</p>;
    if (me.isError) {
      return (
        <div>
          <p>Duckets can't check who can create a household.</p>
          <button type="button" onClick={() => void me.refetch()}>
            Try again
          </button>
        </div>
      );
    }
    if (!me.data.is_admin) {
      return (
        <div>
          <p>You're not in a household yet. Ask a Duckets Admin to invite you.</p>
          <SignOutButton />
        </div>
      );
    }
    return <Navigate to="/households/new" replace />;
  }

  const storedId = storedHouseholdId();
  const selected = households.find(({ id }) => id === storedId) ?? households[0];
  return <Navigate to={householdPath(selected.id)} replace />;
}
