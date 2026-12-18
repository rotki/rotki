import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { allEvmChainsHandlers } from './handlers/all-evm-chains';
import { assetsHandlers } from './handlers/assets';
import { binanceSavingsHandlers } from './handlers/binance-savings';
import { historyEventCounterpartiesHandlers } from './handlers/history-event-counterparties';
import { historyEventProductsHandlers } from './handlers/history-event-products';
import { historyEventsHandlers } from './handlers/history-events';
import { historyTypeMappingHandlers } from './handlers/history-type-mappings';
import { infoHandlers } from './handlers/info';
import { nftsHandlers } from './handlers/nfts';
import { premiumHandlers } from './handlers/premium';
import { queriedAddressesHandlers } from './handlers/queried-addresses';
import { settingsHandlers } from './handlers/settings';
import { skippedExternalEventsHandlers } from './handlers/skipped-external-events';
import { stakingHandlers } from './handlers/staking';
import { supportedChainsHandlers } from './handlers/supported-chains';
import { taskSchedulerHandlers } from './handlers/task-scheduler';

/**
 * Answers every CORS preflight.
 *
 * @remarks
 * happy-dom sends a preflight before a cross-origin request with a body or custom headers, and msw 3
 * no longer answers it on its own. It has to match every origin, not only the backend: a preflight
 * for colibri or raw.githubusercontent.com that nothing answers goes to the real network.
 */
const preflightHandler = http.options('*', () => new HttpResponse(null, {
  headers: {
    'access-control-allow-headers': '*',
    'access-control-allow-methods': '*',
    'access-control-allow-origin': '*',
  },
  status: 204,
}));

const server = setupServer(
  preflightHandler,
  ...historyEventsHandlers,
  ...nftsHandlers,
  ...binanceSavingsHandlers,
  ...infoHandlers,
  ...supportedChainsHandlers,
  ...allEvmChainsHandlers,
  ...historyTypeMappingHandlers,
  ...historyEventCounterpartiesHandlers,
  ...historyEventProductsHandlers,
  ...stakingHandlers,
  ...premiumHandlers,
  ...queriedAddressesHandlers,
  ...settingsHandlers,
  ...skippedExternalEventsHandlers,
  ...assetsHandlers,
  ...taskSchedulerHandlers,
);

export { server };
