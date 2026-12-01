import type { AssetIconRing } from '@/modules/shell/components/asset-icon-display';
import { isPotentialSpam, type SpamAssessment } from './use-spam-assessments';
import { useSpamTokenTrust } from './use-spam-token-trust';

/** How an asset cell marks spam: the icon ring, and whether the label says "Spam" or "Likely spam". */
export interface SpamMarker {
  ring: AssetIconRing;
  marked: boolean;
}

interface UseSpamMarkerReturn {
  spamMarker: (asset: string, assessment?: SpamAssessment) => SpamMarker | undefined;
}

/**
 * Picks the spam marker for an asset cell.
 *
 * @remarks
 * A token already marked as spam is decided: it rings red and says "Spam", whatever the model
 * thinks. Otherwise a flagged estimate on an untrusted token rings amber and says "Likely spam".
 * Anything else gets no marker, so unflagged rows stay quiet.
 */
export function useSpamMarker(): UseSpamMarkerReturn {
  const { isMarkedAsSpam, isTrustedForSpamDisplay } = useSpamTokenTrust();

  function spamMarker(asset: string, assessment?: SpamAssessment): SpamMarker | undefined {
    if (isMarkedAsSpam(asset))
      return { marked: true, ring: 'error' };
    if (!isTrustedForSpamDisplay(asset) && isPotentialSpam(assessment))
      return { marked: false, ring: 'warning' };
    return undefined;
  }

  return { spamMarker };
}
