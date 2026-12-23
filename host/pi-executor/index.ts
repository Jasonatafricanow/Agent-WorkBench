import { Type } from '@earendil-works/pi-ai';
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { executorClient, runtimeConfig } from './client.mjs';

export default function workbenchExecutor(pi: ExtensionAPI) {
  const client = executorClient(runtimeConfig());
  const result = (data: unknown) => ({ content: [{ type: 'text', text: JSON.stringify(data) }], details: data });

  pi.registerTool({
    name: 'workbench_my_inbox', label: 'WorkBench Inbox',
    description: 'List pending and claimed WorkBench tasks assigned to the current agent. Use assignment_id to claim or report.',
    parameters: Type.Object({}),
    execute: async () => result(await client.inbox()),
  });
  pi.registerTool({
    name: 'workbench_accept', label: 'Accept WorkBench Task',
    description: 'Claim a pending task from this agent inbox. Already claimed tasks can be reported directly.',
    parameters: Type.Object({ assignment_id: Type.String() }),
    execute: async (callId: string, args: { assignment_id: string }) =>
      result(await client.claim(args.assignment_id, callId)),
  });
  pi.registerTool({
    name: 'workbench_report', label: 'Report WorkBench Progress',
    description: 'Record verified progress, results, or blockers as the current agent. Set final=true when handing back this run; the owner decides final task closure.',
    parameters: Type.Object({ assignment_id: Type.String(), text: Type.String(), final: Type.Optional(Type.Boolean()) }),
    execute: async (callId: string, args: { assignment_id: string, text: string, final?: boolean }) =>
      result(await client.report(args.assignment_id, callId, args.text, args.final)),
  });
}
