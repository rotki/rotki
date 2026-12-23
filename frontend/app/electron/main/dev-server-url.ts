import process from 'node:process';
import { app } from 'electron';

/**
 * The Vite dev server the renderer is loaded from, or undefined outside a dev run.
 *
 * @remarks
 * `scripts/serve.ts` puts it in the Electron process's environment. It is read at runtime rather
 * than baked in with `import.meta.env`, because every dev run of a checkout builds the main process
 * into the same `dist/`: a baked url sent each window to whichever instance built last. A packaged
 * app never loads a dev server, whatever its environment says.
 */
export function getDevServerUrl(packaged: boolean = app.isPackaged): string | undefined {
  if (packaged)
    return undefined;
  const url = process.env.VITE_DEV_SERVER_URL;
  // An empty value is no url, which `??` would let through.
  if (!url)
    return undefined;
  return url;
}
