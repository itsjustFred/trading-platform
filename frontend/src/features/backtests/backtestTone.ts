/** Sign colour for a measured value; an unmeasured value is muted, not judged. */
export function signedToneClass(value: number | null): string {
  if (value === null) return "text-muted-foreground";
  if (value > 0) return "text-success";
  if (value < 0) return "text-destructive";
  return "text-foreground";
}

/** p-value is lower-is-better; 0.05 is the conventional significance line. */
export function pValueToneClass(value: number | null): string {
  if (value === null) return "text-muted-foreground";
  return value < 0.05 ? "text-success" : "text-destructive";
}
