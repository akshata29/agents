import { useState, useEffect, useRef } from 'react';
import { useQuery } from '@tanstack/react-query';
import { apiClient } from '../api';
import { WebSocketMessage } from '../types';
import { ExportDropdown } from './ExportDropdown';
import {
  Activity,
  CheckCircle,
  XCircle,
  Clock,
  Loader2,
  AlertCircle,
  FileText,
} from 'lucide-react';
import MarkdownRenderer from './MarkdownRenderer';

interface ExecutionMonitorProps {
  executionId: string;
}

export default function ExecutionMonitor({ executionId }: ExecutionMonitorProps) {
  const [wsMessages, setWsMessages] = useState<WebSocketMessage[]>([]);
  const [wsConnected, setWsConnected] = useState(false);
  const isCompleteRef = useRef(false);
  const lastStatusRef = useRef<any>(null);

  // Fetch execution status
  const { data: status, refetch } = useQuery({
    queryKey: ['executionStatus', executionId],
    queryFn: async () => {
      // Don't make the API call if already complete
      if (isCompleteRef.current && lastStatusRef.current) {
        return lastStatusRef.current; // Return cached status
      }
      const result = await apiClient.getExecutionStatus(executionId);
      lastStatusRef.current = result; // Cache the result
      return result;
    },
    refetchInterval: () => {
      // Return false if complete to stop scheduling new intervals
      if (isCompleteRef.current) {
        return false;
      }
      return 2000;
    },
    refetchIntervalInBackground: false,
    enabled: !!executionId,
  });

  // Stop polling when execution completes
  useEffect(() => {
    if (status && !isCompleteRef.current) {
      const complete = status.status === 'success' || 
                      status.status === 'completed' || 
                      status.status === 'failed' || 
                      status.status === 'cancelled';
      
      if (complete) {
        isCompleteRef.current = true;
      }
    }
  }, [status, executionId]);

  // WebSocket connection for real-time updates
  useEffect(() => {
    if (!executionId) return;

    const ws = apiClient.connectWebSocket(executionId);

    ws.onopen = () => {
      console.log('WebSocket connected');
      setWsConnected(true);
    };

    ws.onmessage = (event) => {
      const message: WebSocketMessage = JSON.parse(event.data);
      setWsMessages((prev) => [...prev, message]);
      // Trigger a refetch when we get updates
      refetch();
    };

    ws.onerror = (error) => {
      console.error('WebSocket error:', error);
      setWsConnected(false);
    };

    ws.onclose = () => {
      console.log('WebSocket disconnected');
      setWsConnected(false);
    };

    return () => {
      ws.close();
    };
  }, [executionId, refetch]);

  if (!status) {
    return (
      <div className="flex items-center justify-center h-64">
        <Loader2 className="w-8 h-8 text-primary-500 animate-spin" />
      </div>
    );
  }

  const getStatusIcon = (statusValue: string) => {
    switch (statusValue) {
      case 'success':
      case 'completed':
        return <CheckCircle className="w-5 h-5 text-success-500" />;
      case 'failed':
        return <XCircle className="w-5 h-5 text-error-500" />;
      case 'running':
        return <Loader2 className="w-5 h-5 text-primary-500 animate-spin" />;
      case 'pending':
        return <Clock className="w-5 h-5 text-warning-500" />;
      default:
        return <AlertCircle className="w-5 h-5 text-slate-500" />;
    }
  };

  const getStatusColor = (statusValue: string) => {
    switch (statusValue) {
      case 'success':
      case 'completed':
        return 'text-success-500 bg-success-500/10 border-success-500';
      case 'failed':
        return 'text-error-500 bg-error-500/10 border-error-500';
      case 'running':
        return 'text-primary-500 bg-primary-500/10 border-primary-500';
      case 'pending':
        return 'text-warning-500 bg-warning-500/10 border-warning-500';
      default:
        return 'text-slate-500 bg-slate-500/10 border-slate-500';
    }
  };

  return (
    <div className="space-y-6">
      {/* Status Header */}
      <div className="card">
        <div className="card-header">
          <div className="flex items-center justify-between">
            <div className="flex-1">
              <h2 className="text-xl font-bold text-white flex items-center space-x-2">
                <Activity className="w-5 h-5" />
                <span>Execution Monitor</span>
              </h2>
              {status.metadata?.topic && (
                <p className="text-base text-primary-300 mt-2 font-medium">
                  📋 {status.metadata.topic}
                </p>
              )}
              <p className="text-sm text-slate-400 mt-1">ID: {executionId}</p>
            </div>
            <div className="flex items-center space-x-3">
              {wsConnected ? (
                <div className="flex items-center space-x-2 px-3 py-1 bg-success-500/20 text-success-400 rounded-full text-sm">
                  <div className="w-2 h-2 bg-success-500 rounded-full animate-pulse" />
                  <span>Live</span>
                </div>
              ) : (
                <div className="flex items-center space-x-2 px-3 py-1 bg-slate-700 text-slate-400 rounded-full text-sm">
                  <div className="w-2 h-2 bg-slate-500 rounded-full" />
                  <span>Polling</span>
                </div>
              )}
              <div className={`px-4 py-2 rounded-lg border-2 font-medium ${getStatusColor(status.status)}`}>
                <div className="flex items-center space-x-2">
                  {getStatusIcon(status.status)}
                  <span className="uppercase text-sm">{status.status}</span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Progress Bar */}
      <div className="card">
        <div className="card-body">
          <div className="space-y-2">
            <div className="flex items-center justify-between text-sm">
              <span className="text-slate-300">Overall Progress</span>
              <span className="font-bold text-white">{Math.round(status.progress)}%</span>
            </div>
            <div className="w-full bg-slate-700 rounded-full h-3 overflow-hidden">
              <div
                className="bg-gradient-to-r from-primary-600 to-primary-400 h-full transition-all duration-500 ease-out"
                style={{ width: `${status.progress}%` }}
              />
            </div>
            <div className="flex items-center justify-between text-xs text-slate-400">
              <span>
                {status.completed_tasks.length} completed, {status.failed_tasks.length} failed
              </span>
              {status.duration && <span>{Math.round(status.duration)}s elapsed</span>}
            </div>
          </div>
        </div>
      </div>

      {/* Current Task */}
      {status.current_task && (
        <div className="card border-2 border-primary-500/30">
          <div className="card-body">
            <div className="flex items-center space-x-3">
              {status.status === 'running' ? (
                <Loader2 className="w-6 h-6 text-primary-500 animate-spin" />
              ) : (
                <CheckCircle className="w-6 h-6 text-success-500" />
              )}
              <div>
                <p className="text-sm text-slate-400">
                  {status.status === 'running' ? 'Currently Executing' : 'Last Task'}
                </p>
                <p className="text-lg font-bold text-white">{status.current_task}</p>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Task Progress */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Technical Details */}
        {status.metadata && (
          <div className="card border-2 border-primary-500/30">
            <div className="card-header">
              <h3 className="text-lg font-bold text-white flex items-center space-x-2">
                <Activity className="w-5 h-5 text-primary-500" />
                <span>Technical Details</span>
              </h3>
            </div>
            <div className="card-body space-y-4">
              <div>
                <p className="text-xs text-slate-500 uppercase tracking-wide mb-1">Execution Mode</p>
                <p className="text-sm font-medium text-white">
                  {status.metadata?.execution_mode === 'code'
                    ? '⚙️ Code-Based'
                    : status.metadata?.execution_mode === 'maf-workflow'
                      ? '🔗 MAF Workflow'
                      : '🔄 Research Workflow'}
                </p>
                <p className="text-xs text-slate-400 mt-0.5">{status.metadata?.workflow_engine || 'N/A'}</p>
              </div>

              <div>
                <p className="text-xs text-slate-500 uppercase tracking-wide mb-1">Orchestration Pattern</p>
                <p className="text-sm font-medium text-primary-400">{status.metadata?.orchestration_pattern || 'N/A'}</p>
              </div>

              <div>
                <p className="text-xs text-slate-500 uppercase tracking-wide mb-1">Framework</p>
                <p className="text-sm font-medium text-white">{status.metadata?.framework || 'N/A'}</p>
              </div>

              <div className="pt-3 border-t border-slate-700">
                <p className="text-xs text-slate-500 uppercase tracking-wide mb-2">Execution Stats</p>
                <div className="space-y-2">
                  {status.metadata?.agent_count && (
                    <div className="flex justify-between items-center">
                      <span className="text-xs text-slate-400">Total Agents</span>
                      <span className="text-sm font-medium text-white">{status.metadata.agent_count}</span>
                    </div>
                  )}
                  {status.metadata?.parallel_tasks && (
                    <div className="flex justify-between items-center">
                      <span className="text-xs text-slate-400">Parallel Tasks</span>
                      <span className="text-sm font-medium text-white">{status.metadata.parallel_tasks}</span>
                    </div>
                  )}
                  {status.metadata?.total_phases && (
                    <div className="flex justify-between items-center">
                      <span className="text-xs text-slate-400">Total Phases</span>
                      <span className="text-sm font-medium text-white">{status.metadata.total_phases}</span>
                    </div>
                  )}
                </div>
              </div>

              {status.metadata?.agents_used && Array.isArray(status.metadata.agents_used) && status.metadata.agents_used.length > 0 && (
                <div className="pt-3 border-t border-slate-700">
                  <p className="text-xs text-slate-500 uppercase tracking-wide mb-2">Agents Used</p>
                  <div className="flex flex-wrap gap-1">
                    {status.metadata.agents_used.map((agent: string, idx: number) => (
                      <span
                        key={idx}
                        className="px-2 py-1 text-xs bg-primary-500/20 text-primary-300 rounded border border-primary-500/30"
                      >
                        {agent}
                      </span>
                    ))}
                  </div>
                </div>
              )}

              {status.metadata?.pattern_details && typeof status.metadata.pattern_details === 'object' && (
                <div className="pt-3 border-t border-slate-700">
                  <p className="text-xs text-slate-500 uppercase tracking-wide mb-2">Pattern Details</p>
                  <div className="space-y-1.5">
                    {Object.entries(status.metadata.pattern_details).map(([key, value]) => (
                      <div key={key} className="text-xs">
                        <span className="text-slate-500">{key.replace(/_/g, ' ')}:</span>{' '}
                        <span className="text-slate-300">{String(value)}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        )}

        {/* Completed Tasks */}
        <div className="card">
          <div className="card-header">
            <h3 className="text-lg font-bold text-white flex items-center space-x-2">
              <CheckCircle className="w-5 h-5 text-success-500" />
              <span>Completed Tasks ({status.completed_tasks.length})</span>
            </h3>
          </div>
          <div className="card-body">
            {status.completed_tasks.length === 0 ? (
              <p className="text-slate-500 text-sm">No tasks completed yet</p>
            ) : (
              <div className="space-y-2 max-h-96 overflow-y-auto">
                {status.completed_tasks.map((task: string, index: number) => (
                  <div
                    key={index}
                    className="flex items-center space-x-2 p-3 bg-success-500/10 border border-success-500/30 rounded-lg"
                  >
                    <CheckCircle className="w-4 h-4 text-success-500 flex-shrink-0" />
                    <span className="text-sm text-slate-200">{task}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>

        {/* Failed Tasks */}
        <div className="card">
          <div className="card-header">
            <h3 className="text-lg font-bold text-white flex items-center space-x-2">
              <XCircle className="w-5 h-5 text-error-500" />
              <span>Failed Tasks ({status.failed_tasks.length})</span>
            </h3>
          </div>
          <div className="card-body">
            {status.failed_tasks.length === 0 ? (
              <p className="text-slate-500 text-sm">No failed tasks</p>
            ) : (
              <div className="space-y-2 max-h-96 overflow-y-auto">
                {status.failed_tasks.map((task: string, index: number) => (
                  <div
                    key={index}
                    className="flex items-center space-x-2 p-3 bg-error-500/10 border border-error-500/30 rounded-lg"
                  >
                    <XCircle className="w-4 h-4 text-error-500 flex-shrink-0" />
                    <span className="text-sm text-slate-200">{task}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Task Execution Details - Shows detailed outputs for each task/phase */}
      {status.result && (status.result.core_concepts || status.result.research_plan || status.result.final_report) && (
        <div className="card border-2 border-primary-500/30">
          <div className="card-header">
            <h3 className="text-lg font-bold text-white flex items-center space-x-2">
              <FileText className="w-5 h-5 text-primary-500" />
              <span>Detailed Research Outputs</span>
            </h3>
            <p className="text-xs text-slate-400 mt-1">Expand each section to view detailed research findings</p>
          </div>
          <div className="card-body space-y-3">
            {/* Research Plan */}
            {status.result.research_plan && status.result.research_plan.trim() && (
              <details className="group">
                <summary className="cursor-pointer p-3 bg-slate-700/50 rounded-lg border border-slate-600 hover:border-primary-500/50 transition-all">
                  <span className="font-semibold text-primary-400">📋 Research Plan</span>
                  <span className="text-xs text-slate-400 ml-2">(Click to expand)</span>
                </summary>
                <div className="mt-2 p-4 bg-slate-800/50 rounded-lg border border-slate-700">
                  <MarkdownRenderer content={status.result.research_plan} />
                </div>
              </details>
            )}

            {/* Core Concepts */}
            {status.result.core_concepts && status.result.core_concepts.trim() && (
              <details className="group">
                <summary className="cursor-pointer p-3 bg-slate-700/50 rounded-lg border border-slate-600 hover:border-primary-500/50 transition-all">
                  <span className="font-semibold text-blue-400">🧠 Core Concepts & Definitions</span>
                  <span className="text-xs text-slate-400 ml-2">(Click to expand)</span>
                </summary>
                <div className="mt-2 p-4 bg-slate-800/50 rounded-lg border border-slate-700 max-h-96 overflow-y-auto">
                  <MarkdownRenderer content={status.result.core_concepts} />
                </div>
              </details>
            )}

            {/* Current State */}
            {status.result.current_state && status.result.current_state.trim() && (
              <details className="group">
                <summary className="cursor-pointer p-3 bg-slate-700/50 rounded-lg border border-slate-600 hover:border-primary-500/50 transition-all">
                  <span className="font-semibold text-green-400">📊 Current State & Recent Developments</span>
                  <span className="text-xs text-slate-400 ml-2">(Click to expand)</span>
                </summary>
                <div className="mt-2 p-4 bg-slate-800/50 rounded-lg border border-slate-700 max-h-96 overflow-y-auto">
                  <MarkdownRenderer content={status.result.current_state} />
                </div>
              </details>
            )}

            {/* Applications */}
            {status.result.applications && status.result.applications.trim() && (
              <details className="group">
                <summary className="cursor-pointer p-3 bg-slate-700/50 rounded-lg border border-slate-600 hover:border-primary-500/50 transition-all">
                  <span className="font-semibold text-yellow-400">🔧 Practical Applications & Use Cases</span>
                  <span className="text-xs text-slate-400 ml-2">(Click to expand)</span>
                </summary>
                <div className="mt-2 p-4 bg-slate-800/50 rounded-lg border border-slate-700 max-h-96 overflow-y-auto">
                  <MarkdownRenderer content={status.result.applications} />
                </div>
              </details>
            )}

            {/* Challenges */}
            {status.result.challenges && status.result.challenges.trim() && (
              <details className="group">
                <summary className="cursor-pointer p-3 bg-slate-700/50 rounded-lg border border-slate-600 hover:border-primary-500/50 transition-all">
                  <span className="font-semibold text-orange-400">⚠️ Challenges & Limitations</span>
                  <span className="text-xs text-slate-400 ml-2">(Click to expand)</span>
                </summary>
                <div className="mt-2 p-4 bg-slate-800/50 rounded-lg border border-slate-700 max-h-96 overflow-y-auto">
                  <MarkdownRenderer content={status.result.challenges} />
                </div>
              </details>
            )}

            {/* Future Trends */}
            {status.result.future_trends && status.result.future_trends.trim() && (
              <details className="group">
                <summary className="cursor-pointer p-3 bg-slate-700/50 rounded-lg border border-slate-600 hover:border-primary-500/50 transition-all">
                  <span className="font-semibold text-purple-400">🔮 Future Trends & Predictions</span>
                  <span className="text-xs text-slate-400 ml-2">(Click to expand)</span>
                </summary>
                <div className="mt-2 p-4 bg-slate-800/50 rounded-lg border border-slate-700 max-h-96 overflow-y-auto">
                  <MarkdownRenderer content={status.result.future_trends} />
                </div>
              </details>
            )}

            {/* Final Report (for workflow mode) */}
            {status.result.final_report && status.result.final_report.trim() && (
              <details className="group">
                <summary className="cursor-pointer p-3 bg-slate-700/50 rounded-lg border border-slate-600 hover:border-success-500/50 transition-all">
                  <div className="flex items-center justify-between">
                    <div>
                      <span className="font-semibold text-success-400">📝 Final Research Report</span>
                      <span className="text-xs text-slate-400 ml-2">(Click to expand)</span>
                    </div>
                    <div className="flex items-center gap-2" onClick={(e) => e.stopPropagation()}>
                      <ExportDropdown
                        executionId={executionId}
                        reportContent={status.result.final_report}
                        reportTitle={status.topic || 'Research Report'}
                      />
                    </div>
                  </div>
                </summary>
                <div className="mt-2 p-4 bg-slate-800/50 rounded-lg border border-slate-700 max-h-96 overflow-y-auto">
                  <MarkdownRenderer content={status.result.final_report} />
                </div>
              </details>
            )}
          </div>
        </div>
      )}

      {/* Results */}
      {(status.status === 'success' || status.status === 'completed') && status.result && (
        <div className="card border-2 border-success-500/30">
          <div className="card-header">
            <h3 className="text-lg font-bold text-white flex items-center space-x-2">
              <FileText className="w-5 h-5 text-success-500" />
              <span>Research Results</span>
            </h3>
          </div>
          <div className="card-body space-y-6">
            {/* Executive Summary */}
            {status.result.executive_summary && (
              <div>
                <h4 className="text-md font-bold text-primary-400 mb-3 flex items-center space-x-2">
                  <FileText className="w-4 h-4" />
                  <span>Executive Summary</span>
                </h4>
                <div className="p-4 bg-slate-700/50 rounded-lg border border-slate-600">
                  <MarkdownRenderer content={status.result.executive_summary} />
                </div>
              </div>
            )}

            {/* Research Plan */}
            {status.result.research_plan && (
              <div>
                <h4 className="text-md font-bold text-primary-400 mb-3">Research Plan</h4>
                <div className="p-4 bg-slate-700/50 rounded-lg border border-slate-600">
                  <MarkdownRenderer content={status.result.research_plan} />
                </div>
              </div>
            )}

            {/* Research Findings Sections */}
            {['core_concepts', 'current_state', 'applications', 'challenges', 'future_trends'].map((key) => {
              if (status.result[key]) {
                return (
                  <div key={key}>
                    <h4 className="text-md font-bold text-primary-400 mb-3 capitalize">
                      {key.replace(/_/g, ' ')}
                    </h4>
                    <div className="p-4 bg-slate-700/50 rounded-lg border border-slate-600">
                      <MarkdownRenderer content={status.result[key]} />
                    </div>
                  </div>
                );
              }
              return null;
            })}

            {/* Final Report */}
            {status.result.final_report && (
              <div>
                <div className="flex items-center justify-between mb-3">
                  <h4 className="text-md font-bold text-success-400 flex items-center space-x-2">
                    <CheckCircle className="w-4 h-4" />
                    <span>Final Research Report</span>
                  </h4>
                  <ExportDropdown
                    executionId={executionId}
                    reportContent={status.result.final_report}
                    reportTitle={status.topic || 'Research Report'}
                  />
                </div>
                <div className="p-6 bg-gradient-to-br from-slate-700/50 to-slate-800/50 rounded-lg border-2 border-success-500/30">
                  <div className="prose prose-invert max-w-none">
                    <MarkdownRenderer content={status.result.final_report} />
                  </div>
                </div>
              </div>
            )}

            {/* Validation Results */}
            {status.result.validation_results && (
              <div>
                <h4 className="text-md font-bold text-primary-400 mb-3">Validation Results</h4>
                <div className="p-4 bg-slate-700/50 rounded-lg border border-slate-600">
                  <MarkdownRenderer content={status.result.validation_results} />
                </div>
              </div>
            )}

            {/* All Other Results (fallback) */}
            {!status.result.final_report && 
             !status.result.executive_summary && 
             !status.result.research_plan && (
              <div className="p-4 bg-slate-700/50 rounded-lg border border-slate-600">
                <pre className="whitespace-pre-wrap text-sm text-slate-200 font-mono overflow-x-auto">
                  {JSON.stringify(status.result, null, 2)}
                </pre>
              </div>
            )}
          </div>
        </div>
      )}

      {/* Error Display */}
      {status.error && (
        <div className="card border-2 border-error-500/30">
          <div className="card-header">
            <h3 className="text-lg font-bold text-white flex items-center space-x-2">
              <AlertCircle className="w-5 h-5 text-error-500" />
              <span>Error</span>
            </h3>
          </div>
          <div className="card-body">
            <div className="p-4 bg-error-500/10 rounded-lg">
              <p className="text-error-400 text-sm font-mono">{status.error}</p>
            </div>
          </div>
        </div>
      )}

      {/* WebSocket Messages Log */}
      {wsMessages.length > 0 && (
        <div className="card">
          <div className="card-header">
            <h3 className="text-lg font-bold text-white">Real-Time Event Log</h3>
          </div>
          <div className="card-body">
            <div className="space-y-2 max-h-64 overflow-y-auto">
              {wsMessages.slice(-10).reverse().map((msg, index) => (
                <div key={index} className="p-2 bg-slate-700/50 rounded text-xs font-mono">
                  <span className="text-slate-500">[{msg.type}]</span>{' '}
                  <span className="text-slate-300">
                    {msg.message || msg.task_name || 'Update received'}
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
