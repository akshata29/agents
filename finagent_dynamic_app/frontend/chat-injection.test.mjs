import assert from 'node:assert/strict';
import test from 'node:test';
import { JSDOM } from 'jsdom';
import { createServer } from 'vite';
import reactPlugin from '@vitejs/plugin-react';

const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://127.0.0.1:5173/' });
globalThis.window = dom.window;
globalThis.document = dom.window.document;
Object.defineProperty(globalThis, 'navigator', { value: dom.window.navigator, configurable: true });
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const React = await import('react');
const { createRoot } = await import('react-dom/client');
const { act } = React;
const vite = await createServer({
  configFile: false, logLevel: 'silent', plugins: [reactPlugin()],
  server: { middlewareMode: true }, appType: 'custom',
});
const { apiClient } = await vite.ssrLoadModule('/src/lib/api.ts');
const { ChatPanel } = await vite.ssrLoadModule('/src/chat/ChatPanel.tsx');

const step = id => ({ id, order: 1, action: 'Research', agent: 'Company_Agent', status: 'planned', approval_hash: id });
const plan = steps => ({
  id: 'plan', session_id: 'session', initial_goal: 'Research TEST', steps,
  plan_approval_hash: 'hash', overall_status: 'in_progress',
});

function setText(node, value) {
  Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set.call(node, value);
  node.dispatchEvent(new window.Event('input', { bubbles: true }));
}

async function click(text) {
  const button = [...document.querySelectorAll('button')].find(item => item.textContent.includes(text));
  assert.ok(button, `missing button: ${text}`);
  await act(async () => { button.click(); });
}

async function setup(
  result, refreshedSteps = [step('first'), step('new')], refreshError = false, useHttpAdapter = false, injectError = false,
) {
  const originals = {
    create: apiClient.createChatObjective, inject: apiClient.injectTask, getPlan: apiClient.getPlan,
    adapter: apiClient.http.defaults.adapter,
  };
  let refreshes = 0;
  apiClient.createChatObjective = async () => ({ task_id: 'plan', session_id: 'session', plan: plan([step('first')]) });
  if (useHttpAdapter) {
    apiClient.http.defaults.adapter = async config => ({
      data: result, status: 200, statusText: 'OK', headers: {}, config,
    });
  } else {
    apiClient.injectTask = async () => {
      if (injectError) throw new Error('synthetic sensitive diagnostic');
      return result;
    };
  }
  apiClient.getPlan = async () => {
    refreshes++;
    if (refreshError) throw new Error('synthetic refresh failure');
    return plan(refreshedSteps);
  };
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => { root.render(React.createElement(ChatPanel, { onClose() {} })); });
  const objective = document.querySelector('textarea[placeholder^="Summarize"]');
  await act(async () => { setText(objective, 'Research TEST'); });
  await click('Generate Plan');
  const draft = document.querySelector('textarea[placeholder^="e.g."]');
  assert.ok(draft, 'plan preview did not open');
  await act(async () => { setText(draft, 'Analyze latest 10-Q filing'); });
  await click('Add task to plan');
  return {
    draft, refreshes: () => refreshes,
    async close() {
      await act(async () => root.unmount());
      container.remove();
      Object.assign(apiClient, { createChatObjective: originals.create, injectTask: originals.inject, getPlan: originals.getPlan });
      apiClient.http.defaults.adapter = originals.adapter;
    },
  };
}

test('chat preview retains the draft and displays a clarification instead of claiming success', async () => {
  const fixture = await setup({ success: false, action: 'clarification_needed', message: 'Please clarify the filing.' });
  try {
    assert.equal(fixture.draft.value, 'Analyze latest 10-Q filing');
    assert.match(document.body.textContent, /Please clarify the filing/);
    assert.match(document.querySelector('[role="alert"]').textContent, /Please clarify the filing/);
    assert.doesNotMatch(document.body.textContent, /Task added to the plan/);
    assert.equal(fixture.refreshes(), 0);
  } finally { await fixture.close(); }
});

test('HTTP 200 clarification propagates through the real API client to chat preview', async () => {
  const fixture = await setup(
    { success: false, action: 'clarification_needed', message: 'Choose a filing source.' },
    [step('first')], false, true,
  );
  try {
    assert.equal(fixture.draft.value, 'Analyze latest 10-Q filing');
    assert.match(document.body.textContent, /Choose a filing source/);
    assert.doesNotMatch(document.body.textContent, /Task added to the plan/);
    assert.equal(fixture.refreshes(), 0);
  } finally { await fixture.close(); }
});

test('chat preview displays an unsuccessful plan-status response and keeps the draft', async () => {
  const fixture = await setup({ success: false, action: 'error', message: 'Plan is not in progress.' });
  try {
    assert.equal(fixture.draft.value, 'Analyze latest 10-Q filing');
    assert.match(document.body.textContent, /Plan is not in progress/);
    assert.equal(fixture.refreshes(), 0);
  } finally { await fixture.close(); }
});

test('chat preview clears a draft only after the new step is confirmed in the refreshed plan', async () => {
  const fixture = await setup({ success: true, action: 'added', new_step_id: 'new', message: 'Added.' });
  try {
    assert.equal(fixture.draft.value, '');
    assert.match(document.body.textContent, /Task added to the plan/);
    assert.equal(fixture.refreshes(), 1);
  } finally { await fixture.close(); }
});

test('chat preview retains the draft if a reported addition is absent from the refreshed plan', async () => {
  const fixture = await setup({ success: true, action: 'added', new_step_id: 'new', message: 'Added.' }, [step('first')]);
  try {
    assert.equal(fixture.draft.value, 'Analyze latest 10-Q filing');
    assert.doesNotMatch(document.body.textContent, /Task added to the plan/);
  } finally { await fixture.close(); }
});

test('chat preview does not accept a reported addition without a new identifier', async () => {
  const fixture = await setup({ success: true, action: 'added', message: 'Added.' });
  try {
    assert.equal(fixture.draft.value, 'Analyze latest 10-Q filing');
    assert.match(document.body.textContent, /Could not confirm the added task/);
    assert.equal(fixture.refreshes(), 0);
  } finally { await fixture.close(); }
});

test('chat preview requires every reported new identifier in the persisted plan', async () => {
  const fixture = await setup(
    { success: true, action: 'added', new_step_id: 'new', new_step_ids: ['new', 'missing'], message: 'Added.' },
    [step('first'), step('new')],
  );
  try {
    assert.equal(fixture.draft.value, 'Analyze latest 10-Q filing');
    assert.match(document.body.textContent, /Could not confirm the added task/);
  } finally { await fixture.close(); }
});

test('chat preview keeps the draft and warns when post-addition refresh fails', async () => {
  const fixture = await setup(
    { success: true, action: 'added', new_step_id: 'new', message: 'Added.' },
    [step('first'), step('new')], true,
  );
  try {
    assert.equal(fixture.draft.value, 'Analyze latest 10-Q filing');
    assert.match(document.body.textContent, /Refresh the plan before retrying/);
    assert.doesNotMatch(document.body.textContent, /Task added to the plan/);
  } finally { await fixture.close(); }
});

test('chat preview retains the draft and reports a safe error when injection fails', async () => {
  const fixture = await setup(null, [step('first')], false, false, true);
  try {
    assert.equal(fixture.draft.value, 'Analyze latest 10-Q filing');
    assert.match(document.querySelector('[role="alert"]').textContent, /Unable to add task/);
    assert.doesNotMatch(document.body.textContent, /synthetic sensitive diagnostic|Task added to the plan/);
  } finally { await fixture.close(); }
});

test.after(async () => { await vite.close(); dom.window.close(); });
