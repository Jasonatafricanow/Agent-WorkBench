// Cache-friendly Mind-Runtime bridge for Xiyue (Pi Agent companion on NAS):
// - Pulls the static <mr_ir> prompt contract once and caches it in memory for prefix-cache stability.
// - Per-turn begin/commit/abort stay fail-soft and always strip <mr_ir> locally if Mind-Runtime is unreachable.
// - 20-minute proactive pulse chains /v1/ticks -> /v1/proactive/begin -> host draft -> /v1/proactive/guard
//   (with one rewrite retry) -> WorkBench /v1/delivery/enqueue, aborting cleanly on any terminal failure.

const TRAILING_MR_IR_RE = /\s*<mr_ir>[\s\S]*?<\/mr_ir>\s*$/;
const ANY_MR_IR_RE = /\s*<mr_ir>[\s\S]*?<\/mr_ir>/g;

/**
 * Deterministically strip trailing (or stray/unclosed) <mr_ir>...</mr_ir> blocks from Body LLM output.
 * Mirrors Mind-Runtime's extract_body_ir rules so raw <mr_ir> tags never leak to users or .jsonl logs
 * even when Mind-Runtime is restarting, timed out, or offline.
 */
export function stripMrIrFallback(rawText) {
  const input = String(rawText ?? '');
  if (!input.includes('<mr_ir>')) return input;
  let text = input.replace(TRAILING_MR_IR_RE, '').trimEnd();
  if (text.includes('<mr_ir>')) {
    text = text.replace(ANY_MR_IR_RE, '').trimEnd();
  }
  const openIdx = text.lastIndexOf('<mr_ir>');
  if (openIdx >= 0) {
    text = text.slice(0, openIdx).trimEnd();
  }
  return text;
}

function normalizeUrl(raw) {
  return String(raw || '').trim().replace(/\/+$/, '');
}

/**
 * Create a zero-dependency Node ESM companion bridge connecting Pi Agent, Mind-Runtime, and WorkBench.
 */
export function createMindRuntimeCompanion(options = {}) {
  const env = options.env || process.env;
  const mrUrl = normalizeUrl(options.mrUrl ?? env.MR_HTTP_URL ?? '');
  const mrToken = String(options.mrToken ?? env.MR_HTTP_TOKEN ?? '').trim();
  const agentId = String(options.agentId ?? env.MR_AGENT_ID ?? 'xiyue').trim() || 'xiyue';
  const workbenchUrl = normalizeUrl(options.workbenchUrl ?? env.WORKBENCH_URL ?? 'http://127.0.0.1:8790');
  const workbenchHostToken = String(options.workbenchHostToken ?? env.WORKBENCH_HOST_TOKEN ?? '').trim();
  const workbenchWorkspace = String(options.workbenchWorkspace ?? env.WORKBENCH_WORKSPACE ?? 'work').trim() || 'work';
  const ownerPrincipalId = String(options.ownerPrincipalId ?? env.WORKBENCH_OWNER_PRINCIPAL_ID ?? 'owner').trim() || 'owner';
  const timeoutMs = Number.isFinite(options.timeoutMs) && options.timeoutMs > 0 ? options.timeoutMs : 15000;
  const fetchFn = options.fetch || globalThis.fetch;

  let cachedStaticContract = null;

  async function mrCall(method, path, body = undefined) {
    if (!mrUrl) {
      throw Object.assign(new Error('MR_HTTP_URL is not configured'), { code: 'MR_DISABLED' });
    }
    const headers = {};
    if (mrToken) headers.Authorization = `Bearer ${mrToken}`;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const response = await fetchFn(mrUrl + path, {
      method,
      redirect: 'error',
      signal: AbortSignal.timeout(timeoutMs),
      headers,
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = typeof data?.detail === 'string'
        ? data.detail
        : (data?.detail ? JSON.stringify(data.detail) : `HTTP ${response.status}`);
      throw Object.assign(new Error(detail), { status: response.status, data });
    }
    return data;
  }

  async function wbEnqueue(body) {
    if (!workbenchUrl) {
      throw Object.assign(new Error('WORKBENCH_URL is not configured'), { code: 'WORKBENCH_DISABLED' });
    }
    if (!workbenchHostToken) {
      throw Object.assign(new Error('WORKBENCH_HOST_TOKEN is not configured'), { code: 'WORKBENCH_NO_TOKEN' });
    }
    const response = await fetchFn(workbenchUrl + '/v1/delivery/enqueue', {
      method: 'POST',
      redirect: 'error',
      signal: AbortSignal.timeout(timeoutMs),
      headers: {
        Authorization: `Bearer ${workbenchHostToken}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ workspace_id: workbenchWorkspace, ...body }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.ok === false) {
      const errObj = data?.error || {};
      throw Object.assign(new Error(errObj.message || `HTTP ${response.status}`), {
        status: response.status,
        code: errObj.code || `HTTP_${response.status}`,
        details: errObj,
      });
    }
    return data.result ?? data;
  }

  async function abortProactiveQuietly(wakeId, reason) {
    if (!mrUrl || !wakeId) return;
    try {
      await mrCall('POST', '/v1/proactive/abort', {
        agent_id: agentId,
        wake_id: String(wakeId),
        reason: String(reason || 'host_abort'),
      });
    } catch {
      // Fail-soft: never mask the primary proactive pulse outcome.
    }
  }

  return {
    ready: Boolean(mrUrl),
    agentId,

    /**
     * Fetch GET /v1/prompt-contract once and memoize in memory for static system prompt assembly.
     */
    async getStaticPromptContract() {
      if (cachedStaticContract) return cachedStaticContract;
      if (!mrUrl) return { staticSystemInstruction: '', staticInstructionSha256: '' };
      try {
        const res = await mrCall('GET', '/v1/prompt-contract');
        const contract = {
          staticSystemInstruction: String(res?.static_system_instruction ?? ''),
          staticInstructionSha256: String(res?.static_instruction_sha256 ?? ''),
        };
        if (contract.staticSystemInstruction) {
          cachedStaticContract = contract;
        }
        return contract;
      } catch {
        return { staticSystemInstruction: '', staticInstructionSha256: '' };
      }
    },

    /**
     * Begin a reactive turn via POST /v1/turns/begin; fail-soft so chat continues even if MR is offline.
     */
    async beginTurn({ message, channel = 'telegram', sessionId = 'default', messageId = '', occurredAt } = {}) {
      const text = String(message ?? '');
      if (!mrUrl || !text.trim()) {
        return { interactionId: null, turnId: null, turnContextBlock: '' };
      }
      const payload = {
        agent_id: agentId,
        message: text,
        channel: String(channel || 'telegram'),
        session_id: String(sessionId || 'default'),
        message_id: String(messageId || ''),
      };
      if (occurredAt !== undefined && occurredAt !== null && String(occurredAt).trim()) {
        payload.occurred_at = occurredAt instanceof Date ? occurredAt.toISOString() : String(occurredAt);
      }
      try {
        const res = await mrCall('POST', '/v1/turns/begin', payload);
        if (res?.ok === false || !res?.interaction_id) {
          return { interactionId: null, turnId: null, turnContextBlock: '' };
        }
        return {
          interactionId: String(res.interaction_id),
          turnId: res.turn_id != null ? String(res.turn_id) : null,
          turnContextBlock: String(res.turn_context_block ?? ''),
          staticInstructionSha256: String(res.static_instruction_sha256 ?? ''),
        };
      } catch {
        return { interactionId: null, turnId: null, turnContextBlock: '' };
      }
    },

    /**
     * Commit a turn via POST /v1/turns/commit, stripping <mr_ir> and triggering MR bookkeeping.
     * Falls back to stripMrIrFallback whenever interactionId is missing or MR fails.
     */
    async commitTurn({ interactionId, rawBodyResponse } = {}) {
      const fallbackProse = stripMrIrFallback(rawBodyResponse);
      if (!interactionId || !mrUrl) {
        return {
          ok: false,
          prose: fallbackProse,
          affectDeltas: {},
          memoryReceipts: [],
        };
      }
      try {
        const res = await mrCall('POST', '/v1/turns/commit', {
          agent_id: agentId,
          interaction_id: String(interactionId),
          raw_body_response: String(rawBodyResponse ?? ''),
        });
        const rawProse = typeof res?.prose === 'string' ? res.prose : fallbackProse;
        const cleanProse = rawProse.includes('<mr_ir>') ? stripMrIrFallback(rawProse) : rawProse;
        return {
          ok: Boolean(res?.ok),
          prose: cleanProse,
          affectDeltas: res?.affect_deltas && typeof res.affect_deltas === 'object' ? res.affect_deltas : {},
          memoryReceipts: Array.isArray(res?.memory_receipts) ? res.memory_receipts : [],
        };
      } catch {
        return {
          ok: false,
          prose: fallbackProse,
          affectDeltas: {},
          memoryReceipts: [],
        };
      }
    },

    /**
     * Fail-soft abort of an active reactive turn via POST /v1/turns/abort.
     */
    async abortTurn({ interactionId, reason = 'host_abort' } = {}) {
      if (!interactionId || !mrUrl) return { ok: false };
      try {
        const res = await mrCall('POST', '/v1/turns/abort', {
          agent_id: agentId,
          interaction_id: String(interactionId),
          reason: String(reason || 'host_abort'),
        });
        return { ok: Boolean(res?.ok) };
      } catch {
        return { ok: false };
      }
    },

    /**
     * Periodic (e.g. 20-min) proactive pulse:
     * /v1/ticks -> /v1/proactive/begin -> generateProse -> /v1/proactive/guard (max 1 rewrite)
     * -> WorkBench /v1/delivery/enqueue (with abort fallback on guard exhaustion or enqueue error).
     */
    async runProactivePulse({ generateProse, recipientId, now } = {}) {
      if (!mrUrl) return { triggered: false, reason: 'mr_disabled' };
      if (typeof generateProse !== 'function') {
        throw new TypeError('generateProse must be a function');
      }

      let tick;
      try {
        const tickBody = { agent_id: agentId };
        if (now !== undefined && now !== null && String(now).trim()) {
          tickBody.now = now instanceof Date ? now.toISOString() : String(now);
        }
        tick = await mrCall('POST', '/v1/ticks', tickBody);
      } catch (err) {
        return { triggered: false, reason: 'tick_failed', error: String(err?.message || err) };
      }

      if (!tick?.wake) {
        return { triggered: false, tick };
      }

      const wake = tick.wake;
      const wakeId = wake.wake_id;
      let beginRes;
      try {
        beginRes = await mrCall('POST', '/v1/proactive/begin', {
          agent_id: agentId,
          wake,
        });
      } catch (err) {
        return {
          triggered: false,
          reason: 'proactive_begin_failed',
          wakeId,
          tick,
          error: String(err?.message || err),
        };
      }

      const turnContextBlock = String(beginRes?.turn_context_block ?? '');
      let guard = null;
      let violations = [];

      for (let attempt = 1; attempt <= 2; attempt += 1) {
        let draft;
        try {
          draft = await generateProse({
            actionType: wake.action_type,
            turnContextBlock,
            attempt,
            violations,
          });
        } catch (err) {
          await abortProactiveQuietly(wakeId, 'generate_prose_failed');
          return {
            triggered: false,
            reason: 'generate_prose_failed',
            wakeId,
            error: String(err?.message || err),
          };
        }

        const draftText = String(draft ?? '');
        if (!stripMrIrFallback(draftText).trim()) {
          await abortProactiveQuietly(wakeId, 'empty_proactive_prose');
          return { triggered: false, reason: 'empty_proactive_prose', wakeId };
        }

        try {
          guard = await mrCall('POST', '/v1/proactive/guard', {
            agent_id: agentId,
            wake_id: wakeId,
            raw_body_response: draftText,
          });
        } catch (err) {
          await abortProactiveQuietly(wakeId, 'guard_request_failed');
          return {
            triggered: false,
            reason: 'guard_failed',
            wakeId,
            error: String(err?.message || err),
          };
        }

        if (guard?.disposition !== 'rewrite') {
          break;
        }
        violations = Array.isArray(guard.reason_codes) ? guard.reason_codes : [];
      }

      if (guard?.disposition !== 'accept') {
        if (guard?.disposition === 'rewrite') {
          await abortProactiveQuietly(wakeId, 'guard_rewrite_exhausted');
        }
        return {
          triggered: false,
          reason: 'guard_blocked',
          disposition: guard?.disposition ?? 'reject',
          reasonCodes: Array.isArray(guard?.reason_codes) ? guard.reason_codes : [],
          wakeId,
        };
      }

      const cleanProse = stripMrIrFallback(guard.clean_prose ?? '').trim();
      if (!cleanProse) {
        await abortProactiveQuietly(wakeId, 'empty_guarded_prose');
        return { triggered: false, reason: 'empty_guarded_prose', wakeId };
      }

      const dedupeKey = tick.workbench_dedupe_key || `mr-proactive:${agentId}:${wakeId}`;
      const targetRecipient = String(recipientId || ownerPrincipalId).trim() || ownerPrincipalId;
      try {
        const delivery = await wbEnqueue({
          recipient_id: targetRecipient,
          channel: 'telegram',
          dedupe_key: dedupeKey,
          payload: {
            kind: 'mr_proactive',
            text: cleanProse,
            mr_proactive: {
              agent_id: agentId,
              wake_id: wakeId,
            },
          },
        });
        return {
          triggered: true,
          wakeId,
          actionType: wake.action_type,
          prose: cleanProse,
          dedupeKey,
          delivery,
        };
      } catch (err) {
        await abortProactiveQuietly(wakeId, 'workbench_enqueue_failed');
        return {
          triggered: false,
          reason: 'workbench_enqueue_failed',
          wakeId,
          error: String(err?.message || err),
        };
      }
    },
  };
}
