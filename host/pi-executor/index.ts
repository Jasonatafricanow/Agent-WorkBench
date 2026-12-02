import { Type } from '@earendil-works/pi-ai';
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { executorClient, runtimeConfig } from './client.mjs';

export default function workbenchExecutor(pi: ExtensionAPI) {
  const client = executorClient(runtimeConfig());
  const result = (data: unknown) => ({ content: [{ type: 'text', text: JSON.stringify(data) }], details: data });

  pi.registerTool({
    name: 'workbench_my_inbox', label: '我的工作台任务',
    description: '查看工作台指派给当前 Agent 的待接任务和已接任务。使用 assignment_id 接单或回报。',
    parameters: Type.Object({}),
    execute: async () => result(await client.inbox()),
  });
  pi.registerTool({
    name: 'workbench_accept', label: '工作台接单',
    description: '领取自己收件箱中一项 pending 的任务。已领取的任务可以直接回报。',
    parameters: Type.Object({ assignment_id: Type.String() }),
    execute: async (callId: string, args: { assignment_id: string }) =>
      result(await client.claim(args.assignment_id, callId)),
  });
  pi.registerTool({
    name: 'workbench_report', label: '工作台回报',
    description: '以当前 Agent 身份记录实际进展、结果或阻碍。final=true 表示本次执行已交回，任务结项由主人决定。',
    parameters: Type.Object({ assignment_id: Type.String(), text: Type.String(), final: Type.Optional(Type.Boolean()) }),
    execute: async (callId: string, args: { assignment_id: string, text: string, final?: boolean }) =>
      result(await client.report(args.assignment_id, callId, args.text, args.final)),
  });
}
