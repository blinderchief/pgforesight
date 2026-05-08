// Mirrors backend/foresight/api.py response models.

export type Severity = "safe" | "low" | "medium" | "high" | "critical";
export type Confidence = "low" | "medium" | "high";

export interface Suggestion {
  headline: string;
  rationale: string;
  rewritten_sql: string | null;
}

export interface Prediction {
  kind: string;
  table: string | null;
  raw_sql: string;
  severity: Severity;
  confidence: Confidence;
  lock_mode: string;
  blocks_reads: boolean;
  blocks_writes: boolean;
  estimated_lock_seconds_p50: number;
  estimated_lock_seconds_p95: number;
  rewrites_table: boolean;
  reversible: boolean;
  table_size_bytes: number;
  estimated_rows: number;
  affected_services: string[];
  warnings: string[];
  suggestions: Suggestion[];
  notes: string;
}

export interface PlanResponse {
  overall_severity: Severity;
  db_connected: boolean;
  services_in_blast_radius: string[];
  operations: Prediction[];
  explanation: string | null;
}

export interface PlanRequest {
  sql: string;
  dsn?: string;
  explain?: boolean;
}
