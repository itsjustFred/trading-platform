import { Link, useSearchParams } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { PageHeader } from "../ui";
import { NewDeploymentForm } from "../features/live/NewDeploymentForm";

/** `/live/new`: create a live deployment. `?account=` preselects the account. */
export function NewDeploymentPage() {
  const [searchParams] = useSearchParams();
  const accountId = searchParams.get("account")?.trim() ?? "";
  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title="New deployment"
        description="Run an internal strategy on a broker account, with explicit risk limits."
        breadcrumb={
          <Link to="/live" className="inline-flex items-center gap-1 hover:text-foreground">
            <ArrowLeft className="h-3 w-3" />
            Live Hub
          </Link>
        }
      />
      <NewDeploymentForm key={accountId} initialAccountId={accountId} />
    </div>
  );
}
