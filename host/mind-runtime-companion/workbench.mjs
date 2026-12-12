// WorkBench task tools for the owner's companion agent (Agent-WorkBench DEV_LOG rule 9, 11-18):
// the owner manages their own work directly — on WorkBench's web console, or by telling the companion.
// The companion holds a companion token that only reaches the task tools, as its own bot id bound to the owner.
// A change made on the owner's word cites the owner's message of this turn: the gateway records that
// message's ids in WorkBench first (never its text), so WorkBench can verify who said it.
// Read when the tools are built, not at import: the gateway loads connections.env after its imports run.
const NL = String.fromCharCode(10);
let BASE = '', TOKEN = '', WORKSPACE = 'work', BOT_ID = 'companion';
function configure(env = process.env) {
  BASE = (env.WORKBENCH_URL || 'http://127.0.0.1:8790').replace(/\/$/, '');
  TOKEN = env.WORKBENCH_COMPANION_TOKEN || '';
  WORKSPACE = env.WORKBENCH_WORKSPACE || 'work';
  BOT_ID = env.WORKBENCH_COMPANION_BOT_ID || 'companion';
}

async function call(path, body) {
  const response = await fetch(BASE + path, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(15000),
    headers: { Authorization: 'Bearer ' + TOKEN, 'Content-Type': 'application/json' },
    body: JSON.stringify({ workspace_id: WORKSPACE, ...body }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || data.ok === false) {
    const error = data.error || {};
    throw Object.assign(Error(error.message || `HTTP ${response.status}`), { code: error.code || `HTTP_${response.status}`, details: error });
  }
  return data.result;
}

const text = (value, isError = false) => ({
  content: [{ type: 'text', text: (typeof value === 'string' ? value : JSON.stringify(value)).slice(0, 12000) }],
  details: {}, isError,
});

export function createWorkbench({ Type, owner }) {
  configure();
  const ready = Boolean(TOKEN && owner);
  const identity = { provider: 'telegram', bot_id: BOT_ID, external_user_id: String(owner || '') };
  let turn = null;        // the owner's own Telegram message of this turn, if any
  let recorded = null;    // its source_ref once recorded in WorkBench
  let lastReplyContext = null;  // resolved outbound_card context when replying to a WorkBench notice

  async function recordMessage(message) {
    if (message?.source === 'web' && message?.approval_id) {
      const id = String(message.approval_id);
      const ref = `web://${BOT_ID}/${id}`;
      await call('/v1/companion/message', {
        platform: 'telegram', bot_id: BOT_ID, update_id: `web-${id}`,
        chat_id: 'web', message_id: id,
        external_user_id: String(owner), raw_source_ref: ref,
      });
      return ref;
    }
    if (message?.source === 'telegram_cb' && message?.update_id && message?.chat_id) {
      const uid = String(message.update_id);
      const chatId = String(message.chat_id);
      const ref = `tgcb://${BOT_ID}/${chatId}/${uid}`;
      await call('/v1/companion/message', {
        platform: 'telegram', bot_id: BOT_ID, update_id: `cb-${uid}`,
        chat_id: chatId, message_id: `cb-${uid}`,
        external_user_id: String(owner), raw_source_ref: ref,
      });
      return ref;
    }
    const chatId = message?.chat?.id ?? message?.chat_id;
    if (!message?.update_id || !chatId || !message?.message_id) return null;
    const ref = `tg://${BOT_ID}/${chatId}/${message.message_id}`;
    const replyTo = message?.reply_to_message?.message_id ?? message?.reply_to_message_id;
    const body = {
      platform: 'telegram', bot_id: BOT_ID, update_id: String(message.update_id),
      chat_id: String(chatId), message_id: String(message.message_id),
      external_user_id: String(owner), raw_source_ref: ref,
    };
    if (replyTo != null && String(replyTo).trim()) {
      body.reply_to_message_id = String(replyTo);
    }
    const res = await call('/v1/companion/message', body);
    lastReplyContext = res?.reply_context ?? null;
    return ref;
  }

  async function sourceRef() {
    if (!turn) return null;
    if (!recorded) recorded = await recordMessage(turn);
    return recorded;
  }

  const run = async fn => {
    try { return text(await fn()); }
    catch (error) { return text({ error: error.code || 'ERROR', message: String(error.message).slice(0, 300), details: error.details }, true); }
  };

  const tools = [
    {
      name: 'workbench_overview', label: '工作台总览',
      description: '主人的工作台（WorkBench，也是主人的待办清单；原伴侣待办已并入这里）：NOW/NEXT 焦点、收件箱（含请求人经工作 bot 提的需求）、进行中、等待、阻塞、逾期、承诺。'
        + '主人问起工作、任务、待办、今天要做什么时先看这里。任务状态以这里为准，不凭记忆。',
      parameters: Type.Object({ limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 100 })) }, { additionalProperties: false }),
      execute: (_id, { limit }) => run(() => call('/v1/tools/list_tasks', { identity, limit: limit || 30 })),
    },
    {
      name: 'workbench_task', label: '读取任务',
      description: '读一个任务的详情：版本、历史事件、依赖、提醒、交付物。改之前先读，改动要带 expected_version。',
      parameters: Type.Object({ task_id: Type.String({ minLength: 1 }) }, { additionalProperties: false }),
      execute: (_id, { task_id }) => run(() => call('/v1/tools/get_task', { identity, task_id })),
    },
    {
      name: 'workbench_change', label: '更新工作台',
      description: '按主人这一轮明确说的话改工作台，一次 1-20 个操作，全成或全不成。只在主人明确要求时用（"记个任务""这个做完了""挪到周五"），'
        + '别替主人决定。常用：create_task(title, next_action, soft_due_at, priority 0-4, state READY/DOING/INBOX)、'
        + 'transition(task_id, expected_version, to: READY/DOING/WAITING/BLOCKED/DONE/CANCELLED, reason)、'
        + '「交给某人了、等对方回复」一步写成：create_task 或 transition(to WAITING) 带 waiting_on{awaited_outcome: "请求人反馈初稿", '
        + 'responsible_principal_id: 对方 id（不确定就不填）}；不带 waiting_on 不能进 WAITING。set_focus(slot NOW/NEXT1/NEXT2, task_id)、'
        + 'patch_task(task_id, expected_version, fields{title,next_action,priority,soft_due_at}; 往后推要 delay_kind+reason)、append_progress(task_id, expected_version, text)、'
        + 'set_reminder。时间用 UTC ISO（北京时间减 8 小时）。每个操作写 evidence_type："explicit_user"（主人这轮亲口说的，系统自动引用这条消息）；'
        + '你自己推测的用 "inferred"，推测不能用来结案或改官方期限。用 "ref" 给新建的任务起名、后面用 "$ref" 引用。',
      parameters: Type.Object({ operations: Type.Array(Type.Record(Type.String(), Type.Any()), { minItems: 1, maxItems: 20 }) },
        { additionalProperties: false }),
      execute: (toolCallId, { operations }) => run(async () => {
        const ref = await sourceRef();
        const ops = operations.map(op => (op.evidence_type === 'explicit_user' && ref && !op.source_ref ? { ...op, source_ref: ref } : op));
        return call('/v1/tools/change_tasks', { identity, operations: ops,
          idempotency_key: `${BOT_ID}:${turn?.update_id || 'noturn'}:${toolCallId}` });
      }),
    },
    {
      name: 'workbench_whats_new', label: '工作台有什么新变化',
      description: '自上次看过以来工作台的变化（请求人新提的需求、到期提醒、状态变化）。空表示没有新的。',
      parameters: Type.Object({}, { additionalProperties: false }),
      execute: () => run(() => call('/v1/tools/whats_new', { identity, view: 'companion', mark_seen: true })),
    },
  ];

  return {
    ready,
    tools: ready ? tools : [],
    // /todo: read the WorkBench board as text (including NOW/NEXT focus when set).
    async board() {
      if (!ready) return '工作台没有接上（缺 WORKBENCH_COMPANION_TOKEN）。';
      try {
        const o = await call('/v1/tools/list_tasks', { identity, limit: 100 });
        const dueLabel = t => (t?.soft_due_at || t?.official_due_at)
          ? `（截止 ${String(t.official_due_at || t.soft_due_at).slice(0, 10)}）` : '';
        const focusRows = [['NOW', o.focus?.NOW], ['NEXT1', o.focus?.NEXT1], ['NEXT2', o.focus?.NEXT2]]
          .filter(([, t]) => t?.title).map(([slot, t]) => `· [${slot}] ${t.title}${dueLabel(t)}`);
        const approvalRows = (o.my_approvals || []).map(a => `· ${a.id}｜${a.request_summary}（/approve ${a.id} 或 /deny ${a.id}）`);
        const humanRows = (o.my_human_actions || []).map(h => `· ${h.id}｜${h.title}（/reply ${h.id} 答复内容）`);
        const row = t => `· ${t.title}${dueLabel(t)}`;
        const parts = [];
        if (approvalRows.length) parts.push(['【待审批】', ...approvalRows].join(NL));
        if (humanRows.length) parts.push(['【待我答复】', ...humanRows].join(NL));
        if (focusRows.length) parts.push(['【当前焦点】', ...focusRows].join(NL));
        parts.push(...[['进行中', o.doing], ['逾期', o.overdue], ['卡住', o.blocked], ['等待', o.waiting], ['就绪', o.ready], ['收件箱', o.inbox]]
          .filter(([, rows]) => rows?.length).map(([name, rows]) => [`【${name}】`, ...rows.map(row)].join(NL)));
        const body = parts.join(NL + NL) || 'WorkBench 当前是空的。';
        return `${body}${NL}${NL}指令：/todo 事项名 ｜ /approve <id> ｜ /deny <id> ｜ /reply <id> 内容`;
      } catch (error) { return `工作台读取失败：${String(error.message).slice(0, 200)}`; }
    },
    // /todo <text>: quick-add one inbox task directly into WorkBench citing the owner's Telegram message.
    async quickAdd(message, title) {
      if (!ready) return '工作台没有接上（缺 WORKBENCH_COMPANION_TOKEN）。';
      const clean = String(title || '').trim();
      if (!clean) return '用法：/todo 看 WorkBench 待办；/todo 事项名 直接记入 WorkBench 收件箱。';
      if (clean.length > 300) return '事项标题请控制在 300 字以内。';
      try {
        const ref = await recordMessage(message);
        if (!ref) return '未能获取当前 Telegram 消息编号，无法记入 WorkBench。';
        const res = await call('/v1/tools/change_tasks', {
          identity,
          idempotency_key: `${BOT_ID}:cmd-todo:${message.update_id}`,
          operations: [{
            op: 'create_task',
            title: clean,
            state: 'INBOX',
            priority: 2,
            evidence_type: 'explicit_user',
            source_ref: ref,
            reason: '主人在 Telegram 发送 /todo 快速记入 WorkBench',
          }],
        });
        const created = Array.isArray(res) ? res[0] : res;
        return `已记入 WorkBench 收件箱：${clean}${NL}任务 ID：${created?.task_id || '-'}`;
      } catch (error) { return `工作台写入失败：${String(error.message).slice(0, 200)}`; }
    },
    // /approve <apr_id> | /deny <apr_id>: explicit owner decision citing this Telegram message (never exposed as an LLM tool).
    async decideApproval(message, approvalId, approve) {
      if (!ready) return '工作台没有接上（缺 WORKBENCH_COMPANION_TOKEN）。';
      const cleanId = String(approvalId || '').trim();
      if (!cleanId) return approve ? '用法：/approve apr-xxx' : '用法：/deny apr-xxx';
      try {
        const ref = await recordMessage(message);
        if (!ref) return '未能获取当前 Telegram 消息编号，无法提交审批决定。';
        const res = await call('/v1/approvals/decide', {
          identity,
          approval_id: cleanId,
          approve: Boolean(approve),
          source_ref: ref,
        });
        const label = res?.status === 'approved' ? '✅ 已批准'
          : res?.status === 'denied' ? '⛔ 已拒绝'
          : res?.status === 'expired' ? '⚠️ 该审批单已过期'
          : `状态：${res?.status || 'done'}`;
        return `${label}（${cleanId}）${res?.wake_event_id ? `${NL}已自动发送唤醒事件：${res.wake_event_id}` : ''}`;
      } catch (error) { return `审批操作失败：${String(error.message).slice(0, 200)}`; }
    },
    // /reply <hum_id> <text>: explicit owner answer to a pending human_action_request, automatically resuming waiting Agent Runs.
    async replyHuman(message, humanActionId, replyText) {
      if (!ready) return '工作台没有接上（缺 WORKBENCH_COMPANION_TOKEN）。';
      const cleanId = String(humanActionId || '').trim();
      const cleanReply = String(replyText || '').trim();
      if (!cleanId || !cleanReply) return '用法：/reply hum-xxx 你的答复内容';
      if (cleanReply.length > 2000) return '答复内容请控制在 2000 字以内。';
      try {
        const ref = await recordMessage(message);
        if (!ref) return '未能获取当前 Telegram 消息编号，无法提交答复。';
        const res = await call('/v1/tools/change_tasks', {
          identity,
          idempotency_key: `${BOT_ID}:cmd-reply:${message.update_id}`,
          operations: [{
            op: 'respond_human_action',
            human_action_id: cleanId,
            status: 'completed',
            response: { reply: cleanReply },
            evidence_type: 'explicit_user',
            source_ref: ref,
            reason: '主人在 Telegram 发送 /reply 答复待处理事项',
          }],
        });
        const out = Array.isArray(res) ? res[0] : res;
        return `✅ 已记录答复（${cleanId}）${out?.resume_wake_event_id ? `${NL}⚡ 已自动唤醒执行 Agent 继续处理` : ''}`;
      } catch (error) { return `答复提交失败：${String(error.message).slice(0, 200)}`; }
    },
    // G4: audit an approval the owner gave this turn in another flow (Facetide review passphrase).
    async recordApproval(record) {
      const ref = await sourceRef();
      if (!ref) throw Error('这一轮没有主人本人的消息');
      return call('/v1/tools/record_approval', { identity, source_ref: ref, ...record });
    },
    // O52: the owner's "批准 CODE" reply (their own Telegram message, outside a chat turn) recorded as an approval.
    // Returns the external approval id the card fills then cite. Throws when WorkBench is not reachable.
    async recordVaultApproval(message, record) {
      if (!ready) throw Error('工作台没有接上');
      const ref = await recordMessage(message);
      if (!ref) throw Error('拿不到这条消息的编号');
      const result = await call('/v1/tools/record_approval', { identity, system: 'companion-vault', source_ref: ref,
        decided_at: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'), ...record });
      return result.external_approval_id;
    },
    // O52: one vault value going into a page (never the value). Written before the fill; a failure stops the fill.
    async recordCredentialUse(record) {
      if (!ready) throw Error('工作台没有接上');
      return call('/v1/tools/record_credential_use', { identity, ...record });
    },
    // Only the owner's own inbound message counts as their word (the same rule as panel approval).
    beginTurn(message) {
      recorded = null;
      lastReplyContext = null;
      const replyTo = message?.reply_to_message?.message_id ?? message?.reply_to_message_id ?? null;
      turn = message ? {
        update_id: message.update_id,
        chat_id: message.chat?.id ?? message.chat_id,
        message_id: message.message_id,
        ...(replyTo != null ? { reply_to_message_id: String(replyTo) } : {}),
      } : null;
    },
    async recordInbound(message) {
      if (!ready) return { source_ref: null, reply_context: null };
      const ref = await recordMessage(message || turn);
      return { source_ref: ref, reply_context: lastReplyContext };
    },
    replyContext() {
      return lastReplyContext;
    },
  };
}
