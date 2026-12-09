#!/usr/bin/env node
// Standalone daemon host wrapping createMindRuntimeCompanion with SIGINT/SIGTERM handling
// and single-instance lockfile exclusion.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createMindRuntimeCompanion } from '../xiyue-companion/mind_runtime.mjs';

const intervalMs = Math.max(
  1000,
  Number.parseInt(process.env.MR_PULSE_INTERVAL_MS || '60000', 10) || 60000,
);
const lockFile =
  process.env.WB_MR_COMPANION_LOCK ||
  path.join(os.tmpdir(), `wb-mr-companion-${process.env.MR_AGENT_ID || 'default'}.lock`);
const runOnce = process.argv.includes('--once');

let lockFd = null;
try {
  lockFd = fs.openSync(lockFile, 'wx');
  fs.writeFileSync(lockFd, `${process.pid}\n`, 'utf8');
} catch (err) {
  if (err && err.code === 'EEXIST') {
    console.error(`[wb-mr-companion] another instance holds lock: ${lockFile}`);
    process.exit(0);
  }
  throw err;
}

function cleanupLock() {
  try {
    if (lockFd !== null) fs.closeSync(lockFd);
  } catch {}
  try {
    fs.unlinkSync(lockFile);
  } catch {}
}

const companion = createMindRuntimeCompanion({
  mrUrl: process.env.MR_HTTP_URL || '',
  mrToken: process.env.MR_HTTP_TOKEN || '',
  agentId: process.env.MR_AGENT_ID || 'assistant',
  workbenchUrl: process.env.WORKBENCH_URL || 'http://127.0.0.1:8790',
  workbenchHostToken: process.env.WORKBENCH_HOST_TOKEN || '',
  workbenchWorkspace: process.env.WORKBENCH_WORKSPACE || 'work',
  ownerPrincipalId: process.env.WORKBENCH_OWNER_PRINCIPAL_ID || 'owner',
});

let stopping = false;
let timer = null;

async function pulse() {
  if (stopping) return;
  try {
    const res = await companion.runProactivePulse({
      draftProactive: async (ctx) => String(ctx?.promptBlock || '').trim() || 'Checking in.',
    });
    if (res?.enqueued || res?.wakeId) {
      console.log(JSON.stringify({ ts: new Date().toISOString(), ...res }));
    }
  } catch (err) {
    console.error(`[wb-mr-companion] pulse error: ${err?.message || err}`);
  }
}

function shutdown(signal) {
  if (stopping) return;
  stopping = true;
  if (timer) clearInterval(timer);
  cleanupLock();
  console.error(`[wb-mr-companion] received ${signal}, exiting cleanly`);
  process.exit(0);
}

process.on('SIGINT', () => shutdown('SIGINT'));
process.on('SIGTERM', () => shutdown('SIGTERM'));

if (runOnce) {
  await pulse();
  cleanupLock();
  process.exit(0);
} else {
  await pulse();
  timer = setInterval(pulse, intervalMs);
}
