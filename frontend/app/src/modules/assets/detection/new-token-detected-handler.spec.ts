import type { Router } from 'vue-router';
import type { useNewlyDetectedTokensDb } from './use-newly-detected-tokens-db';
import { type NotificationData, NotificationGroup } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { createPinia, setActivePinia } from 'pinia';
import { describe, expect, it, vi } from 'vitest';
import { useI18n } from 'vue-i18n';
import { useNotificationsStore } from '@/modules/core/notifications/use-notifications-store';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { createNewTokenDetectedHandler } from './new-token-detected-handler';
import { NewDetectedToken } from './types';

const { addToken } = vi.hoisted(() => ({
  addToken: vi.fn<ReturnType<typeof useNewlyDetectedTokensDb>['addToken']>(),
}));

vi.mock('./use-newly-detected-tokens-db', () => ({
  useNewlyDetectedTokensDb: (): Pick<ReturnType<typeof useNewlyDetectedTokensDb>, 'addToken'> => ({ addToken }),
}));

describe('new token notifications', () => {
  it('should leave a pending group alone for a disabled NFT and extend it after opting in', async () => {
    setActivePinia(createPinia());
    const { t } = useI18n({ useScope: 'global' });
    const handler = createNewTokenDetectedHandler(t, createMock<Router>());
    useNotificationsStore().add([createMock<NotificationData>({
      group: NotificationGroup.NEW_DETECTED_TOKENS,
      groupCount: 2,
    })]);
    const token = NewDetectedToken.parse({ tokenIdentifier: 'eip155:100/erc1155:0x1234567890AbcdEF1234567890aBcdef12345678/7' });
    addToken.mockResolvedValue(true);

    expect(await handler.handle(token)).toBeNull();
    expect(addToken).not.toHaveBeenCalled();

    useSettingsRepo().updateFrontend({ notifyNewNfts: true });
    expect(await handler.handle(token)).toMatchObject({ groupCount: 3 });
    expect(addToken).toHaveBeenCalledExactlyOnceWith(token);
  });
});
