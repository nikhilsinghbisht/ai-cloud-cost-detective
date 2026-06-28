export interface ResourceGroup {
  name: string;
  location?: string | null;
  tags?: Record<string, string>;
}

export interface AzureResource {
  name: string | null;
  type: string | null;
  location: string | null;
  sku: string | null;
  tags: Record<string, string>;
}

export type Severity = "high" | "medium" | "low";

export interface Issue {
  resource_name: string;
  resource_type: string;
  category: string;
  severity: Severity;
  action?: string;
  recommended_sku?: string;
  description: string;
  recommendation: string;
  estimated_monthly_savings_usd: number;
  fix_command: string;
}

export interface ResourceCost {
  name: string | null;
  type: string | null;
  sku: string | null;
  monthly_cost_usd: number | null;
}

export interface AdvisorRecommendation {
  resource_name: string;
  impacted_field?: string | null;
  problem: string;
  solution: string;
  recommended_sku?: string;
  savings_usd?: number | null;
  currency?: string;
  impact?: string;
}

export interface Analysis {
  summary: string;
  estimated_monthly_savings_usd: number;
  real_monthly_cost_usd?: number;
  resource_costs?: ResourceCost[];
  advisor_recommendations?: AdvisorRecommendation[];
  issues: Issue[];
  fix_commands: string[];
}

export interface AnalyzeResponse {
  analysis_id: string;
  record_id: number | null;
  resource_group: string;
  resource_count: number;
  resources: AzureResource[];
  analysis: Analysis;
}

export interface HistoryItem {
  id: number;
  user_id: number | null;
  resource_group: string;
  resources_scanned: number;
  issues_found: number;
  estimated_savings: string | null;
  analysis_result: Analysis | null;
  status: string;
  created_at: string;
}

export interface User {
  id: number;
  email: string;
}

export interface AuthResponse {
  token: string;
  user: User;
}

export interface ProgressMessage {
  analysis_id: string;
  message: string;
  timestamp: string;
  status?: "complete" | "error";
  record_id?: number | null;
}
