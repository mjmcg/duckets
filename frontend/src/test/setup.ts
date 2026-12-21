import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";
import { resetPageNavigationForTests } from "../api/client";

afterEach(() => {
  cleanup();
  resetPageNavigationForTests();
});
