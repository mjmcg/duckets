import { useQueryClient } from "@tanstack/react-query";
import { useRef, useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router";
import { api, ApiError } from "../api/client";
import {
  householdPath,
  useHouseholds,
} from "../households/HouseholdContext";

export function CreateHousehold() {
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const households = useHouseholds().data?.households;

  async function createHousehold(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sendingRef.current) return;

    const trimmedName = name.trim();
    const length = [...trimmedName].length;
    if (length < 1 || length > 100) {
      setError("Enter a name of 1 to 100 characters.");
      return;
    }

    sendingRef.current = true;
    setSending(true);
    setError(null);

    try {
      const result = await api.send<{ id: string }>(
        "POST",
        "/api/households",
        { name: trimmedName },
      );
      await queryClient.cancelQueries({ queryKey: ["households"] });
      await queryClient.invalidateQueries({ queryKey: ["households"] });
      navigate(householdPath(result.id));
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === "household_name_taken") {
        setError("A household with that name already exists.");
      } else if (caught instanceof ApiError && caught.code === "invalid") {
        setError("Enter a name of 1 to 100 characters.");
      } else {
        setError("The household couldn't be created. Try again.");
      }
      sendingRef.current = false;
      setSending(false);
    }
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
