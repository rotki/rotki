import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { err, ok } from 'plainfp/result';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { RequestCancelledError } from '@/modules/core/api/request-queue/errors';
import { isRequestFailure, RequestFailed } from '@/modules/core/api/request-result';
import { createStatusError } from '@/modules/core/api/response-handlers';
import { IssueKind, IssueSeverity, IssueState } from '@/modules/history/data-issues/constants';
import { useDataIssues } from '@/modules/history/data-issues/use-data-issues';

const listIssues = vi.fn();
const getIssue = vi.fn();
const dismissIssue = vi.fn();
const reopenIssue = vi.fn();
const resolveIssueManually = vi.fn();
const retryAutoRemediation = vi.fn();

vi.mock('@/modules/history/data-issues/api/use-data-issues-api', () => ({
  useDataIssuesApi: (): Record<string, unknown> => ({
    dismissIssue,
    getIssue,
    listIssues,
    reopenIssue,
    resolveIssueManually,
    retryAutoRemediation,
  }),
}));

function createIssue(overrides: Partial<DataIssue> = {}): DataIssue {
  return {
    asset: 'ETH',
    autoRemediationAttempts: [],
    createdAt: 1710000100,
    eventIdentifier: null,
    groupIdentifier: null,
    id: 1,
    kind: IssueKind.NEGATIVE_BALANCE,
    location: 'ethereum',
    locationLabel: '0x0000000000000000000000000000000000000001',
    payload: {},
    protocol: null,
    resolvedAt: null,
    severity: IssueSeverity.WARNING,
    state: IssueState.OPEN,
    tsEnd: 1710000000,
    tsStart: 1710000000,
    ...overrides,
  };
}

describe('useDataIssues', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('should return the collection on a successful fetch', async () => {
    const collection = { data: [createIssue()], found: 1, limit: 10, total: 1 };
    listIssues.mockResolvedValue({ ok: true, value: collection });
    const { fetchData } = useDataIssues();

    const result = await fetchData({ limit: 10, offset: 0 });

    expect(result).toStrictEqual(ok(collection));
  });

  it('should carry the failure with its status for the table to show and file', async () => {
    const cause = createStatusError(500, 'generic', { message: 'boom' });
    listIssues.mockResolvedValue(err({ cause, message: 'generic', type: 'network' }));
    const { fetchData } = useDataIssues();

    const result = await fetchData({ limit: 10, offset: 0 });

    expect(result).toStrictEqual(err(RequestFailed({ cause, failureCause: 'unknown', message: 'boom', path: undefined, status: 500 })));
  });

  it('should carry a cancelled list request as cancelled, not failed', async () => {
    const cause = new RequestCancelledError('Request was cancelled');
    listIssues.mockResolvedValue(err({ cause, message: 'Request was cancelled', type: 'network' }));
    const { fetchData } = useDataIssues();

    const result = await fetchData({ limit: 10, offset: 0 });

    assert(!result.ok);
    expect(isRequestFailure(result.error)).toBe(false);
  });

  it('should resolve the payload to a plain value before querying', async () => {
    listIssues.mockResolvedValue({ ok: true, value: { data: [], found: 0, limit: 10, total: 0 } });
    const { fetchData } = useDataIssues();

    await fetchData(ref({ limit: 10, offset: 0 }));

    expect(listIssues).toHaveBeenCalledWith({ limit: 10, offset: 0 });
  });

  it('should forward unix-second period bounds unchanged to listIssues without scaling to milliseconds', async () => {
    listIssues.mockResolvedValue({ ok: true, value: { data: [], found: 0, limit: 10, total: 0 } });
    const { fetchData } = useDataIssues();

    await fetchData({ fromTimestamp: 1672531200, limit: 10, offset: 0, toTimestamp: 1704067199 });

    expect(listIssues).toHaveBeenLastCalledWith({
      fromTimestamp: 1672531200,
      limit: 10,
      offset: 0,
      toTimestamp: 1704067199,
    });

    await fetchData({ kind: IssueKind.MISSING_PRICE, limit: 10, offset: 0, toTimestamp: 1704067199 });

    expect(listIssues).toHaveBeenLastCalledWith({
      kind: IssueKind.MISSING_PRICE,
      limit: 10,
      offset: 0,
      toTimestamp: 1704067199,
    });
  });

  it('should return the updated issue on a successful dismiss', async () => {
    const updated = createIssue({ state: IssueState.DISMISSED });
    dismissIssue.mockResolvedValue(ok(updated));
    const { dismiss } = useDataIssues();

    const result = await dismiss(1);

    expect(dismissIssue).toHaveBeenCalledWith(1);
    expect(result).toStrictEqual(ok(updated));
  });

  it('should hand a failed dismiss back to the caller', async () => {
    const error = { cause: new Error('nope'), message: 'nope', type: 'conflict' } as const;
    dismissIssue.mockResolvedValue(err(error));
    const { dismiss } = useDataIssues();

    const result = await dismiss(1);

    expect(result).toStrictEqual(err(error));
  });

  it('should pass the note through when resolving manually', async () => {
    resolveIssueManually.mockResolvedValue(ok(createIssue({ state: IssueState.RESOLVED })));
    const { resolveManually } = useDataIssues();

    await resolveManually(3, 'fixed externally');

    expect(resolveIssueManually).toHaveBeenCalledWith(3, 'fixed externally');
  });

  it('should hand a failed retry back to the caller', async () => {
    const error = { cause: new Error('conflict'), message: 'conflict', type: 'conflict' } as const;
    retryAutoRemediation.mockResolvedValue(err(error));
    const { retry } = useDataIssues();

    const result = await retry(9);

    expect(retryAutoRemediation).toHaveBeenCalledWith(9);
    expect(result).toStrictEqual(err(error));
  });

  it('should fetch one issue independently of list filters', async () => {
    const issue = createIssue({ id: 42 });
    getIssue.mockResolvedValue({ ok: true, value: issue });
    const { fetchIssue } = useDataIssues();

    const result = await fetchIssue(42);

    expect(getIssue).toHaveBeenCalledWith(42);
    expect(result.issue).toStrictEqual(issue);
  });

  it('should return the read error for a missing issue', async () => {
    getIssue.mockResolvedValue({ error: { message: 'issue 42 not found', type: 'not-found' }, ok: false });
    const { fetchIssue } = useDataIssues();

    const result = await fetchIssue(42);

    expect(result.issue).toBeUndefined();
    expect(result.error).toBe('issue 42 not found');
  });
});
