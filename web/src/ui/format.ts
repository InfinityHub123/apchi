/**
 * How times and sizes read on screen.
 *
 * One formatter so "11 Nov 14:02" means the same thing on every screen. Local time, because
 * the person reading is matching it against a clock on their own wall.
 */

const DAY_TIME = new Intl.DateTimeFormat(undefined, {
  day: "numeric",
  month: "short",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});
const DATE = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });

const at = (iso: string) => new Date(iso);

export const dayTime = (iso: string) => DAY_TIME.format(at(iso));
export const date = (iso: string) => DATE.format(at(iso));

/** Whole days from now until `iso`; negative once it has passed. */
export function daysUntil(iso: string): number {
  return Math.floor((at(iso).getTime() - Date.now()) / 86_400_000);
}

export function bytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10 * 1024 ? 1 : 0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export const plural = (n: number, one: string, many = `${one}s`) =>
  `${n} ${n === 1 ? one : many}`;
