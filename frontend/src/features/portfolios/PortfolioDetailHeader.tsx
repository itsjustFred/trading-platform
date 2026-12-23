import { ArrowLeft, PencilLine, Trash2 } from "lucide-react";

import { Button, ButtonLink, PageHeader } from "../../ui";

function formatCreatedDate(value: string): string {
  if (!value) return "—";
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? new Date(parsed).toISOString().slice(0, 10) : value;
}

export function PortfolioDetailHeader({
  name,
  componentCount,
  createdAt,
  deleting,
  onRename,
  onDelete,
}: Readonly<{
  name: string;
  componentCount: number;
  createdAt: string;
  deleting: boolean;
  onRename: () => void;
  onDelete: () => void;
}>) {
  return (
    <PageHeader
      title={name}
      description={`${componentCount} components · created ${formatCreatedDate(createdAt)}`}
      actions={
        <>
          <ButtonLink to="/portfolios" variant="outline" icon={<ArrowLeft className="h-3.5 w-3.5" />}>
            Back
          </ButtonLink>
          <Button
            variant="outline"
            icon={<PencilLine className="h-3.5 w-3.5" />}
            onClick={onRename}
          >
            Rename
          </Button>
          <Button
            variant="danger"
            icon={<Trash2 className="h-3.5 w-3.5" />}
            onClick={onDelete}
            disabled={deleting}
          >
            {deleting ? "Deleting…" : "Delete"}
          </Button>
        </>
      }
    />
  );
}
