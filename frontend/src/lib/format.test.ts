import { afterEach, expect, test, vi } from "vitest";
import { formatDate, formatDateTime, formatMoney, formatPercent, formatUnits } from "./format";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

test.each([
  ["1234.5", "$1,234.50"],
  ["-2000", "-$2,000.00"],
  ["12345678901234567.89", "$12,345,678,901,234,567.89"],
])("formats USD %s without losing cents", (value, expected) => {
  expect(formatMoney(value)).toBe(expected);
});

test.each([
  ["100.000000", "100"],
  ["0.1234567", "0.123457"],
])("formats %s units with at most six fractional places", (value, expected) => {
  expect(formatUnits(value)).toBe(expected);
});

test.each([
  ["0.2984", "29.8%"],
  ["-1.2", "-120.0%"],
  ["1", "100.0%"],
  ["1.5E-2", "1.5%"],
  ["0E-8", "0.0%"],
])("formats the decimal fraction %s as a percentage", (value, expected) => {
  expect(formatPercent(value)).toBe(expected);
});

test("formats an ISO calendar date without changing its day", () => {
  expect(formatDate("2026-06-15")).toBe("Jun 15, 2026");
});

test("formats an instant in the browser's time zone, with plain spaces", () => {
  vi.stubEnv("TZ", "America/New_York");

  expect(formatDateTime("2026-12-22T12:38:00+00:00")).toBe("Dec 22, 2026, 7:38 AM");
});

test("returns plain spaces where the browser's locale data has narrow ones", () => {
  vi.spyOn(Intl, "DateTimeFormat").mockImplementation(function () {
    return { format: () => "Dec 22, 2026, 7:38\u202fAM" } as unknown as Intl.DateTimeFormat;
  });

  expect(formatDateTime("2026-12-22T12:38:00+00:00")).toBe("Dec 22, 2026, 7:38 AM");
});
