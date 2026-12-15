// Absolute UTC, so every device reads a record at the same time the server wrote it.
const utcTime = new Intl.DateTimeFormat("en-GB", {
  year: "numeric", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
  hourCycle: "h23", timeZone: "UTC", timeZoneName: "short",
});
export const when = (value: string) => { const date = new Date(value); return Number.isNaN(date.getTime()) ? value : utcTime.format(date); };

// Up to six places, so a cap in whole micro-dollars shows exactly as the owner signs it.
const dollars = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 6 });
export const money = (value: number) => dollars.format(value);
// Whole cents for an average or a chart reading; a cost under a cent keeps its digits.
const wholeCents = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
export const cents = (value: number) => value >= 0.01 ? wholeCents.format(value) : money(value);
