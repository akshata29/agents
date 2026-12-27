import type { ChatStatusResponse } from '../lib/api';

type Plan = ChatStatusResponse['plan'];

/** Compare persisted per-document revisions, never delivery or client-clock order. */
export function acceptPlanSnapshot(current: Plan | null, candidate: Plan): Plan {
  if (!current) return candidate;
  if (
    current.id !== candidate.id || current.session_id !== candidate.session_id ||
    !Number.isSafeInteger(candidate.revision) || candidate.revision < current.revision ||
    (candidate.revision === current.revision &&
      candidate.overall_status !== current.overall_status)
  ) return current;
  const prior = new Map(current.steps.map(step => [step.id, step]));
  let stepAdvanced = false;
  if (new Set(candidate.steps.map(step => step.id)).size !== candidate.steps.length) return current;
  for (const step of candidate.steps) {
    const old = prior.get(step.id);
    if (!Number.isSafeInteger(step.revision) || step.revision < 0) return current;
    if (!old) {
      if (candidate.revision === current.revision) return current;
      continue;
    }
    if (step.revision < old.revision) return current;
    if (step.revision > old.revision) stepAdvanced = true;
    if (step.revision === old.revision &&
        (step.status !== old.status || step.approval_hash !== old.approval_hash)) return current;
  }
  if (candidate.revision === current.revision && candidate.steps.length !== current.steps.length) return current;
  if (
    candidate.revision === current.revision && !stepAdvanced &&
    (candidate.plan_approval_hash !== current.plan_approval_hash ||
     (current.plan_approved && !candidate.plan_approved))
  ) return current;
  return candidate;
}
