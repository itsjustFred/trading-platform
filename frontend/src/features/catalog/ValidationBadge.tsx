import { Badge } from "../../ui";
import type { ValidationState } from "../../lib/dataCatalog.ts";

/** Health of a stored file or instrument. Warnings carry the reason as a tooltip. */
export function ValidationBadge({
  status,
  warningMessage,
}: Readonly<{ status: ValidationState; warningMessage?: string | null }>) {
  if (status === "OK") {
    return <Badge tone="success">OK</Badge>;
  }
  return (
    <Badge tone="warning" title={warningMessage || "Validation warning"}>
      Warning
    </Badge>
  );
}
