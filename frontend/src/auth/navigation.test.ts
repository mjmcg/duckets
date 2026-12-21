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
  "/SIGN-IN",
  "/SETUP",
  "/INVITE/secret-token",
  "/RESET/secret-token",
  "/%69nvite/secret-token",
  "/invite/%",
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
  ["/setupx", "/setupx"],
  ["/sign-inx", "/sign-inx"],
])("keeps a safe next path %s", (value, expected) => {
  expect(safeNext(value, "https://duckets.test")).toBe(expected);
});

test.each(["/%61pi/auth/me", "/%41PI/auth/me"])(
  "next refuses an encoded /api path %s",
  (value) => {
    expect(safeNext(value, "https://duckets.test")).toBeNull();
  },
);
