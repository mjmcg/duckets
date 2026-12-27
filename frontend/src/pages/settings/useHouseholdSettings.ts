import { useQuery } from "@tanstack/react-query";
import { api } from "../../api/client";
import { householdKey, useHouseholdId } from "../../households/HouseholdContext";

export type HouseholdSettings = {
  time_zone: string;
  quicken_path_set: boolean;
  finnhub_api_key_set: boolean;
};

export const settingsKey = (householdId: string) =>
  householdKey(householdId, "settings", "household");

export function useHouseholdSettings() {
  const householdId = useHouseholdId();
  return useQuery({
    queryKey: settingsKey(householdId),
    queryFn: () => api.household(householdId).get<HouseholdSettings>("/settings/household"),
  });
}
