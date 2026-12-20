import { NewOptimizationForm } from "../features/optimizations/NewOptimizationForm";
import { ButtonLink, PageBody, PageHeader } from "../ui";

export function NewOptimizationPage() {
  return (
    <div className="flex flex-col">
      <PageHeader
        title="New optimization"
        description="Sweep a base backtest's parameters with Optuna (TPE). The best run is picked in sample; validation and test check it out of sample."
        actions={
          <ButtonLink to="/optimizations" variant="outline">
            Back
          </ButtonLink>
        }
      />
      <PageBody>
        <NewOptimizationForm />
      </PageBody>
    </div>
  );
}
