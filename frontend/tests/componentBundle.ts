import { mkdirSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { build, type Plugin } from "esbuild";

// Shared esbuild harness for the component tests: each test swaps the API
// client / toast context / router for recording shims, bundles the real .tsx
// the way Vite resolves it, and renders the result into jsdom. Keeping the
// bundling in one place means a test file only declares its shims and what it
// renders - and the boilerplate is not duplicated across files (SonarCloud
// flags it).

const here = path.dirname(fileURLToPath(import.meta.url));
export const frontendRoot = path.resolve(here, "..");

export interface ComponentShim {
  /** Regex matched against the import specifier (e.g. /api\\/client$/). */
  match: RegExp;
  /** ESM source the specifier resolves to. */
  contents: string;
}

export type BundleTarget =
  | { entryPoint: string }
  | {
      stdin: {
        contents: string;
        sourcefile: string;
        /** Defaults to `frontendRoot`; tests/ probes pass the tests dir. */
        resolveDir?: string;
      };
    };

/**
 * Bundle `target` with esbuild and import the result: either an on-disk .tsx
 * (`entryPoint`, absolute path) or inline source (`stdin`, resolved against
 * `frontendRoot`). `cacheName` isolates the output under
 * node_modules/.cache so parallel test files never share a stale bundle.
 */
export async function bundleComponent(
  cacheName: string,
  target: BundleTarget,
  shims: ComponentShim[] = [],
): Promise<Record<string, unknown>> {
  const outDir = path.join(frontendRoot, "node_modules", ".cache", cacheName);
  mkdirSync(outDir, { recursive: true });
  const outfile = path.join(outDir, "bundle.mjs");

  const contentsByKey = new Map<string, string>();
  const shimPlugin: Plugin = {
    name: `${cacheName}-shims`,
    setup(pluginBuild) {
      shims.forEach((shim, index) => {
        const key = `shim-${index}`;
        contentsByKey.set(key, shim.contents);
        pluginBuild.onResolve({ filter: shim.match }, () => ({
          path: key,
          namespace: `${cacheName}-shim`,
        }));
      });
      pluginBuild.onLoad(
        { filter: /.*/, namespace: `${cacheName}-shim` },
        (args) => ({
          contents: contentsByKey.get(args.path) ?? "",
          loader: "js",
        }),
      );
    },
  };

  await build({
    ...("entryPoint" in target
      ? { entryPoints: [target.entryPoint] }
      : {
          stdin: {
            contents: target.stdin.contents,
            resolveDir: target.stdin.resolveDir ?? frontendRoot,
            loader: "tsx" as const,
            sourcefile: target.stdin.sourcefile,
          },
        }),
    bundle: true,
    format: "esm",
    platform: "node",
    jsx: "automatic",
    // Prefer ESM builds: the default node resolution picks CJS bundles whose
    // `require` calls an ESM outfile cannot satisfy.
    mainFields: ["module", "main"],
    outfile,
    plugins: [shimPlugin],
    external: ["react", "react/jsx-runtime"],
    logLevel: "silent",
  });

  return (await import(pathToFileURL(outfile).href)) as Record<
    string,
    unknown
  >;
}
