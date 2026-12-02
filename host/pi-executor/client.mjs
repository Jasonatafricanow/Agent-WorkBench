import { readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import path from 'node:path';

export function runtimeConfig() {
  const dir = process.env.PI_CODING_AGENT_DIR || path.join(homedir(), '.pi', 'agent');
  const file = process.env.WORKBENCH_EXECUTOR_CONFIG || path.join(dir, 'workbench-executor.json');
  return JSON.parse(readFileSync(file, 'utf8'));
}

export function executorClient({baseUrl, token}, transport = fetch) {
  const url = new URL(baseUrl);
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname))) {
    throw new Error('Use loopback HTTP or HTTPS for the WorkBench executor connection');
  }
  async function call(action, data = {}) {
    const response = await transport(new URL('v1/executor/' + action, url.href.replace(/\/?$/, '/')), {
      method: 'POST', redirect: 'error', signal: AbortSignal.timeout(12000),
      headers: {Authorization: 'Bearer ' + token, 'Content-Type': 'application/json'},
      body: JSON.stringify(data),
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error?.message || body.code || 'WorkBench HTTP ' + response.status);
    return body.result;
  }
  return {
    inbox: () => call('inbox'),
    claim: (assignment, key) => call('claim', {assignment_id: assignment, idempotency_key: key}),
    report: (assignment, key, text, final = false) => call('report', {
      assignment_id: assignment, idempotency_key: key, text, final,
    }),
  };
}
