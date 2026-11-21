export function displayDate(value?: string | null) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : date.toLocaleString();
}

export function tokens(value?: string | number | null) {
  const amount = Number(value ?? 0);
  return Number.isFinite(amount) ? amount.toLocaleString() : "—";
}

// A run with no priced LLM call has an unknown cost, not a zero one; only a run
// that never billed tokens is genuinely free.
export function dollars(value?: string | number | null, source?: string | null) {
  if (source === "unavailable") return "Not priced";
  if (value == null) return "—";
  const amount = Number(value);
  return Number.isFinite(amount) ? `$${amount.toFixed(4)}` : String(value);
}

const COST_SOURCE_HINTS: Record<string, string> = {
  provider: "Billed cost as reported by the provider.",
  configured: "Estimated at record time from the configured per-model rates.",
  repriced:
    "The provider returned no cost and no rates were configured when this ran, so it was priced during replay using the rates in force on the day of each call.",
  unavailable:
    "This provider did not return a cost and no local token pricing covers the model, so spend is unknown rather than zero. Set SPECCIRCUIT_MODEL_PRICING to estimate it.",
};

export function costSourceHint(source?: string | null) {
  if (!source) return "No billed tokens.";
  return COST_SOURCE_HINTS[source] ?? `Cost reported by: ${source}`;
}
