import { useEffect, useRef, useState } from 'react'
import { api } from '../api'
import type { Ctx, RankingResult, RankingSettings, VowelInfo } from '../types'
import { Button, Card, Field, LogBox, Notice } from '../components/ui'
import { DataTable } from '../components/DataTable'
import { PlotlyChart } from '../components/PlotlyChart'
import { saveText, toCsv } from '../lib'
import { useBusy } from '../hooks/useBusy'

// phontrast 2.5.0's rank_contrasts(): rank speakers on one contrast by √JSD,
// check the ranking against Pillai, and report where the comparison is licensed.
export function RankingCard({ ctx, vowels, columns }: { ctx: Ctx; vowels: VowelInfo[]; columns: string[] }) {
  const pt = ctx.status?.tools.phontrast
  const rOk = !!pt?.available && !!pt?.supports_ranking
  const [vowelA, setVowelA] = useState('')
  const [vowelB, setVowelB] = useState('')
  const [groupBy, setGroupBy] = useState('') // '' = the speaker column
  const [engine, setEngine] = useState('builtin')
  const [margin, setMargin] = useState(0.25)
  const [minTokens, setMinTokens] = useState(10)
  const [bwCheck, setBwCheck] = useState(true)
  const [result, setResult] = useState<RankingResult | null>(null)
  const { busy, error, run } = useBusy()
  const applied = useRef('')

  useEffect(() => {
    if (vowels.length >= 2 && !vowelA && !vowelB) {
      setVowelA(vowels[0].vowel)
      setVowelB(vowels[1].vowel)
    }
  }, [vowels, vowelA, vowelB])

  // Mirror the session's stored ranking settings (a loaded recipe or the last run), once each.
  useEffect(() => {
    const s: RankingSettings | null | undefined = ctx.status?.data.ranking
    if (!s) return
    const key = JSON.stringify(s)
    if (key === applied.current) return
    applied.current = key
    if (s.vowel_a) setVowelA(s.vowel_a)
    if (s.vowel_b) setVowelB(s.vowel_b)
    const g = Array.isArray(s.group_by) ? s.group_by[0] : s.group_by
    setGroupBy(g && columns.includes(g) ? g : '')
    if (s.engine === 'builtin' || (s.engine === 'phontrast' && rOk)) setEngine(s.engine)
    if (s.margin) setMargin(s.margin)
    if (s.min_tokens) setMinTokens(s.min_tokens)
    if (s.bw_check != null) setBwCheck(s.bw_check)
  }, [ctx.status, columns, rOk])

  const rank = () =>
    run(async () => {
      setResult(null)
      const res = (await api.post('/api/ranking', {
        vowel_a: vowelA,
        vowel_b: vowelB,
        group_by: groupBy || null,
        engine,
        margin,
        min_tokens: minTokens,
        bw_check: bwCheck,
        dark: ctx.dark,
      })) as RankingResult
      setResult(res)
    })

  const label = (v: VowelInfo) => v.keyword ?? v.vowel
  const r = result?.phontrast
  const rHint = !pt?.available
    ? 'install R + phontrast for the plug-in bandwidth'
    : !pt.supports_ranking
      ? `phontrast ${pt.version} is installed; ranking needs ${pt.current ?? '2.5.0'} — update it in Set up tools`
      : undefined

  return (
    <Card
      title="Rank speakers on one contrast"
      subtitle="phontrast 2.5.0's protocol: measure each speaker's contrast with √JSD and Pillai on the same tokens, rank them, and check whether the two measures order the speakers alike."
    >
      <div className="grid-3">
        <Field label="Vowel A">
          <select value={vowelA} onChange={(e) => setVowelA(e.target.value)}>
            {vowels.map((v) => (
              <option key={v.vowel} value={v.vowel}>
                {label(v)}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Vowel B">
          <select value={vowelB} onChange={(e) => setVowelB(e.target.value)}>
            {vowels.map((v) => (
              <option key={v.vowel} value={v.vowel}>
                {label(v)}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Rank the levels of">
          <select value={groupBy} onChange={(e) => setGroupBy(e.target.value)}>
            <option value="">Speakers (default)</option>
            {columns.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Engine" hint={rHint}>
          <select value={engine} onChange={(e) => setEngine(e.target.value)}>
            <option value="builtin">Built-in (Scott bandwidth)</option>
            {rOk && <option value="phontrast">phontrast (R, recommended estimator)</option>}
          </select>
        </Field>
        <Field label="Flag margin" hint="rank difference from which the two measures disagree (default 0.25)">
          <select value={margin} onChange={(e) => setMargin(Number(e.target.value))}>
            {[0.15, 0.2, 0.25, 0.3, 0.4].map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Minimum tokens per vowel" hint="speakers below it are not measured (default 10)">
          <input
            type="number"
            min={2}
            step={1}
            value={minTokens}
            onChange={(e) => setMinTokens(Math.max(2, Number(e.target.value) || 2))}
          />
        </Field>
      </div>
      <div className="stat-toggles">
        <label className="checkbox">
          <input type="checkbox" checked={bwCheck} onChange={(e) => setBwCheck(e.target.checked)} />
          bandwidth check (re-rank at half and double bandwidth)
        </label>
      </div>
      <Button primary onClick={rank} busy={busy} disabled={!vowelA || !vowelB || vowelA === vowelB}>
        Rank speakers
      </Button>
      {vowelA && vowelA === vowelB && <p className="muted small">Choose two different vowels.</p>}
      {error && <Notice kind="error">{error}</Notice>}

      {result && (
        <>
          <Notice kind="info">
            {result.summary.map((line, i) => (
              <div key={i}>{line}</div>
            ))}
          </Notice>
          {result.warnings.length > 0 && (
            <Notice kind="warn">
              {result.warnings.map((line, i) => (
                <div key={i}>{line}</div>
              ))}
            </Notice>
          )}
          <PlotlyChart figure={result.figure} height={520} exportName="vowelchemy_rank_agreement" />
          <div className="row-between">
            <span className="muted small">
              pr_jsd / pr_pillai: percentile ranks (0–1) · rank_diff = pr_jsd − pr_pillai · rank_basis: the
              measure to rank that speaker by at their token count
            </span>
            {result.full_csv && (
              <Button onClick={() => saveText(result.full_csv!, 'vowelchemy_ranking.csv')}>⬇️ Download CSV</Button>
            )}
          </div>
          <DataTable table={result.table} />
          <p className="muted small">
            A blank <code>flag</code> means the speaker's smaller vowel has too few tokens for the
            comparison to be read, not that the measures agree. Flagged speakers are worth a look at
            their vowel plot: the two measures respond to different things (Pillai to the means, √JSD
            to the whole distributions). <code>set_aside</code> marks speakers whose rank depends on
            the smoothing bandwidth.
          </p>
        </>
      )}

      {r && r.error && <Notice kind="warn">{r.error}</Notice>}
      {r && !r.error && (
        <>
          <h4>phontrast (R) — rank_contrasts()</h4>
          {r.notes && r.notes.length > 0 && <Notice kind="info">{r.notes.join(' ')}</Notice>}
          {r.figure && <PlotlyChart figure={r.figure} height={520} exportName="vowelchemy_rank_agreement_r" />}
          {r.table ? (
            <>
              <div className="row-between">
                <span className="muted small">
                  estimator: {r.meta?.bw ?? '?'} bandwidth · phontrast {r.meta?.phontrast_version ?? ''}
                </span>
                <Button onClick={() => saveText(toCsv(r.table!), 'vowelchemy_ranking_phontrast.csv')}>
                  ⬇️ Download
                </Button>
              </div>
              <DataTable table={r.table} />
            </>
          ) : (
            <Notice kind="warn">rank_contrasts() produced no table — see the log below.</Notice>
          )}
          <LogBox text={r.log ?? ''} />
        </>
      )}
    </Card>
  )
}
