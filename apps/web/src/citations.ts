import type { Finding } from "./api/schemas";

export type Citation = NonNullable<Finding["evidence"]>[number];

/** A quote that was not found models nothing, whatever the reviewer marked it as. */
export function isFoundPrecedent(citation: Citation): boolean {
  return Boolean(citation.precedent) && (citation.status === "verified" || citation.status === "moved");
}
