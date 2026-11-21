/** Build-time settings for the control plane UI. */

/**
 * Themes the behavior review diagrams can render with.
 *
 * - `aurora`: soft gradient canvas, rounded nodes and depth shading.
 * - `classic`: flat high-contrast outlines.
 */
export const DIAGRAM_THEMES = ["aurora", "classic"] as const;

export type DiagramTheme = (typeof DIAGRAM_THEMES)[number];

/** Theme applied to every behavior diagram. Switch it to any name in `DIAGRAM_THEMES`. */
export const DIAGRAM_THEME: DiagramTheme = "aurora";
