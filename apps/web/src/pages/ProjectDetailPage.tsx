import { Card, PageHeader } from "@mildford/ui";
import { useQuery } from "@tanstack/react-query";
import { programApi } from "../api/programClient";
import { ApiState, EmptyState } from "../components/ApiState";
import { PublicationPanel, ReconciliationPanel } from "../components/program/ProgramPanels";
import { unwrap } from "./ProjectsPage";

export function ProjectDetailPage({ projectId }: { projectId: string }) {
  const project = useQuery({
    queryKey: ["program", "project", projectId],
    queryFn: () => unwrap(programApi.project(projectId)),
    retry: 1,
  });
  const behaviors = useQuery({
    queryKey: ["program", "behaviors", projectId],
    queryFn: () => unwrap(programApi.behaviors(projectId)),
    retry: 1,
  });
  const reconciliations = useQuery({
    queryKey: ["program", "reconciliations", projectId],
    queryFn: () => unwrap(programApi.reconciliations(projectId)),
    retry: 1,
  });
  const publications = useQuery({
    queryKey: ["program", "publications", projectId],
    queryFn: () => unwrap(programApi.publications(projectId)),
    retry: 1,
  });
  return (
    <>
      <PageHeader
        className="page-header"
        description="Repository attachments, behaviors, reconciliation, and publication for one project."
        eyebrow="Project"
        title={project.data?.project.name ?? projectId}
      />
      <Card className="content-card" padding="spacious">
        {project.isError && <ApiState error={project.error} />}
        <h3>Repositories</h3>
        <ul className="program-editor__list">
          {(project.data?.attachments ?? []).map((attachment) => (
            <li key={attachment.attachmentId} data-access={attachment.accessStatus}>
              {attachment.repository.providerKind} · {attachment.repository.host} ·{" "}
              {attachment.repository.repositoryKey} · access {attachment.accessStatus.replace("_", " ")} ·
              publication {attachment.publicationEnabled ? "enabled" : "disabled"}
            </li>
          ))}
        </ul>
        {(project.data?.hiddenAttachments ?? 0) > 0 && (
          <p role="note">
            {project.data?.hiddenAttachments} repositories are hidden because repository access was lost.
          </p>
        )}
        <h3>Behaviors</h3>
        {behaviors.data?.length === 0 && <EmptyState>No behaviors promoted yet.</EmptyState>}
        <ul className="program-editor__list">
          {(behaviors.data ?? []).map((behavior) => (
            <li key={behavior.projectBehaviorId}>
              <a href={`#/projects/${encodeURIComponent(projectId)}/behaviors/${encodeURIComponent(behavior.projectBehaviorId)}`}>
                {behavior.title}
              </a>
              {behavior.retired && " (retired)"} · current{" "}
              {behavior.pointers.current ? `v${behavior.pointers.current.version}` : "not set"} · desired{" "}
              {behavior.pointers.desired ? `v${behavior.pointers.desired.version}` : "not set"}
            </li>
          ))}
        </ul>
      </Card>
      <ReconciliationPanel views={reconciliations.data ?? []} />
      <PublicationPanel plan={null} records={publications.data ?? []} />
    </>
  );
}
