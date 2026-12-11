import type { LogService } from '@electron/main/log-service';
import { parseStarlingLine } from '@shared/starling/starling-log-line';

/**
 * Forward one starling stderr line to the electron log. A line with no level of its own is written
 * at the current level, so the level filter never drops it.
 */
export function forwardStarlingLine(logger: LogService, line: string): void {
  const { level, message } = parseStarlingLine(line);
  logger.write(level ?? logger.getLogLevel(), message);
}
