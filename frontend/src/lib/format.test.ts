import { afterEach, expect, test, vi } from "vitest";
import {
  formatDate,
  formatDateTime,
  formatMoney,
  formatPercent,
  formatSince,
  formatUnits,
} from "./format";

// By the calendar in New York, where it's 9:30 in the evening: already the 27th in UTC.
test.each([
  ["a moment ago", "2026-12-27T02:29:00+00:00", "today at 9:29 PM"],
  ["early today", "2026-12-26T05:01:00+00:00", "today at 12:01 AM"],
  ["two minutes before that", "2026-12-26T04:59:00+00:00", "yesterday at 11:59 PM"],
  ["early yesterday", "2026-12-25T05:00:00+00:00", "yesterday at 12:00 AM"],
  ["the day before", "2026-12-25T04:59:00+00:00", "2 days ago"],
  ["9 days ago", "2026-12-17T21:05:00+00:00", "9 days ago"],
  ["30 days ago, before the clocks changed too", "2026-11-26T21:05:00+00:00", "30 days ago"],
  ["31 days ago", "2026-11-25T21:05:00+00:00", "Nov 25, 2026"],
  ["another year", "2025-01-02T03:00:00+00:00", "Jan 1, 2025"],
  ["later today, by a clock that's ahead", "2026-12-27T02:45:00+00:00", "today at 9:45 PM"],
  ["tomorrow, by a clock that's ahead", "2026-12-28T02:45:00+00:00", "today at 9:45 PM"],
])("says when %s was", (_name, iso, expected) => {
  vi.stubEnv("TZ", "America/New_York");
  vi.useFakeTimers({ now: new Date("2026-12-27T02:30:00Z"), toFake: ["Date"] });

  expect(formatSince(iso)).toBe(expected);
});

test("counts days by the calendar when a day has 23 hours", () => {
  vi.stubEnv("TZ", "America/New_York");
  vi.useFakeTimers({ now: new Date("2026-03-09T04:10:00Z"), toFake: ["Date"] }); // 12:10 AM

  expect(formatSince("2026-03-08T04:50:00+00:00")).toBe("2 days ago"); // the 7th, 11:50 PM
  expect(formatSince("2026-03-08T05:10:00+00:00")).toBe("yesterday at 12:10 AM");
});

afterEach(() => {
  vi.useRealTimers();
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
