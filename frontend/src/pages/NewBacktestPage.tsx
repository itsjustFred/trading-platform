import { PageBody, PageHeader, Spinner } from "../ui";

/** Placeholder until the rebuilt form lands on this branch. */
export function NewBacktestPage() {
  return (
    <div className="flex flex-col">
      <PageHeader title="New backtest" />
      <PageBody>
        <Spinner label="This form is being rebuilt." />
      </PageBody>
    </div>
  );
}
