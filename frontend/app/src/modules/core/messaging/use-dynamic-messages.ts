import { checkIfDevelopment } from '@shared/utils';
import { createSharedComposable, isDefined, useSessionStorage } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { FetchError, ofetch } from 'ofetch';
import { computed } from 'vue';
import { camelCaseTransformer } from '@/modules/core/api/transformers';
import { logger } from '@/modules/core/common/logging/logging';
import { DashboardSchema, type VisibilityPeriod, WelcomeSchema } from '@/modules/core/messaging/dynamic-messages';
import { usePremium } from '@/modules/premium/use-premium';

export const serializer = {
  read: (v: any): any => (v ? JSON.parse(v) : null),
  write: (v: any): string => JSON.stringify(v),
};

/**
 * Shows the announcements rotki publishes remotely on the login screen and the dashboard.
 *
 * @remarks
 * Demo mode has none, not even those cached earlier in the session: they are time-limited and
 * would end up in documentation screenshots.
 */
export const useDynamicMessages = createSharedComposable(() => {
  const isDemoMode = import.meta.env.VITE_DEMO_MODE !== undefined;
  const branch = checkIfDevelopment() ? 'develop' : 'main';
  const welcomeMessages = useSessionStorage<WelcomeSchema | null>('rotki.messages.welcome', null, {
    serializer,
  });
  const dashboardMessages = useSessionStorage<DashboardSchema | null>('rotki.messages.dashboard', null, {
    serializer,
  });

  if (isDemoMode) {
    set(welcomeMessages, null);
    set(dashboardMessages, null);
  }

  const premium = usePremium();

  const welcomeHeader = computed(() => {
    if (!isDefined(welcomeMessages))
      return null;

    const { header, text } = get(welcomeMessages);

    return {
      header,
      text,
    };
  });

  const getValidMessages = <T extends { period: VisibilityPeriod }>(messages: T[]): T[] => {
    const now = Date.now() / 1000;

    return messages.filter(x => x.period.start <= now && x.period.end > now);
  };

  const getFirstValidMessage = <T extends { period: VisibilityPeriod }>(messages: T[]): T | null =>
    getValidMessages(messages)[0] ?? null;

  const welcomeMessage = computed(() => {
    if (!isDefined(welcomeMessages))
      return null;

    const { messages } = get(welcomeMessages);
    return getFirstValidMessage(messages);
  });

  const activeWelcomeMessages = computed(() => {
    if (!isDefined(welcomeMessages))
      return [];

    return getValidMessages(get(welcomeMessages).messages);
  });

  const activeDashboardMessages = computed(() => {
    if (!isDefined(dashboardMessages))
      return [];

    const isPremium = get(premium);
    const validMessages = getValidMessages(get(dashboardMessages));

    return validMessages.filter((message) => {
      if (message.target === 'free' && isPremium)
        return false;

      if (message.target === 'premium' && !isPremium)
        return false;

      return true;
    });
  });

  const getWelcomeData = async (): Promise<WelcomeSchema | null> => {
    try {
      const response = await ofetch<object>(
        `https://raw.githubusercontent.com/rotki/data/${branch}/messages/welcome.json`,
        { responseType: 'json' },
      );

      return WelcomeSchema.parse(camelCaseTransformer(response));
    }
    catch (error: unknown) {
      if (!(error instanceof FetchError))
        logger.error(error);

      return null;
    }
  };

  const getDashboardData = async (): Promise<DashboardSchema | null> => {
    try {
      const response = await ofetch<object>(
        `https://raw.githubusercontent.com/rotki/data/${branch}/messages/dashboard.json`,
        { responseType: 'json' },
      );
      return DashboardSchema.parse(camelCaseTransformer(response));
    }
    catch (error: unknown) {
      if (!(error instanceof FetchError))
        logger.error(error);

      return null;
    }
  };

  const fetchMessages = async (): Promise<void> => {
    if (isDemoMode)
      return;

    set(welcomeMessages, await getWelcomeData());
    set(dashboardMessages, await getDashboardData());
  };

  return {
    activeDashboardMessages,
    activeWelcomeMessages,
    fetchMessages,
    welcomeHeader,
    welcomeMessage,
  };
});
