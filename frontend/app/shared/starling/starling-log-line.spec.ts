import { describe, expect, it } from 'vitest';
import { LogLevel } from '../log-level';
import { parseStarlingLine } from './starling-log-line';

describe('parseStarlingLine', () => {
  it('should read the level and drop the timestamp of a starling line', () => {
    const line = '2026-12-11T10:40:10.467424Z [starling]  WARN starling_proxy: slow upstream';
    expect(parseStarlingLine(line)).toStrictEqual({
      level: LogLevel.WARNING,
      message: '[starling] starling_proxy: slow upstream',
    });
  });

  it('should keep a colibri line marked as colibri', () => {
    const line = '2026-12-11T10:40:12.001Z [colibri]  ERROR colibri::api: bind failed';
    expect(parseStarlingLine(line)).toStrictEqual({
      level: LogLevel.ERROR,
      message: '[colibri] colibri::api: bind failed',
    });
  });

  it('should mark an untagged tracing line as starling', () => {
    expect(parseStarlingLine('2026-12-11T10:00:00.123Z  INFO starling: ready')).toStrictEqual({
      level: LogLevel.INFO,
      message: '[starling] starling: ready',
    });
  });

  it('should strip ANSI coloring before matching', () => {
    const esc = String.fromCharCode(27);
    const line = `${esc}[2m2026-12-11T10:00:00Z${esc}[0m [starling] ${esc}[32m INFO${esc}[0m starling: ready`;
    expect(parseStarlingLine(line)).toStrictEqual({ level: LogLevel.INFO, message: '[starling] starling: ready' });
  });

  it('should leave the level unset for an inherited backend line', () => {
    expect(parseStarlingLine('Traceback (most recent call last):')).toStrictEqual({
      level: undefined,
      message: '[starling] Traceback (most recent call last):',
    });
  });
});
