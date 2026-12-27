import { useState } from 'react';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { TrendingUp } from 'lucide-react';
import { TaskList } from './components/TaskList';
import { TaskInput } from './components/TaskInput';
import { PlanView } from './components/PlanView';
import { UserHistory } from './components/UserHistory';
import { IQResearch } from './components/IQResearch';
import { apiClient, apiErrorMessage, Plan } from './lib/api';
import { ChatFab } from './chat/ChatFab';
import './App.css';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
});

function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <AppContent />
      <ChatFab />
    </QueryClientProvider>
  );
}

function AppContent() {
  const [selectedSession, setSelectedSession] = useState<string | null>(null);
  const [selectedPlanId, setSelectedPlanId] = useState<string | null>(null);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [isCreatingPlan, setIsCreatingPlan] = useState(false);
  const [view, setView] = useState<'new' | 'detail' | 'history' | 'iq'>('new');
  const [error, setError] = useState<string | null>(null);
  const health = useQuery({
    queryKey: ['backend-health'],
    queryFn: () => apiClient.healthCheck(),
    refetchInterval: 30000,
    retry: false,
  });
  const identity = useQuery({
    queryKey: ['current-user'],
    queryFn: () => apiClient.currentUser(),
    refetchInterval: 30000,
    retry: false,
  });

  const handleTaskSelect = async (sessionId: string, planId: string) => {
    setError(null);
    try {
      const planData = await apiClient.getPlan(sessionId, planId);
      setPlan(planData);
      setSelectedSession(sessionId);
      setSelectedPlanId(planId);
      setView('detail');
    } catch (err) {
      setError(apiErrorMessage(err, 'Could not load the research plan.'));
    }
  };

  const handleCreatePlan = async (objective: string, ticker?: string) => {
    setIsCreatingPlan(true);
    setError(null);
    
    try {
      const inputTask = {
        description: objective,
        ticker: ticker
        // No session_id - backend will create new one
      };
      
      const newPlan = await apiClient.createPlan(inputTask);
      setPlan(newPlan);
      setSelectedSession(newPlan.session_id);
      setSelectedPlanId(newPlan.id);
      setView('detail');
      return true;
    } catch (err) {
      setError(apiErrorMessage(err, 'Could not create the plan. Check service access and backend logs.'));
      return false;
    } finally {
      setIsCreatingPlan(false);
    }
  };

  const handleNewTask = () => {
    setPlan(null);
    setSelectedSession(null);
    setSelectedPlanId(null);
    setError(null);
    setView('new');
  };

  const refreshPlan = async () => {
    if (!selectedSession || !selectedPlanId) return;
    
    try {
      const updatedPlan = await apiClient.getPlan(selectedSession, selectedPlanId);
      setPlan(updatedPlan);
    } catch (err) {
      setError(apiErrorMessage(err, 'Could not refresh the research plan.'));
    }
  };

  return (
    <div className="min-h-screen bg-slate-900 text-slate-100 flex flex-col">
      {/* Header */}
      <header className="bg-slate-800 border-b border-slate-700">
        <div className="px-6 py-4">
          <div className="flex items-center justify-between">
            <div className="flex items-center space-x-3">
              <TrendingUp className="w-8 h-8 text-primary-500" />
              <div>
                <h1 className="text-2xl font-bold text-white">
                  Financial Research Platform
                </h1>
                <p className="text-sm text-slate-400">
                  Multi-Agent Equity Analysis System
                </p>
              </div>
            </div>
            <div className="flex items-center space-x-2 text-sm">
              <div className="px-3 py-1 bg-slate-700 text-slate-200 rounded-full">
                {identity.isLoading ? 'Checking sign-in' : identity.isError ? 'Sign-in unavailable' :
                  identity.data?.identity_assurance === 'entra_jwt_validated' ? 'Signed in with Entra' :
                    'Unverified development identity'}
              </div>
              <div
                className="px-3 py-1 bg-slate-700 text-slate-200 rounded-full"
                title="This only checks backend startup, not its downstream services."
              >
                {health.isLoading ? 'Checking backend' : health.isError ? 'Backend unavailable' : 'Backend started'}
              </div>
            </div>
          </div>
        </div>
      </header>

      {/* Navigation */}
      <div className="bg-slate-800 border-b border-slate-700">
        <div className="px-6">
          <div className="flex space-x-1">
            <button
              onClick={handleNewTask}
              className={`px-6 py-3 font-medium transition-colors ${
                view === 'new'
                  ? 'text-primary-400 border-b-2 border-primary-400'
                  : 'text-slate-400 hover:text-slate-300'
              }`}
            >
              New Research
            </button>
            <button
              onClick={() => plan && setView('detail')}
              className={`px-6 py-3 font-medium transition-colors ${
                view === 'detail'
                  ? 'text-primary-400 border-b-2 border-primary-400'
                  : 'text-slate-400 hover:text-slate-300'
              }`}
              disabled={!plan}
            >
              Task Details
            </button>
            <button
              onClick={() => setView('history')}
              className={`px-6 py-3 font-medium transition-colors ${
                view === 'history'
                  ? 'text-primary-400 border-b-2 border-primary-400'
                  : 'text-slate-400 hover:text-slate-300'
              }`}
            >
              History
            </button>
            <button
              onClick={() => setView('iq')}
              className={`px-6 py-3 font-medium transition-colors ${
                view === 'iq'
                  ? 'text-primary-400 border-b-2 border-primary-400'
                  : 'text-slate-400 hover:text-slate-300'
              }`}
            >
              IQ Sources
            </button>
          </div>
        </div>
      </div>

      {/* Main Content - 3 Panel Layout */}
      <div className="flex-1 flex overflow-hidden">
        {/* Left Sidebar - Compact Task List */}
        <div className="w-56 flex-shrink-0">
          <TaskList
            onTaskSelect={handleTaskSelect}
            selectedPlanId={selectedPlanId}
          />
        </div>

        {/* Center/Right Panel - Main Content Area with Right Output Panel */}
        <div className="flex-1 flex overflow-hidden">
          <div className="flex-1 overflow-y-auto bg-slate-900 p-6">
            {error && (
              <div role="alert" className="mb-4 rounded border border-red-500/40 bg-red-500/10 p-3 text-sm text-red-200">
                {error}
              </div>
            )}
            {view === 'new' && (
              <TaskInput
                onSubmit={handleCreatePlan}
                isLoading={isCreatingPlan}
              />
            )}
            
            {view === 'history' && (
              <div className="max-w-4xl mx-auto">
                <UserHistory onSelectTask={handleTaskSelect} />
              </div>
            )}
            {view === 'iq' && <IQResearch />}
            
            {view === 'detail' && plan && (
              <div className="h-full">
                <PlanView
                  plan={plan}
                  onDecidePlan={async (approved) => {
                    setError(null);
                    try {
                      const updated = await apiClient.approvePlan({
                        session_id: plan.session_id,
                        plan_id: plan.id,
                        approved,
                        approval_hash: plan.plan_approval_hash,
                      });
                      setPlan(updated);
                    } catch (err) {
                      setError(apiErrorMessage(err, 'Could not record the plan decision.'));
                    }
                  }}
                  onApprove={async (stepId) => {
                    setError(null);
                    try {
                      const result = await apiClient.approveStep({
                        session_id: plan.session_id,
                        plan_id: plan.id,
                        step_id: stepId,
                        approved: true,
                        approval_hash: plan.steps.find(step => step.id === stepId)?.approval_hash ?? ''
                      });
                      if (!result.success) setError('The step could not be completed. Review its status and backend logs.');
                      await refreshPlan();
                    } catch (err) {
                      setError(apiErrorMessage(err, 'Could not approve the step.'));
                    }
                  }}
                  onReject={async (stepId, reason) => {
                    setError(null);
                    try {
                      const result = await apiClient.approveStep({
                        session_id: plan.session_id,
                        plan_id: plan.id,
                        step_id: stepId,
                        approved: false,
                        human_feedback: reason,
                        approval_hash: plan.steps.find(step => step.id === stepId)?.approval_hash ?? ''
                      });
                      if (!result.success) setError('The step could not be rejected. Review its status and backend logs.');
                      await refreshPlan();
                    } catch (err) {
                      setError(apiErrorMessage(err, 'Could not reject the step.'));
                    }
                  }}
                  onRefreshPlan={refreshPlan}
                  isExecuting={false}
                />
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Footer */}
      <footer className="bg-slate-800 border-t border-slate-700">
        <div className="px-6 py-4">
          <div className="flex items-center justify-between text-sm text-slate-400">
            <div>
              Powered by Microsoft Agent Framework & Foundation Framework
            </div>
            <div>
              v2.0.0 | Dynamic Planning
            </div>
          </div>
        </div>
      </footer>
    </div>
  );
}

export default App;
