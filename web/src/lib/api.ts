import {
  User,
  ProblemOpportunity,
  Project,
  ProjectFile,
  Approval,
  SystemHealth,
  ResearchSession,
  DeploymentRecord,
  TeacherExplanation,
  IntegrationsStatus,
  BenchmarkCase,
  BenchmarkRunRecord,
} from '@/types';

class ApiClient {
  private baseUrl: string = (process.env.NEXT_PUBLIC_API_URL || '').replace(/\/+$/, '');
  private tokenKey: string = 'p2p_token';
  private userKey: string = 'p2p_user';

  getToken(): string | null {
    if (typeof window === 'undefined') return null;
    return localStorage.getItem(this.tokenKey);
  }

  setToken(token: string | null) {
    if (typeof window === 'undefined') return;
    if (token) {
      localStorage.setItem(this.tokenKey, token);
    } else {
      localStorage.removeItem(this.tokenKey);
    }
  }

  getUser(): User | null {
    if (typeof window === 'undefined') return null;
    const raw = localStorage.getItem(this.userKey);
    try {
      return raw ? JSON.parse(raw) : null;
    } catch {
      return null;
    }
  }

  setUser(user: User | null) {
    if (typeof window === 'undefined') return;
    if (user) {
      localStorage.setItem(this.userKey, JSON.stringify(user));
    } else {
      localStorage.removeItem(this.userKey);
    }
  }

  async request<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
    const url = `${this.baseUrl}${endpoint}`;
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...(options.headers as Record<string, string>),
    };

    const token = this.getToken();
    if (token) {
      headers['Authorization'] = `Bearer ${token}`;
    }

    try {
      const resp = await fetch(url, {
        ...options,
        headers,
      });

      if (resp.status === 401 && !endpoint.includes('/auth/login') && !endpoint.includes('/auth/register')) {
        this.setToken(null);
        this.setUser(null);
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('auth:expired'));
        }
        throw new Error('Session expired. Please sign in again.');
      }

      if (!resp.ok) {
        let errorMsg = `Request failed (${resp.status})`;
        const rawText = await resp.text().catch(() => '');
        if (rawText) {
          try {
            const errData = JSON.parse(rawText);
            errorMsg = errData.detail || errData.error || errData.message || errorMsg;
          } catch {
            if (!rawText.trimStart().startsWith('<')) {
              errorMsg = `${errorMsg}: ${rawText.trim().slice(0, 180)}`;
            }
          }
        }
        throw new Error(errorMsg);
      }

      const contentType = resp.headers.get('content-type') || '';
      if (contentType.includes('application/json')) {
        return (await resp.json()) as T;
      }
      return (await resp.text()) as unknown as T;
    } catch (err: any) {
      console.error(`API Error [${endpoint}]:`, err);
      throw err;
    }
  }

  // ── Auth ──────────────────────────────────────────────────────────────────
  async login(email: string, password: string): Promise<{ access_token: string; user: User }> {
    const data = await this.request<{ access_token?: string; token?: string; user: User }>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ email, password }),
    });
    const token = data.access_token || data.token;
    if (token) {
      this.setToken(token);
      this.setUser(data.user);
    }
    return { access_token: token || '', user: data.user };
  }

  async register(name: string, username: string, email: string, password: string): Promise<{ access_token: string; user: User }> {
    const data = await this.request<{ access_token?: string; token?: string; user: User }>('/api/auth/register', {
      method: 'POST',
      body: JSON.stringify({
        name,
        full_name: name,
        username,
        email,
        password,
      }),
    });
    const token = data.access_token || data.token;
    if (token) {
      this.setToken(token);
      this.setUser(data.user);
    }
    return { access_token: token || '', user: data.user };
  }

  async getMe(): Promise<User> {
    const data = await this.request<{ user?: User } & User>('/api/auth/me');
    return data.user || data;
  }

  async logout(): Promise<void> {
    try {
      await this.request('/api/auth/logout', { method: 'POST' });
    } catch {
      // Clear client state even if session already expired
    } finally {
      this.setToken(null);
      this.setUser(null);
    }
  }

  async updateSettings(settings: { operating_mode?: string; preferences?: Record<string, any> }) {
    return await this.request('/api/auth/settings', {
      method: 'PUT',
      body: JSON.stringify(settings),
    });
  }

  // ── Orchestrator (Prompt Journey & Refinement) ───────────────────────────
  async startPromptJourney(prompt: string): Promise<{
    session_id: string;
    opportunities: ProblemOpportunity[];
    query: string;
    sources_count: number;
    problems_count: number;
  }> {
    return await this.request('/api/orchestrator/prompt', {
      method: 'POST',
      body: JSON.stringify({ prompt }),
    });
  }

  async refineOpportunities(
    feedback: string,
    sessionId: string | null = null,
    history: { role: string; content: string }[] = [],
    currentOpportunities: ProblemOpportunity[] = []
  ): Promise<{
    message: string;
    opportunities: ProblemOpportunity[];
    session_id: string;
  }> {
    return await this.request('/api/orchestrator/opportunities/refine', {
      method: 'POST',
      body: JSON.stringify({
        feedback,
        session_id: sessionId,
        history,
        current_opportunities: currentOpportunities,
      }),
    });
  }

  async generateProjectBlueprint(
    projectId: string,
    techStack?: Record<string, any>,
    customInstructions?: string
  ) {
    const body = techStack || customInstructions ? {
      tech_stack: techStack,
      custom_instructions: customInstructions,
    } : undefined;

    return await this.request(`/api/orchestrator/projects/${encodeURIComponent(projectId)}/blueprint`, {
      method: 'POST',
      body: body ? JSON.stringify(body) : undefined,
    });
  }

  async buildWorkspace(
    projectId: string,
    forceBuild = false,
    useAi = true,
    customInstructions?: string
  ): Promise<{
    status?: string;
    files_written?: number;
    total_files?: number;
    ai_generated?: boolean;
    detected_framework?: string;
    validation?: any;
    snapshot_version?: number | null;
    preserved_existing?: boolean;
    message?: string;
    approval_required?: boolean;
    mode?: string;
  }> {
    return await this.request(
      `/api/orchestrator/projects/${encodeURIComponent(projectId)}/build`,
      {
        method: 'POST',
        body: JSON.stringify({
          force_build: forceBuild,
          use_ai: useAi,
          custom_instructions: customInstructions,
        }),
      }
    );
  }

  async chatWithProjectCopilot(
    projectId: string,
    message: string,
    history: { role: string; content: string }[] = []
  ): Promise<{
    reply: string;
    suggested_actions?: string[];
    suggested_tech_stack?: Record<string, any>;
    change_plan?: any;
    timestamp?: string;
  }> {
    return await this.request(
      `/api/orchestrator/projects/${encodeURIComponent(projectId)}/chat`,
      {
        method: 'POST',
        body: JSON.stringify({ message, history }),
      }
    );
  }

  async suggestProjectTechStack(
    projectId: string,
    customRequirements?: string,
    apply = false
  ): Promise<{
    project_id: string;
    tech_stack: Record<string, any>;
    applied: boolean;
    message: string;
  }> {
    return await this.request(
      `/api/orchestrator/projects/${encodeURIComponent(projectId)}/suggest-tech-stack`,
      {
        method: 'POST',
        body: JSON.stringify({ custom_requirements: customRequirements, apply }),
      }
    );
  }

  async applyProjectTechStack(
    projectId: string,
    techStack: Record<string, any>,
    rearchitect: boolean = true,
    customInstructions?: string
  ): Promise<{ project: Project; blueprint?: Record<string, any>; message: string }> {
    return await this.request(
      `/api/orchestrator/projects/${encodeURIComponent(projectId)}/apply-tech-stack`,
      {
        method: 'POST',
        body: JSON.stringify({
          tech_stack: techStack,
          rearchitect,
          custom_instructions: customInstructions,
        }),
      }
    );
  }

  async testWorkspace(projectId: string): Promise<{
    status?: string;
    passed?: boolean;
    tests_passed?: number;
    tests_failed?: number;
    test_results?: {
      status?: string;
      passed?: boolean;
      stdout?: string;
      stderr?: string;
      returncode?: number;
      executed_at?: string;
    };
    current_stage?: string;
  }> {
    return await this.request(
      `/api/orchestrator/projects/${encodeURIComponent(projectId)}/test`,
      {
        method: 'POST',
      }
    );
  }

  async teachConcept(projectId: string, topic: string, level = 'intermediate'): Promise<{ explanation: TeacherExplanation }> {
    return await this.request<{ explanation: TeacherExplanation }>(
      `/api/orchestrator/projects/${encodeURIComponent(projectId)}/teach`,
      {
        method: 'POST',
        body: JSON.stringify({ topic, level }),
      }
    );
  }

  async syncGitHub(projectId: string, token: string, repositoryName = '', isPrivate = true): Promise<any> {
    return await this.request<any>(`/api/orchestrator/projects/${encodeURIComponent(projectId)}/github`, {
      method: 'POST',
      body: JSON.stringify({
        token,
        repository_name: repositoryName,
        private: isPrivate,
      }),
    });
  }

  async deployCloud(projectId: string, provider = 'vercel', verifyUrl = ''): Promise<{
    success?: boolean;
    approval_required?: boolean;
    deployment_url?: string;
    deploy_url?: string;
    status?: string;
    error?: string;
    manifests_generated?: string[];
    [key: string]: any;
  }> {
    return await this.request<any>(
      `/api/orchestrator/projects/${encodeURIComponent(projectId)}/deploy`,
      {
        method: 'POST',
        body: JSON.stringify({
          provider,
          verify_url: verifyUrl,
        }),
      }
    );
  }

  async getWorkspaceFiles(projectId: string) {
    return await this.request<{ files: { path: string; purpose?: string; content?: string }[] }>(
      `/api/orchestrator/projects/${encodeURIComponent(projectId)}/files`
    );
  }

  // ── Projects ─────────────────────────────────────────────────────────────
  async listProjects(): Promise<Project[]> {
    const data = await this.request<any>('/api/projects');
    return Array.isArray(data) ? data : data.projects || [];
  }

  async getProject(projectId: string): Promise<Project> {
    const data = await this.request<any>(`/api/projects/${encodeURIComponent(projectId)}`);
    if (data && data.project) {
      return {
        ...data.project,
        files: data.files || [],
      };
    }
    return data;
  }

  async createProject(
    title: string,
    description: string,
    problemCandidateId: string | null = null,
    repositoryName: string = '',
    techStack: Record<string, any> | null = null,
    customInstructions: string = ''
  ): Promise<Project> {
    const data = await this.request<any>('/api/projects', {
      method: 'POST',
      body: JSON.stringify({
        name: title,
        title,
        description: description || '',
        problem_id: problemCandidateId || '',
        problem_candidate_id: problemCandidateId || '',
        repository_name: repositoryName || '',
        tech_stack: techStack || undefined,
        custom_instructions: customInstructions || undefined,
      }),
    });
    return (data && data.project) ? data.project : data;
  }

  async updateProject(projectId: string, data: Partial<Project>): Promise<Project> {
    return await this.request(`/api/projects/${encodeURIComponent(projectId)}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  }

  async deleteProject(projectId: string, force = true): Promise<{ message: string; id?: string }> {
    return await this.request<{ message: string; id?: string }>(
      `/api/projects/${encodeURIComponent(projectId)}?force=${force}`,
      {
        method: 'DELETE',
      }
    );
  }

  async getProjectState(projectId: string) {
    return await this.request(`/api/projects/${encodeURIComponent(projectId)}/state`);
  }

  async analyzeIdea(payload: {
    description: string;
    title?: string;
    category?: string;
    target_audience?: string;
    preferred_technology?: Record<string, any>;
    design_preferences?: string;
  }): Promise<{ title: string; description: string; detected_category: string; blueprint: Record<string, any> }> {
    return await this.request('/api/projects/analyze-idea', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  }

  async getProjectResearchIntelligence(projectId: string): Promise<any> {
    return await this.request(`/api/projects/${encodeURIComponent(projectId)}/research-intelligence`);
  }

  async downloadProjectZip(projectId: string): Promise<Blob> {
    const url = `${this.baseUrl}/api/projects/${encodeURIComponent(projectId)}/download`;
    const headers: Record<string, string> = {};
    const token = this.getToken();
    if (token) {
      headers['Authorization'] = `Bearer ${token}`;
    }
    const resp = await fetch(url, { method: 'GET', headers });
    if (!resp.ok) {
      let msg = `Download failed (${resp.status})`;
      try {
        const errData = await resp.json();
        msg = errData.detail || errData.message || msg;
      } catch {
        // ignore non-json body
      }
      throw new Error(msg);
    }
    return await resp.blob();
  }

  // ── Live Preview & Debugger ──────────────────────────────────────────────
  async getProjectPreviewStatus(projectId: string): Promise<any> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/status`);
  }

  async getProjectPreviewLogs(projectId: string, limit = 150): Promise<{ logs: string[]; total: number; status?: string }> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/logs?limit=${limit}`);
  }

  async startProjectPreview(projectId: string): Promise<any> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/start`, { method: 'POST' });
  }

  async stopProjectPreview(projectId: string): Promise<any> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/stop`, { method: 'POST' });
  }

  async restartProjectPreview(projectId: string): Promise<any> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/restart`, { method: 'POST' });
  }

  async testProjectLive(projectId: string): Promise<any> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/test-live`);
  }

  async diagnoseProjectError(
    projectId: string,
    errorContext?: string,
    extraLogs?: string[]
  ): Promise<any> {
    const body = errorContext || extraLogs
      ? JSON.stringify({ error_context: errorContext, extra_logs: extraLogs })
      : undefined;
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/diagnose`, {
      method: 'POST',
      body,
    });
  }

  async applyProjectFix(
    projectId: string,
    file: string,
    originalSnippet: string,
    replacementSnippet: string,
    options?: {
      content?: string;
      actions?: Array<Record<string, any>>;
      rebuildAndRestart?: boolean;
    }
  ): Promise<any> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/apply-fix`, {
      method: 'POST',
      body: JSON.stringify({
        file,
        original_snippet: originalSnippet,
        replacement_snippet: replacementSnippet,
        content: options?.content,
        actions: options?.actions,
        rebuild_and_restart: options?.rebuildAndRestart ?? true,
      }),
    });
  }

  async autoRepairProject(
    projectId: string,
    payload?: { error_context?: string; extra_logs?: string[]; max_attempts?: number }
  ): Promise<any> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/auto-repair`, {
      method: 'POST',
      body: payload ? JSON.stringify(payload) : undefined,
    });
  }

  async rollbackProjectFix(projectId: string, file: string): Promise<any> {
    return await this.request(`/api/preview/${encodeURIComponent(projectId)}/rollback-fix`, {
      method: 'POST',
      body: JSON.stringify({ file }),
    });
  }

  // ── Iterative Editor & Snapshots ─────────────────────────────────────────
  async getProjectChangeHistory(projectId: string): Promise<{ history: any[]; total_versions: number }> {
    return await this.request(`/api/editor/projects/${encodeURIComponent(projectId)}/history`);
  }

  async applyProjectChange(
    projectId: string,
    planId: string,
    approved = true,
    plan?: Record<string, any>
  ): Promise<any> {
    return await this.request(`/api/editor/projects/${encodeURIComponent(projectId)}/apply`, {
      method: 'POST',
      body: JSON.stringify({ plan_id: planId, approved, plan }),
    });
  }

  async rollbackProjectChange(projectId: string, version?: number): Promise<any> {
    return await this.request(`/api/editor/projects/${encodeURIComponent(projectId)}/rollback`, {
      method: 'POST',
      body: JSON.stringify({ version }),
    });
  }

  // ── Direct Workspace File Editor ─────────────────────────────────────────
  async listWorkspaceFiles(projectId: string): Promise<{ project_id: string; total: number; files: ProjectFile[] }> {
    return await this.request(`/api/editor/projects/${encodeURIComponent(projectId)}/files`);
  }

  async saveWorkspaceFile(
    projectId: string,
    payload: {
      path: string;
      content: string;
      mode?: 'upsert' | 'create' | 'replace';
      description?: string;
      create_snapshot?: boolean;
    }
  ): Promise<any> {
    return await this.request(`/api/editor/projects/${encodeURIComponent(projectId)}/files`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
  }

  async uploadWorkspaceFiles(
    projectId: string,
    files: File[],
    targetDir = '',
    overwrite = true,
    customPaths?: string[]
  ): Promise<any> {
    const url = `${this.baseUrl}/api/editor/projects/${encodeURIComponent(projectId)}/files/upload`;
    const formData = new FormData();
    files.forEach((f) => formData.append('files', f));
    formData.append('target_dir', targetDir);
    formData.append('overwrite', String(overwrite));
    if (customPaths && customPaths.length > 0) {
      formData.append('paths_json', JSON.stringify(customPaths));
    }

    const headers: Record<string, string> = {};
    const token = this.getToken();
    if (token) {
      headers['Authorization'] = `Bearer ${token}`;
    }

    const resp = await fetch(url, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!resp.ok) {
      let msg = `Upload failed (${resp.status})`;
      try {
        const errData = await resp.json();
        msg = errData.detail || errData.message || msg;
      } catch {
        // ignore non-json body
      }
      throw new Error(msg);
    }
    return await resp.json();
  }

  async renameWorkspaceFile(
    projectId: string,
    oldPath: string,
    newPath: string,
    overwrite = false
  ): Promise<any> {
    return await this.request(`/api/editor/projects/${encodeURIComponent(projectId)}/files/rename`, {
      method: 'POST',
      body: JSON.stringify({ old_path: oldPath, new_path: newPath, overwrite }),
    });
  }

  async deleteWorkspaceFile(projectId: string, filePath: string): Promise<any> {
    return await this.request(
      `/api/editor/projects/${encodeURIComponent(projectId)}/files?path=${encodeURIComponent(filePath)}`,
      { method: 'DELETE' }
    );
  }

  // ── Approvals ────────────────────────────────────────────────────────────
  async listApprovals(status: string = 'pending'): Promise<Approval[]> {
    const query = status ? `?status=${encodeURIComponent(status)}` : '';
    const data = await this.request<any>(`/api/approvals${query}`);
    return Array.isArray(data) ? data : data.approvals || [];
  }

  async respondApproval(approvalId: string, decision: 'approve' | 'reject' | 'approved' | 'rejected', feedback = '') {
    return await this.request(`/api/approvals/${encodeURIComponent(approvalId)}/decide`, {
      method: 'POST',
      body: JSON.stringify({
        decision,
        reason: feedback,
        feedback,
      }),
    });
  }

  async listAuditLogs(category?: string, limit = 50): Promise<any[]> {
    const query = category ? `?category=${encodeURIComponent(category)}&limit=${limit}` : `?limit=${limit}`;
    const data = await this.request<any>(`/api/approvals/audit${query}`);
    return Array.isArray(data) ? data : data.audit_logs || [];
  }

  // ── Research & Discovery ─────────────────────────────────────────────────
  async listResearchSessions(): Promise<ResearchSession[]> {
    const data = await this.request<any>('/api/research/sessions');
    return Array.isArray(data) ? data : data.sessions || [];
  }

  async getResearchSession(sessionId: string): Promise<ResearchSession> {
    const data = await this.request<any>(`/api/research/sessions/${encodeURIComponent(sessionId)}`);
    if (data && data.session) {
      return {
        ...data.session,
        sources: data.sources || [],
        problems: data.problems || [],
      };
    }
    return data;
  }

  async getProblems(sessionId: string): Promise<ProblemOpportunity[]> {
    const data = await this.request<any>(`/api/research/sessions/${encodeURIComponent(sessionId)}/problems`);
    return Array.isArray(data) ? data : data.problems || [];
  }

  async getResearchIntegrationStatus(): Promise<any> {
    return await this.request('/api/research/integration-status');
  }

  async validateOpportunity(payload: {
    query: string;
    domain?: string;
    geography?: string;
    target_users?: string;
    constraints?: string;
    sync?: boolean;
  }): Promise<any> {
    return await this.request('/api/research/validate', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  }

  async getSessionStatus(sessionId: string): Promise<any> {
    return await this.request(`/api/research/sessions/${encodeURIComponent(sessionId)}/status`);
  }

  async getSessionReport(sessionId: string): Promise<{ report?: any }> {
    return await this.request(`/api/research/sessions/${encodeURIComponent(sessionId)}/report`);
  }

  async cancelResearchSession(sessionId: string): Promise<any> {
    return await this.request(`/api/research/sessions/${encodeURIComponent(sessionId)}/cancel`, {
      method: 'POST',
    });
  }

  async convertReportToProject(
    reportId: string,
    payload: {
      opportunity_index?: number;
      title?: string;
      description?: string;
      approved?: boolean;
      approved_blueprint_hash?: string;
      approve_experimental_hypotheses?: boolean;
    }
  ): Promise<{ project?: Project; message?: string }> {
    return await this.request(`/api/research/reports/${encodeURIComponent(reportId)}/convert-to-project`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  }

  // ── Integrations & External Cloud ─────────────────────────────────────────
  async getIntegrationsStatus(): Promise<IntegrationsStatus> {
    return await this.request<IntegrationsStatus>('/api/integrations/status');
  }

  async authorizeGitHub(): Promise<{ authorization_url: string; state: string }> {
    return await this.request<{ authorization_url: string; state: string }>('/api/integrations/github/authorize');
  }

  async testGitHubConnection(): Promise<any> {
    return await this.request<any>('/api/integrations/github/test');
  }

  async disconnectGitHub(): Promise<{ message: string }> {
    return await this.request<{ message: string }>('/api/integrations/github', {
      method: 'DELETE',
    });
  }

  async verifyVercel(): Promise<{ valid: boolean; username?: string; message?: string }> {
    return await this.request<any>('/api/integrations/vercel/verify');
  }

  async verifyRender(): Promise<{ valid: boolean; user?: any; message?: string }> {
    return await this.request<any>('/api/integrations/render/verify');
  }

  // ── Deployments & Health ─────────────────────────────────────────────────
  async getDeployments(projectId = ''): Promise<DeploymentRecord[]> {
    const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : '';
    const data = await this.request<any>(`/api/integrations/deployments${query}`);
    return Array.isArray(data) ? data : data.deployments || [];
  }

  async rollbackDeployment(deploymentId: string): Promise<{ success?: boolean; message?: string; error?: string; [key: string]: any }> {
    return await this.request<any>(`/api/integrations/deployments/${encodeURIComponent(deploymentId)}/rollback`, {
      method: 'POST',
    });
  }

  async getHealth(): Promise<SystemHealth> {
    return await this.request<SystemHealth>('/api/health');
  }

  // ── Benchmarks & Evaluation ──────────────────────────────────────────────
  async listBenchmarkCases(): Promise<BenchmarkCase[]> {
    return await this.request<BenchmarkCase[]>('/api/v1/benchmarks/cases');
  }

  async listBenchmarkRuns(projectId?: string): Promise<BenchmarkRunRecord[]> {
    const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : '';
    return await this.request<BenchmarkRunRecord[]>(`/api/v1/benchmarks/runs${query}`);
  }

  async getBenchmarkRunDetails(runId: string): Promise<BenchmarkRunRecord> {
    return await this.request<BenchmarkRunRecord>(`/api/v1/benchmarks/runs/${encodeURIComponent(runId)}`);
  }

  async triggerBenchmarkRun(payload: {
    project_id?: string;
    case_ids?: string[];
    skip_app_eval?: boolean;
  }): Promise<BenchmarkRunRecord> {
    return await this.request<BenchmarkRunRecord>('/api/v1/benchmarks/run', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  }
}

export const api = new ApiClient();
