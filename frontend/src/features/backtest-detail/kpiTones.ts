import { isUnavailableStatValue } from "../../lib/statFormat";

export function profitFactorTone(
  value: number | null | undefined,
): string | undefined {
  if (isUnavailableStatValue(value)) return undefined;
  return (value as number) > 1
    ? "var(--color-success)"
    : "var(--color-destructive)";
}

export function winRateTone(value: number | null | undefined): string | undefined {
  if (isUnavailableStatValue(value)) return undefined;
  return (value as number) > 50
    ? "var(--color-success)"
    : "var(--color-destructive)";
}

export function sortinoTone(value: number | null | undefined): string | undefined {
  if (isUnavailableStatValue(value)) return undefined;
  return (value as number) > 1
    ? "var(--color-success)"
    : "var(--color-warning)";
}

export function calmarTone(value: number | null | undefined): string | undefined {
  if (isUnavailableStatValue(value)) return undefined;
  return (value as number) > 1
    ? "var(--color-success)"
    : "var(--color-warning)";
}
