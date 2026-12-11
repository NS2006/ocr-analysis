import type { ClaudeCall, ClaudeState, ReadMode } from '@contract-ocr/shared-types';
import { formatCount, totalTokens } from './format.ts';
import { t } from './i18n.ts';

// One way to read (owner 2026-12-10, the OCR mode removed): Claude reads the identity page with the NIK blacked out,
// while the local OCR reads the NIK, the signature and the vendor. Without Claude (switched off, or not available) the
// same run reads everything on this laptop instead of being refused.

/** Whether a run started now has Claude reading the identity page: on, or starting (workers coming up with it). */
export const claudeReads = (state: ClaudeState | null) => state === 'on' || state === 'starting';

/** How "Jalankan OCR" reads, by the backend's `claude` state. */
export const flowLabel = (state: ClaudeState | null) => (claudeReads(state) ? t().claude.pageFlow : t().claude.flow[state ?? 'off']);

/** How a run without Claude reads: everything on this laptop. */
export const flowDescription = () => t().claude.patterns;

/** Why Claude is not helping, for the run area; null when it is, or is still starting. */
export function claudeHint(state: ClaudeState | null): string | null {
  if (state === 'off') return t().claude.hintOff;
  if (state === 'unavailable') return t().claude.hintUnavailable;
  return null;
}

/** `teks halaman identitas (12.475 token), potongan baris NIK (2.010 token)`: what was sent for one file, in order. */
export function callsLabel(calls: ClaudeCall[]): string {
  const { calls: labels, callTokens } = t().claude;
  return calls
    .map(({ kind, tokens }) => (tokens ? callTokens(labels[kind], formatCount(totalTokens(tokens))) : labels[kind]))
    .join(', ');
}

/** A job in the lists: how it read, and whether Claude was helping when it ran. Runs saved in the modes that can no
 *  longer be started keep their label: the OCR mode ('ocr', removed 2026-12-10) and the no-OCR trial ('full_page'). */
export function jobFlowLabel(claude: boolean, mode: ReadMode): string {
  const m = t().claude;
  if (mode === 'claude_page') return claude ? m.jobPage : m.jobPatterns;
  if (mode === 'full_page') return m.jobFullPage;
  return claude ? m.jobClaude : m.jobPatterns;
}

/** A saved run's read mode, for the history's filter: every mode a saved run can have. */
export const modeLabel = (mode: ReadMode) => t().claude.modes[mode];

export const pageDescription = () => t().claude.pageDescription;

/** What a run with Claude sends to it, in the run confirmation. */
export const pageConsent = (pdfs: number) => t().claude.pageConsent(pdfs);

/** The one line a run confirmation always shows when Claude reads; `pageConsent` spells it out under "Detail". Null
 *  when nothing leaves the laptop. */
export const pageNotice = (state: ClaudeState | null) => (claudeReads(state) ? t().claude.pageNotice : null);
