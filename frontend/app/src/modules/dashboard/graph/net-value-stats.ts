import { type BigNumber, Zero } from '@rotki/common';

export interface NetValueZoomRange {
  /** Inclusive start timestamp in seconds. */
  start: number;
  /** Inclusive end timestamp in seconds. */
  end: number;
}

export interface NetValueDeltaResult {
  startingValue: BigNumber;
  endValue: BigNumber;
  balanceDelta: BigNumber;
}

/** Use the size of the starting balance so reducing a debt shows an increase. */
export function netValueChangePercent({ balanceDelta, startingValue }: NetValueDeltaResult): string {
  const percent = balanceDelta.dividedBy(startingValue.abs()).multipliedBy(100);
  return percent.isFinite() ? percent.toFormat(2) : '-';
}

/**
 * The first snapshot in the range that is not zero, or undefined when there is none to measure
 * from.
 *
 * @remarks
 * Leading zeros are skipped because a portfolio reports zero for every point before its first
 * snapshot. Measuring a delta from one of those would report the whole balance as growth.
 *
 * The last point of the series is the live total, appended by the statistics store, so it is never
 * a baseline. Taking it as one when every snapshot is zero would compare the total with itself and
 * report "0.00 %" for a portfolio that has no history at all.
 */
function firstNonZero(data: BigNumber[], from: number, to: number): BigNumber | undefined {
  const lastSnapshot = Math.min(to, data.length - 2);
  if (from > lastSnapshot)
    return undefined;

  for (let i = from; i <= lastSnapshot; i++) {
    const value = data[i];
    if (value && !value.isZero())
      return value;
  }
  return undefined;
}

interface IndexRange {
  first: number;
  last: number;
}

function findWindowIndices(times: number[], zoom: NetValueZoomRange): IndexRange {
  let first = -1;
  let last = -1;
  for (const [i, t] of times.entries()) {
    if (t < zoom.start || t > zoom.end)
      continue;
    if (first === -1)
      first = i;
    last = i;
  }
  return { first, last };
}

function isFullRange(times: number[], zoom: NetValueZoomRange | undefined): boolean {
  if (!zoom)
    return true;
  const last = times.at(-1);
  return last !== undefined && zoom.start <= times[0] && zoom.end >= last;
}

/**
 * Without a zoom (or when zoom covers the full range) returns the legacy
 * delta: first non-zero datapoint vs live `totalNetWorth`. With a partial
 * zoom, both ends come from the visible window.
 *
 * Without a non-zero snapshot to start from, both the starting value and the delta are zero, so
 * the percentage reads as "no baseline" rather than as "no change".
 */
export function computeNetValueDelta(
  data: BigNumber[],
  times: number[],
  totalNetWorth: BigNumber,
  zoom?: NetValueZoomRange,
): NetValueDeltaResult {
  if (data.length === 0 || times.length === 0) {
    return { balanceDelta: Zero, endValue: Zero, startingValue: Zero };
  }

  if (!zoom || isFullRange(times, zoom)) {
    const startingValue = firstNonZero(data, 0, data.length - 1);
    if (!startingValue)
      return { balanceDelta: Zero, endValue: totalNetWorth, startingValue: Zero };
    const balanceDelta = totalNetWorth.minus(startingValue);
    return { balanceDelta, endValue: totalNetWorth, startingValue };
  }

  const { first, last } = findWindowIndices(times, zoom);
  if (first === -1) {
    return { balanceDelta: Zero, endValue: Zero, startingValue: Zero };
  }

  const endValue = data[last] ?? Zero;
  const startingValue = firstNonZero(data, first, last);
  if (!startingValue)
    return { balanceDelta: Zero, endValue, startingValue: Zero };
  const balanceDelta = endValue.minus(startingValue);
  return { balanceDelta, endValue, startingValue };
}
