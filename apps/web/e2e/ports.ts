/**
 * Ports of the two servers the browser tests start. They are fixed and deliberately not
 * the development defaults (API 8000, Vite 5173/4173), so a test run can never attach to
 * a developer's own API and database.
 */
export const API_PORT = 8765;
export const WEB_PORT = 4317;
