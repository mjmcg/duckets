import { expect, test } from "vitest";
import { safeNext } from "./navigation";

test.each([
  "//evil.test",
  "/\\evil.test",
  "/\t/evil.test",
  "/a/..//evil.test",
  "/api",
  "/api/accounts",
  "/setup",
  "/sign-in",
  "/invite/secret-token",
  "/reset/secret-token",
  "/%2f%2fevil.test",
  "/%5c%5cevil.test",
  "https://duckets.test/h/known",
  "https://evil.test/path",
])("refuses unsafe next path %s", (value) => {
  expect(safeNext(value, "https://duckets.test")).toBeNull();
});

test.each([
  ["/", "/"],
  ["/h/known", "/h/known"],
  ["/h/known?tab=value#detail", "/h/known?tab=value#detail"],
])("keeps a safe next path %s", (value, expected) => {
  expect(safeNext(value, "https://duckets.test")).toBe(expected);
});
