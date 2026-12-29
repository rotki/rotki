import type { NetValue } from '@rotki/common';

export interface NetValueChartData extends NetValue {
  snapshotCount: number;
  /** Event history has no appended live point or editable snapshots. */
  historical?: boolean;
  /** A missing value leaves a gap. A balance of zero is a valid observation. */
  missingValues?: readonly boolean[];
  /** A snapshot uses a stand-in rate or a historical total covers only the priced assets. */
  estimated?: readonly boolean[];
  /**
   * Per estimated point, when the rate it was converted at was quoted, unix seconds; undefined
   * when it used today's rate.
   */
  rateTimes?: readonly (number | undefined)[];
}
