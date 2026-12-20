import type { Tone } from "../../ui/tone";

/** Text colour token for a value tone. Neutral stays the foreground colour. */
export const TONE_TEXT: Record<Tone, string> = {
  success: "text-success",
  danger: "text-destructive",
  warning: "text-warning",
  info: "text-primary",
  violet: "text-violet",
  neutral: "text-foreground",
};
