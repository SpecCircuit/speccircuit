import { useEffect, useState } from "react";
import { Layout } from "./components/Layout";
import { AttentionPage } from "./pages/AttentionPage";
import { BehaviorEditorPage } from "./pages/BehaviorEditorPage";
import { CostPage } from "./pages/CostPage";
import { ProjectDetailPage } from "./pages/ProjectDetailPage";
import { ProjectsPage } from "./pages/ProjectsPage";
import { PullRequestDetailPage } from "./pages/PullRequestDetailPage";
import { PullRequestsPage } from "./pages/PullRequestsPage";
import { RunDetailPage } from "./pages/RunDetailPage";
import { RunsPage } from "./pages/RunsPage";

function currentRoute() {
  return window.location.hash.slice(1) || "/prs";
}

export function App() {
  const [route, setRoute] = useState(currentRoute);

  useEffect(() => {
    const updateRoute = () => setRoute(currentRoute());
    window.addEventListener("hashchange", updateRoute);
    return () => window.removeEventListener("hashchange", updateRoute);
  }, []);

  const pullRequestMatch = route.match(/^\/prs\/(.+)$/);
  const runMatch = route.match(/^\/runs\/([^/]+)$/);
  const behaviorMatch = route.match(/^\/projects\/([^/]+)\/behaviors\/([^/]+)$/);
  const projectMatch = route.match(/^\/projects\/([^/]+)$/);
  let page = <PullRequestsPage />;
  if (behaviorMatch) {
    page = (
      <BehaviorEditorPage
        behaviorId={decodeURIComponent(behaviorMatch[2])}
        projectId={decodeURIComponent(behaviorMatch[1])}
      />
    );
  } else if (projectMatch) {
    page = <ProjectDetailPage projectId={decodeURIComponent(projectMatch[1])} />;
  } else if (route === "/projects") {
    page = <ProjectsPage />;
  } else if (pullRequestMatch) {
    page = <PullRequestDetailPage prKey={decodeURIComponent(pullRequestMatch[1])} />;
  } else if (runMatch) page = <RunDetailPage runId={decodeURIComponent(runMatch[1])} />;
  else if (route === "/runs") page = <RunsPage />;
  else if (route === "/attention") page = <AttentionPage />;
  else if (route === "/cost") page = <CostPage />;

  return <Layout route={route}>{page}</Layout>;
}
