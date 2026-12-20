import { onlineManager, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router";
import { api, ApiError } from "../api/client";
import {
  householdPath,
  type Household,
  useHouseholds,
} from "../households/HouseholdContext";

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
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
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

  function certainCreateError(caught: unknown): string {
    if (caught instanceof ApiError && caught.code === "household_name_taken") {
      return "A household with that name already exists.";
    }
    if (caught instanceof ApiError && caught.code === "invalid") {
      return "Enter a name of 1 to 100 characters, without hidden or control characters.";
    }
    return "The household couldn't be created. Try again.";
  }

  function retryRecovery(startedOnline: boolean) {
    return (failureCount: number, error: Error): boolean => {
      if (!startedOnline && !onlineManager.isOnline()) return false;
      const retry = queryClient.getDefaultOptions().queries?.retry ?? 3;
      if (retry === true) return true;
      if (typeof retry === "number") return failureCount < retry;
      return typeof retry === "function" && retry(failureCount, error);
    };
  }

  async function createHousehold(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sendingRef.current) return;

    const trimmedName = name.trim();
    if (/[\p{Cc}\p{Cf}\p{Cs}]/u.test(trimmedName)) {
      setError("Names can't contain hidden or control characters.");
      return;
    }
    const length = [...trimmedName].length;
    if (length < 1 || length > 100) {
      setError("Enter a name of 1 to 100 characters.");
      return;
    }

    const cachedHouseholds = queryClient.getQueryData<HouseholdList>(["households"])?.households;
    const listedIds = cachedHouseholds === undefined
      ? null
      : new Set(cachedHouseholds.map(({ id }) => id));
    sendingRef.current = true;
    setSending(true);
    setError(null);

    let createdId: string;
    try {
      const result = await api.send<unknown>(
        "POST",
        "/api/households",
        { name: trimmedName },
      );
      createdId = createdHouseholdId(result);
    } catch (caught) {
      const uncertain = !(caught instanceof ApiError) || caught.status >= 500;
      if (!uncertain) {
        finishWithError(certainCreateError(caught));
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
              retry: retryRecovery(onlineManager.isOnline()),
            })
            .catch(() => undefined);
          return;
        }
        const list = await queryClient.fetchQuery<HouseholdList>({
          queryKey: ["households"],
          queryFn: () => api.get<HouseholdList>("/api/households"),
          staleTime: 0,
          networkMode: "always",
          retry: retryRecovery(onlineManager.isOnline()),
        });
        const created = list.households.filter(
          (household) =>
            !listedIds.has(household.id) &&
            normalizedName(household.name) === normalizedName(trimmedName),
        );
        if (activeRef.current && created.length === 1 && isHouseholdId(created[0].id)) {
          navigate(householdPath(created[0].id));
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
    if (activeRef.current) navigate(householdPath(createdId));
  }

  return (
    <main className="mx-auto w-full max-w-lg p-6 lg:p-8">
      <h1 className="text-2xl font-semibold tracking-tight">Create a household</h1>
      <form className="mt-6 space-y-4" onSubmit={createHousehold}>
        <div className="space-y-1">
          <label htmlFor="household-name" className="block text-sm font-semibold">
            Name
          </label>
          <input
            id="household-name"
            type="text"
            value={name}
            onChange={(event) => setName(event.target.value)}
            className="w-full rounded-md border border-border bg-surface px-3 py-2"
          />
        </div>
        {error && <p role="alert">{error}</p>}
        <button
          type="submit"
          disabled={sending}
          className="rounded-md bg-ink px-4 py-2 font-semibold text-surface disabled:opacity-60"
        >
          Create
        </button>
        {households && households.length > 0 && <Link to="/">Cancel</Link>}
      </form>
    </main>
  );
}
