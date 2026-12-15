import { readFileSync } from 'node:fs';
import { parseArgs } from 'node:util';

function readReport(path) {
  return JSON.parse(readFileSync(path, 'utf8'));
}

// With one worker the gap since the previous test includes suite setup and teardown.
// Charge it to the next test so files with expensive beforeAll hooks get their share.
function* results(suite) {
  for (const spec of suite.specs ?? []) {
    for (const test of spec.tests) {
      for (const result of test.results) {
        if (result.status !== 'skipped')
          yield { file: spec.file, end: Date.parse(result.startTime) + result.duration };
      }
    }
  }
  for (const child of suite.suites ?? [])
    yield* results(child);
}

function durations(paths) {
  const times = new Map();
  for (const path of paths) {
    const report = readReport(path);
    let previous = Date.parse(report.stats.startTime);
    for (const { file, end } of [...results(report)].sort((a, b) => a.end - b.end)) {
      times.set(file, (times.get(file) ?? 0) + end - previous);
      previous = end;
    }
  }
  return Object.fromEntries([...times].sort().map(([file, ms]) => [file, Math.max(1, Math.round(ms / 1000))]));
}

function matrix(report, count) {
  // Always discover the current suite. Timings only influence placement, never selection.
  const files = [...new Set(report.suites.map(suite => suite.file))];
  if (!files.length || !Number.isInteger(count) || count < 1)
    throw new Error('Expected a non-empty Playwright report and a positive shard count');

  const weights = readReport(new URL('./e2e-durations.json', import.meta.url));
  const seconds = file => weights[file] ?? 30;
  const shards = Array.from({ length: Math.min(count, files.length) }, () => ({ files: [], seconds: 0 }));
  for (const file of files.sort((a, b) => seconds(b) - seconds(a))) {
    const shard = shards.reduce((a, b) => a.seconds <= b.seconds ? a : b);
    shard.files.push(file);
    shard.seconds += seconds(file);
  }
  return { include: shards.map(({ files }, i) => ({ shard: i + 1, files: files.join('\n') })) };
}

// Refresh from a successful run after downloading test-timings-shard-* with gh run download:
// node .github/scripts/e2e-shards.mjs --refresh test-timings-shard-*/results.json > .github/scripts/e2e-durations.json
const { values, positionals } = parseArgs({ options: { refresh: { type: 'boolean' } }, allowPositionals: true });
if (values.refresh)
  console.log(JSON.stringify(durations(positionals), null, 2));
else
  console.log(JSON.stringify(matrix(readReport(positionals[0]), Number(positionals[1]))));
