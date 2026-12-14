// 工作 Bot / 成员B专属 Bot 复用溪月差事专员的受控客户端
// 通过专属租户 Token（WORKBOT_ERRAND_TOKEN）调用本机共享差事专员接口：
// - 凭据保险柜、浏览器 Profile/Cookie 与回调通知均在底座侧按 Token 绑定的 scope 硬隔离；
// - 共享差事专员的模型白名单与一键热切换能力，无需在工作 Bot 侧重复维护浏览器执行器。

export function createErrandClient({
  baseUrl = process.env.WORKBOT_ERRAND_URL || '',
  token = process.env.WORKBOT_ERRAND_TOKEN || '',
  callbackUrl = process.env.WORKBOT_ERRAND_CALLBACK_URL || '',
  callbackToken = process.env.WORKBOT_ERRAND_CALLBACK_TOKEN || '',
  callerId = process.env.WORKBOT_BOT_ID || 'workbot',
  fetchImpl = globalThis.fetch,
} = {}) {
  const base = String(baseUrl || '').replace(/\/$/, '');
  const tok = String(token || '').trim();
  const ready = Boolean(base && tok);

  async function req(method, path, body = undefined) {
    if (!ready) throw Object.assign(Error('未配置共享差事专员连接（缺 WORKBOT_ERRAND_URL / WORKBOT_ERRAND_TOKEN）'), { code: 'ERRAND_NOT_CONFIGURED' });
    const response = await fetchImpl(base + path, {
      method,
      signal: AbortSignal.timeout(15000),
      headers: {
        'X-Errand-Token': tok,
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.ok === false) {
      throw Object.assign(Error(data.error || `HTTP ${response.status}`), { code: data.code || `HTTP_${response.status}`, details: data });
    }
    return data;
  }

  return {
    ready,
    start: ({ task, context = '', model } = {}) => req('POST', '/errand/dispatch/start', {
      task,
      context,
      ...(model ? { model } : {}),
      callerId,
      ...(callbackUrl ? { callbackUrl, callbackToken } : {}),
    }),
    status: ({ since = 0, id = '' } = {}) => {
      const qs = new URLSearchParams();
      if (since) qs.set('since', String(since));
      if (id) qs.set('id', String(id));
      const suffix = qs.toString() ? `?${qs.toString()}` : '';
      return req('GET', `/errand/dispatch/status${suffix}`);
    },
    reply: ({ text, id = '' } = {}) => req('POST', '/errand/dispatch/reply', { text, ...(id ? { id } : {}) }),
    cancel: ({ id = '' } = {}) => req('POST', '/errand/dispatch/cancel', { ...(id ? { id } : {}) }),
    approval: ({ text, approvalId, decision, message } = {}) => req('POST', '/errand/dispatch/approval', {
      ...(text ? { text } : {}),
      ...(approvalId ? { approvalId, decision } : {}),
      ...(message ? { message } : {}),
    }),
  };
}
