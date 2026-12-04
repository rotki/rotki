import { describe, expect, it } from 'vitest';
import { getClientId } from '@/modules/core/api/client-id';
import { RequestTarget } from '@/modules/core/api/constants';
import { transformRequestBody, transformRequestHeaders, transformRequestQuery } from './request-transformers';

describe('request-transformers', () => {
  describe('transformRequestBody', () => {
    it('should return null/undefined as-is', () => {
      expect(transformRequestBody(null, {})).toBeNull();
      expect(transformRequestBody(undefined, {})).toBeUndefined();
    });

    it('should return FormData as-is without transformation', () => {
      const formData = new FormData();
      formData.append('key', 'value');

      const result = transformRequestBody(formData, {});

      expect(result).toBe(formData);
    });

    it('should convert keys to snake_case by default', () => {
      const body = { userName: 'test', isActive: true };

      const result = transformRequestBody(body, {});

      expect(result).toEqual({ user_name: 'test', is_active: true });
    });

    it('should skip snake_case conversion when skipSnakeCase is true', () => {
      const body = { userName: 'test', isActive: true };

      const result = transformRequestBody(body, { skipSnakeCase: true });

      expect(result).toEqual({ userName: 'test', isActive: true });
    });

    it('should skip nested transformation for specified keys when skipSnakeCase is an array', () => {
      const body = {
        asyncQuery: true,
        upToVersion: 5,
        conflicts: {
          someAssetId: 'local',
          anotherAssetId: 'remote',
        },
      };

      const result = transformRequestBody(body, { skipSnakeCase: ['conflicts'] });

      expect(result).toEqual({
        async_query: true,
        up_to_version: 5,
        conflicts: {
          someAssetId: 'local',
          anotherAssetId: 'remote',
        },
      });
    });

    it('should filter empty properties when filterEmptyProperties is true', () => {
      const body = { userName: 'test', emptyField: null, undefinedField: undefined };

      const result = transformRequestBody(body, { filterEmptyProperties: true });

      expect(result).toEqual({ user_name: 'test' });
    });

    it('should filter empty properties with custom options', () => {
      const body = { userName: 'test', emptyString: '', keepThis: null };

      const result = transformRequestBody(body, {
        filterEmptyProperties: { removeEmptyString: true, alwaysPickKeys: ['keepThis'] },
      });

      expect(result).toEqual({ user_name: 'test', keep_this: null });
    });

    it('should apply both filtering and snake_case conversion', () => {
      const body = { firstName: 'John', lastName: null, middleName: undefined };

      const result = transformRequestBody(body, { filterEmptyProperties: true });

      expect(result).toEqual({ first_name: 'John' });
    });

    it('should handle nested objects', () => {
      const body = { userData: { firstName: 'John', lastName: 'Doe' } };

      const result = transformRequestBody(body, {});

      expect(result).toEqual({ user_data: { first_name: 'John', last_name: 'Doe' } });
    });

    it('should handle arrays in body', () => {
      const body = { userIds: [1, 2, 3], tagNames: ['one', 'two'] };

      const result = transformRequestBody(body, {});

      expect(result).toEqual({ user_ids: [1, 2, 3], tag_names: ['one', 'two'] });
    });
  });

  describe('transformRequestQuery', () => {
    it('should return undefined for undefined input', () => {
      const result = transformRequestQuery(undefined, {});

      expect(result).toBeUndefined();
    });

    it('should convert keys to snake_case by default', () => {
      const query = { pageSize: 10, sortOrder: 'asc' };

      const result = transformRequestQuery(query, {});

      expect(result).toEqual({ page_size: 10, sort_order: 'asc' });
    });

    it('should skip snake_case conversion when skipSnakeCase is true', () => {
      const query = { pageSize: 10, sortOrder: 'asc' };

      const result = transformRequestQuery(query, { skipSnakeCase: true });

      expect(result).toEqual({ pageSize: 10, sortOrder: 'asc' });
    });

    it('should skip nested transformation for specified keys when skipSnakeCase is an array', () => {
      const query = {
        pageSize: 10,
        filterData: { nestedKey: 'value' },
      };

      const result = transformRequestQuery(query, { skipSnakeCase: ['filterData'] });

      expect(result).toEqual({
        page_size: 10,
        filter_data: JSON.stringify({ nestedKey: 'value' }),
      });
    });

    it('should filter empty properties when filterEmptyProperties is true', () => {
      const query = { page: 1, filter: null, search: undefined };

      const result = transformRequestQuery(query, { filterEmptyProperties: true });

      expect(result).toEqual({ page: 1 });
    });

    it('should filter empty strings when removeEmptyString is set', () => {
      const query = { page: 1, search: '', filter: 'active' };

      const result = transformRequestQuery(query, {
        filterEmptyProperties: { removeEmptyString: true },
      });

      expect(result).toEqual({ page: 1, filter: 'active' });
    });

    it('should keep an empty alwaysPickKeys value while still dropping null ones', () => {
      const query = { page: 1, required: '', optional: null };

      const result = transformRequestQuery(query, {
        filterEmptyProperties: { alwaysPickKeys: ['required'] },
      });

      expect(result).toEqual({ page: 1, required: '' });
    });

    it('should keep boolean values as booleans', () => {
      const query = { isActive: true, isDeleted: false };

      const result = transformRequestQuery(query, {});

      expect(result).toEqual({ is_active: true, is_deleted: false });
    });

    it('should keep numeric values as numbers, including 0', () => {
      const query = { limit: 100, offset: 0 };

      const result = transformRequestQuery(query, {});

      expect(result).toEqual({ limit: 100, offset: 0 });
    });
  });

  describe('transformRequestHeaders', () => {
    it('should add the window client id to a backend request', () => {
      const headers = new Headers(transformRequestHeaders(undefined));

      expect(headers.get('X-Rotki-Client-Id')).toBe(getClientId());
    });

    it('should keep the headers the request already carries', () => {
      const headers = new Headers(transformRequestHeaders({ 'Content-Type': 'application/json' }, RequestTarget.CORE));

      expect(headers.get('Content-Type')).toBe('application/json');
      expect(headers.get('X-Rotki-Client-Id')).toBe(getClientId());
    });

    it('should leave a colibri request without the client id', () => {
      const original = { Accept: 'application/json' };

      expect(transformRequestHeaders(original, RequestTarget.COLIBRI)).toBe(original);
    });
  });
});
