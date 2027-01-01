import type { useI18n } from 'vue-i18n';
import type { useRouter } from 'vue-router';
import type { NewDetectedToken } from '@/modules/assets/detection/types';
import type { MessageHandler } from '@/modules/core/messaging/interfaces';
import { NotificationGroup, NotificationKind, Severity } from '@rotki/common';
import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { useNewlyDetectedTokens } from '@/modules/assets/detection/use-newly-detected-tokens';
import { createStateWithNotificationHandler } from '@/modules/core/messaging/utils';
import { useNotificationsStore } from '@/modules/core/notifications/use-notifications-store';

export function createNewTokenDetectedHandler(
  t: ReturnType<typeof useI18n>['t'],
  router: ReturnType<typeof useRouter>,
): MessageHandler<NewDetectedToken> {
  const { addNewDetectedToken } = useNewlyDetectedTokens();
  const notificationsStore = useNotificationsStore();
  const { data: notifications } = storeToRefs(notificationsStore);

  return createStateWithNotificationHandler<NewDetectedToken, number>(
    async (data: NewDetectedToken) => {
      if (!await addNewDetectedToken(data))
        return 0;

      const existingNotification = get(notifications).find(
        ({ group }) => group === NotificationGroup.NEW_DETECTED_TOKENS,
      );
      return (existingNotification?.groupCount ?? 0) + 1;
    },
    async (data: NewDetectedToken, count: number) => {
      if (count === 0)
        return null;

      return {
        action: {
          action: async () => router.push({ name: '/asset-manager/more/newly-detected/' }),
          label: t('notification_messages.new_detected_token.action'),
        },
        kind: NotificationKind.ANNOUNCEMENT,
        group: NotificationGroup.NEW_DETECTED_TOKENS,
        groupCount: count,
        message: t(
          'notification_messages.new_detected_token.message',
          {
            count,
            identifier: data.tokenIdentifier,
          },
          count,
        ),
        severity: Severity.INFO,
        title: t('notification_messages.new_detected_token.title', count),
      };
    },
  );
}
