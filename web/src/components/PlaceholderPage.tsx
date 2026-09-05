import { PageHeader } from "./PageHeader";
import { EmptyState } from "./EmptyState";

// A TASTEFUL placeholder for a destination that has no real implementation
// yet -- never fakes data. See the plan's "Global app shell" requirement:
// Projects must fully work this milestone; other destinations may be
// placeholders but must never fake data.
export function PlaceholderPage({ title }: { title: string }) {
  return (
    <>
      <PageHeader title={title} />
      <EmptyState title="Not yet available" detail="This part of the dashboard is planned for a future milestone." />
    </>
  );
}
