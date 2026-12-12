/**
 * The optional backtest rule set (#431) typed into the Create Backtest form.
 *
 * The backend validates the shape (`runner/engines/rules.py::BacktestRuleSet`,
 * unknown rules or fields are a 422). This only turns the text into the JSON
 * object the API takes: blank means "no rules", and anything that is not a
 * JSON object is refused here so the run never starts rule-free by accident.
 */
export type BacktestRulesInput =
  | { ok: true; rules: Record<string, unknown> | undefined }
  | { ok: false; error: string };

export function parseBacktestRules(text: string): BacktestRulesInput {
  const trimmed = text.trim();
  if (trimmed === "") {
    return { ok: true, rules: undefined };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch (err: unknown) {
    const detail = err instanceof Error && err.message ? `: ${err.message}` : "";
    return { ok: false, error: `Rules must be valid JSON${detail}` };
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { ok: false, error: "Rules must be a JSON object, e.g. {\"loss_breaker\": {}}" };
  }
  return { ok: true, rules: parsed as Record<string, unknown> };
}
