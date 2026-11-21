import { Button, Card, Checkbox, SectionHeader, TextField } from "@mildford/ui";
import { type FormEvent, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { ApiState } from "./ApiState";

/** Admits a pull request for analysis and follows the new run. */
export function SubmitRunForm() {
  const queryClient = useQueryClient();
  const [prUrl, setPrUrl] = useState("");
  const [force, setForce] = useState(false);
  const [profile, setProfile] = useState("");
  const profiles = useQuery({
    queryKey: ["review-profiles"],
    queryFn: api.reviewProfiles,
    retry: 1,
  });
  const createRun = useMutation({
    mutationFn: () => api.createRun(prUrl, force, profile || undefined),
    onSuccess: (run) => {
      setPrUrl("");
      setForce(false);
      setProfile("");
      void queryClient.invalidateQueries({ queryKey: ["runs"] });
      window.location.hash = `#/runs/${encodeURIComponent(run.id)}`;
    },
  });

  function submit(event: FormEvent) {
    event.preventDefault();
    createRun.mutate();
  }

  return (
    <section aria-labelledby="start-analysis-heading">
      <Card className="content-card" elevated padding="spacious">
        <SectionHeader id="start-analysis-heading" title="Start an analysis" />
        <form className="submit-form" onSubmit={submit}>
          <TextField
            label="Pull request URL"
            onChange={(event) => setPrUrl(event.target.value)}
            placeholder="https://github.com/org/repo/pull/123"
            isRequired
            type="url"
            value={prUrl}
          />
          {(profiles.data?.profiles.length ?? 0) > 0 && (
            <label className="submit-form__profile">
              Review profile
              <select onChange={(event) => setProfile(event.target.value)} value={profile}>
                <option value="">Match by repository</option>
                {profiles.data?.profiles.map((item) => (
                  <option key={item.name} title={item.match.join(", ")} value={item.name}>
                    {item.name}
                    {item.depth ? ` · ${item.depth}` : ""}
                  </option>
                ))}
              </select>
            </label>
          )}
          <Checkbox
            isSelected={force}
            className="submit-form__checkbox"
            label="Force re-analyze"
            onChange={(event) => setForce(event.target.checked)}
          />
          <Button isDisabled={createRun.isPending} isPending={createRun.isPending} type="submit" variant="primary">
            {createRun.isPending ? "Submitting…" : "Analyze PR"}
          </Button>
        </form>
        {createRun.isError && <ApiState error={createRun.error} label="Could not create run" />}
        {profiles.data?.error && (
          <p className="quiet">Review profiles could not be loaded: {profiles.data.error}</p>
        )}
      </Card>
    </section>
  );
}
