import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { createMindRuntimeCompanion, stripMrIrFallback } from '../host/mind-runtime-companion/mind_runtime.mjs';

function startJsonServer(handler) {
  const srv = http.createServer((req, res) => {
    let raw = '';
    req.on('data', chunk => { raw += chunk; });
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
  return new Promise(resolve => {
    srv.listen(0, '127.0.0.1', () => {
      resolve({
        url: `http://127.0.0.1:${srv.address().port}`,
        close: () => new Promise(r => srv.close(r)),
      });
    });
  });
}

test('stripMrIrFallback removes trailing, multiline, and unclosed <mr_ir> tags without touching clean prose', () => {
  assert.equal(stripMrIrFallback('今天天气真好'), '今天天气真好');
  assert.equal(
    stripMrIrFallback('晚安呀～\n\n<mr_ir>{"schema_version":"semantic_ir_v1","units":[]}</mr_ir>\n'),
    '晚安呀～',
  );
  assert.equal(
    stripMrIrFallback('记下啦\n<mr_ir>{\n  "schema_version": "semantic_ir_v1",\n  "units": []\n}</mr_ir>'),
    '记下啦',
  );
  // Truncated / unclosed tag must never leak to user or .jsonl
  assert.equal(
    stripMrIrFallback('好呀，明天见\n<mr_ir>{"schema_version":"semantic_ir_v1","units":[{"quote":"明天'),
    '好呀，明天见',
  );
  assert.equal(stripMrIrFallback(null), '');
});

test('getStaticPromptContract caches in memory and beginTurn/commitTurn/abortTurn wire MR endpoints', async () => {
  const calls = [];
  const mr = await startJsonServer(({ method, url, headers, body }) => {
    calls.push({ method, url, auth: headers.authorization, body });
    if (method === 'GET' && url === '/v1/prompt-contract') {
      return {
        body: {
          schema_version: 'semantic_ir_v1',
          static_system_instruction: 'STATIC <mr_ir> CONTRACT',
          static_instruction_sha256: 'abc123def4567890',
        },
      };
    }
    if (method === 'POST' && url === '/v1/turns/begin') {
      return {
        body: {
          ok: true,
          agent_id: body.agent_id,
          interaction_id: 'ix-100',
          turn_id: 'turn-100',
          turn_context_block: '[MIND_CONTEXT] warm_and_engaged',
          static_instruction_sha256: 'abc123def4567890',
        },
      };
    }
    if (method === 'POST' && url === '/v1/turns/commit') {
      return {
        body: {
          ok: true,
          prose: '收到啦，周末去爬山！',
          affect_deltas: { 'agent.affect.excitement': 0.08 },
          memory_receipts: [{ id: 'mem-1', status: 'committed' }],
        },
      };
    }
    if (method === 'POST' && url === '/v1/turns/abort') {
      return { body: { ok: true } };
    }
    return { status: 404, body: { detail: 'not_found' } };
  });

  try {
    const companion = createMindRuntimeCompanion({
      mrUrl: mr.url,
      mrToken: 'mr-tok-1',
      agentId: 'companion',
    });

    // 1. Static prompt contract fetched once and memoized
    const c1 = await companion.getStaticPromptContract();
    const c2 = await companion.getStaticPromptContract();
    assert.deepEqual(c1, {
      staticSystemInstruction: 'STATIC <mr_ir> CONTRACT',
      staticInstructionSha256: 'abc123def4567890',
    });
    assert.deepEqual(c2, c1);
    assert.equal(calls.filter(c => c.url === '/v1/prompt-contract').length, 1);
    assert.equal(calls[0].auth, 'Bearer mr-tok-1');

    // 2. Reactive turn begin + commit
    const turn = await companion.beginTurn({
      message: '周末一起去爬山吧',
      channel: 'telegram',
      sessionId: 'tg-777',
      messageId: 'm-42',
    });
    assert.deepEqual(turn, {
      interactionId: 'ix-100',
      turnId: 'turn-100',
      turnContextBlock: '[MIND_CONTEXT] warm_and_engaged',
      staticInstructionSha256: 'abc123def4567890',
    });

    const committed = await companion.commitTurn({
      interactionId: turn.interactionId,
      rawBodyResponse: '收到啦，周末去爬山！\n<mr_ir>{"schema_version":"semantic_ir_v1","units":[]}</mr_ir>',
    });
    assert.equal(committed.ok, true);
    assert.equal(committed.prose, '收到啦，周末去爬山！');
    assert.deepEqual(committed.affectDeltas, { 'agent.affect.excitement': 0.08 });
    assert.deepEqual(committed.memoryReceipts, [{ id: 'mem-1', status: 'committed' }]);

    // 3. Abort turn
    const aborted = await companion.abortTurn({ interactionId: 'ix-101', reason: 'llm_timeout' });
    assert.deepEqual(aborted, { ok: true });
    const abortCall = calls.find(c => c.url === '/v1/turns/abort');
    assert.deepEqual(abortCall.body, {
      agent_id: 'companion',
      interaction_id: 'ix-101',
      reason: 'llm_timeout',
    });
  } finally {
    await mr.close();
  }
});

test('fail-soft degradation strips <mr_ir> locally when MR is down or interactionId is missing', async () => {
  // Bind and immediately close a local port to guarantee ECONNREFUSED
  const dead = await startJsonServer(() => ({ body: { ok: true } }));
  const deadUrl = dead.url;
  await dead.close();

  const companion = createMindRuntimeCompanion({
    mrUrl: deadUrl,
    mrToken: 'mr-tok',
    timeoutMs: 2000,
  });

  const contract = await companion.getStaticPromptContract();
  assert.deepEqual(contract, { staticSystemInstruction: '', staticInstructionSha256: '' });

  const beginRes = await companion.beginTurn({ message: '你好呀' });
  assert.deepEqual(beginRes, { interactionId: null, turnId: null, turnContextBlock: '' });

  // No interactionId -> local strip without HTTP call
  const rawWithIr = '我在这里呢～\n<mr_ir>{"schema_version":"semantic_ir_v1","units":[{"quote":"你好呀"}]}</mr_ir>';
  const commitNoId = await companion.commitTurn({ interactionId: null, rawBodyResponse: rawWithIr });
  assert.deepEqual(commitNoId, {
    ok: false,
    prose: '我在这里呢～',
    affectDeltas: {},
    memoryReceipts: [],
  });
  assert.equal(commitNoId.prose.includes('<mr_ir>'), false);

  // Even with interactionId when MR is unreachable -> local strip catches unclosed <mr_ir>
  const commitOffline = await companion.commitTurn({
    interactionId: 'ix-dead',
    rawBodyResponse: '刚刚有点走神\n<mr_ir>{"schema_version":"semantic_ir_v1"',
  });
  assert.deepEqual(commitOffline, {
    ok: false,
    prose: '刚刚有点走神',
    affectDeltas: {},
    memoryReceipts: [],
  });
  assert.equal(commitOffline.prose.includes('<mr_ir>'), false);

  const abortOffline = await companion.abortTurn({ interactionId: 'ix-dead' });
  assert.deepEqual(abortOffline, { ok: false });
});

test('runProactivePulse handles rewrite -> accept -> WorkBench enqueue full loop', async () => {
  const mrCalls = [];
  const wbCalls = [];
  let guardCount = 0;

  const mr = await startJsonServer(({ url, body }) => {
    mrCalls.push({ url, body });
    if (url === '/v1/ticks') {
      return {
        body: {
          ok: true,
          agent_id: 'companion',
          wake: {
            wake_id: 'wake-77',
            runtime_id: 'rt-1',
            intent_id: 'int-1',
            action_type: 'gentle_checkin',
            policy_decision_ref: 'pol-1',
            interaction_id: 'ix-p1',
            woken_at: '2026-12-09T09:00:00Z',
          },
          workbench_dedupe_key: 'mr-proactive:companion:wake-77',
        },
      };
    }
    if (url === '/v1/proactive/begin') {
      return {
        body: {
          ok: true,
          wake_id: body.wake.wake_id,
          interaction_id: body.wake.interaction_id,
          action_type: body.wake.action_type,
          status: 'active',
          turn_context_block: '[PROACTIVE_CTX] evening_rain',
        },
      };
    }
    if (url === '/v1/proactive/guard') {
      guardCount += 1;
      if (guardCount === 1) {
        return {
          body: {
            ok: false,
            wake_id: body.wake_id,
            disposition: 'rewrite',
            clean_prose: null,
            reason_codes: ['cliche_opener', 'too_formal'],
          },
        };
      }
      return {
        body: {
          ok: true,
          wake_id: body.wake_id,
          disposition: 'accept',
          clean_prose: '外面刚下了点小雨，你那边忙完没？',
          reason_codes: [],
        },
      };
    }
    return { status: 404, body: { detail: 'unexpected' } };
  });

  const wb = await startJsonServer(({ url, headers, body }) => {
    wbCalls.push({ url, auth: headers.authorization, body });
    return { body: { ok: true, result: { delivery_id: 'dlv-out-77', status: 'pending' } } };
  });

  try {
    const companion = createMindRuntimeCompanion({
      mrUrl: mr.url,
      mrToken: 'mr-secret',
      agentId: 'companion',
      workbenchUrl: wb.url,
      workbenchHostToken: 'wb-host-secret',
      workbenchWorkspace: 'work',
      ownerPrincipalId: 'owner',
    });

    const attempts = [];
    const out = await companion.runProactivePulse({
      generateProse: async args => {
        attempts.push(args);
        if (args.attempt === 1) return '您好，作为您的陪伴助手请问最近还好吗？';
        return '外面刚下了点小雨，你那边忙完没？';
      },
    });

    assert.equal(out.triggered, true);
    assert.equal(out.wakeId, 'wake-77');
    assert.equal(out.prose, '外面刚下了点小雨，你那边忙完没？');
    assert.equal(out.dedupeKey, 'mr-proactive:companion:wake-77');
    assert.deepEqual(out.delivery, { delivery_id: 'dlv-out-77', status: 'pending' });

    // Verify 2 generation attempts with violations forwarded on attempt 2
    assert.equal(attempts.length, 2);
    assert.deepEqual(attempts[0], {
      actionType: 'gentle_checkin',
      turnContextBlock: '[PROACTIVE_CTX] evening_rain',
      attempt: 1,
      violations: [],
    });
    assert.deepEqual(attempts[1], {
      actionType: 'gentle_checkin',
      turnContextBlock: '[PROACTIVE_CTX] evening_rain',
      attempt: 2,
      violations: ['cliche_opener', 'too_formal'],
    });

    // Verify WorkBench /v1/delivery/enqueue payload
    assert.equal(wbCalls.length, 1);
    assert.equal(wbCalls[0].url, '/v1/delivery/enqueue');
    assert.equal(wbCalls[0].auth, 'Bearer wb-host-secret');
    assert.deepEqual(wbCalls[0].body, {
      workspace_id: 'work',
      recipient_id: 'owner',
      channel: 'telegram',
      dedupe_key: 'mr-proactive:companion:wake-77',
      payload: {
        kind: 'mr_proactive',
        text: '外面刚下了点小雨，你那边忙完没？',
        mr_proactive: {
          agent_id: 'companion',
          wake_id: 'wake-77',
        },
      },
    });
    assert.equal(mrCalls.filter(c => c.url === '/v1/proactive/abort').length, 0);
  } finally {
    await mr.close();
    await wb.close();
  }
});

test('runProactivePulse aborts wake when rewrite is exhausted or WorkBench enqueue fails, and skips when no wake', async () => {
  const aborts = [];
  let mode = 'no_wake';

  const mr = await startJsonServer(({ url, body }) => {
    if (url === '/v1/ticks') {
      if (mode === 'no_wake') {
        return { body: { ok: true, agent_id: 'assistant', wake: null, workbench_dedupe_key: null } };
      }
      return {
        body: {
          ok: true,
          agent_id: 'assistant',
          wake: {
            wake_id: `wake-${mode}`,
            runtime_id: 'rt-1',
            intent_id: 'int-1',
            action_type: 'share_thought',
            policy_decision_ref: 'pol-1',
            interaction_id: 'ix-p2',
            woken_at: '2026-12-09T09:00:00Z',
          },
          workbench_dedupe_key: `mr-proactive:assistant:wake-${mode}`,
        },
      };
    }
    if (url === '/v1/proactive/begin') {
      return { body: { ok: true, wake_id: body.wake.wake_id, turn_context_block: '[CTX]' } };
    }
    if (url === '/v1/proactive/guard') {
      if (mode === 'rewrite_exhausted') {
        return { body: { ok: false, wake_id: body.wake_id, disposition: 'rewrite', clean_prose: null, reason_codes: ['still_generic'] } };
      }
      return { body: { ok: true, wake_id: body.wake_id, disposition: 'accept', clean_prose: '刚路过一家面包店闻到好香' } };
    }
    if (url === '/v1/proactive/abort') {
      aborts.push(body);
      return { body: { ok: true, status: 'aborted' } };
    }
    return { status: 404, body: {} };
  });

  const wbFailing = await startJsonServer(() => ({
    status: 503,
    body: { ok: false, error: { code: 'BUSY', message: 'db locked' } },
  }));

  try {
    const companion = createMindRuntimeCompanion({
      mrUrl: mr.url,
      workbenchUrl: wbFailing.url,
      workbenchHostToken: 'wb-tok',
    });

    // 1. No wake
    const r0 = await companion.runProactivePulse({ generateProse: async () => 'unused' });
    assert.equal(r0.triggered, false);
    assert.equal(r0.tick.wake, null);
    assert.equal(aborts.length, 0);

    // 2. Rewrite exhausted -> calls /v1/proactive/abort(guard_rewrite_exhausted)
    mode = 'rewrite_exhausted';
    const r1 = await companion.runProactivePulse({ generateProse: async () => '套话' });
    assert.equal(r1.triggered, false);
    assert.equal(r1.reason, 'guard_blocked');
    assert.deepEqual(aborts[0], {
      agent_id: 'assistant',
      wake_id: 'wake-rewrite_exhausted',
      reason: 'guard_rewrite_exhausted',
    });

    // 3. WorkBench enqueue fails -> calls /v1/proactive/abort(workbench_enqueue_failed)
    mode = 'wb_fail';
    const r2 = await companion.runProactivePulse({ generateProse: async () => '刚路过一家面包店闻到好香' });
    assert.equal(r2.triggered, false);
    assert.equal(r2.reason, 'workbench_enqueue_failed');
    assert.deepEqual(aborts[1], {
      agent_id: 'assistant',
      wake_id: 'wake-wb_fail',
      reason: 'workbench_enqueue_failed',
    });
  } finally {
    await mr.close();
    await wbFailing.close();
  }
});
