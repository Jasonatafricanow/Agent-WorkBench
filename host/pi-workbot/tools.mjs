// Agent-facing tools: the WorkBench facade (list/get/change/whats_new) plus work-scoped memory.
// Memory is written by the Agent itself at the end of a turn (owner decision 11-17), like a handoff note.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { createRequire } from 'node:module';
import { wb } from './workbench-client.mjs';
import { getTurn } from './turn-context.mjs';
import { RETRY_FILE, retryMemoryWrites } from './memory-retry.mjs';
import { createErrandClient } from './errand-client.mjs';

const require = createRequire((process.env.PI_RUNTIME || '/opt/pi-runtime') + '/package.json');
const { Type } = require('typebox');
const MEM = (process.env.MRMEM_URL || 'http://127.0.0.1:8880').replace(/\/$/, '');
const MEM_SCOPE = process.env.WORKBOT_MEMORY_SCOPE || 'workbench';
const AGENT_IDENTITY = { provider: 'host', bot_id: process.env.WORKBOT_BOT_ID || 'workbot',
  external_user_id: process.env.WORKBOT_AGENT_EXTERNAL_ID || 'agent' };
export { RETRY_FILE, retryMemoryWrites };
const out = value => ({ content: [{ type: 'text', text: typeof value === 'string' ? value : JSON.stringify(value) }], details: {} });

export function createWorkbenchTools(sessionManager) {
  const errandClient = createErrandClient();
  const turn = () => {
    const current = getTurn(sessionManager.getSessionId());
    if (!current?.identity) throw Error('no verified identity for this run');
    return current;
  };
  const call = async (path, body) => {
    try { return out(await wb(path, { identity: turn().identity, ...body })); }
    catch (error) { return { ...out({ error: error.code || 'ERROR', message: error.message, details: error.details }), isError: true }; }
  };
  const memory = async (path, body, { retry = false } = {}) => {
    // Reading: the person in this chat must hold a grant (requesters normally do not), so nothing private
    // reaches their turn. Writing at wrap-up is done by the handling Agent, under the Agent's own grant.
    const current = turn();
    const identity = path === '/search' ? current.identity : (current.agentIdentity || AGENT_IDENTITY);
    let grant;
    try {
      grant = await wb('/v1/memory/authorize', { identity, action: path === '/search' ? 'memory.read' : 'memory.write' });
    } catch {
      return { ...out({ error: 'MEMORY_FORBIDDEN', message: 'no memory access for this identity' }), isError: true };
    }
    body = { ...body, user_id: grant.memory_user_id };
    try {
      const headers = {
        Authorization: 'Bearer ' + (process.env.MRMEM_TOKEN || ''),
        'Content-Type': 'application/json',
      };
      if (path === '/search') {
        headers['X-MRMem-Search-Mode'] = 'path_a';
        headers['X-MRMem-Policy-Profile'] = 'production_assistant';
      }
      const response = await fetch(MEM + path, {
        method: 'POST', signal: AbortSignal.timeout(8000),
        headers,
        body: JSON.stringify(body),
      });
      if (response.status >= 400 && response.status < 500) {  // invalid request: queueing it would not help
        const detail = await response.text().catch(() => '');
        return { ...out({ error: 'MEMORY_REJECTED', message: `HTTP ${response.status} ${detail.slice(0, 120)}` }), isError: true };
      }
      if (!response.ok) throw Error('HTTP ' + response.status);
      const parsed = await response.json();
      if (path === '/search' && Array.isArray(parsed?.data)) {
        parsed.data = parsed.data.filter(item => String(item?.id || '') !== 'meta:no_recorded_evidence');
      }
      return out(parsed);
    } catch (error) {
      if (retry) {  // the write has a deterministic id, so the gateway can replay it safely later
        fs.appendFileSync(RETRY_FILE, JSON.stringify({ path, identity, body }) + '\n');
        return out({ queued: true, message: 'memory service unavailable; write queued for retry' });
      }
      return out({ error: 'MEMORY_UNAVAILABLE', message: String(error.message).slice(0, 120) });
    }
  };
  return [
    { name: 'list_tasks', label: '工作台总览',
      description: 'WorkBench overview: next_for_owner (ranked pending work for the owner), NOW/NEXT focus, inbox, waiting (on whom), blocked, overdue, commitments, deliverables, my human requests. Requesters only see their own requests.',
      parameters: Type.Object({ limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 200 })) }),
      execute: async (_id, { limit }) => call('/v1/tools/list_tasks', { limit: limit || 50 }) },
    { name: 'get_task', label: '读取任务',
      description: 'Read one task with its version, done_summary (shared progress notes), next_action, events, dependencies, reminders, commitments, deliverables, responsibility and latest checkpoint. Read before every change: writes need expected_version.',
      parameters: Type.Object({ task_id: Type.String({ minLength: 1 }) }),
      execute: async (_id, { task_id }) => call('/v1/tools/get_task', { task_id }) },
    { name: 'change_tasks', label: '更新工作台',
      description: 'Apply 1-40 operations atomically (all or nothing). Ops: create_task, patch_task, set_official_due, transition, append_progress, set_focus(owner), add_dependency, resolve_dependency, set_reminder, cancel_reminder, link_inbox, request_human_action, respond_human_action, record_commitment, update_commitment, register_deliverable, update_deliverable, owner_confirm_and_close(owner), save_checkpoint, create_schedule, set_schedule_active, add_watch, cancel_watch, assign_responsibility(owner), set_responsibility_status(owner), propose_change, create_project, update_project, handoff. add_dependency kind: external_response|prerequisite_task|artifact|permission|other. set_reminder accepts repeat_every_days + max_repeats for chasing until answered. Every op needs evidence_type (explicit_user|verified_tool|reported_third_party|inferred|system). Use "ref" to name a new object and "$ref" to use it later in the batch.',
      parameters: Type.Object({ operations: Type.Array(Type.Record(Type.String(), Type.Any()), { minItems: 1, maxItems: 40 }) }),
      execute: async (toolCallId, { operations }) => {
        const current = turn();
        // Idempotency key = source event + this tool call: a re-sent identical call replays its receipt.
        // A new Run has new tool call ids, so the model must still read before it writes (versions).
        try {
          const result = await wb('/v1/tools/change_tasks', { identity: current.identity,
            idempotency_key: `${current.wakeEventId || 'adhoc'}:${toolCallId}`, operations });
          current.touched ??= new Set();
          for (const item of result || []) if (item.task_id) current.touched.add(item.task_id);
          return out(result);
        } catch (error) {
          return { ...out({ error: error.code || 'ERROR', message: error.message, details: error.details }), isError: true };
        }
      } },
    { name: 'whats_new', label: '自上次以来的变化',
      description: 'Changes since this identity last looked (empty = nothing new). Use instead of re-reading everything.',
      parameters: Type.Object({}),
      execute: async () => call('/v1/tools/whats_new', { view: 'workbot', mark_seen: true }) },
    { name: 'send_external_message', label: '对外发消息',
      description: 'Send a message to someone (e.g. a requester) on behalf of the owner about a specific task. Always goes through the delegation/approval guard; if it is blocked, stop and say it awaits approval. Not for replying in the current chat — just reply normally there.',
      parameters: Type.Object({ task_id: Type.String({ minLength: 1 }), recipient_principal_id: Type.String({ minLength: 1 }),
        text: Type.String({ minLength: 1, maxLength: 3500 }) }),
      execute: async (toolCallId, { task_id, recipient_principal_id, text }) => {
        const current = turn();
        try {
          const result = await wb('/v1/delivery/enqueue', { recipient_id: recipient_principal_id, channel: 'telegram',
            payload: { text, kind: 'external_message' }, task_id, dedupe_key: `ext:${current.wakeEventId || 'adhoc'}:${toolCallId}` });
          return out({ queued: result.delivery_id, note: 'queued for delivery; it is only "sent" once the carrier confirms' });
        } catch (error) {
          return { ...out({ error: error.code || 'ERROR', message: error.message }), isError: true };
        }
      } },
    { name: 'work_memory_search', label: '检索工作记忆',
      description: 'Search work-scoped memory for past decisions and context. Background only; current task state always comes from get_task.',
      parameters: Type.Object({ query: Type.String({ minLength: 1, maxLength: 500 }) }),
      execute: async (_id, { query }) => memory('/search', { query, top_k: 5, profile: 'elastic' }) },
    { name: 'work_memory_write', label: '收尾写工作记忆',
      description: 'At the end of a turn, write a handoff note of what was actually stated or done this turn: who said/decided/did what, and when, pointing at the source. Not your own inferences, advice or predictions, and never generalise one occurrence into "always/often/usually" (patterns are left to the memory system). Your suggestions belong in the reply; record them only once the owner agreed. Skip small talk.',
      parameters: Type.Object({ summary: Type.String({ minLength: 1, maxLength: 800 }), source_ref: Type.Optional(Type.String()) }),
      execute: async (toolCallId, { summary, source_ref }) => {
        const current = turn();
        // An incognito chat (/incognito) leaves nothing in long-term memory, whatever the model decides.
        if (current.incognito) return out({ skipped: true, message: 'incognito chat: nothing from it is written to memory' });
        const sessionId = String(current.sessionId || 'unknown').replace(/[^\w-]/g, '-').slice(0, 80);
        const requestId = `workbot:${current.wakeEventId || 'adhoc'}:${toolCallId}`;
        return memory('/add', {
          request_id: requestId,
          session_id: sessionId,
          messages: [{ role: 'assistant', speaker: 'WorkBot', content: summary, timestamp: Date.now() }],
        }, { retry: true });
      } },
    { name: 'list_active_runs', label: '查看活跃执行',
      description: 'Inspect currently running coding-agent executor runs, their live telemetry (elapsed, steps, idle, repeat count, focus), and health signal (healthy/slow_command/stalled/looping).',
      parameters: Type.Object({}),
      execute: async () => call('/v1/executor/runs', {}) },
    { name: 'control_agent_run', label: '控制运行中任务',
      description: 'Send a coordinator control signal to an active coding-agent Run: wrap_up (ask runner to stop main turn and save checkpoint/progress cleanly) or kill (immediate abort).',
      parameters: Type.Object({
        assignment_id: Type.String({ minLength: 1 }),
        action: Type.Union([Type.Literal('wrap_up'), Type.Literal('kill')]),
        reason: Type.Optional(Type.String({ maxLength: 400 })),
      }),
      execute: async (_id, { assignment_id, action, reason }) => call('/v1/executor/control', {
        assignment_id, action, reason: reason || '',
      }) },
    // 复用共享差事专员（三层隔离底座）：仅在配置 WORKBOT_ERRAND_URL + WORKBOT_ERRAND_TOKEN 时启用
    ...(errandClient.ready ? [{
      name: 'workbot_errand', label: '共享差事专员',
      description: '调用隔离的后台差事专员执行网页操作、查动态页面、填表等事务（本租户保险柜/浏览器 Profile/通知路由全隔离）。action：start(task,context?,model?) 派单；status(since?) 查进度与增量事件；reply(text) 转达用户回复；cancel 取消。',
      parameters: Type.Object({
        action: Type.Union([Type.Literal('start'), Type.Literal('status'), Type.Literal('reply'), Type.Literal('cancel')]),
        task: Type.Optional(Type.String({ maxLength: 2000 })),
        context: Type.Optional(Type.String({ maxLength: 4000 })),
        model: Type.Optional(Type.String({ maxLength: 120 })),
        text: Type.Optional(Type.String({ maxLength: 2000 })),
        since: Type.Optional(Type.Integer({ minimum: 0 })),
      }),
      execute: async (_id, p) => {
        try {
          if (p.action === 'start') {
            if (!p.task) return { ...out({ error: 'MISSING_TASK', message: 'start 需要 task' }), isError: true };
            return out(await errandClient.start({ task: p.task, context: p.context || '', model: p.model }));
          }
          if (p.action === 'status') return out(await errandClient.status({ since: p.since || 0 }));
          if (p.action === 'reply') {
            if (!p.text) return { ...out({ error: 'MISSING_TEXT', message: 'reply 需要 text' }), isError: true };
            return out(await errandClient.reply({ text: p.text }));
          }
          if (p.action === 'cancel') return out(await errandClient.cancel());
          return { ...out({ error: 'UNKNOWN_ACTION', message: `未知动作：${p.action}` }), isError: true };
        } catch (error) {
          return { ...out({ error: error.code || 'ERRAND_ERROR', message: String(error.message || error).slice(0, 300) }), isError: true };
        }
      },
    }] : []),
  ];
}
