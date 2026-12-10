import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

const source = await readFile(
  new URL('../pi/.pi/agent/extensions/provider-usage.ts', import.meta.url),
  'utf8',
);
const moduleSource = stripTypeScriptTypes(source);
const { formatQuota, default: extension } = await import(
  `data:text/javascript;base64,${Buffer.from(moduleSource).toString('base64')}`
);

const FIXED_CLOCK = () => '2026-11-26';

test('formatQuota reads the nested codex limits and computes remaining budget', () => {
  const value = {
    rateLimitsByLimitId: {
      codex: {
        primary: { windowDurationMins: 300, usedPercent: 12.34, resetsAt: 1_800_000_000 },
        secondary: { windowDurationMins: 10080, usedPercent: 50, resetsAt: 0 },
      },
    },
  };
  const out = formatQuota(value, FIXED_CLOCK);
  assert.ok(out.startsWith('Codex CLI quota: '));
  assert.match(out, /5h 87\.7% left \(resets 2026-11-26\)/);
  assert.match(out, /week 50% left/);
  assert.doesNotMatch(out, /week .*resets/);
});

test('formatQuota falls back to the flat rateLimits object', () => {
  const out = formatQuota(
    { rateLimits: { primary: { windowDurationMins: 300, usedPercent: 0, resetsAt: 0 } } },
    FIXED_CLOCK,
  );
  assert.equal(out, 'Codex CLI quota: 5h 100% left');
});

test('formatQuota returns undefined for malformed or empty payloads', () => {
  assert.equal(formatQuota(undefined, FIXED_CLOCK), undefined);
  assert.equal(formatQuota(null, FIXED_CLOCK), undefined);
  assert.equal(formatQuota('quota', FIXED_CLOCK), undefined);
  assert.equal(formatQuota({}, FIXED_CLOCK), undefined);
});

test('formatQuota skips windows with out-of-range usedPercent', () => {
  const out = formatQuota(
    {
      rateLimits: {
        primary: { windowDurationMins: 300, usedPercent: -1, resetsAt: 1 },
        secondary: { windowDurationMins: 10080, usedPercent: 101, resetsAt: 1 },
      },
    },
    FIXED_CLOCK,
  );
  assert.equal(out, undefined);
});

test('formatQuota invokes the injected clock only for positive resetsAt', () => {
  const seen = [];
  const clock = date => {
    seen.push(date);
    return 'clocked';
  };
  const out = formatQuota(
    {
      rateLimits: {
        primary: { windowDurationMins: 300, usedPercent: 10, resetsAt: 2 },
        secondary: { windowDurationMins: 10080, usedPercent: 20, resetsAt: 0 },
      },
    },
    clock,
  );
  assert.equal(seen.length, 1);
  assert.ok(seen[0] instanceof Date);
  assert.equal(seen[0].getTime(), 2000);
  assert.match(out, /resets clocked/);
});

test('extension registers the usage-quota command and lifecycle hooks', () => {
  const hooks = {};
  const commands = new Map();
  extension({
    on(name, callback) {
      hooks[name] = callback;
    },
    registerCommand(name, definition) {
      commands.set(name, definition);
    },
  });
  assert.deepEqual(
    Object.keys(hooks).sort(),
    ['agent_end', 'model_select', 'session_shutdown', 'session_start'],
  );
  assert.equal(
    commands.get('usage-quota')?.description,
    "Refresh the Codex CLI account quota shown in Pi's footer",
  );
});

test('usage-quota notifies only in TUI and only for non-codex providers', async () => {
  const hooks = {};
  const commands = new Map();
  extension({
    on(name, callback) {
      hooks[name] = callback;
    },
    registerCommand(name, definition) {
      commands.set(name, definition);
    },
  });
  const handler = commands.get('usage-quota').handler;
  const notify = [];
  const ui = { notify: (...args) => notify.push(args) };

  await handler({}, { mode: 'headless', model: { provider: 'anthropic' }, ui });
  assert.deepEqual(notify, []);

  await handler({}, { mode: 'tui', model: { provider: 'anthropic' }, ui });
  assert.deepEqual(notify, [
    ['No account quota adapter for this provider. Session usage is in the footer.', 'info'],
  ]);
});
