// Pure helpers for the plan-suggestions panel, kept out of the page so the
// rules (which columns are decidable, what a PATCH must send) are testable
// without a browser. The plan shapes themselves live in api/types.ts.

import type { FieldSemanticType, PlanResponse, PlanSuggestion } from "../api/types";

// Below this the detector is guessing; accepting en masse would paste
// wrong types over whole tables. Per-column choice stays available for
// anything suggested — this cutoff guards the DEFAULT (what arrives ticked
// and what Accept-confident restores).
export const CONFIDENT_CONFIDENCE = 0.85;

// The default-tick bar (owner 2026-11-26: the suggestion is the default;
// refined 2026-12-03 "C"): a suggestion is only pre-selected when at least
// half its sampled values validate — confidence ALONE must not override
// measurement. Null share = nothing was sampleable for that type;
// confidence then stands (a native-date column is 1.0 by fact, not guess).
export const DEFAULT_TICK_VALIDATED_SHARE = 0.5;

export function isConfident(s: PlanSuggestion): boolean {
  if (s.confidence < CONFIDENT_CONFIDENCE) return false;
  return s.validated_share === null || s.validated_share >= DEFAULT_TICK_VALIDATED_SHARE;
}

export function hasAnySuggestion(plan: PlanResponse): boolean {
  return plan.tables.some((t) => t.columns.some((c) => c.suggestion !== null));
}

// A selection records the CHOSEN semantic type per column, not a tick: the
// reviewer may pick one of the suggestion's ranked alternatives instead of
// the top guess (A, owner 2026-12-03).
export type Selection = Record<string, Record<string, FieldSemanticType>>;

export function pick(
  selection: Selection,
  table: string,
  column: string,
  type: FieldSemanticType | null,
): Selection {
  const forTable = { ...(selection[table] ?? {}) };
  if (type === null) delete forTable[column];
  else forTable[column] = type;
  const next = { ...selection, [table]: forTable };
  if (Object.keys(forTable).length === 0) delete next[table];
  return next;
}

export function acceptConfident(plan: PlanResponse): Selection {
  const next: Selection = {};
  for (const t of plan.tables) {
    for (const c of t.columns) {
      if (c.suggestion && c.semantic_type === null && isConfident(c.suggestion)) {
        (next[t.table] ??= {})[c.column] = c.suggestion.semantic_type;
      }
    }
  }
  return next;
}

export function countSelected(selection: Selection): number {
  return Object.values(selection).reduce((n, cols) => n + Object.keys(cols).length, 0);
}

// What a Save sends: only the chosen columns with their chosen type, merged
// server-side (the PATCH merges per table/column, so untouched columns keep
// whatever they had).
export function selectionToFieldConfigs(
  selection: Selection,
): Record<string, Record<string, FieldSemanticType>> {
  const out: Record<string, Record<string, FieldSemanticType>> = {};
  for (const [table, cols] of Object.entries(selection)) {
    if (Object.keys(cols).length === 0) continue;
    out[table] = { ...cols };
  }
  return out;
}
