import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createIdleMemorySleepHook, createProseGenerator } from '../host/mind-runtime-companion/daemon.mjs';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const DAEMON_PATH = path.join(REPO_ROOT, 'host', 'mind-runtime-companion', 'daemon.mjs');

function startJsonServer(handler) {
  const srv = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (chunk) => {
      raw += chunk;
    });
    req.on('end', () => {
      const body = raw ? JSON.parse(raw) : null;
      const result = handler({
        method: req.method,
        url: req.url,
        headers: req.headers,
        body,
      });
      const status = result?.status ?? 200;
      const payload = result?.body ?? { ok: true };
      res.writeHead(status, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(payload));
    });
  });
  return new Promise((resolve) => {
    srv.listen(0, '127.0.0.1', () => {
      resolve({
        url: `http://127.0.0.1:${srv.address().port}`,
        close: () => new Promise((r) => srv.close(r)),
      });
    });
  });
}

function runDaemonOnce(extraEnv) {
  const lockFile = path.join(
    os.tmpdir(),
    `wb-mr-companion-test-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}.lock`,
  );
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [DAEMON_PATH, '--once'], {
      cwd: REPO_ROOT,
      env: {
        ...process.env,
        WB_MR_COMPANION_LOCK: lockFile,
        MR_COMPANION_LLM_BASE_URL: '',
        MR_COMPANION_LLM_API_KEY: '',
        MR_COMPANION_LLM_MODEL: '',
        MR_COMPANION_TEMPLATE_FALLBACK: '0',
        ...extraEnv,
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (d) => {
      stdout += d.toString();
    });
    child.stderr.on('data', (d) => {
      stderr += d.toString();
    });
    child.on('error', reject);
    child.on('close', (code) => resolve({ code, stdout, stderr }));
  });
}

test('createProseGenerator rejects unconfigured LLM unless MR_COMPANION_TEMPLATE_FALLBACK=1 and never emits turnContextBlock', async () => {
  const secretCtx = '[PRIVATE_MR_CONTEXT] internal_state=curious; user_fact=secret_note_12345';
  const genStrict = createProseGenerator({});
  await assert.rejects(
    () => genStrict({ actionType: 'proactive_message', turnContextBlock: secretCtx }),
    /not configured/i,
  );

  const genFallback = createProseGenerator({ MR_COMPANION_TEMPLATE_FALLBACK: '1' });
  const prose = await genFallback({ actionType: 'proactive_message', turnContextBlock: secretCtx });
  assert.ok(prose.length > 0);
  assert.doesNotMatch(prose, /PRIVATE_MR_CONTEXT|secret_note_12345/);
});

test('daemon --once calls OpenAI /chat/completions, never leaks turnContextBlock, and exits 0', async () => {
  const secretCtx = '[PRIVATE_MR_CONTEXT] internal_state=warm; secret_token=never_leak_me';
  const seen = { llm: [], mr: [], wb: [] };

  const llm = await startJsonServer(({ method, url, headers, body }) => {
    seen.llm.push({ method, url, auth: headers.authorization, body });
    if (method === 'POST' && url === '/v1/chat/completions') {
      return {
        body: {
          choices: [{ message: { content: 'Hope your afternoon is going smoothly!' } }],
        },
      };
    }
    return { status: 404, body: { error: 'not_found' } };
  });

  const mr = await startJsonServer(({ method, url, body }) => {
    seen.mr.push({ method, url, body });
    if (method === 'POST' && url === '/v1/ticks') {
      return {
        body: {
          ok: true,
          wake: { wake_id: 'wake-llm-1', action_type: 'proactive_message' },
          workbench_dedupe_key: 'mr-proactive:assistant:wake-llm-1',
        },
      };
    }
    if (method === 'POST' && url === '/v1/proactive/begin') {
      return { body: { ok: true, turn_context_block: secretCtx } };
    }
    if (method === 'POST' && url === '/v1/proactive/guard') {
      return {
        body: { ok: true, disposition: 'accept', clean_prose: body.raw_body_response },
      };
    }
    return { status: 404, body: { detail: 'not_found' } };
  });

  const wb = await startJsonServer(({ method, url, body }) => {
    seen.wb.push({ method, url, body });
    if (method === 'POST' && url === '/v1/delivery/enqueue') {
      return { body: { ok: true, result: { delivery_id: 'dlv-llm-1' } } };
    }
    return { status: 404, body: { ok: false } };
  });

  try {
    const res = await runDaemonOnce({
      MR_HTTP_URL: mr.url,
      MR_HTTP_TOKEN: 'mr-tok',
      MR_AGENT_ID: 'assistant',
      WORKBENCH_URL: wb.url,
      WORKBENCH_HOST_TOKEN: 'wb-tok',
      MR_COMPANION_LLM_BASE_URL: `${llm.url}/v1`,
      MR_COMPANION_LLM_API_KEY: 'llm-key',
      MR_COMPANION_LLM_MODEL: 'gpt-4o-mini',
    });
    assert.equal(res.code, 0, res.stderr);
    assert.equal(seen.llm.length, 1);
    assert.equal(seen.llm[0].url, '/v1/chat/completions');
    assert.equal(seen.llm[0].auth, 'Bearer llm-key');
    assert.equal(seen.wb.length, 1);
    assert.equal(seen.wb[0].body.payload.text, 'Hope your afternoon is going smoothly!');
    assert.doesNotMatch(seen.wb[0].body.payload.text, /PRIVATE_MR_CONTEXT|never_leak_me/);
  } finally {
    await Promise.all([llm.close(), mr.close(), wb.close()]);
  }
});

test('daemon --once triggers /v1/proactive/abort and exits 1 when LLM is unconfigured without template fallback', async () => {
  const seenMr = [];
  const mr = await startJsonServer(({ method, url, body }) => {
    seenMr.push({ method, url, body });
    if (method === 'POST' && url === '/v1/ticks') {
      return { body: { ok: true, wake: { wake_id: 'wake-nollm-1', action_type: 'proactive_message' } } };
    }
    if (method === 'POST' && url === '/v1/proactive/begin') {
      return { body: { ok: true, turn_context_block: '[PRIVATE_MR_CONTEXT] never send me' } };
    }
    if (method === 'POST' && url === '/v1/proactive/abort') {
      return { body: { ok: true, status: 'aborted' } };
    }
    return { status: 404, body: { detail: 'not_found' } };
  });

  try {
    const res = await runDaemonOnce({
      MR_HTTP_URL: mr.url,
      MR_HTTP_TOKEN: 'mr-tok',
      MR_AGENT_ID: 'assistant',
      WORKBENCH_URL: 'http://127.0.0.1:1',
      WORKBENCH_HOST_TOKEN: 'wb-tok',
    });
    assert.equal(res.code, 1);
    const abortCall = seenMr.find((c) => c.url === '/v1/proactive/abort');
    assert.ok(abortCall, 'expected /v1/proactive/abort to be called');
    assert.equal(abortCall.body.wake_id, 'wake-nollm-1');
    assert.equal(abortCall.body.reason, 'generate_prose_failed');
  } finally {
    await mr.close();
  }
});

test('daemon --once exits 0 on quiet tick and exits 1 on unreachable MR_HTTP_URL', async () => {
  const mr = await startJsonServer(({ method, url }) => {
    if (method === 'POST' && url === '/v1/ticks') {
      return { body: { ok: true, wake: null } };
    }
    return { status: 404, body: { detail: 'not_found' } };
  });

  try {
    const okRes = await runDaemonOnce({
      MR_HTTP_URL: mr.url,
      MR_HTTP_TOKEN: 'mr-tok',
      MR_AGENT_ID: 'assistant',
      WORKBENCH_URL: 'http://127.0.0.1:8790',
      WORKBENCH_HOST_TOKEN: 'wb-tok',
    });
    assert.equal(okRes.code, 0, okRes.stderr);

    const badRes = await runDaemonOnce({
      MR_HTTP_URL: 'http://127.0.0.1:1',
      MR_HTTP_TOKEN: 'mr-tok',
      MR_AGENT_ID: 'assistant',
      WORKBENCH_URL: 'http://127.0.0.1:8790',
      WORKBENCH_HOST_TOKEN: 'wb-tok',
    });
    assert.equal(badRes.code, 1);
  } finally {
    await mr.close();
  }
});

test('createIdleMemorySleepHook respects mode/idle threshold/pending writes and logs non-fatal warnings on failure', async () => {
  // 1. No-op under legacy default mode
  const legacyHook = createIdleMemorySleepHook({ WORKBENCH_MRMEM_API_MODE: 'legacy' });
  legacyHook.noteWrite(1000);
  const legRes = await legacyHook.maybeRunIdleSleep(10_000_000);
  assert.equal(legRes.triggered, false);
  assert.equal(legRes.reason, 'mode_not_truespan_v41');

  // 2. Fires once after idle threshold when new writes exist under truespan_v41
  const calls = [];
  const warns = [];
  let failSleep = false;
  const mockFetch = async (url, opts) => {
    calls.push({ url, opts });
    if (failSleep) {
      return { ok: false, status: 503, json: async () => ({ error: 'sidecar_busy' }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: 'ok', healthy: true }) };
  };
  const mockLogger = { warn: (msg) => warns.push(msg) };

  const hook = createIdleMemorySleepHook(
    {
      WORKBENCH_MRMEM_API_MODE: 'truespan_v41',
      MRMEM_TRUESPAN_URL: 'http://127.0.0.1:8882',
      MRMEM_TOKEN: 'ts-tok',
      MR_SLEEP_IDLE_MS: '5000',
    },
    mockFetch,
    mockLogger,
  );

  // Zero writes -> does not trigger
  const r0 = await hook.maybeRunIdleSleep(10_000);
  assert.equal(r0.triggered, false);
  assert.equal(r0.reason, 'no_new_writes');

  // Write recorded at t=10000 -> too early at t=12000
  hook.noteWrite(10_000);
  const r1 = await hook.maybeRunIdleSleep(12_000);
  assert.equal(r1.triggered, false);
  assert.equal(r1.reason, 'not_idle_enough');

  // Idle >= 5000ms at t=16000 -> calls POST /v1/memory/sleep once and resets pendingWrites
  const r2 = await hook.maybeRunIdleSleep(16_000);
  assert.equal(r2.triggered, true);
  assert.equal(r2.ok, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, 'http://127.0.0.1:8882/v1/memory/sleep');
  assert.equal(calls[0].opts.headers.Authorization, 'Bearer ts-tok');
  const sentBody = JSON.parse(calls[0].opts.body);
  assert.equal(sentBody.user_id, 'work:work');
  assert.equal(sentBody.discover_tree_sops, true);

  // Subsequent idle tick without new writes does not re-fire
  const r3 = await hook.maybeRunIdleSleep(30_000);
  assert.equal(r3.triggered, false);
  assert.equal(r3.reason, 'no_new_writes');

  // Failure never throws and emits structured warning log
  failSleep = true;
  hook.noteWrite(31_000);
  const r4 = await hook.maybeRunIdleSleep(40_000);
  assert.equal(r4.triggered, true);
  assert.equal(r4.ok, false);
  assert.equal(warns.length, 1);
  const parsedWarn = JSON.parse(warns[0]);
  assert.equal(parsedWarn.level, 'warn');
  assert.equal(parsedWarn.event, 'mrmem_idle_sleep_failed');
});
