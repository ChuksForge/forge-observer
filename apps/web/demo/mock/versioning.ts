// Port of packages/versioning/diff.py and compare.py for the static demo.
// difflib.SequenceMatcher is replaced by an LCS-based matcher, so edge-case pairings can differ slightly.
import type { CompareMetric, DiffChange, DiffSignal, PromptCompare, PromptDiff, Verdict } from '../../lib/api'

const PAIR_THRESHOLD = 0.45
const STRONG = new Set(['must', 'never', 'always', 'required', 'only', 'shall', 'strictly', 'ensure', 'critical', 'mandatory', 'prohibited', 'forbidden'])
const WEAK = new Set(['may', 'might', 'try', 'optionally', 'consider', 'prefer', 'ideally', 'could', 'can', 'possibly', 'if', 'possible'])
const NEGATIONS = new Set(['not', 'no', 'never', "don't", 'dont', 'cannot', "can't", 'without', 'avoid'])
const SENT_BOUNDARY = /[.!?]\s+(?=[A-Z0-9"'(\[])/g
const BULLET = /^\s*(?:[-*+•]|\d+[.)])\s+/

type Op = { tag: 'equal' | 'replace' | 'delete' | 'insert'; i1: number; i2: number; j1: number; j2: number }

function matchedPairs<T>(a: readonly T[], b: readonly T[]): [number, number][] {
  const n = a.length
  const m = b.length
  const dp: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0))
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
    }
  }
  const out: [number, number][] = []
  let i = 0
  let j = 0
  while (i < n && j < m) {
    if (a[i] === b[j]) { out.push([i, j]); i++; j++ }
    else if (dp[i + 1][j] >= dp[i][j + 1]) i++
    else j++
  }
  return out
}

function opcodes<T>(a: readonly T[], b: readonly T[]): Op[] {
  const ops: Op[] = []
  const pairs = matchedPairs(a, b)
  let i = 0
  let j = 0
  let k = 0
  const gap = (pi: number, pj: number) => {
    if (i < pi && j < pj) ops.push({ tag: 'replace', i1: i, i2: pi, j1: j, j2: pj })
    else if (i < pi) ops.push({ tag: 'delete', i1: i, i2: pi, j1: j, j2: pj })
    else if (j < pj) ops.push({ tag: 'insert', i1: i, i2: pi, j1: j, j2: pj })
  }
  while (k < pairs.length) {
    const [pi, pj] = pairs[k]
    gap(pi, pj)
    let len = 1
    while (k + len < pairs.length && pairs[k + len][0] === pi + len && pairs[k + len][1] === pj + len) len++
    ops.push({ tag: 'equal', i1: pi, i2: pi + len, j1: pj, j2: pj + len })
    i = pi + len
    j = pj + len
    k += len
  }
  gap(a.length, b.length)
  return ops
}

function ratio<T>(a: readonly T[], b: readonly T[]): number {
  const total = a.length + b.length
  return total === 0 ? 1 : (2 * matchedPairs(a, b).length) / total
}

const normalize = (t: string) => t.replace(/\r\n?/g, '\n').replace(/\s+$/, '')
const keyOf = (t: string) => (t.toLowerCase().match(/[a-z0-9_']+/g) ?? []).join(' ')
const wordsOf = (t: string) => t.match(/[A-Za-z0-9_']+|[^\sA-Za-z0-9_']/g) ?? []
const lexicalSim = (a: string, b: string) => ratio(keyOf(a).split(' '), keyOf(b).split(' '))

interface Unit { text: string; line: number; key: string }

function splitSentences(body: string): string[] {
  const out: string[] = []
  let start = 0
  const re = new RegExp(SENT_BOUNDARY.source, 'g')
  let m: RegExpExecArray | null
  while ((m = re.exec(body)) !== null) {
    out.push(body.slice(start, m.index + 1))
    start = m.index + m[0].length
  }
  out.push(body.slice(start))
  return out
}

function splitUnits(text: string): Unit[] {
  const units: Unit[] = []
  normalize(text).split('\n').forEach((line, idx) => {
    if (!line.trim()) return
    const body = line.replace(BULLET, '').trim()
    const parts = body.length > 120 ? splitSentences(body) : [body]
    for (const p of parts) {
      const part = p.trim()
      if (part) units.push({ text: part, line: idx + 1, key: keyOf(part) })
    }
  })
  return units
}

export function extractVariables(content: string): string[] {
  const found: [number, string][] = []
  for (const re of [/\{\{\s*([A-Za-z_]\w*)\s*\}\}/g, /\$\{([A-Za-z_]\w*)\}/g]) {
    for (const m of content.matchAll(re)) found.push([m.index ?? 0, m[1]])
  }
  found.sort((x, y) => x[0] - y[0])
  return Array.from(new Set(found.map((f) => f[1])))
}

function wordDiff(oldT: string, newT: string) {
  const a = wordsOf(oldT)
  const b = wordsOf(newT)
  return opcodes(a, b).filter((o) => o.tag !== 'equal')
    .map((o) => ({ op: o.tag, old: a.slice(o.i1, o.i2).join(' '), new: b.slice(o.j1, o.j2).join(' ') }))
}

const tokenSet = (t: string) => (t.match(/[A-Za-z']+/g) ?? []).map((w) => w.toLowerCase())
const numbersOf = (t: string) => t.match(/\d+(?:\.\d+)?/g) ?? []
const count = (ws: string[], set: Set<string>) => ws.filter((w) => set.has(w)).length

function signalsForPair(oldT: string, newT: string): DiffSignal[] {
  const out: DiffSignal[] = []
  const ot = tokenSet(oldT)
  const nt = tokenSet(newT)
  const [oS, nS, oW, nW] = [count(ot, STRONG), count(nt, STRONG), count(ot, WEAK), count(nt, WEAK)]
  if (oS > nS && nW >= oW) out.push({ kind: 'instruction_softened', before: oldT, after: newT })
  else if (nS > oS && oW >= nW) out.push({ kind: 'instruction_strengthened', before: oldT, after: newT })
  if (count(ot, NEGATIONS) !== count(nt, NEGATIONS)) out.push({ kind: 'negation_changed', before: oldT, after: newT })
  const on = numbersOf(oldT)
  const nn = numbersOf(newT)
  if (on.join(',') !== nn.join(',')) out.push({ kind: 'numbers_changed', before: on, after: nn, context: newT })
  return out
}

function unifiedDiff(oldN: string, newN: string): string {
  const a = oldN.split('\n')
  const b = newN.split('\n')
  const lines = ['--- old', '+++ new']
  for (const o of opcodes(a, b)) {
    if (o.tag === 'equal') a.slice(o.i1, o.i2).forEach((l) => lines.push('  ' + l))
    else {
      a.slice(o.i1, o.i2).forEach((l) => lines.push('- ' + l))
      b.slice(o.j1, o.j2).forEach((l) => lines.push('+ ' + l))
    }
  }
  return lines.join('\n')
}

export function diffPrompts(oldText: string, newText: string): Omit<PromptDiff, 'name' | 'from' | 'to'> {
  const oldN = normalize(oldText)
  const newN = normalize(newText)
  const oldVars = extractVariables(oldN)
  const newVars = extractVariables(newN)
  const variables = { added: newVars.filter((v) => !oldVars.includes(v)), removed: oldVars.filter((v) => !newVars.includes(v)) }
  const stats: Record<string, number> = {
    unchanged: 0, cosmetic: 0, moved: 0, modified: 0, added: 0, removed: 0,
    chars_old: oldN.length, chars_new: newN.length,
    words_old: oldN.split(/\s+/).filter(Boolean).length, words_new: newN.split(/\s+/).filter(Boolean).length,
  }
  if (oldN === newN) {
    return { identical: true, change_kind: 'identical', similarity: 1, stats, changes: [], signals: [], variables, unified: '' }
  }
  const ou = splitUnits(oldN)
  const nu = splitUnits(newN)
  const changes: DiffChange[] = []
  const signals: DiffSignal[] = []
  let simTotal = 0
  const removedUnits: Unit[] = []
  const addedUnits: Unit[] = []

  for (const op of opcodes(ou.map((u) => u.key), nu.map((u) => u.key))) {
    if (op.tag === 'equal') {
      for (let k = 0; k < op.i2 - op.i1; k++) {
        const a = ou[op.i1 + k]
        const b = nu[op.j1 + k]
        if (a.text !== b.text) {
          stats.cosmetic++
          changes.push({ type: 'cosmetic', old: a.text, new: b.text, old_line: a.line, new_line: b.line })
        } else stats.unchanged++
        simTotal += 1
      }
      continue
    }
    const olds = ou.slice(op.i1, op.i2)
    const news = nu.slice(op.j1, op.j2)
    const scored: [number, number, number][] = []
    for (let i = 0; i < olds.length; i++) for (let j = 0; j < news.length; j++) scored.push([lexicalSim(olds[i].text, news[j].text), i, j])
    scored.sort((x, y) => y[0] - x[0] || y[1] - x[1] || y[2] - x[2])
    const usedO = new Set<number>()
    const usedN = new Set<number>()
    const pairs: [number, number, number][] = []
    for (const [s, i, j] of scored) {
      if (s < PAIR_THRESHOLD) break
      if (usedO.has(i) || usedN.has(j)) continue
      usedO.add(i); usedN.add(j); pairs.push([i, j, s])
    }
    pairs.sort((x, y) => x[0] - y[0] || x[1] - y[1])
    for (const [i, j, s] of pairs) {
      const a = olds[i]
      const b = news[j]
      stats.modified++
      simTotal += s
      changes.push({ type: 'modified', old: a.text, new: b.text, old_line: a.line, new_line: b.line,
        similarity: Math.round(s * 1000) / 1000, word_diff: wordDiff(a.text, b.text) })
      signals.push(...signalsForPair(a.text, b.text))
    }
    olds.forEach((u, i) => { if (!usedO.has(i)) removedUnits.push(u) })
    news.forEach((u, j) => { if (!usedN.has(j)) addedUnits.push(u) })
  }

  const addedByKey = new Map<string, Unit[]>()
  for (const u of addedUnits) addedByKey.set(u.key, [...(addedByKey.get(u.key) ?? []), u])
  const stillRemoved: Unit[] = []
  for (const u of removedUnits) {
    const list = addedByKey.get(u.key)
    const m = list?.shift()
    if (m) {
      stats.moved++
      simTotal += 1
      changes.push({ type: 'moved', old: u.text, new: m.text, old_line: u.line, new_line: m.line })
    } else stillRemoved.push(u)
  }
  const stillAdded = Array.from(addedByKey.values()).flat().sort((x, y) => x.line - y.line)
  for (const u of stillRemoved) {
    stats.removed++
    changes.push({ type: 'removed', old: u.text, new: null, old_line: u.line, new_line: null })
  }
  for (const u of stillAdded) {
    stats.added++
    changes.push({ type: 'added', old: null, new: u.text, old_line: null, new_line: u.line })
  }
  variables.added.forEach((v) => signals.push({ kind: 'variable_added', variable: v }))
  variables.removed.forEach((v) => signals.push({ kind: 'variable_removed', variable: v }))

  const similarity = Math.round(Math.min(1, simTotal / (Math.max(ou.length, nu.length) || 1)) * 10000) / 10000
  const substantive = stats.modified + stats.added + stats.removed
  const kind: PromptDiff['change_kind'] = substantive === 0 ? (stats.cosmetic ? 'cosmetic' : 'reordered')
    : similarity >= 0.9 ? 'minor' : similarity >= 0.6 ? 'moderate' : 'major'
  const order: Record<string, number> = { modified: 0, removed: 1, added: 2, moved: 3, cosmetic: 4 }
  changes.sort((x, y) => order[x.type] - order[y.type] || (x.new_line ?? x.old_line ?? 0) - (y.new_line ?? y.old_line ?? 0))
  return { identical: false, change_kind: kind, similarity, stats, changes, signals, variables, unified: unifiedDiff(oldN, newN) }
}

// ── compare ──────────────────────────────────────────────────────────────────

export interface VersionStats {
  n: number; scored: number; hallucinated: number; errors: number
  avg_latency_ms: number | null; sd_latency_ms: number | null
  avg_cost_usd: number | null; sd_cost_usd: number | null
  p50_latency_ms: number | null; p95_latency_ms: number | null; avg_tokens: number | null
}

const erfc = (x: number): number => {
  // Abramowitz and Stegun 7.1.26, accurate to about 1.5e-7
  const z = Math.abs(x)
  const t = 1 / (1 + 0.5 * z)
  const r = t * Math.exp(-z * z - 1.26551223 + t * (1.00002368 + t * (0.37409196 + t * (0.09678418 + t * (-0.18628806 +
    t * (0.27886807 + t * (-1.13520398 + t * (1.48851587 + t * (-0.82215223 + t * 0.17087277)))))))))
  return x >= 0 ? r : 2 - r
}
const normSf2 = (z: number) => erfc(Math.abs(z) / Math.SQRT2)

function twoPropP(x1: number, n1: number, x2: number, n2: number): number {
  x1 = Math.min(x1, n1); x2 = Math.min(x2, n2)
  const p1 = x1 / n1
  const p2 = x2 / n2
  const pooled = (x1 + x2) / (n1 + n2)
  const se = Math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
  return se === 0 ? 1 : normSf2((p2 - p1) / se)
}

function welchP(m1: number, s1: number | null, n1: number, m2: number, s2: number | null, n2: number): number | null {
  if (s1 === null || s2 === null || n1 < 2 || n2 < 2) return null
  const se = Math.sqrt((s1 * s1) / n1 + (s2 * s2) / n2)
  return se === 0 ? (m1 === m2 ? 1 : 0) : normSf2((m2 - m1) / se)
}

function verdictOf(delta: number | null, p: number | null, enough: boolean, alpha: number): Verdict {
  if (delta === null) return 'no_data'
  if (!enough) return 'insufficient_data'
  if (p === null) return 'not_tested'
  if (p >= alpha || delta === 0) return 'no_significant_change'
  return delta < 0 ? 'improved' : 'regressed'
}

function metric(name: string, base: number | null, cand: number | null, nb: number, nc: number, p: number | null,
                minSamples: number, alpha: number, unit: CompareMetric['unit']): CompareMetric {
  const delta = base === null || cand === null ? null : cand - base
  const enough = nb >= minSamples && nc >= minSamples
  return {
    metric: name, unit, base, candidate: cand, abs_delta: delta,
    rel_delta: base === null || cand === null || base === 0 ? null : (cand - base) / base,
    n_base: nb, n_candidate: nc, p_value: p === null ? null : Math.round(p * 1e6) / 1e6,
    verdict: verdictOf(delta, p, enough, alpha),
  }
}

function sentence(m: CompareMetric, baseLabel: string, candLabel: string): string | null {
  const label: Record<string, string> = { hallucination_rate: 'hallucination rate', error_rate: 'error rate',
    avg_latency_ms: 'average latency', avg_cost_usd: 'average cost per call' }
  if (!(m.metric in label) || m.rel_delta === null || m.base === null || m.candidate === null ||
      (m.verdict !== 'improved' && m.verdict !== 'regressed')) return null
  const word = m.rel_delta < 0 ? 'lower' : 'higher'
  const detail = m.unit === 'ratio' ? `${(m.base * 100).toFixed(1)}% -> ${(m.candidate * 100).toFixed(1)}%`
    : m.unit === 'ms' ? `${m.base.toFixed(0)} ms -> ${m.candidate.toFixed(0)} ms`
    : `$${m.base.toFixed(5)} -> $${m.candidate.toFixed(5)}`
  return `${candLabel} has ${(Math.abs(m.rel_delta) * 100).toFixed(1)}% ${word} ${label[m.metric]} than ${baseLabel} (${detail})`
}

export function compareVersions(base: VersionStats, cand: VersionStats, baseLabel: string, candLabel: string,
                                minSamples = 30, alpha = 0.05): Pick<PromptCompare, 'base_label' | 'candidate_label' | 'base_traces' | 'candidate_traces' | 'min_samples' | 'alpha' | 'overall' | 'summary' | 'metrics'> {
  const metrics: CompareMetric[] = []
  const hBase = base.scored ? base.hallucinated / base.scored : null
  const hCand = cand.scored ? cand.hallucinated / cand.scored : null
  metrics.push(metric('hallucination_rate', hBase, hCand, base.scored, cand.scored,
    base.scored && cand.scored ? twoPropP(base.hallucinated, base.scored, cand.hallucinated, cand.scored) : null, minSamples, alpha, 'ratio'))
  const eBase = base.n ? base.errors / base.n : null
  const eCand = cand.n ? cand.errors / cand.n : null
  metrics.push(metric('error_rate', eBase, eCand, base.n, cand.n,
    base.n && cand.n ? twoPropP(base.errors, base.n, cand.errors, cand.n) : null, minSamples, alpha, 'ratio'))
  metrics.push(metric('avg_latency_ms', base.avg_latency_ms, cand.avg_latency_ms, base.n, cand.n,
    welchP(base.avg_latency_ms ?? 0, base.sd_latency_ms, base.n, cand.avg_latency_ms ?? 0, cand.sd_latency_ms, cand.n), minSamples, alpha, 'ms'))
  metrics.push(metric('avg_cost_usd', base.avg_cost_usd, cand.avg_cost_usd, base.n, cand.n,
    welchP(base.avg_cost_usd ?? 0, base.sd_cost_usd, base.n, cand.avg_cost_usd ?? 0, cand.sd_cost_usd, cand.n), minSamples, alpha, 'usd'))
  metrics.push(metric('p50_latency_ms', base.p50_latency_ms, cand.p50_latency_ms, base.n, cand.n, null, minSamples, alpha, 'ms'))
  metrics.push(metric('p95_latency_ms', base.p95_latency_ms, cand.p95_latency_ms, base.n, cand.n, null, minSamples, alpha, 'ms'))
  metrics.push(metric('avg_tokens', base.avg_tokens, cand.avg_tokens, base.n, cand.n, null, minSamples, alpha, 'tokens'))

  const verdicts = new Set(metrics.filter((m) => ['hallucination_rate', 'error_rate', 'avg_latency_ms', 'avg_cost_usd'].includes(m.metric)).map((m) => m.verdict))
  const overall: PromptCompare['overall'] =
    verdicts.has('improved') && verdicts.has('regressed') ? 'mixed'
    : verdicts.has('regressed') ? 'regressed'
    : verdicts.has('improved') ? 'improved'
    : base.n < minSamples || cand.n < minSamples ? 'insufficient_data' : 'no_significant_change'
  let summary = metrics.map((m) => sentence(m, baseLabel, candLabel)).filter((s): s is string => s !== null)
  if (summary.length === 0) {
    summary = overall === 'insufficient_data'
      ? [`Not enough traces to compare ${candLabel} with ${baseLabel} (${cand.n} vs ${base.n}; need at least ${minSamples} each).`]
      : [`No statistically significant difference between ${candLabel} and ${baseLabel}.`]
  }
  return { base_label: baseLabel, candidate_label: candLabel, base_traces: base.n, candidate_traces: cand.n,
    min_samples: minSamples, alpha, overall, summary, metrics }
}
