// Shapes of the JSON the Python server returns. See `build_state_payload` in src/server.py.

export type LoginStatus = "idle" | "launching" | "awaiting_login" | "saving" | "error";

export interface Session {
  auth_exists: boolean;
  updated_at: string | null;
  login_status: LoginStatus;
  login_message: string;
}

export interface Platform {
  id: string;
  label: string;
  needs_search_url: boolean;
  url_placeholder: string;
  pages_label: string;
  note: string;
  accent: string;
  session: Session;
  headless: boolean;
  applied_24h: number;
}

export interface RunResult {
  platform: string;
  label: string;
  outcome: string;
  reason: string;
  stats: { applied: number };
}

export interface RunState {
  running: boolean;
  phase: string;
  active_platform: string | null;
  message: string;
  finished_at: string | null;
  countdown_seconds: number | null;
  results?: RunResult[];
}

export type JobStatus =
  | "APPLIED"
  | "ALREADY_APPLIED"
  | "SKIPPED_EXTERNAL"
  | "SKIPPED_UNAVAILABLE"
  | "FAILED";

export interface QaItem {
  question: string;
  answer: string;
  source: string;
}

export interface Job {
  job_id: string;
  platform: string;
  title: string;
  company: string;
  url: string;
  location: string;
  salary: string;
  status: JobStatus | (string & {});
  detail: string;
  qa: QaItem[];
  updated_at: string;
}

export interface Guess {
  key: string;
  question: string;
  answer: string;
  platform: string;
  times_asked: number;
}

export interface SavedAnswer {
  question: string;
  answer: string;
}

export interface ParsedResume {
  full_name?: string;
  current_role?: string;
  total_experience_years?: number | null;
  location?: string;
  summary?: string;
  skills?: string[];
  raw_text?: string;
  [key: string]: unknown;
}

export interface Resume {
  filename?: string;
  updated_at?: string;
  parsed?: ParsedResume | null;
}

export type AiProvider = "gemini" | "local";

export interface AiProviders {
  resume: AiProvider;
  qa: AiProvider;
  note: AiProvider;
}

export interface EnvStatus {
  gemini_configured: boolean;
  gemini_masked: string;
  gemini_model: string;
  local_llm_url: string;
  local_llm_model: string;
  local_llm_online: boolean;
  local_llm_error: string;
  ai_providers: AiProviders;
}

export interface AppState {
  platforms: Platform[];
  env: EnvStatus;
  resume: Resume | null;
  saved_answers: SavedAnswer[];
  guesses: Guess[];
  run: RunState;
  counts: Partial<Record<JobStatus | "TOTAL", number>>;
  jobs: Job[];
  logs: string[];
}

export type Page = "dashboard" | "history" | "logs";

export interface HistoryFilters {
  platform: string;
  status: string;
  search: string;
}
