import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import {
  buildAcceptCardReplyMarkup,
  compactSpool,
  extractAttachments,
  formatInboundText,
  openSpool,
  parseAcceptCallbackData,
  parseWorktreeCallbackData,
  resolveAcceptDeliverableId,
} from '../host/pi-workbot/intake-helpers.mjs';
import { retryMemoryWrites } from '../host/pi-workbot/memory-retry.mjs';

test('extractAttachments handles photo, document, voice and formats prompt text', () => {
  const msg = {
    caption: '请收补充材料',
    photo: [{ file_id: 'small-1', file_size: 100 }, { file_id: 'large-2', file_size: 900 }],
    document: { file_id: 'doc-1', file_name: 'invoice.pdf', mime_type: 'application/pdf', file_size: 4096 },
  };
  const atts = extractAttachments(msg);
  assert.equal(atts.length, 2);
  assert.equal(atts[0].kind, 'document');
  assert.equal(atts[0].file_ref, 'doc-1');
  assert.equal(atts[1].kind, 'photo');
  assert.equal(atts[1].file_ref, 'large-2');

  const formatted = formatInboundText(msg.caption, atts);
  assert.match(formatted, /请收补充材料/);
  assert.match(formatted, /\[附件 document: invoice\.pdf \(ref=doc-1\)\]/);
  assert.match(formatted, /\[附件 photo: large-2 \(ref=large-2\)\]/);
});

test('compactSpool preserves unfinished updates and drops done entries', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-spool-'));
  const spoolFile = path.join(dir, 'inbound.jsonl');
  fs.writeFileSync(spoolFile, [
    JSON.stringify({ update_id: 'u1', text: 'first', attachments: [] }),
    JSON.stringify({ update_id: 'u2', text: 'second', attachments: [{ kind: 'photo', file_ref: 'p2' }] }),
    JSON.stringify({ update_id: 'u1', done: true }),
  ].join('\n') + '\n');

  const open = compactSpool(spoolFile);
  assert.equal(open.size, 1);
  assert.equal(open.get('u2').text, 'second');
  assert.equal(openSpool(spoolFile).size, 1);
  assert.doesNotMatch(fs.readFileSync(spoolFile, 'utf8'), /first/);
  fs.rmSync(dir, { recursive: true, force: true });
});

test('retryMemoryWrites handles 200 ok, 403 revoked grant, 4xx drop, and 5xx retain', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-mem-'));
  const retryFile = path.join(dir, 'memory-retry.jsonl');
  const rows = [
    { path: '/upsert', identity: { external_user_id: 'ok-agent' }, body: { id: 'm1', text: 'sent ok' } },
    { path: '/upsert', identity: { external_user_id: 'revoked-agent' }, body: { id: 'm2', text: 'revoked' } },
    { path: '/upsert', identity: { external_user_id: 'ok-agent' }, body: { id: 'm3', text: 'bad payload' } },
    { path: '/upsert', identity: { external_user_id: 'ok-agent' }, body: { id: 'm4', text: 'transient fail' } },
  ];
  fs.writeFileSync(retryFile, rows.map(r => JSON.stringify(r)).join('\n') + '\n');

  const received = [];
  const memServer = http.createServer((req, res) => {
    let raw = '';
    req.on('data', chunk => { raw += chunk; });
    req.on('end', () => {
      const payload = JSON.parse(raw);
      received.push(payload.id);
      if (payload.id === 'm1') { res.writeHead(200, { 'Content-Type': 'application/json' }); res.end('{"ok":true}'); }
      else if (payload.id === 'm3') { res.writeHead(422); res.end('invalid'); }
      else { res.writeHead(503); res.end('busy'); }
    });
  });
  await new Promise(resolve => memServer.listen(0, '127.0.0.1', resolve));
  const memUrl = `http://127.0.0.1:${memServer.address().port}`;

  try {
    const processed = await retryMemoryWrites({
      retryFile,
      memUrl,
      memToken: 'tok',
      authorize: async identity => {
        if (identity.external_user_id === 'revoked-agent') {
          const err = new Error('denied');
          err.status = 403;
          throw err;
        }
        return { allowed: true };
      },
    });
    assert.equal(processed, 3); // m1 ok, m2 revoked drop, m3 4xx drop; only m4 retained
    assert.deepEqual(received, ['m1', 'm3', 'm4']);
    const remaining = fs.readFileSync(retryFile, 'utf8').trim().split('\n').map(JSON.parse);
    assert.equal(remaining.length, 1);
    assert.equal(remaining[0].body.id, 'm4');
  } finally {
    memServer.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('mind-runtime-companion workbench.mjs forwards reply_to_message_id and returns reply_context', async () => {
  const { createWorkbench } = await import('../host/mind-runtime-companion/workbench.mjs');
  const seen = [];
  const srv = http.createServer((req, res) => {
    let raw = '';
    req.on('data', chunk => { raw += chunk; });
    req.on('end', () => {
      const body = JSON.parse(raw);
      seen.push({ url: req.url, body });
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        ok: true,
        result: {
          source_ref: body.raw_source_ref,
          accepted: true,
          reply_context: body.reply_to_message_id === '5501'
            ? { kind: 'ask_human', task_id: 'tsk-1', human_request_id: 'hum-1' }
            : null,
        },
      }));
    });
  });
  await new Promise(resolve => srv.listen(0, '127.0.0.1', resolve));
  const prevUrl = process.env.WORKBENCH_URL;
  const prevTok = process.env.WORKBENCH_COMPANION_TOKEN;
  const prevWs = process.env.WORKBENCH_WORKSPACE;
  const prevBot = process.env.WORKBENCH_COMPANION_BOT_ID;
  process.env.WORKBENCH_URL = `http://127.0.0.1:${srv.address().port}`;
  process.env.WORKBENCH_COMPANION_TOKEN = 'test-companion-tok';
  process.env.WORKBENCH_WORKSPACE = 'work';
  process.env.WORKBENCH_COMPANION_BOT_ID = 'companion';
  try {
    const DummyType = {
      Object: () => ({}), Optional: () => ({}), Integer: () => ({}),
      String: () => ({}), Array: () => ({}), Record: () => ({}), Any: () => ({}),
    };
    const wb = createWorkbench({ Type: DummyType, owner: '777001' });
    wb.beginTurn({
      update_id: 901,
      chat: { id: 777001 },
      message_id: 5502,
      reply_to_message: { message_id: 5501 },
    });
    const out = await wb.recordInbound();
    assert.equal(seen.length, 1);
    assert.equal(seen[0].url, '/v1/companion/message');
    assert.equal(seen[0].body.reply_to_message_id, '5501');
    assert.deepEqual(out.reply_context, { kind: 'ask_human', task_id: 'tsk-1', human_request_id: 'hum-1' });
    assert.deepEqual(wb.replyContext(), out.reply_context);
  } finally {
    srv.close();
    if (prevUrl === undefined) delete process.env.WORKBENCH_URL; else process.env.WORKBENCH_URL = prevUrl;
    if (prevTok === undefined) delete process.env.WORKBENCH_COMPANION_TOKEN; else process.env.WORKBENCH_COMPANION_TOKEN = prevTok;
    if (prevWs === undefined) delete process.env.WORKBENCH_WORKSPACE; else process.env.WORKBENCH_WORKSPACE = prevWs;
    if (prevBot === undefined) delete process.env.WORKBENCH_COMPANION_BOT_ID; else process.env.WORKBENCH_COMPANION_BOT_ID = prevBot;
  }
});

test('pi-workbot one-click accept helpers build inline keyboard and resolve deliverable_id', () => {
  const markup = buildAcceptCardReplyMarkup({ one_click_accept: true, deliverable_id: 'dlv-abc123' });
  assert.equal(markup.inline_keyboard[0][0].callback_data, 'accept:dlv-abc123');
  assert.equal(buildAcceptCardReplyMarkup({ one_click_accept: false, deliverable_id: 'dlv-abc123' }), null);
  assert.equal(parseAcceptCallbackData('accept:dlv-abc123'), 'dlv-abc123');
  assert.equal(parseAcceptCallbackData('other:123'), null);
  assert.equal(resolveAcceptDeliverableId('dlv-explicit extra', { deliverable_id: 'dlv-card' }), 'dlv-explicit');
  assert.equal(resolveAcceptDeliverableId('', { deliverable_id: 'dlv-card' }), 'dlv-card');
  assert.equal(resolveAcceptDeliverableId('', null), null);
});

test('pi-workbot parseWorktreeCallbackData parses accept_and_merge, resume, and discard', () => {
  assert.deepEqual(
    parseWorktreeCallbackData('wb:wt:am:dlv-1'),
    { action: 'accept_and_merge', deliverable_id: 'dlv-1' },
  );
  assert.deepEqual(
    parseWorktreeCallbackData('wb:wt:rs:t-1'),
    { action: 'resume', task_id: 't-1' },
  );
  assert.deepEqual(
    parseWorktreeCallbackData('wb:wt:dc:t-1'),
    { action: 'discard', task_id: 't-1' },
  );
  assert.equal(parseWorktreeCallbackData('wb:wt:am:'), null);
  assert.equal(parseWorktreeCallbackData('wb:other:1'), null);
});
