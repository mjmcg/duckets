import { Plus } from "lucide-react";
import { Link, useNavigate } from "react-router";
import { Button } from "../../components/ui/button";
import { householdPath, useHouseholdId } from "../../households/HouseholdContext";
import { HouseholdSwitcher } from "../../households/HouseholdSwitcher";
import { MemberCards } from "./MemberCards";
import { PageHeading } from "./parts";
import { useRole } from "./useRole";

export function HouseholdPage() {
  const householdId = useHouseholdId();
  const role = useRole();
  const navigate = useNavigate();
  return (
    <>
      <PageHeading
        beside={
          <>
            <HouseholdSwitcher />
            {role === "admin" ? (
              <Button
                className="ml-auto shrink-0"
                size="small"
                onClick={() => navigate(householdPath(householdId, "/settings/household/new"))}
              >
                <Plus aria-hidden="true" className="shrink-0" size={16} />
                New household
              </Button>
            ) : null}
          </>
        }
        title="Household"
      >
        Who this household plans for.{" "}
        {role === "admin" ? (
          <>
            Who can sign in is in{" "}
            <Link
              className="font-semibold text-link underline"
              to={householdPath(householdId, "/settings/people")}
            >
              Users
            </Link>
            .
          </>
        ) : (
          "This isn't the list of who can sign in."
        )}
        {role === "viewer" ? " You can see this page but not change it." : null}
      </PageHeading>
      <MemberCards />
    </>
  );
}
