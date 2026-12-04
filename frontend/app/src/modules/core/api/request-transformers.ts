import type { NonEmptyPropertiesOptions } from '@/modules/core/api/types';
import { CLIENT_ID_HEADER, getClientId } from '@/modules/core/api/client-id';
import { RequestTarget } from '@/modules/core/api/constants';
import { queryTransformer, snakeCaseTransformer } from '@/modules/core/api/transformers';
import { nonEmptyProperties } from '@/modules/core/common/data/data';

/**
 * BodyInit covers strings, blobs and streams as well as the plain objects the API is given. Only the
 * latter can have their keys renamed, so the others are recognised and passed through.
 */
function isPlainBody(
  body: BodyInit | Record<string, unknown> | null | undefined,
): body is Record<string, unknown> {
  return typeof body === 'object'
    && body !== null
    && !(body instanceof FormData)
    && !(body instanceof Blob)
    && !(body instanceof URLSearchParams)
    && !(body instanceof ReadableStream)
    && !(body instanceof ArrayBuffer)
    && !ArrayBuffer.isView(body);
}

export interface TransformOptions {
  skipSnakeCase?: boolean | string[];
  filterEmptyProperties?: true | NonEmptyPropertiesOptions;
}

/**
 * Transforms request body: filters empty properties and converts to snake_case.
 *
 * @remarks
 * Only a plain payload object is transformed. Every other `BodyInit`, a `FormData` or a `Blob`
 * among them, is passed through untouched, since neither filtering nor key renaming means
 * anything for it.
 */
export function transformRequestBody(
  body: BodyInit | Record<string, unknown> | null | undefined,
  options: TransformOptions,
): BodyInit | Record<string, unknown> | null | undefined {
  if (!isPlainBody(body))
    return body;

  let transformed = body;

  if (options.filterEmptyProperties) {
    const filterOptions = options.filterEmptyProperties === true ? {} : options.filterEmptyProperties;
    transformed = nonEmptyProperties(transformed, filterOptions);
  }

  if (options.skipSnakeCase !== true) {
    const skipKeys = Array.isArray(options.skipSnakeCase) ? options.skipSnakeCase : undefined;
    transformed = snakeCaseTransformer(transformed, skipKeys);
  }

  return transformed;
}

/**
 * Transforms query parameters: filters empty properties and converts to snake_case.
 */
export function transformRequestQuery(
  query: Record<string, unknown> | undefined,
  options: TransformOptions,
): Record<string, unknown> | undefined {
  if (!query)
    return undefined;

  let transformed = query;

  if (options.filterEmptyProperties) {
    const filterOptions = options.filterEmptyProperties === true ? {} : options.filterEmptyProperties;
    transformed = nonEmptyProperties(transformed, filterOptions);
  }

  if (options.skipSnakeCase !== true) {
    const skipKeys = Array.isArray(options.skipSnakeCase) ? options.skipSnakeCase : undefined;
    return queryTransformer(transformed, skipKeys);
  }

  // skipSnakeCase leaves both the keys and the values alone, so the bag is handed back as it is.
  return transformed;
}

/**
 * Adds this window's client id to a backend request's headers, so the backend scopes the async
 * tasks the request spawns or reads to this window.
 *
 * @remarks
 * Colibri has no async tasks, so its requests keep their headers as they are.
 */
export function transformRequestHeaders(
  headers: HeadersInit | undefined,
  target?: RequestTarget,
): HeadersInit | undefined {
  if (target === RequestTarget.COLIBRI)
    return headers;

  const merged = new Headers(headers);
  merged.set(CLIENT_ID_HEADER, getClientId());
  return merged;
}
