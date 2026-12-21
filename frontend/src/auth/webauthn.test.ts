import { expect, test } from "vitest";
import { passkeysNeedAName } from "./webauthn";

test.each(["127.0.0.1", "192.0.2.10", "::1", "2001:db8::1"])(
  "an IP host %s needs a passkey name",
  (hostname) => {
    expect(passkeysNeedAName(hostname)).toBe(true);
  },
);

test.each(["duckets.local", "localhost", "ducketshome.test"])(
  "a named host %s can use passkeys subject to the server's origin check",
  (hostname) => {
    expect(passkeysNeedAName(hostname)).toBe(false);
  },
);
