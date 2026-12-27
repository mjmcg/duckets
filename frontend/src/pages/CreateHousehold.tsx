import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router";
import { api, ApiError } from "../api/client";
import { needed } from "../auth/ConfirmDialog";
import { Button, linkClasses } from "../components/ui/button";
import { ErrorMessage, TextField } from "../components/ui/field";
import {
  householdPath,
  type Household,
  useHouseholds,
  useOptionalHouseholdId,
} from "../households/HouseholdContext";
import { Card, PageHeading } from "./settings/parts";
import { useRole } from "./settings/useRole";

type HouseholdList = { households: Household[] };

function normalizedName(name: string): string {
  return name.normalize("NFC").toLowerCase();
}

function isHouseholdId(id: unknown): id is string {
  return typeof id === "string" && /^[0-9a-f]{16}$/.test(id);
}

function createdHouseholdId(payload: unknown): string {
  if (
    typeof payload === "object" &&
    payload !== null &&
    "id" in payload &&
    isHouseholdId(payload.id)
  ) {
    return payload.id;
  }
  throw new TypeError("Create response did not contain a usable household id");
}

export function CreateHousehold() {
  const isAdmin = useRole() === "admin";
  return (
    <>
      <PageHeading title="Create a household">
        Each household keeps its own accounts, members and settings.
      </PageHeading>
      <Card>{isAdmin ? <CreateForm /> : <p>Only an Admin can create a household.</p>}</Card>
    </>
  );
}

export function CreateForm() {
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null); // about anything but the name
  const [nameError, setNameError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const nameRef = useRef<HTMLInputElement>(null);
  const openId = useOptionalHouseholdId();
  const sendingRef = useRef(false);
  const activeRef = useRef(true);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const households = useHouseholds().data?.households;

  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, []);

  function finishWithError(message: string): void {
    if (!activeRef.current) return;
    setError(message);
    sendingRef.current = false;
    setSending(false);
  }

  function refuseName(message: string): void {
    if (!activeRef.current) return;
    setNameError(message);
    nameRef.current?.focus();
    sendingRef.current = false;
    setSending(false);
  }

  function finishWithRefusal(caught: ApiError): void {
    if (caught.code === "household_name_taken") {
      refuseName("Another household already has that name. Use a different one.");
    } else if (caught.code === "invalid") {
      refuseName("Enter a name of 1 to 100 characters, without hidden or control characters.");
    } else {
      finishWithError("The household couldn't be created. Try again.");
    }
  }

  async function createHousehold(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sendingRef.current) return;

    const trimmedName = name.trim();
    setError(null);
    if (/[\p{Cc}\p{Cf}\p{Cs}]/u.test(trimmedName)) {
      refuseName("Names can't contain hidden or control characters.");
      return;
    }
    if (trimmedName === "") {
      refuseName("Enter a name.");
      return;
    }
    if ([...trimmedName].length > 100) {
      refuseName("Enter a name of 1 to 100 characters.");
      return;
    }

    const cachedHouseholds = queryClient.getQueryData<HouseholdList>(["households"])?.households;
    const listedIds = cachedHouseholds === undefined
      ? null
      : new Set(cachedHouseholds.map(({ id }) => id));
    sendingRef.current = true;
    setSending(true);
    setNameError(null);

    let createdId: string;
    try {
      const result = await api.send<unknown>(
        "POST",
        "/api/households",
        { name: trimmedName },
        needed`create the household "${trimmedName}"`,
      );
      createdId = createdHouseholdId(result);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status < 500) {
        finishWithRefusal(caught);
        return;
      }

      try {
        await queryClient.cancelQueries({ queryKey: ["households"] });
        if (listedIds === null) {
          finishWithError("The household couldn't be created. Try again.");
          void queryClient
            .fetchQuery<HouseholdList>({
              queryKey: ["households"],
              queryFn: () => api.get<HouseholdList>("/api/households"),
              staleTime: 0,
              networkMode: "always",
            })
            .catch(() => undefined);
          return;
        }
        const list = await queryClient.fetchQuery<HouseholdList>({
          queryKey: ["households"],
          queryFn: () => api.get<HouseholdList>("/api/households"),
          staleTime: 0,
          networkMode: "always",
        });
        const created = list.households.filter(
          (household) =>
            !listedIds.has(household.id) &&
            normalizedName(household.name) === normalizedName(trimmedName),
        );
        if (activeRef.current && created.length === 1 && isHouseholdId(created[0].id)) {
          navigate(householdPath(created[0].id, "/settings/household"));
        } else {
          finishWithError("The household couldn't be created. Try again.");
        }
      } catch {
        finishWithError("The household couldn't be created. Try again.");
      }
      return;
    }

    await queryClient.cancelQueries({ queryKey: ["households"] });
    void queryClient.invalidateQueries({
      queryKey: ["households"],
      refetchType: "all",
    });
    if (activeRef.current) navigate(householdPath(createdId, "/settings/household"));
  }

  return (
    <form className="space-y-3.5" onSubmit={createHousehold}>
      <TextField
        autoComplete="off"
        clearError={() => setNameError(null)}
        error={nameError}
        help="Everyone in the household sees it."
        id="household-name"
        label="Name"
        type="text"
        readOnly={sending}
        ref={nameRef}
        value={name}
        onChange={(event) => setName(event.target.value)}
      />
      {error && <ErrorMessage>{error}</ErrorMessage>}
      <div className="flex flex-wrap items-center gap-5">
        <Button disabled={sending} kind="main" type="submit" working={sending}>
          {sending ? "Creating…" : "Create household"}
        </Button>
        {households && households.length > 0 && (
          <Link
            className={linkClasses}
            to={openId ? householdPath(openId, "/settings/household") : "/"}
          >
            Cancel
          </Link>
        )}
      </div>
    </form>
  );
}
