// Switch @mildford/ui between the published npm package and a local checkout of its
// source, https://github.com/MildfordHQ/mildford-ui.
//
//   pnpm mildford:link [dir]   use a local checkout (default: $MILDFORD_UI_DIR, else a
//                              mildford-ui directory beside this repository)
//   pnpm mildford:unlink       go back to the published package
//   pnpm mildford:check        fail if a link would be committed (run by CI)
//
// `pnpm link` (pnpm 10.0) records the link as a `pnpm.overrides` entry in package.json and
// in pnpm-lock.yaml, and `pnpm unlink` does not remove it, so `unlink` here removes the
// override and reinstalls, which restores both files to the published package.
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const PACKAGE = "@mildford/ui";
const app = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const manifestPath = join(app, "package.json");
const lockPath = join(app, "pnpm-lock.yaml");

function pnpm(...args) {
  execFileSync("pnpm", args, { cwd: app, stdio: "inherit", shell: process.platform === "win32" });
}

function readManifest() {
  return JSON.parse(readFileSync(manifestPath, "utf8"));
}

function link(dirArgument) {
  const dir = resolve(dirArgument ?? process.env.MILDFORD_UI_DIR ?? join(app, "../../../mildford-ui"));
  const manifest = join(dir, "package.json");
  if (!existsSync(manifest) || JSON.parse(readFileSync(manifest, "utf8")).name !== PACKAGE) {
    throw new Error(
      `${dir} is not a ${PACKAGE} checkout; clone https://github.com/MildfordHQ/mildford-ui there (or pass its path)`,
    );
  }
  if (!existsSync(join(dir, "dist", "index.js"))) {
    console.warn(`${dir}/dist is missing: run \`pnpm build\` (or \`pnpm dev\` to rebuild on change) there.`);
  }
  pnpm("link", relative(app, dir));
  console.log(`\n${PACKAGE} now resolves to ${dir}. Keep \`pnpm dev\` running there so dist/ stays`);
  console.log("current, and run `pnpm mildford:unlink` before committing package.json or pnpm-lock.yaml.");
}

function unlink() {
  const manifest = readManifest();
  const overrides = manifest.pnpm?.overrides;
  if (!overrides || !(PACKAGE in overrides)) {
    console.log(`${PACKAGE} is not linked.`);
    return;
  }
  delete overrides[PACKAGE];
  if (Object.keys(overrides).length === 0) delete manifest.pnpm.overrides;
  if (Object.keys(manifest.pnpm).length === 0) delete manifest.pnpm;
  writeFileSync(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`);
  pnpm("install");
  console.log(`\n${PACKAGE} resolves to the published ${manifest.dependencies[PACKAGE]} again.`);
}

function check() {
  const manifest = readManifest();
  const problems = [];
  const spec = manifest.dependencies?.[PACKAGE];
  if (!/^\d+\.\d+\.\d+(?:-[\w.]+)?$/.test(spec ?? "")) {
    problems.push(`package.json depends on ${PACKAGE} "${spec}", not an exact published version`);
  }
  if (manifest.pnpm?.overrides?.[PACKAGE] !== undefined) {
    problems.push(`package.json overrides ${PACKAGE} with "${manifest.pnpm.overrides[PACKAGE]}"`);
  }
  if (/\b(?:link|file):/.test(readFileSync(lockPath, "utf8"))) {
    problems.push("pnpm-lock.yaml resolves a dependency to a local path (link: or file:)");
  }
  if (problems.length > 0) {
    for (const problem of problems) console.error(`error: ${problem}`);
    console.error("Run `pnpm mildford:unlink` and commit the restored files.");
    process.exit(1);
  }
  console.log(`${PACKAGE} resolves to the published ${spec}.`);
}

const [command, argument] = process.argv.slice(2);
const commands = { link: () => link(argument), unlink, check };
if (!(command in commands)) {
  console.error("usage: mildford-ui.mjs link [dir] | unlink | check");
  process.exit(2);
}
try {
  commands[command]();
} catch (error) {
  console.error(`error: ${error.message}`);
  process.exit(1);
}
