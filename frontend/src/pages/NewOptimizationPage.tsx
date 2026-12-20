import { PageBody, PageHeader, Spinner } from "../ui";

/** Placeholder until the rebuilt form lands on this branch. */
export function NewOptimizationPage() {
  return (
    <div className="flex flex-col">
      <PageHeader title="New optimization" />
      <PageBody>
        <Spinner label="This form is being rebuilt." />
      </PageBody>
    </div>
  );
}
