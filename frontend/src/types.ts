export interface ToolInfo {
  available: boolean
  version: string | null
  hint: string
  path?: string | null
  r_version?: string | null
  library?: string | null
  probing?: boolean
  supports_ranking?: boolean // phontrast >= 2.5.0: rank_contrasts(), bw_scale, extra metrics
  outdated?: boolean // usable, but older than the release the built-in engine ports
  current?: string
}

// One R installation found on the machine, probed for phontrast.
export interface RCandidate {
  path: string
  r_version: string | null
  library?: string | null
  package: string | null
  version: string | null
  supported: boolean
  in_use: boolean
}

export interface SeparationSettings {
  vowels?: string[]
  group_by?: string | string[] | null
  dims?: string[] | null
  engine?: string
  density?: string
  bw?: string
  min_tokens?: number
  bootstrap?: number
  conf_level?: number
  permutations?: number
  plot_metric?: string
  bw_scale?: number
}

export interface RankingSettings {
  vowel_a?: string
  vowel_b?: string
  group_by?: string | string[] | null
  dims?: string[] | null
  engine?: string
  margin?: number
  ceiling?: number
  bw_check?: boolean
  min_tokens?: number
}

export interface RankingResult {
  table: TablePayload
  summary: string[]
  warnings: string[]
  settings: RankingSettings
  figure: PlotlyFigure
  full_csv?: string
  phontrast: {
    ok?: boolean
    log?: string
    notes?: string[]
    meta?: Record<string, string>
    table?: TablePayload | null
    figure?: PlotlyFigure | null
    error?: string
  } | null
}

// MFA's alignment_analysis.csv, summarized after an alignment run.
export interface AlignmentAnalysis {
  n_utterances: number
  metrics: Record<string, { median: number; p05: number; p95: number }>
  review: { file?: string; speaker?: string; begin?: number; end?: number; flags: number }[]
}

export interface Status {
  tools: { mfa: ToolInfo; newfave: ToolInfo; phontrast: ToolInfo }
  data: {
    loaded: boolean
    n_tokens: number
    n_speakers: number
    norm_method: string
    schema: Record<string, string>
    tracks_loaded?: boolean
    remove_outliers?: boolean
    separation?: SeparationSettings | null
    ranking?: RankingSettings | null
  }
  browse_confined?: boolean
  native_dialog?: boolean // the server machine can show its own folder chooser
  tool_env?: string | null
  app?: AppInfo
  probing?: boolean
  update?: UpdateInfo
}

// Result of the once-per-session check against GitHub's releases.
export interface UpdateInfo {
  current: string
  latest: string | null
  url: string
  update_available: boolean
  checked: boolean
  error?: string | null
  disabled?: boolean
  hint?: string
}

export interface AppInfo {
  version: string
  location: string
  python: string
  executable: string
  frozen: boolean
  webui: string | null
}

export interface ToolEnvironment {
  path: string
  name: string
  source: string
  tools: string[]
}

export interface ToolInstallOption {
  possible: boolean
  reason: string
  target?: 'app' | 'env' | 'r'
  prefix?: string
  env_name?: string
  path?: string | null
  r_version?: string | null
}

export interface ToolsPayload {
  tools: { mfa: ToolInfo; newfave: ToolInfo; phontrast: ToolInfo }
  selected: string | null
  selected_locked?: boolean
  r?: { selected: string | null; selected_locked?: boolean; candidates: RCandidate[] }
  install: Record<string, ToolInstallOption>
  app: AppInfo
  environments?: ToolEnvironment[]
}

export interface TablePayload {
  columns: string[]
  records: Record<string, unknown>[]
  n_total: number
  n_shown: number
  norm_notes?: string[]
}

export interface VowelInfo {
  vowel: string
  label: string
  keyword?: string
  lexset?: string
  n: number
}

export interface GlossaryTerm {
  term: string
  definition: string
}

export interface Project {
  name: string
  has_vowels: boolean
  has_tracks: boolean
  modified: number
}

export interface NormMethod {
  key: string
  label: string
  description: string
  units: string
}

export interface CorpusItem {
  stem: string
  speaker: string
  audio: string | null
  transcript: string | null
  aligned: boolean
}

export interface ScanResult {
  summary: Record<string, number>
  fully_aligned: boolean
  warnings: string[]
  items: CorpusItem[]
  existing_vowel_csvs: string[]
  speakers?: string[] // the speaker ids the scan produced (first 200)
  speaker_from?: string
  pairing_problem?: string | null // why nothing can be aligned, when nothing can
  speaker_chars?: number
}

export interface GroupingColumns {
  columns: string[]
  values: Record<string, string[]>
  context_columns?: string[]
  norm_formants: string[]
}

export interface SeparationResult {
  builtin: TablePayload | null
  figure_bar: PlotlyFigure | null
  figure_matrix: PlotlyFigure | null
  full_csv?: string
  plot_metric?: string
  settings?: SeparationSettings
  phontrast: {
    ok?: boolean
    log?: string
    notes?: string[]
    table?: TablePayload | null
    error?: string
  } | null
}

export interface LayoutSuggestion {
  root: string
  audio_dir: string | null
  transcript_dir: string | null
  aligned_dir: string | null
  speakers_csv: string | null
  counts: { wav: number; transcript: number; aligned: number }
  audio_dirs: string[]
  transcript_dirs: string[]
  aligned_dirs: string[]
  vowel_csvs: string[]
}

export interface BrowseEntry {
  name: string
  path: string
  has_wav?: boolean
  has_transcript?: boolean
}

export interface BrowseResult {
  path: string
  parent: string | null
  home: string
  dirs: BrowseEntry[]
  files: { name: string; path: string }[]
}

export interface JobSnapshot {
  id: string
  kind: string
  status: 'running' | 'done' | 'error'
  phase: string | null
  percent: number | null
  log: string
  result: Record<string, unknown> | null
  error: string | null
}

export type PlotlyFigure = { data: unknown[]; layout: Record<string, unknown> }

export type Stage = 'corpus' | 'align' | 'extract' | 'dataset' | 'visualize' | 'separation'

export interface Ctx {
  status: Status | null
  refresh: () => Promise<void>
  dark: boolean
  go: (s: Stage) => void
}
