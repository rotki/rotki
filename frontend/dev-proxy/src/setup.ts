import type { ServerResponse } from 'node:http';

export function applyCors(res: ServerResponse): void {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS, PUT, PATCH, DELETE');
  res.setHeader('Access-Control-Allow-Headers', 'X-Requested-With,content-type,X-Rotki-Client-Id');
  res.setHeader('Access-Control-Allow-Credentials', 'true');
}
