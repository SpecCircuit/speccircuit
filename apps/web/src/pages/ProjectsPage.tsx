import { Card, PageHeader } from "@mildford/ui";
import { useQuery } from "@tanstack/react-query";
import type { ProgramResult } from "../api/programClient";
import { programApi } from "../api/programClient";
import { ApiState, EmptyState } from "../components/ApiState";

/** Turns a typed program result into a react-query value; failures carry the typed code. */
export async function unwrap<T>(result: Promise<ProgramResult<T>>): Promise<T> {
  const value = await result;
  if (!value.ok) throw new Error(`Program API: ${value.code}`);
  return value.data;
}

export function ProjectsPage() {
  const projects = useQuery({
    queryKey: ["program", "projects"],
    queryFn: () => unwrap(programApi.projects()),
    retry: 1,
  });
  return (
    <>
      <PageHeader
        className="page-header"
        description="Persistent behavior history people promoted and corrected. Not semantic truth, conformance, or merge safety."
        eyebrow="Persistent semantic program"
        title="Projects"
      />
      <Card className="content-card" padding="spacious">
        {projects.isError && <ApiState error={projects.error} />}
        {projects.isLoading && <p className="quiet">Loading projects…</p>}
        {projects.data?.length === 0 && <EmptyState>No projects yet. Create one with the API or `speccircuit-program project create`.</EmptyState>}
        <ul className="program-editor__list">
          {(projects.data ?? []).map((project) => (
            <li key={project.projectId}>
              <a href={`#/projects/${encodeURIComponent(project.projectId)}`}>{project.name}</a>{" "}
              <code>{project.projectId}</code>
            </li>
          ))}
        </ul>
      </Card>
    </>
  );
}
