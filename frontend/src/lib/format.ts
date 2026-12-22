const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const units = new Intl.NumberFormat("en-US", { maximumFractionDigits: 6 });
const percent = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});
const calendarDate = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
});

export function formatMoney(value: string): string {
  return money.format(value as never);
}

export function formatUnits(value: string): string {
  return units.format(value as never);
}

export function formatPercent(fraction: string): string {
  // Decimal's wire form can include an exponent; shift only its significand.
  const [significand, exponent] = fraction.trim().split(/[eE]/);
  const [whole, decimals = ""] = significand.split(".");
  const digits = decimals.padEnd(2, "0");
  const shifted = `${whole}${digits.slice(0, 2)}.${digits.slice(2)}`;
  const scaled = exponent === undefined ? shifted : `${shifted}e${exponent}`;
  return `${percent.format(scaled as never)}%`;
}

export function formatDate(iso: string): string {
  const [year, month, day] = iso.split("-").map(Number);
  const date = new Date(0);
  date.setUTCFullYear(year, month - 1, day);
  return calendarDate.format(date);
}

export function formatDateTime(iso: string): string {
  // Made per call, so it follows the browser's own time zone.
  const instant = new Intl.DateTimeFormat("en-US", { dateStyle: "medium", timeStyle: "short" });
  // Some locale data puts a narrow no-break space before AM and PM.
  return instant.format(new Date(iso)).replace(/\s/g, " ");
}
