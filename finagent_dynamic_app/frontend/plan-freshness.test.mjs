import assert from 'node:assert/strict';
import test from 'node:test';
import { acceptPlanSnapshot } from './src/chat/planFreshness.ts';

const plan = (statuses, overall = 'in_progress', revision = 0, revisions = statuses.map(() => 0)) => ({
  id: 'plan', session_id: 'session', plan_approval_hash: 'reviewed',
  overall_status: overall, revision,
  steps: statuses.map((status, index) => ({ id: String(index), approval_hash: String(index), status, revision: revisions[index] })),
});

test('newer persisted stream snapshot advances an older poll during an outage', () => {
  const polled = plan(['completed', 'executing'], 'in_progress', 1, [2, 1]);
  const event = plan(['completed', 'completed'], 'completed', 2, [2, 2]);
  assert.equal(acceptPlanSnapshot(polled, event), event);
});

test('late stale events and late polls cannot regress accepted progress', () => {
  const current = plan(['completed', 'completed'], 'completed', 2, [2, 2]);
  assert.equal(acceptPlanSnapshot(current, plan(['completed', 'executing'], 'in_progress', 1, [2, 1])), current);
  assert.equal(acceptPlanSnapshot(current, plan(['completed', 'failed'], 'failed', 1, [2, 1])), current);
  assert.equal(acceptPlanSnapshot(current, { ...current, plan_approval_hash: 'other' }), current);
  const corrected = plan(['completed', 'completed'], 'failed', 3, [2, 2]);
  assert.equal(acceptPlanSnapshot(current, corrected), corrected);
});

test('a reviewed step edit advances only with its persisted revision', () => {
  const current = plan(['planned']);
  const edited = { ...plan(['planned'], 'in_progress', 0, [1]), plan_approval_hash: 'edited' };
  assert.equal(acceptPlanSnapshot(current, edited), edited);
  assert.equal(acceptPlanSnapshot(edited, current), edited);
});
