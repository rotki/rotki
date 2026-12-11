import path from 'node:path';
import { sessionLogName } from './session-log-name';

/**
 * A PEP 440 development segment, as nightlies carry it: `1.44.4.dev20261211` from the dev-builds
 * workflow, `1.44.4.dev12+gabc1234` from setuptools-scm. A release tag (`1.44.4`, `v1.44.4`) has
 * none.
 */
const DEV_SEGMENT = /\.dev\d*(?:\+|$)/;

export interface BuildIdentity {
  /** Whether this is an installed build rather than a run from source. */
  packaged: boolean;
  /** The version the build was made for, as packaging passes it in `ROTKI_VERSION`. */
  version: string;
}

/**
 * Core's `is_production()` rule, so Electron and core agree on which side of a split a build is
 * on: anything run from source, and any packaged build whose version has a dev segment, is a
 * develop build. Only a packaged release is production.
 */
export function isDevelopBuild({ packaged, version }: BuildIdentity): boolean {
  return !packaged || DEV_SEGMENT.test(version);
}

/**
 * Where a develop build keeps Electron's own state (localStorage with the saved backend options,
 * `app.config.json`, the saved passwords), inside the release's folder as `develop_logs` is.
 */
const DEVELOP_USER_DATA_DIR = 'develop_userdata';

/**
 * The Electron `userData` folder for a build, given the release's (Electron's default). A develop
 * build gets its own so it never reads a release's saved data or log directory, passwords or
 * settings, and never writes over them; production keeps the default.
 */
export function userDataPath(develop: boolean, releaseUserData: string): string {
  return develop ? path.join(releaseUserData, DEVELOP_USER_DATA_DIR) : releaseUserData;
}

const PRODUCTION_LOG_DIR = 'logs';
/**
 * A develop build keeps its logs apart from an installed release, the way core keeps its data in
 * `develop_data` instead of `data`, so the two never write to or rotate each other's files.
 */
const DEVELOP_LOG_DIR = 'develop_logs';

export interface LogLayout {
  /** The folder under `<appData>/rotki` that holds the logs. */
  directoryName: string;
  /** The name `filename` is written under. */
  filename: string;
}

/**
 * Where a build writes `filename`. Production keeps the plain name in `logs`. A develop build
 * uses `develop_logs` and gives each session its own file, named after its start time the way
 * core names `rotkehlchen.log` outside production, so the two sort together.
 */
export function logLayout(develop: boolean, filename: string, startedAt: Date = new Date()): LogLayout {
  if (!develop)
    return { directoryName: PRODUCTION_LOG_DIR, filename };
  return { directoryName: DEVELOP_LOG_DIR, filename: sessionLogName(filename, startedAt) };
}
