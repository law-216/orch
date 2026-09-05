import { useLocation, useParams } from "react-router-dom";
import { NewProjectWizard } from "../components/NewProjectWizard";
import { PageHeader } from "../components/PageHeader";

export function NewProjectPage() {
  const { sessionId } = useParams<{ sessionId: string }>();
  const location = useLocation();
  const roadmapMode = location.pathname.endsWith("/roadmap");

  return (
    <>
      <PageHeader title="New Project" subtitle="Create and initialize an Orch project without leaving the browser." />
      <NewProjectWizard sessionId={sessionId ?? null} roadmapMode={roadmapMode} />
    </>
  );
}
