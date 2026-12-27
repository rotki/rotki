import { useEventListener } from '@vueuse/core';
import { useI18n } from 'vue-i18n';
import { onBeforeRouteLeave } from 'vue-router';
import { useConfirm } from '@/modules/core/common/use-confirm';

export function useAnnualDraftGuard(dirty: () => boolean, calculating: () => boolean): void {
  const { t } = useI18n({ useScope: 'global' });
  const { ask } = useConfirm();

  onBeforeRouteLeave(async () => {
    if (!dirty())
      return true;
    const running = calculating();
    return await ask({
      message: running ? t('history.annual_close.leave_running') : t('history.annual_close.leave_message'),
      primaryAction: running ? t('common.actions.continue') : t('common.actions.discard'),
      title: t('history.annual_close.leave_title'),
    }) === 'confirm';
  });

  useEventListener(window, 'beforeunload', (event) => {
    if (dirty()) {
      event.preventDefault();
      event.returnValue = '';
    }
  });
}
