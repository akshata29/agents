/**
 * PlanView Component
 * 
 * Displays the generated plan with steps and execution output
 * Clean layout with left steps panel and right output panel
 */

import React, { useState, useMemo, useEffect, useRef } from 'react';
import { Play, CheckCircle, XCircle, Clock, TrendingUp, Users, Zap, Activity } from 'lucide-react';
import { Plan, Step, AgentMessage, apiClient } from '../lib/api';
import { renderSafeMarkdown } from '../lib/markdown';
import { committedReplyFallback } from '../chat/summaryOutput';
import { TaskInjection } from './TaskInjection';

interface PlanViewProps {
  plan: Plan;
  onDecidePlan: (approved: boolean) => Promise<void>;
  onApprove: (stepId: string) => Promise<void>;
  onReject: (stepId: string, reason?: string) => Promise<void>;
  onRefreshPlan?: () => Promise<void>; // Add refresh callback
  isExecuting?: boolean;
}

export const PlanView: React.FC<PlanViewProps> = ({
  plan,
  onDecidePlan,
  onApprove,
  onReject,
  onRefreshPlan,
  isExecuting = false
}) => {
  const [selectedStep, setSelectedStep] = useState<string | null>(null);
  const [processingSteps, setProcessingSteps] = useState<Set<string>>(new Set());
  const [decidingPlan, setDecidingPlan] = useState(false);
  const [stepMessages, setStepMessages] = useState<AgentMessage[]>([]);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [messagesError, setMessagesError] = useState<string | null>(null);
  
  // Use ref to always have the latest plan without causing re-renders
  const planRef = useRef(plan);
  useEffect(() => {
    planRef.current = plan;
  }, [plan]);

  // Clear selected step when plan changes
  useEffect(() => {
    // If there's a selected step, verify it exists in the current plan
    if (selectedStep && plan.steps) {
      const stepExists = plan.steps.some(s => s.id === selectedStep);
      if (!stepExists) {
        setSelectedStep(null);
      }
    }
  }, [plan.id, plan.steps, selectedStep]);

  // Fetch messages when selected step changes
  useEffect(() => {
    if (!selectedStep || !plan.session_id) return;
    setStepMessages([]);
    setMessagesError(null);
    let cancelled = false;
    let latestRequest = 0;

    const fetchMessages = async () => {
      const requestId = ++latestRequest;
      setLoadingMessages(true);
      try {
        const allMessages = await apiClient.getMessagesByPlan(plan.session_id, plan.id);
        // Filter messages for the selected step
        const filtered = allMessages.filter(msg => msg.step_id === selectedStep);
        if (!cancelled && requestId === latestRequest) {
          setStepMessages(filtered);
          setMessagesError(null);
        }
      } catch {
        if (!cancelled && requestId === latestRequest) {
          setMessagesError('Unable to load step messages. Check service access.');
          setStepMessages([]);
        }
      } finally {
        if (!cancelled && requestId === latestRequest) setLoadingMessages(false);
      }
    };

    // Helper function to check if step is in terminal state
    const isStepTerminal = (stepId: string): boolean => {
      const currentPlan = planRef.current;
      const stepData = currentPlan.steps?.find(s => s.id === stepId);
      const status = stepData?.status;
      const isTerminal = status === 'completed' || 
                        status === 'failed' || 
                        status === 'rejected';
      
      return isTerminal;
    };

    // Initial fetch
    fetchMessages();
    
    // Check if step is already terminal - if so, don't start polling
    if (isStepTerminal(selectedStep)) {
      return () => { cancelled = true; };
    }
    
    // Set up polling only for non-terminal steps
    const pollInterval = setInterval(async () => {
      if (isStepTerminal(selectedStep)) {
        await fetchMessages();
        clearInterval(pollInterval);
        return;
      }
      
      await fetchMessages();
    }, 2000);
    
    return () => {
      cancelled = true;
      clearInterval(pollInterval);
    };
  }, [selectedStep, plan.session_id, plan.id]);

  const getStatusBadge = (status: string) => {
    const badges = {
      'planned': { text: 'PLANNED', class: 'bg-orange-500/20 text-orange-400 border-orange-500/30' },
      'awaiting_feedback': { text: 'AWAITING', class: 'bg-yellow-500/20 text-yellow-400 border-yellow-500/30' },
      'approved': { text: 'APPROVED', class: 'bg-blue-500/20 text-blue-400 border-blue-500/30' },
      'executing': { text: 'EXECUTING', class: 'bg-purple-500/20 text-purple-400 border-purple-500/30' },
      'completed': { text: 'COMPLETED', class: 'bg-success-500/20 text-success-400 border-success-500/30' },
      'failed': { text: 'FAILED', class: 'bg-error-500/20 text-error-400 border-error-500/30' },
      'rejected': { text: 'REJECTED', class: 'bg-error-500/20 text-error-400 border-error-500/30' },
    };
    const badge = badges[status as keyof typeof badges] || badges.planned;
    return <span className={`px-2 py-0.5 rounded text-xs font-medium border ${badge.class}`}>{badge.text}</span>;
  };

  // Helper to check if dependencies are met for a step
  const checkDependenciesMet = (step: Step): { met: boolean; unmetDeps: Step[]; hasRejectedDeps: boolean } => {
    if (!step.dependencies || step.dependencies.length === 0) {
      return { met: true, unmetDeps: [], hasRejectedDeps: false };
    }

    const unmetDeps: Step[] = [];
    let hasRejectedDeps = false;
    
    for (const depId of step.dependencies) {
      const depStep = plan.steps?.find(s => s.id === depId);
      if (depStep) {
        if (depStep.status === 'rejected') {
          hasRejectedDeps = true;
          unmetDeps.push(depStep);
        } else if (depStep.status !== 'completed') {
          unmetDeps.push(depStep);
        }
      }
    }

    return {
      met: unmetDeps.length === 0,
      unmetDeps,
      hasRejectedDeps
    };
  };

  const canApprove = (step: Step) => {
    const isPending = ['planned', 'awaiting_feedback', 'action_requested'].includes(step.status);
    const dependenciesMet = (step.dependencies || []).every(id => {
      const dependency = plan.steps?.find(candidate => candidate.id === id);
      return dependency && ['completed', 'rejected'].includes(dependency.status);
    });
    return plan.plan_approved && isPending && dependenciesMet;
  };

  const handleApprove = async (stepId: string) => {
    setProcessingSteps(prev => new Set(prev).add(stepId));
    try {
      await onApprove(stepId);
    } finally {
      setProcessingSteps(prev => {
        const next = new Set(prev);
        next.delete(stepId);
        return next;
      });
    }
  };

  const handleReject = async (stepId: string, reason?: string) => {
    setProcessingSteps(prev => new Set(prev).add(stepId));
    try {
      await onReject(stepId, reason);
    } finally {
      setProcessingSteps(prev => {
        const next = new Set(prev);
        next.delete(stepId);
        return next;
      });
    }
  };

  const isStepProcessing = (stepId: string) => {
    return processingSteps.has(stepId);
  };

  // Helper function to extract the actual result from agent_reply
  const extractResult = (agentReply: string | undefined): string => {
    if (!agentReply) return '';
    
    // First, trim the string
    const trimmed = agentReply.trim();
    
    // Check if it looks like a Python dict (starts with { and has 'result':)
    if (trimmed.startsWith('{') && trimmed.includes("'result':")) {
      try {
        // Find the start of the result field value
        const resultStart = trimmed.indexOf("'result':");
        if (resultStart !== -1) {
          // Find where the result value starts (after the colon and optional whitespace/quote)
          let valueStart = resultStart + "'result':".length;
          
          // Skip whitespace
          while (valueStart < trimmed.length && /\s/.test(trimmed[valueStart])) {
            valueStart++;
          }
          
          // Check if it's a string (starts with ' or ")
          if (trimmed[valueStart] === '"' || trimmed[valueStart] === "'") {
            const quoteChar = trimmed[valueStart];
            valueStart++; // Skip opening quote
            
            // Find the closing quote (handling escaped quotes)
            let valueEnd = valueStart;
            while (valueEnd < trimmed.length) {
              if (trimmed[valueEnd] === '\\') {
                valueEnd += 2; // Skip escaped character
                continue;
              }
              if (trimmed[valueEnd] === quoteChar) {
                break; // Found closing quote
              }
              valueEnd++;
            }
            
            // Extract the value
            let result = trimmed.substring(valueStart, valueEnd);
            
            // Unescape common escape sequences
            result = result.replace(/\\n/g, '\n');
            result = result.replace(/\\t/g, '\t');
            result = result.replace(/\\r/g, '\r');
            result = result.replace(/\\"/g, '"');
            result = result.replace(/\\'/g, "'");
            result = result.replace(/\\\\/g, '\\');
            
            return result;
          }
        }
      } catch { /* Fall back to the original text. */ }
    }
    
    // Try standard JSON parsing as fallback
    if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
      try {
        const parsed = JSON.parse(trimmed);
        
        if (parsed.result !== undefined && parsed.result !== null) {
          return String(parsed.result);
        }
        
        // Look for other common fields
        const resultFields = ['content', 'output', 'response', 'data', 'text', 'message'];
        for (const field of resultFields) {
          if (parsed[field] !== undefined && parsed[field] !== null) {
            return String(parsed[field]);
          }
        }
      } catch { /* Fall back to the original text. */ }
    }
    
    // If all parsing fails, return as-is
    return agentReply;
  };

  const selectedStepData = selectedStep ? plan.steps?.find(s => s.id === selectedStep) : null;

  // Calculate stats
  const stats = useMemo(() => {
    const steps = plan.steps || [];
    const completed = steps.filter(s => s.status === 'completed').length;
    const failed = steps.filter(s => s.status === 'failed').length;
    const rejected = steps.filter(s => s.status === 'rejected').length;
    const inProgress = steps.filter(s => ['approved', 'awaiting_feedback'].includes(s.status)).length;
    const uniqueAgents = new Set(steps.map(s => s.agent)).size;
    
    // Progress calculation: count completed, failed, and rejected as "finished"
    const finishedSteps = completed + failed + rejected;
    const progress = steps.length > 0 ? (finishedSteps / steps.length) * 100 : 0;
    
    return {
      total: steps.length,
      completed,
      failed,
      rejected,
      inProgress,
      pending: steps.length - finishedSteps - inProgress,
      uniqueAgents,
      progress: Math.round(progress)
    };
  }, [plan.steps]);

  return (
    <div className="h-full flex flex-col">
      {/* Main flex container with panels */}
      <div className="flex gap-6 flex-1 min-h-0">{/* Left Panel - Plan and Steps List (Reduced to 40% width) */}
      <div className="w-2/5 space-y-4 overflow-y-auto pr-2">
        {/* Plan Header with Stats */}
        <div className="bg-gradient-to-br from-slate-800 to-slate-900 rounded-lg shadow-lg border border-slate-700 p-5">
          <div className="flex items-start justify-between mb-4">
            <div className="flex-1">
              <div className="flex items-center gap-2 mb-2">
                <Play className="w-5 h-5 text-primary-400" />
                <h2 className="text-lg font-semibold text-white">Research Plan</h2>
              </div>
              <p className="text-sm text-slate-300 line-clamp-2">{plan.initial_goal}</p>
              {plan.plan_approved ? (
                <p className="mt-2 text-sm text-green-300">
                  Plan approved{plan.plan_approver ? ` by ${plan.plan_approver}` : ''}
                </p>
              ) : plan.overall_status === 'in_progress' && (
                <div className="mt-3 flex items-center gap-2">
                  <span className="text-sm text-yellow-300">Review the plan before deciding.</span>
                  {[true, false].map(approved => (
                    <button
                      key={String(approved)}
                      type="button"
                      disabled={decidingPlan}
                      onClick={async () => {
                        setDecidingPlan(true);
                        try { await onDecidePlan(approved); } finally { setDecidingPlan(false); }
                      }}
                      className="rounded border border-slate-500 px-2 py-1 text-sm disabled:opacity-40"
                    >
                      {approved ? 'Approve plan' : 'Reject plan'}
                    </button>
                  ))}
                </div>
              )}
              {plan.ticker && (
                <div className="mt-2 inline-flex items-center gap-1 px-2 py-1 bg-primary-500/20 border border-primary-500/30 rounded text-xs font-semibold text-primary-400">
                  <TrendingUp className="w-3 h-3" />
                  {plan.ticker}
                </div>
              )}
            </div>
            <div className="ml-4">
              {plan.overall_status === 'in_progress' && (
                <span className="px-3 py-1 rounded-full text-xs font-medium bg-blue-500/20 text-blue-400 border border-blue-500/30">
                  IN PROGRESS
                </span>
              )}
              {plan.overall_status === 'completed' && (
                <span className="px-3 py-1 rounded-full text-xs font-medium bg-success-500/20 text-success-400 border border-success-500/30">
                  COMPLETED
                </span>
              )}
            </div>
          </div>

          {/* Progress Bar */}
          <div className="mb-4">
            <div className="flex items-center justify-between text-xs text-slate-400 mb-2">
              <span>Overall Progress</span>
              <span className="font-semibold text-white">{stats.progress}%</span>
            </div>
            <div className="w-full bg-slate-700 rounded-full h-2 overflow-hidden">
              <div 
                className="h-full bg-gradient-to-r from-primary-500 to-primary-400 transition-all duration-500 ease-out relative"
                style={{ width: `${stats.progress}%` }}
              >
                <div className="absolute inset-0 bg-white/20 animate-pulse"></div>
              </div>
            </div>
            <div className="flex items-center justify-between mt-2 text-xs">
              <span className="text-slate-400">{stats.completed} of {stats.total} completed</span>
              <div className="flex gap-3">
                {stats.rejected > 0 && (
                  <span className="text-orange-400">{stats.rejected} rejected</span>
                )}
                {stats.failed > 0 && (
                  <span className="text-error-400">{stats.failed} failed</span>
                )}
              </div>
            </div>
          </div>

          {/* Stats Grid */}
          <div className="grid grid-cols-3 gap-3">
            <div className="bg-slate-900/50 rounded-lg p-3 border border-slate-600/50">
              <div className="flex items-center gap-2 mb-1">
                <Activity className="w-4 h-4 text-blue-400" />
                <span className="text-xs text-slate-400">Active</span>
              </div>
              <div className="text-lg font-bold text-white">{stats.inProgress}</div>
            </div>
            
            <div className="bg-slate-900/50 rounded-lg p-3 border border-slate-600/50">
              <div className="flex items-center gap-2 mb-1">
                <Users className="w-4 h-4 text-purple-400" />
                <span className="text-xs text-slate-400">Agents</span>
              </div>
              <div className="text-lg font-bold text-white">{stats.uniqueAgents}</div>
            </div>
            
            <div className="bg-slate-900/50 rounded-lg p-3 border border-slate-600/50">
              <div className="flex items-center gap-2 mb-1">
                <Zap className="w-4 h-4 text-yellow-400" />
                <span className="text-xs text-slate-400">Pending</span>
              </div>
              <div className="text-lg font-bold text-white">{stats.pending}</div>
            </div>
          </div>
        </div>

        {/* Steps List - Clean and Compact */}
        <div className="space-y-2">
          {plan.steps?.map((step, index) => (
            <div 
              key={step.id} 
              onClick={() => setSelectedStep(step.id)}
              className={`bg-slate-800 rounded-lg border border-slate-700 p-4 cursor-pointer hover:border-primary-500/50 transition-all ${
                selectedStep === step.id ? 'border-primary-500 shadow-lg' : ''
              }`}
            >
              <div className="flex items-center gap-3">
                {/* Step Number with dynamic status color */}
                <div className={`flex-shrink-0 w-8 h-8 rounded-full flex items-center justify-center font-bold text-sm border-2 transition-all ${
                  step.status === 'completed' ? 'bg-success-500/20 border-success-500 text-success-400' :
                  step.status === 'failed' ? 'bg-error-500/20 border-error-500 text-error-400' :
                  step.status === 'approved' ? 'bg-blue-500/20 border-blue-500 text-blue-400 animate-pulse' :
                  step.status === 'awaiting_feedback' ? 'bg-yellow-500/20 border-yellow-500 text-yellow-400' :
                  'bg-slate-700 border-slate-600 text-slate-300'
                }`}>
                  {index + 1}
                </div>

                {/* Step Info */}
                <div className="flex-1 min-w-0">
                  <div className="flex items-center gap-2 mb-1">
                    {getStatusBadge(step.status)}
                    {step.manually_injected && (
                      <span className="px-2 py-0.5 bg-purple-500/20 border border-purple-500/30 rounded text-xs font-medium text-purple-300 flex items-center gap-1">
                        <svg className="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 4v16m8-8H4" />
                        </svg>
                        Manual
                      </span>
                    )}
                    {step.tools && step.tools.length > 0 && (
                      <span className="px-2 py-0.5 bg-blue-500/20 border border-blue-500/30 rounded text-xs font-mono text-blue-300">
                        {step.tools.join(', ')}
                      </span>
                    )}
                  </div>
                  <p className="text-slate-100 text-sm font-medium mb-1">{step.action}</p>
                  {step.parameters && Object.keys(step.parameters).length > 0 && (
                    <p className="mb-1 break-all text-xs text-slate-400">
                      Parameters: {JSON.stringify(step.parameters)}
                    </p>
                  )}
                  {step.required_artifacts && step.required_artifacts.length > 0 && (
                    <p className="mb-1 text-xs text-slate-400">
                      Required artifacts: {step.required_artifacts.join(', ')}
                    </p>
                  )}
                  <div className="text-xs text-slate-400">
                    <span>Agent: {step.agent}</span>
                    {step.dependencies && step.dependencies.length > 0 && (
                      <>
                        {' • '}
                        <span className="text-yellow-400">
                          Depends on {step.dependencies.length} step{step.dependencies.length > 1 ? 's' : ''}
                        </span>
                        {(() => {
                          const { met, unmetDeps, hasRejectedDeps } = checkDependenciesMet(step);
                          if (hasRejectedDeps) {
                            return (
                              <span className="ml-1 text-orange-400">(⚠️ {unmetDeps.filter(d => d.status === 'rejected').length} rejected - review needed)</span>
                            );
                          } else if (!met) {
                            return (
                              <span className="ml-1 text-yellow-300">(⚠️ {unmetDeps.length} pending)</span>
                            );
                          } else {
                            return (
                              <span className="ml-1 text-green-400">(✓ ready)</span>
                            );
                          }
                        })()}
                      </>
                    )}
                  </div>
                </div>

                {/* Compact Action Buttons */}
                {['planned', 'awaiting_feedback', 'action_requested'].includes(step.status) && (
                  <div className="flex gap-1" onClick={(e) => e.stopPropagation()}>
                    {(() => {
                      const { hasRejectedDeps } = checkDependenciesMet(step);
                      const approveTitle = hasRejectedDeps 
                        ? "⚠️ Some dependencies were rejected. Approve to proceed anyway?"
                        : "Approve & Execute";
                      
                      return (
                        <button
                          onClick={() => handleApprove(step.id)}
                          disabled={isExecuting || isStepProcessing(step.id) || !canApprove(step)}
                          title={approveTitle}
                          className={`p-2 ${hasRejectedDeps ? 'bg-orange-600 hover:bg-orange-700' : 'bg-success-600 hover:bg-success-700'} text-white rounded transition-colors disabled:opacity-40 disabled:cursor-not-allowed`}
                        >
                          <CheckCircle className="w-4 h-4" />
                        </button>
                      );
                    })()}
                    <button
                      onClick={() => {
                        const reason = prompt('Reason for rejection (optional):');
                        if (reason !== null) { // User didn't cancel
                          handleReject(step.id, reason || undefined);
                        }
                      }}
                      disabled={!plan.plan_approved || isExecuting || isStepProcessing(step.id)}
                      title="Reject"
                      className="p-2 bg-error-600 hover:bg-error-700 text-white rounded transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
                    >
                      <XCircle className="w-4 h-4" />
                    </button>
                  </div>
                )}

                {/* Status Indicator for Completed/Running */}
                {step.status === 'completed' && (
                  <CheckCircle className="w-5 h-5 text-success-400" />
                )}
                {step.status === 'approved' && (
                  <Clock className="w-5 h-5 text-blue-400 animate-spin" />
                )}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Right Panel - Execution Output (Expanded to 60% width) */}
      <div className="w-3/5 flex-shrink-0">
        <div className="bg-gradient-to-br from-slate-800 to-slate-900 rounded-lg shadow-lg border border-slate-700 p-5 h-full flex flex-col">
          <div className="flex items-center gap-2 mb-4">
            <Activity className="w-5 h-5 text-primary-400" />
            <h3 className="text-lg font-semibold text-white">Execution Output</h3>
          </div>
          
          {selectedStepData ? (
            <div className="flex-1 overflow-y-auto space-y-4">
              {/* Step Details Header */}
              <div className="bg-slate-900/50 rounded-lg border border-slate-600/50 p-4">
                <div className="flex items-center gap-2 mb-2">
                  <div className={`w-6 h-6 rounded-full flex items-center justify-center text-xs font-bold border-2 ${
                    selectedStepData.status === 'completed' ? 'bg-success-500/20 border-success-500 text-success-400' :
                    selectedStepData.status === 'failed' ? 'bg-error-500/20 border-error-500 text-error-400' :
                    selectedStepData.status === 'approved' ? 'bg-blue-500/20 border-blue-500 text-blue-400' :
                    'bg-slate-700 border-slate-600 text-slate-300'
                  }`}>
                    {plan.steps?.findIndex(s => s.id === selectedStep)! + 1}
                  </div>
                  <div className="text-sm font-medium text-slate-200">{selectedStepData.action}</div>
                </div>
                <div className="flex items-center gap-3 mt-2">
                  {getStatusBadge(selectedStepData.status)}
                  <div className="flex items-center gap-1 text-xs text-slate-400">
                    <Users className="w-3 h-3" />
                    <span>{selectedStepData.agent}</span>
                  </div>
                </div>
              </div>

              {/* Agent Messages - show progress and final result */}
              <div className="flex-1 flex flex-col min-h-0 space-y-3">
                {messagesError && <p role="alert" className="text-sm text-red-300">{messagesError}</p>}
                {stepMessages.length > 0 ? (
                  (() => {
                    // Check if we have a result message
                    const hasResult = stepMessages.some(m => m.message_type === 'action_response')
                      || Boolean(committedReplyFallback(selectedStepData, stepMessages));
                    const hasError = stepMessages.some(m => m.message_type === 'error');
                    
                    return stepMessages.map((msg) => (
                      <div key={msg.id} className="animate-fadeIn">
                        {/* Progress Message - only show if no result/error yet */}
                        {msg.message_type === 'progress' && !hasResult && !hasError && (
                          <div className="flex items-start gap-2 p-3 bg-blue-500/10 border border-blue-500/30 rounded-lg">
                            <Activity className="w-4 h-4 text-blue-400 mt-0.5 animate-pulse" />
                            <div className="flex-1">
                              <span className="text-xs font-semibold text-blue-300 block mb-1">IN PROGRESS</span>
                              <p className="text-sm text-blue-100">{msg.content}</p>
                            </div>
                          </div>
                        )}
                        
                        {/* Result Message */}
                        {msg.message_type === 'action_response' && (
                          <div className="flex-1 flex flex-col min-h-0">
                            <div className="flex items-center gap-2 mb-3">
                              <Zap className="w-4 h-4 text-yellow-400" />
                              <span className="text-xs font-semibold text-slate-400">RESULT</span>
                            </div>
                            <div 
                              className="flex-1 p-5 bg-slate-900 rounded-lg border border-slate-600 overflow-y-auto shadow-inner custom-scrollbar prose prose-invert prose-sm max-w-none"
                              dangerouslySetInnerHTML={renderSafeMarkdown(extractResult(msg.content))}
                              style={{
                                fontSize: '0.875rem',
                                lineHeight: '1.6',
                              }}
                            />
                          </div>
                        )}
                        
                        {/* Error Message */}
                        {msg.message_type === 'error' && (
                          <div className="p-4 bg-error-500/10 border border-error-500/30 rounded-lg text-sm text-error-400 flex items-start gap-2">
                            <XCircle className="w-5 h-5 flex-shrink-0 mt-0.5" />
                            <div>
                              <strong className="block mb-1">Error Occurred</strong>
                              <span>{msg.content}</span>
                            </div>
                          </div>
                        )}
                        {stepMessages.length > 0 && committedReplyFallback(selectedStepData, stepMessages) && (
                          <div className="flex-1 p-5 bg-slate-900 rounded-lg border border-slate-600 overflow-y-auto shadow-inner custom-scrollbar prose prose-invert prose-sm max-w-none"
                            dangerouslySetInnerHTML={renderSafeMarkdown(extractResult(selectedStepData.agent_reply!))}
                          />
                        )}
                      </div>
                    ));
                  })()
                ) : (
                  <>
                    {/* Fallback to agent_reply if no messages */}
                    {selectedStepData.agent_reply ? (
                      <div className="flex-1 flex flex-col min-h-0">
                        <div className="flex items-center gap-2 mb-3">
                          <Zap className="w-4 h-4 text-yellow-400" />
                          <span className="text-xs font-semibold text-slate-400">RESULT</span>
                        </div>
                        <div 
                          className="flex-1 p-5 bg-slate-900 rounded-lg border border-slate-600 overflow-y-auto shadow-inner custom-scrollbar prose prose-invert prose-sm max-w-none"
                          dangerouslySetInnerHTML={renderSafeMarkdown(extractResult(selectedStepData.agent_reply))}
                          style={{
                            fontSize: '0.875rem',
                            lineHeight: '1.6',
                          }}
                        />
                      </div>
                    ) : loadingMessages ? (
                      <div className="text-center text-slate-500 text-sm py-8">
                        <Activity className="w-8 h-8 mx-auto mb-2 opacity-50 animate-pulse" />
                        <p>Loading...</p>
                      </div>
                    ) : (
                      <div className="text-center text-slate-500 text-sm py-8">
                        {selectedStepData.status === 'planned' || selectedStepData.status === 'awaiting_feedback' ? (
                          <div>
                            <Clock className="w-8 h-8 mx-auto mb-2 opacity-50" />
                            <p>Awaiting approval</p>
                          </div>
                        ) : selectedStepData.status === 'executing' || selectedStepData.status === 'approved' ? (
                          <div>
                            <Activity className="w-8 h-8 mx-auto mb-2 opacity-50 animate-pulse" />
                            <p>Agent is working...</p>
                          </div>
                        ) : (
                          <div>
                            <Clock className="w-8 h-8 mx-auto mb-2 opacity-50" />
                            <p>No output yet</p>
                          </div>
                        )}
                      </div>
                    )}
                  </>
                )}
              </div>

              {/* Legacy error message display */}
              {selectedStepData.error_message && !stepMessages.some(m => m.message_type === 'error') && (
                <div className="p-4 bg-error-500/10 border border-error-500/30 rounded-lg text-sm text-error-400 flex items-start gap-2">
                  <XCircle className="w-5 h-5 flex-shrink-0 mt-0.5" />
                  <div>
                    <strong className="block mb-1">Error Occurred</strong>
                    <span>{selectedStepData.error_message}</span>
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div className="flex-1 flex items-center justify-center text-slate-500 text-sm">
              <div className="text-center">
                <Play className="w-12 h-12 mx-auto mb-3 opacity-50" />
                <p>Select a step to view details</p>
              </div>
            </div>
          )}
        </div>
      </div>
      </div>

      {/* Task Injection - Only show for in-progress plans */}
      {plan.overall_status === 'in_progress' && (
        <div className="mt-4">
          <TaskInjection
            planId={plan.id}
            sessionId={plan.session_id}
            objective={plan.initial_goal}
            currentSteps={plan.steps?.map(step => ({
              id: step.id,
              order: step.order || 0,
              action: step.action,
              agent: step.agent,
              status: step.status
            })) || []}
            onTaskInjected={async () => {
              // Refresh the plan to show the new task
              if (onRefreshPlan) {
                await onRefreshPlan();
              } else {
                window.location.reload(); // Fallback
              }
            }}
          />
        </div>
      )}
    </div>
  );
};
