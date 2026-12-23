import type { ActionStatus } from '@/modules/core/common/action';
import type {
  AddTransactionHashPayload,
  RepullingEthStakingPayload,
  RepullingEthStakingResponse,
  RepullingExchangeEventsPayload,
  RepullingExchangeEventsResponse,
  RepullingTransactionPayload,
  RepullingTransactionResponse,
} from '@/modules/history/events/event-payloads';
import { Blockchain, toHumanReadable } from '@rotki/common';
import { createSharedComposable } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { isErr, map as mapResult, type Result } from 'plainfp/result';
import { useI18n } from 'vue-i18n';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { ApiValidationError, type ValidationErrors } from '@/modules/core/api/types/errors';
import { displayDateFormatter } from '@/modules/core/common/date-formatter';
import { logger } from '@/modules/core/common/logging/logging';
import { getErrorMessage, useNotifications } from '@/modules/core/notifications/use-notifications';
import { captureSession } from '@/modules/core/session/session-lifecycle';
import { isActionable, type TaskError } from '@/modules/core/tasks/task-result';
import { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import {
  repullEthStakingActivity,
  repullExchangeEventsActivity,
  repullTransactionsActivity,
} from '@/modules/history/events/tx/repulling.activity';
import { useHistoryTransactionDecoding } from '@/modules/history/events/tx/use-history-transaction-decoding';
import { useRefreshTransactions } from '@/modules/history/events/tx/use-refresh-transactions';
import { useSetting } from '@/modules/settings/use-setting';
import { useNativeTask } from '@/modules/task-center/use-native-task';

export interface RepullingTransactionResult extends RepullingTransactionResponse {
  /** Targeted re-pulls handle decoding here. Bulk re-pulls use the chain breakdown. */
  decoding?: 'complete' | 'pending' | 'unverified';
}

export const useHistoryTransactions = createSharedComposable(() => {
  const { t } = useI18n({ useScope: 'global' });
  const { notifyInfo } = useNotifications();
  const {
    addTransactionHash: addTransactionHashCaller,
    hasPendingTransactions,
    repullingEthStakingEvents: repullingEthStakingEventsCaller,
    repullingExchangeEvents: repullingExchangeEventsCaller,
    repullingTransactions: repullingTransactionsCaller,
  } = useHistoryEventsApi();

  const { submitTask } = useNativeTask();
  const dateDisplayFormat = useSetting('dateDisplayFormat');
  const { decodeAfterRefetch } = useHistoryTransactionDecoding();
  const { refreshTransactions } = useRefreshTransactions();

  const formatTimestamp = (seconds: number | undefined): string | undefined => {
    if (seconds === undefined)
      return undefined;

    return displayDateFormatter.format(new Date(seconds * 1000), get(dateDisplayFormat));
  };

  const addTransactionHash = async (payload: AddTransactionHashPayload): Promise<ActionStatus<ValidationErrors | string>> => {
    let success = false;
    let message: ValidationErrors | string = '';
    try {
      await addTransactionHashCaller(payload);
      success = true;
    }
    catch (error: unknown) {
      message = getErrorMessage(error);
      if (error instanceof ApiValidationError) {
        message = error.getValidationErrors(payload);
      }
    }

    return { message, success };
  };

  const buildDateRange = (fromTimestamp?: number, toTimestamp?: number): string => {
    const from = formatTimestamp(fromTimestamp);
    const to = formatTimestamp(toTimestamp);

    if (!to && !from)
      return '';

    // 0 = only from, 1 = only to, 2 = both
    let choice: number;
    if (from && to)
      choice = 2;
    else
      choice = from ? 0 : 1;
    return t('actions.date_range', { from, to }, choice);
  };

  async function verifyDecoding(payload: RepullingTransactionPayload): Promise<RepullingTransactionResult['decoding']> {
    try {
      return await hasPendingTransactions(payload) ? 'pending' : 'complete';
    }
    catch (error: unknown) {
      if (isRequestCancellation(error))
        return undefined;
      logger.error(error);
      return 'unverified';
    }
  }

  const repullingTransactions = async (payload: RepullingTransactionPayload): Promise<RepullingTransactionResult | undefined> => {
    const sameSession = captureSession();
    const dateRange = buildDateRange(payload.fromTimestamp, payload.toTimestamp);
    const messagePayload = {
      address: payload.address,
      chain: payload.chain ? toHumanReadable(payload.chain) : undefined,
      dateRange,
    };

    const isAddressSpecified = payload.address && payload.chain;

    const subtitle = isAddressSpecified
      ? t('actions.repulling_transaction.task.description', messagePayload)
      : t('actions.repulling_transaction.task.no_address_or_chain_transaction', messagePayload);

    const outcome = await submitTask<RepullingTransactionResponse>({
      id: repullTransactionsActivity.id(payload),
      kind: repullTransactionsActivity.kind,
      rerunnable: false,
      userStarted: true,
      run: async ({ runTask }): Promise<Result<RepullingTransactionResponse, TaskError>> =>
        runTask<RepullingTransactionResponse>(async () => repullingTransactionsCaller(payload)),
      subtitle,
      title: t('task_center.group.repulling'),
    });

    if (isErr(outcome)) {
      if (isActionable(outcome.error))
        logger.error(outcome.error.message);
      return undefined;
    }

    if (!sameSession())
      return undefined;
    return finishRepull(payload, outcome.value, sameSession);
  };

  async function finishRepull(
    payload: RepullingTransactionPayload,
    result: RepullingTransactionResponse,
    sameSession: () => boolean,
  ): Promise<RepullingTransactionResult | undefined> {
    if (!payload.chain || !payload.address || !(result.needsDecoding || result.newTransactionsCount > 0))
      return result;

    if (isErr(await decodeAfterRefetch(payload.chain)) || !sameSession())
      return undefined;

    if (payload.chain === Blockchain.SOLANA)
      return { ...result, decoding: 'complete' };

    const decoding = await verifyDecoding(payload);
    return decoding && sameSession() ? { ...result, decoding } : undefined;
  }

  const repullingExchangeEvents = async (payload: RepullingExchangeEventsPayload): Promise<boolean> => {
    const dateRange = buildDateRange(payload.fromTimestamp, payload.toTimestamp);
    const messagePayload = {
      dateRange,
      exchange: payload.label,
    };

    const subtitle = t('actions.repulling_exchange_events.task.description', messagePayload);

    const outcome = await submitTask<RepullingExchangeEventsResponse>({
      id: repullExchangeEventsActivity.id(payload),
      kind: repullExchangeEventsActivity.kind,
      rerunnable: false,
      userStarted: true,
      run: async ({ runTask }): Promise<Result<RepullingExchangeEventsResponse, TaskError>> => mapResult(
        await runTask<RepullingExchangeEventsResponse>(
          async () => repullingExchangeEventsCaller(payload),
        ),
        value => value,
      ),
      subtitle,
      title: t('task_center.group.repulling'),
    });

    if (!isErr(outcome)) {
      const { storedEvents } = outcome.value;
      notifyInfo(
        t('actions.repulling_exchange_events.task.title'),
        storedEvents ? t('actions.repulling_exchange_events.success.description', { length: storedEvents }) : t('actions.repulling_exchange_events.success.no_events_description'),
      );

      return storedEvents > 0;
    }
    if (isActionable(outcome.error))
      logger.error(outcome.error.message);
    return false;
  };

  const repullingEthStakingEvents = async (payload: RepullingEthStakingPayload): Promise<boolean> => {
    const dateRange = buildDateRange(payload.fromTimestamp, payload.toTimestamp);
    const messagePayload = {
      dateRange,
      entryType: toHumanReadable(payload.entryType),
    };

    const subtitle = t('actions.repulling_eth_staking.task.description', messagePayload);

    const outcome = await submitTask<RepullingEthStakingResponse>({
      id: repullEthStakingActivity.id(payload),
      kind: repullEthStakingActivity.kind,
      rerunnable: false,
      userStarted: true,
      run: async ({ runTask }): Promise<Result<RepullingEthStakingResponse, TaskError>> => mapResult(
        await runTask<RepullingEthStakingResponse>(
          async () => repullingEthStakingEventsCaller(payload),
        ),
        value => value,
      ),
      subtitle,
      title: t('task_center.group.repulling'),
    });

    if (!isErr(outcome)) {
      const { total, perValidator, perAddress } = outcome.value;

      const validatorDetails = Object.entries(perValidator)
        .map(([index, count]) => `  ${t('actions.repulling_eth_staking.success.validator_entry', { index, count })}`)
        .join('\n');

      const addressDetails = Object.entries(perAddress)
        .map(([address, count]) => `  ${t('actions.repulling_eth_staking.success.address_entry', { address, count })}`)
        .join('\n');

      const details = [
        validatorDetails ? `${t('actions.repulling_eth_staking.success.per_validator')}:\n${validatorDetails}` : '',
        addressDetails ? `${t('actions.repulling_eth_staking.success.per_address')}:\n${addressDetails}` : '',
      ].filter(Boolean).join('\n\n');

      notifyInfo(
        t('actions.repulling_eth_staking.task.title'),
        total
          ? `${t('actions.repulling_eth_staking.success.description', { ...messagePayload, count: total })}\n${details}`
          : t('actions.repulling_eth_staking.success.no_events_description', messagePayload),
      );

      return total > 0;
    }
    if (isActionable(outcome.error))
      logger.error(outcome.error.message);
    return false;
  };

  return {
    addTransactionHash,
    refreshTransactions,
    repullingEthStakingEvents,
    repullingExchangeEvents,
    repullingTransactions,
  };
});
