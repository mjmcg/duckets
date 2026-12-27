import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router";
import { api } from "../api/client";
import { Button, linkClasses } from "../components/ui/button";
import { ErrorMessage } from "../components/ui/field";
import { householdKey, householdPath, useHouseholdId } from "../households/HouseholdContext";
import { ImportFile } from "./imports/ImportFile";
import { PastImports } from "./imports/PastImports";
import { counted } from "./imports/reads";

export function Imports() {
  const householdId = useHouseholdId();
  const navigate = useNavigate();
  const query = useQuery({
    queryKey: householdKey(householdId, "accounts"),
    queryFn: () =>
      api.household(householdId).get<{ accounts: { to_check: boolean }[] }>("/accounts"),
  });
  const accounts = query.isError ? undefined : query.data?.accounts;
  const toCheck = accounts?.filter(({ to_check }) => to_check).length ?? 0;
  const checkPath = householdPath(householdId, "/imports/check");

  return (
    <div className="space-y-4">
      {query.isError ? (
        <div className="space-y-2">
          <ErrorMessage>Duckets can't read the accounts.</ErrorMessage>
          <Button size="small" onClick={() => void query.refetch()}>
            Try again
          </Button>
        </div>
      ) : null}
      {toCheck > 0 ? (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-card border border-line bg-info-subtle px-5 py-4 shadow-card">
          <div>
            <p className="font-semibold">{counted(toCheck, "new account")} to check</p>
            <p className="text-ink-muted">Say who owns {toCheck === 1 ? "it" : "each one"}.</p>
          </div>
          <Button kind="main" onClick={() => void navigate(checkPath)}>
            Check accounts
          </Button>
        </div>
      ) : null}
      <ImportFile />
      <PastImports />
      {accounts && accounts.length > 0 && toCheck === 0 ? (
        <p className="flex flex-wrap items-center gap-x-2 text-ink-muted">
          Every account is checked.
          <Link className={linkClasses} to={checkPath}>
            See who owns each one
          </Link>
        </p>
      ) : null}
    </div>
  );
}
