import { get, set } from '@vueuse/shared';
import { isPlainObject, pick } from 'es-toolkit';
import { computed, type ComputedRef, onWatcherCleanup, ref, type Ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { type FormApi, useForm } from '@/modules/core/form/use-form';
import { type FailureSlot, useFailureSlot } from '@/modules/shell/components/named-failure';
import { annualFormSchema, type AnnualFormState, annualFormState, annualPayload, type Draft, nextYear, outsideYear, usesParent } from './annual-form';
import { type AnnualDetail, type AnnualInputs, type AnnualSummary, validAnnualYear } from './types';

interface Options {
  draft: Draft;
  loadParent: (identifier: number) => Promise<AnnualDetail>;
  revisions: () => AnnualSummary[];
  calculating: () => boolean;
  uploadPending: () => boolean;
  calculate: (inputs: AnnualInputs) => Promise<AnnualDetail | undefined>;
  calculated: (detail: AnnualDetail) => void;
}

interface AnnualForm extends Pick<FormApi<AnnualFormState, AnnualInputs>, 'state' | 'dirty' | 'errorCount' | 'errors' | 'touch'> {
  busy: ComputedRef<boolean>;
  failure: FailureSlot['failure'];
  importConflict: ComputedRef<boolean>;
  selectedYear: ComputedRef<string>;
  onCalculate: () => Promise<void>;
}

/** Marshmallow nests row errors under list indices. The form addresses them by dotted paths. */
function fieldErrors(errors: Record<string, unknown>, mappingCount: number): Record<string, string[]> {
  const result: Record<string, string[]> = {};

  function collect(entries: Record<string, unknown>, prefix: string): void {
    for (const [key, value] of Object.entries(entries)) {
      const path = prefix + key;
      if (isPlainObject(value)) {
        collect(value, `${path}.`);
        continue;
      }

      const messages = (Array.isArray(value) ? value : [value]).filter(message => typeof message === 'string');
      const [group, index] = path.split('.');
      if (group === 'mappings' && Number(index) >= mappingCount)
        (result.mappingsCsv ??= []).push(...messages);
      else if (['principalProtocols', 'payments', 'kusama'].includes(group))
        (result[group] ??= []).push(...messages);
      else
        result[path] = messages;
    }
  }

  collect(errors, '');
  return result;
}

const openingFields = ['mappings', 'mappingsCsv', 'policy', 'poolCustody', 'principalProtocols', 'rules', 'samePoolSwap', 'threshold'] as const;

type OpeningSettings = Pick<AnnualFormState, typeof openingFields[number]>;

function openingSettings(parent: AnnualDetail, identifier: number, year: number): OpeningSettings {
  const seed = nextYear(parent);
  if (!seed || parent.identifier !== identifier || seed.inputs.year !== year)
    throw new Error('Invalid opening revision');

  return pick(annualFormState(seed), openingFields);
}

/** Keep edits with the opening they describe when switching away and back. */
function trackOpeningSettings(state: AnnualFormState, { draft, loadParent }: Options, onLoad: () => void, failed: (error: unknown) => void): Readonly<Ref<boolean>> {
  const loading = ref<boolean>(false);
  if (draft.sourceId !== undefined)
    return loading;

  const choices = new Map<number | undefined, OpeningSettings>();
  watch(() => usesParent(state.opening) ? state.parentId : undefined, async (next, previous) => {
    if (!get(loading))
      choices.set(previous, pick(state, openingFields));
    set(loading, false);

    const saved = choices.get(next);
    if (saved || next === undefined) {
      Object.assign(state, saved ?? pick(annualFormState({ inputs: { year: draft.inputs.year } }), openingFields));
      return;
    }

    let current = true;
    onWatcherCleanup(() => {
      current = false;
    });
    onLoad();
    set(loading, true);
    try {
      const parent = await loadParent(next);
      if (!current)
        return;

      Object.assign(state, openingSettings(parent, next, Number(state.year)));
      set(loading, false);
    }
    catch (error: unknown) {
      if (current) {
        state.parentId = undefined;
        if (!isRequestCancellation(error))
          failed(error);
      }
    }
  }, { flush: 'sync' });
  return loading;
}

export function useAnnualForm(options: Options): AnnualForm {
  const { t } = useI18n({ useScope: 'global' });
  const { clear, failure, report } = useFailureSlot();
  const { dirty, errorCount, errors, setServerErrors, state, submit, submitting, touch } = useForm<AnnualFormState, AnnualInputs>({
    initial: () => annualFormState(options.draft),
    schema: () => annualFormSchema(options.revisions()),
    transform: (state) => {
      const { inputs, sourceId } = options.draft;
      const detached = sourceId === undefined && inputs.parentId !== undefined && (!usesParent(state.opening) || state.parentId !== inputs.parentId);
      return annualPayload(state, detached ? { year: inputs.year } : inputs, sourceId);
    },
    submit: async (inputs) => {
      const revision = await options.calculate(inputs);
      if (revision)
        options.calculated(revision);
      return { success: !!revision };
    },
  });
  const loadingParent = trackOpeningSettings(state, options, clear, error => report(t('history.annual_close.load_failed'), error));
  const busy = computed<boolean>(() => get(loadingParent) || options.calculating() || get(submitting));
  const selectedYear = computed<string>(previous => validAnnualYear(state.year) ? state.year : previous ?? '');
  const importConflict = computed<boolean>(() => validAnnualYear(state.year)
    && (outsideYear(state.payments, Number(state.year)) || outsideYear(state.kusama, Number(state.year))));

  function handleError(error: unknown): void {
    const title = t('history.annual_close.calculation_failed');
    if (!(error instanceof ApiValidationError)) {
      report(title, error);
      return;
    }
    const validation = error.getValidationErrors(state);
    if (typeof validation === 'string') {
      report(title, validation || error);
      return;
    }
    const fields = fieldErrors(validation, state.mappings.length);
    setServerErrors(fields);
    const messages = ['mappings', 'prices', 'overrides', 'rules', 'settlements'].flatMap(field => fields[field] ?? []);
    if (messages.length > 0)
      report(title, messages.join(' '));
  }

  async function onCalculate(): Promise<void> {
    if (get(busy) || options.uploadPending() || get(importConflict))
      return;
    clear();
    setServerErrors({});
    try {
      await submit();
    }
    catch (error: unknown) {
      if (!isRequestCancellation(error))
        handleError(error);
    }
  }

  watch(selectedYear, () => {
    state.parentId = undefined;
  }, { flush: 'sync' });

  return { busy, dirty, errorCount, errors, failure, importConflict, selectedYear, onCalculate, state, touch };
}
