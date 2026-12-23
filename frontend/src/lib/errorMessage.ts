/**
 * Pick the message to show for a caught value.
 *
 * The naive `err instanceof Error ? err.message : fallback` is wrong in a way
 * that hides failures: `new Error("")` and `new Error("   ")` are both real
 * Errors with an empty-ish message, and returning that empty string is worse
 * than returning nothing at all. Callers then branch on truthiness, so the
 * error branch never runs, the message never renders, and the UI falls through
 * to its loading or empty state instead - the user watches a spinner for a
 * request that already failed.
 *
 * A non-empty message is still preferred over the fallback: the server said
 * something specific and it is more useful than our generic text.
 */
export function describeError(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message.trim() !== "") {
    return error.message;
  }
  return fallback;
}

/**
 * Turn a FastAPI `detail` into the operator-facing message. Validation errors
 * arrive as a list of `{loc, msg}` objects; without this the caller only saw
 * the HTTP status text ("Unprocessable Entity") and lost what the backend said
 * (e.g. a cost declared both as a field and in `parameters`).
 */
export function describeApiDetail(detail: unknown): string {
  if (typeof detail === "string") {
    return detail.trim();
  }
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") return item.trim();
        if (typeof item !== "object" || item === null) return "";
        const record = item as { loc?: unknown; msg?: unknown };
        const msg = typeof record.msg === "string" ? record.msg.trim() : "";
        if (!msg) return "";
        const loc = Array.isArray(record.loc)
          ? record.loc.filter((part) => part !== "body" && part !== "query" && part !== "path").map(String).join(".")
          : "";
        return loc ? `${loc}: ${msg}` : msg;
      })
      .filter((part) => part !== "");
    return parts.join("; ");
  }
  if (typeof detail === "object" && detail !== null) {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === "string") return message.trim();
    if (message != null) return JSON.stringify(message);
  }
  return "";
}

/**
 * Message for a failed API request. FastAPI puts validation failures in
 * `detail` as a list of `{loc, msg}`, which `ApiError.message` flattens to the
 * HTTP status text; prefer the detail so "OHLCV coverage has internal gaps" or
 * a 422 cost conflict reaches the operator instead of "Unprocessable Entity".
 */
export function describeRequestError(error: unknown, fallback: string): string {
  if (error instanceof Error && "detail" in error) {
    const detail = describeApiDetail((error as { detail?: unknown }).detail);
    if (detail) return detail;
  }
  return describeError(error, fallback);
}
