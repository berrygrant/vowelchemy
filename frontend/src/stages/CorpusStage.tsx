import { useState } from 'react'
import { api } from '../api'
import type { Ctx, LayoutSuggestion, ScanResult } from '../types'
import { Button, Card, Field, Metric, Notice } from '../components/ui'
import { PathInput } from '../components/PathInput'
import { DataTable } from '../components/DataTable'
import { useBusy } from '../hooks/useBusy'

export function CorpusStage({ ctx }: { ctx: Ctx }) {
  const [rootDir, setRootDir] = useState('')
  const [audioDir, setAudioDir] = useState('')
  const [transcriptDir, setTranscriptDir] = useState('')
  const [alignedDir, setAlignedDir] = useState('')
  const [speakersPath, setSpeakersPath] = useState('')
  const [speakerFrom, setSpeakerFrom] = useState('auto')
  const [speakerChars, setSpeakerChars] = useState(3)
  const [scan, setScan] = useState<ScanResult | null>(null)
  const [detect, setDetect] = useState<LayoutSuggestion | null>(null)
  const { busy, error, run } = useBusy()

  const autodetect = () =>
    run(async () => {
      const res = (await api.post('/api/corpus/autodetect', { root_dir: rootDir })) as LayoutSuggestion
      setDetect(res)
      if (res.audio_dir) setAudioDir(res.audio_dir)
      if (res.transcript_dir) setTranscriptDir(res.transcript_dir)
      if (res.aligned_dir) setAlignedDir(res.aligned_dir)
      if (res.speakers_csv) setSpeakersPath(res.speakers_csv)
    })

  const doScan = () =>
    run(async () => {
      const res = (await api.post('/api/corpus/scan', {
        audio_dir: audioDir,
        transcript_dir: transcriptDir || null,
        aligned_dir: alignedDir || null,
        speakers_path: speakersPath || null,
        speaker_from: speakerFrom,
        speaker_chars: speakerFrom === 'chars' ? speakerChars : 0,
      })) as ScanResult
      setScan(res)
      await ctx.refresh()
    })

  const loadCsv = (path: string) =>
    run(async () => {
      await api.post('/api/voweldata/load', { csv_path: path })
      await ctx.refresh()
      ctx.go('dataset')
    })

  const s = scan?.summary
  const native = Boolean(ctx.status?.native_dialog)
  const detectedCsvs = detect?.vowel_csvs ?? []
  const scannedCsvs = scan?.existing_vowel_csvs ?? []
  const loadableCsvs = Array.from(new Set([...detectedCsvs, ...scannedCsvs]))

  return (
    <div className="stage">
      <h1>1 · Locate the corpus</h1>
      <p className="muted">
        Point Vowelchemy at your recordings and transcripts. Give a single <b>root folder</b> and
        let it find the sub-folders, or set each path yourself. Paths are on the machine running the
        app (including mounted remote drives). Every field takes a folder <b>dropped</b> from
        Finder / Explorer{native ? ', opens your system’s own folder chooser (📂 Choose…)' : ''}, or
        has a <b>Browse…</b> picker.
      </p>

      <Card title="Auto-detect from a root folder">
        <Field label="Root / corpus folder" hint="we'll fuzzy-match the audio, transcript, and aligned sub-folders">
          <PathInput
            value={rootDir}
            onChange={setRootDir}
            placeholder="/data/my_corpus"
            nativeDialog={native}
            dropHint="Drag the corpus folder (or an alias to it) from Finder / Explorer and drop it here."
          />
        </Field>
        <Button onClick={autodetect} busy={busy} disabled={!rootDir}>
          🪄 Auto-detect layout
        </Button>
        {detect && (
          <Notice kind={detect.counts.wav > 0 || detectedCsvs.length > 0 ? 'success' : 'warn'}>
            Found <b>{detect.counts.wav}</b> wav, <b>{detect.counts.transcript}</b> transcript, and{' '}
            <b>{detect.counts.aligned}</b> aligned-TextGrid file(s). Fields below were filled in — adjust
            if needed.
            {detectedCsvs.length > 0 && (
              <> Also spotted {detectedCsvs.length} vowel CSV(s) — loadable below.</>
            )}
          </Notice>
        )}
      </Card>

      <Card title="Corpus paths">
        <div className="grid-2">
          <Field label="Audio folder (.wav)">
            <PathInput value={audioDir} onChange={setAudioDir} placeholder="/data/my_corpus/audio" nativeDialog={native} />
          </Field>
          <Field label="Transcript folder" hint="blank = same as audio">
            <PathInput value={transcriptDir} onChange={setTranscriptDir} nativeDialog={native} />
          </Field>
          <Field label="Aligned TextGrid folder" hint="optional">
            <PathInput value={alignedDir} onChange={setAlignedDir} nativeDialog={native} />
          </Field>
          <Field label="Speaker demographics CSV" hint="optional">
            <PathInput value={speakersPath} onChange={setSpeakersPath} mode="file" exts="csv,tsv" nativeDialog={native} />
          </Field>
          <Field
            label="Speakers are identified by"
            hint="the aligner adapts to each speaker, so every person should count as their own"
          >
            <select value={speakerFrom} onChange={(e) => setSpeakerFrom(e.target.value)}>
              <option value="auto">Automatic (speaker folder if there is one, else the file name)</option>
              <option value="folder">Sub-folder name (one folder per speaker)</option>
              <option value="file">File name (one speaker per recording)</option>
              <option value="prefix">File name before the first _ - . or space</option>
              <option value="chars">First characters of the file name</option>
            </select>
          </Field>
          {speakerFrom === 'chars' && (
            <Field label="Number of characters" hint="e.g. 3 turns S01_interview.wav into speaker S01">
              <input
                type="number"
                min={1}
                step={1}
                value={speakerChars}
                onChange={(e) => setSpeakerChars(Math.max(1, Number(e.target.value) || 1))}
              />
            </Field>
          )}
        </div>
        <Button primary onClick={doScan} busy={busy} disabled={!audioDir}>
          🔍 Scan corpus
        </Button>
        {error && <Notice kind="error">{error}</Notice>}
      </Card>

      {s && (
        <Card title="What we found">
          <div className="metrics">
            <Metric label="Recordings" value={s.recordings} />
            <Metric label="Paired" value={s.paired} />
            <Metric label="Aligned" value={s.aligned} />
            <Metric label="Speakers" value={s.speakers} />
          </div>
          {scan!.pairing_problem && s.aligned === 0 && (
            <Notice kind="warn">
              <b>Nothing can be aligned yet.</b> {scan!.pairing_problem}
            </Notice>
          )}
          {scan!.speakers && scan!.speakers.length > 0 && (
            <p className="muted small">
              Speakers: {scan!.speakers.slice(0, 12).join(', ')}
              {scan!.speakers.length > 12 ? `, … (${s.speakers} in all)` : ''}. If this is not one entry
              per person, change <b>Speakers are identified by</b> above and scan again.
            </p>
          )}
          {s.speakers === 1 && s.recordings > 1 && (
            <Notice kind="warn">
              All {s.recordings} recordings count as <b>one speaker</b>. If they are different people,
              choose a file-name rule above and scan again before aligning.
            </Notice>
          )}
          {s.needs_alignment > 0 ? (
            <Notice kind="info">
              {s.needs_alignment} recording(s) still need force-alignment → go to <b>stage 2</b>.
            </Notice>
          ) : scan!.fully_aligned ? (
            <Notice kind="success">Recordings are already force-aligned → skip to <b>stage 3</b>.</Notice>
          ) : null}
          {scan!.warnings.length > 0 && (
            <details className="details">
              <summary>{scan!.warnings.length} warning(s)</summary>
              <ul>
                {scan!.warnings.map((w, i) => (
                  <li key={i}>{w}</li>
                ))}
              </ul>
            </details>
          )}
          {scan!.items.length > 0 && (
            <details className="details">
              <summary>Recording list ({scan!.items.length})</summary>
              <DataTable
                table={{
                  columns: ['stem', 'speaker', 'audio', 'transcript', 'aligned'],
                  records: scan!.items.map((it) => ({
                    stem: it.stem,
                    speaker: it.speaker,
                    audio: it.audio,
                    transcript: it.transcript,
                    aligned: it.aligned ? '✓' : '',
                  })),
                  n_total: scan!.items.length,
                  n_shown: Math.min(scan!.items.length, 200),
                }}
              />
            </details>
          )}
        </Card>
      )}

      {loadableCsvs.length > 0 && (
        <Card title="Existing extracted-vowel files" subtitle="Skip straight to analysis by loading one.">
          {loadableCsvs.map((p) => (
            <div key={p} className="row-between">
              <code className="path">{p}</code>
              <Button onClick={() => loadCsv(p)} busy={busy}>
                Load
              </Button>
            </div>
          ))}
        </Card>
      )}
    </div>
  )
}
