import { FolderOpen, FolderOutput, LoaderCircle, RotateCcw } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'

import { createExportRun, listExportRuns, previewExportRun } from '../clients/exportRuns'
import { restoreRewriteBackup } from '../clients/exports'
import { selectDirectory } from '../clients/filesystem'
import { releaseCopyExport } from '../clients/tasks'
import {
  isCopyExportTask,
  profileResolutions,
  validateExportRunAestheticMinimum,
  validateExportRunDomainMinimum,
} from '../profileWorkspace'
import type { ExportRun, ExportRunPreview, ExportRunSettings, Task } from '../types'
import { EmptyState, ErrorBlock, LoadingBlock, StatusPill } from '../ui'
import { RewritePreviewPanel } from '../components/RewritePreviewPanel'

const activeRunStatuses = new Set(['queued', 'planning', 'copying', 'verifying', 'publishing'])
// Mirrors `ELIGIBILITY_REASONS` in backend/dataset_audit_studio/export_runs/eligibility.py minus
// `included`, which is a keep reason and never part of an exclusion summary.
const invalidMetricReasons = ['missing', 'non_finite', 'out_of_range', 'provenance_mismatch', 'ambiguous']
const exclusionKeys = [
  'resolution_below_minimum',
  'manual_exclude',
  'domain_below_minimum',
  ...invalidMetricReasons.map((reason) => `domain_${reason}`),
  'aesthetic_below_minimum',
  ...invalidMetricReasons.map((reason) => `aesthetic_${reason}`),
  'style_outlier',
  ...invalidMetricReasons.map((reason) => `style_${reason}`),
  'duplicate_non_representative',
  'folder_below_minimum',
]
const exclusionReasonLabels: Record<string, string> = {
  manual_exclude: '人工排除',
  resolution_below_minimum: '分辨率不足',
  duplicate_non_representative: '重复非代表',
  style_outlier: '画风离群',
  domain_below_minimum: '目标域不足',
  aesthetic_below_minimum: '美学不足',
  folder_below_minimum: '文件夹数量不足',
}

type ExportPageProps = {
  task: Task | null
  onChanged: () => Promise<void>
  onRewriteConfirmed: (task: Task) => void
}

function warningLabel(code: string) {
  return code === 'duplicate_multiple_manual_keeps'
    ? '同一重复组有多张已人工保留的图片，将全部保留。'
    : code
}

export function ExportsPage({ task, onChanged, onRewriteConfirmed }: ExportPageProps) {
  const [restoreBusy, setRestoreBusy] = useState(false)
  const [runs, setRuns] = useState<ExportRun[]>([])
  const [runsLoading, setRunsLoading] = useState(false)
  const [runsError, setRunsError] = useState<string | null>(null)
  const [refreshKey, setRefreshKey] = useState(0)
  const [outputRoot, setOutputRoot] = useState('')
  const [minimumResolution, setMinimumResolution] = useState<number>(profileResolutions[0])
  const [domainEnabled, setDomainEnabled] = useState(false)
  const [domainMinimum, setDomainMinimum] = useState('')
  const [excludeExactVisualDuplicates, setExcludeExactVisualDuplicates] = useState(false)
  const [styleOutlierMode, setStyleOutlierMode] = useState<ExportRunSettings['style_outlier_mode']>('off')
  const [aestheticEnabled, setAestheticEnabled] = useState(false)
  const [aestheticMinimum, setAestheticMinimum] = useState('')
  const [minimumFolderImages, setMinimumFolderImages] = useState('1')
  const [addRepeatPrefix, setAddRepeatPrefix] = useState(true)
  const [sampleSeenMode, setSampleSeenMode] = useState<ExportRunSettings['sample_seen_mode']>('off')
  const [sampleSeenTarget, setSampleSeenTarget] = useState('')
  const [imageFormat, setImageFormat] = useState<ExportRunSettings['image_format']>('original')
  const [exportExcluded, setExportExcluded] = useState(false)
  const [preview, setPreview] = useState<ExportRunPreview | null>(null)
  const [previewLoading, setPreviewLoading] = useState(false)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [creating, setCreating] = useState(false)
  const [pickerBusy, setPickerBusy] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)
  const [firstRunCreated, setFirstRunCreated] = useState(false)
  const previewRequest = useRef(0)
  const isCopy = isCopyExportTask(task)
  const isFirstCopy = isCopy && task?.status === 'evidence_review'
  const isRepeatCopy = isCopy && task?.status === 'completed'
  const canConfigure = (isFirstCopy && !firstRunCreated) || isRepeatCopy
  const domainError = validateExportRunDomainMinimum(domainEnabled, domainMinimum)
  const aestheticError = validateExportRunAestheticMinimum(aestheticEnabled, aestheticMinimum)
  const folderImagesError = positiveIntegerError(minimumFolderImages, '最小文件夹图片数')
  const sampleTargetError = sampleSeenMode === 'manual'
    ? positiveIntegerError(sampleSeenTarget, '手动 sample seen 目标')
    : null

  useEffect(() => () => { previewRequest.current += 1 }, [])

  useEffect(() => {
    if (!task) {
      setRuns([])
      setRunsError(null)
      setRunsLoading(false)
      return
    }
    const controller = new AbortController()
    const taskId = task.id
    let timer: number
    let active = runs.some((run) => activeRunStatuses.has(run.status))
    const refresh = async () => {
      setRunsLoading(true)
      try {
        const result = await listExportRuns(taskId, { offset: 0, limit: 50 }, controller.signal)
        if (controller.signal.aborted) return
        setRuns(result.items)
        setRunsError(null)
        active = result.items.some((run) => activeRunStatuses.has(run.status))
      } catch (reason) {
        if (!controller.signal.aborted) {
          setRunsError(reason instanceof Error ? reason.message : '无法读取导出历史')
        }
      } finally {
        if (!controller.signal.aborted) {
          setRunsLoading(false)
          if (active) timer = window.setTimeout(refresh, 2000)
        }
      }
    }
    timer = window.setTimeout(refresh, 0)
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [refreshKey, task?.id])

  useEffect(() => {
    if (!isFirstCopy) setFirstRunCreated(false)
  }, [isFirstCopy])

  const invalidatePreview = () => {
    previewRequest.current += 1
    setPreview(null)
    setPreviewError(null)
    setFormError(null)
  }

  const settings = (): ExportRunSettings | null => {
    const root = outputRoot.trim()
    if (!root) {
      setFormError('请选择新的空导出目录')
      return null
    }
    if (domainError || aestheticError || folderImagesError || sampleTargetError) {
      setFormError(domainError ?? aestheticError ?? folderImagesError ?? sampleTargetError)
      return null
    }
    return {
      output_root: root,
      minimum_resolution: minimumResolution,
      domain_minimum: domainEnabled ? Number(domainMinimum) : null,
      exclude_exact_visual_duplicates: excludeExactVisualDuplicates,
      style_outlier_mode: styleOutlierMode,
      aesthetic_minimum: aestheticEnabled ? Number(aestheticMinimum) : null,
      minimum_folder_images: Number(minimumFolderImages),
      add_repeat_prefix: addRepeatPrefix,
      sample_seen_mode: sampleSeenMode,
      sample_seen_target: sampleSeenMode === 'manual' ? Number(sampleSeenTarget) : null,
      image_format: imageFormat,
      export_excluded: exportExcluded,
    }
  }

  const browse = async () => {
    if (!task || pickerBusy || creating || previewLoading) return
    setPickerBusy(true)
    try {
      const selection = await selectDirectory('output', outputRoot)
      if (!selection.cancelled && selection.path) {
        setOutputRoot(selection.path)
        invalidatePreview()
      }
    } catch (reason) {
      setFormError(reason instanceof Error ? reason.message : '无法选择导出目录')
    } finally {
      setPickerBusy(false)
    }
  }

  const requestPreview = async () => {
    if (!task) return
    const input = settings()
    if (!input) return
    const request = ++previewRequest.current
    setPreview(null)
    setPreviewLoading(true)
    setPreviewError(null)
    try {
      const result = await previewExportRun(task.id, input)
      if (request === previewRequest.current) setPreview(result)
    } catch (reason) {
      if (request === previewRequest.current) {
        setPreviewError(reason instanceof Error ? reason.message : '无法生成导出预览')
      }
    } finally {
      if (request === previewRequest.current) setPreviewLoading(false)
    }
  }

  const create = async () => {
    if (!task || !preview) return
    const input = settings()
    if (!input) return
    setCreating(true)
    setFormError(null)
    try {
      const run = isFirstCopy
        ? await releaseCopyExport(task.id, task.row_version, 'evidence_review', {
          ...input,
          preview_digest: preview.preview_digest,
        })
        : await createExportRun(task.id, { ...input, preview_digest: preview.preview_digest })
      setRuns((current) => [run, ...current.filter((item) => item.id !== run.id)])
      setPreview(null)
      setRefreshKey((current) => current + 1)
      if (isFirstCopy) {
        setFirstRunCreated(true)
        await onChanged()
      }
    } catch (reason) {
      setFormError(reason instanceof Error ? reason.message : '无法创建导出')
    } finally {
      setCreating(false)
    }
  }

  const restore = async () => {
    if (!task || !window.confirm('恢复最近一次复写备份。已有同名源文件不会被覆盖。')) return
    setRestoreBusy(true)
    try {
      const result = await restoreRewriteBackup(task.id, task.row_version)
      window.alert(`已恢复 ${result.restored_files.toLocaleString()} 个文件。`)
    } catch (reason) {
      window.alert(reason instanceof Error ? reason.message : '恢复复写备份失败')
    } finally {
      setRestoreBusy(false)
    }
  }

  if (!task) return <EmptyState title="未选择任务" detail="先选择需要查看的任务" />

  return (
    <div className="page-stack">
      {canConfigure ? (
        <section className="panel repeat-export-panel">
          <header className="panel-header"><div><h2>{isFirstCopy ? '配置首次导出' : '创建重复导出'}</h2><span>先生成预览，再创建后台导出。</span></div></header>
          <div className="repeat-export-form">
            <label className="field span-2"><span>输出目录</span><div className="path-input"><input aria-label="导出目录" disabled={creating || previewLoading || pickerBusy} onChange={(event) => { setOutputRoot(event.target.value); invalidatePreview() }} value={outputRoot} /><button aria-busy={pickerBusy} aria-label="选择导出目录" className="icon-button path-picker-button" disabled={creating || previewLoading || pickerBusy} onClick={() => void browse()} title="用 Windows 窗口选择导出目录" type="button">{pickerBusy ? <LoaderCircle className="spin" size={17} /> : <FolderOpen size={17} />}</button></div></label>
            <label className="field"><span>最低分辨率</span><select aria-label="最低分辨率" disabled={creating || previewLoading} onChange={(event) => { setMinimumResolution(Number(event.target.value)); invalidatePreview() }} value={minimumResolution}>{profileResolutions.map((resolution) => <option key={resolution} value={resolution}>{resolution}</option>)}</select></label>
            <label className="field"><span>导出图像格式</span><select aria-label="导出图像格式" disabled={creating || previewLoading} onChange={(event) => { setImageFormat(event.target.value as ExportRunSettings['image_format']); invalidatePreview() }} value={imageFormat}><option value="original">保持原格式</option><option value="jpeg">JPEG</option><option value="png">PNG</option><option value="webp">WebP</option></select></label>
            <label className="field"><span>最小文件夹图片数</span><input aria-label="最小文件夹图片数" disabled={creating || previewLoading} min="1" onChange={(event) => { setMinimumFolderImages(event.target.value); invalidatePreview() }} step="1" type="number" value={minimumFolderImages} /></label>
            <label className="repeat-aesthetic-toggle"><input aria-label="启用目标域最低分" checked={domainEnabled} disabled={creating || previewLoading} onChange={(event) => { setDomainEnabled(event.target.checked); invalidatePreview() }} type="checkbox" /><span>按目标域最低分筛选</span></label>
            <label className="repeat-aesthetic-toggle"><input aria-label="排除完全和视觉重复" checked={excludeExactVisualDuplicates} disabled={creating || previewLoading} onChange={(event) => { setExcludeExactVisualDuplicates(event.target.checked); invalidatePreview() }} type="checkbox" /><span>排除完全和视觉重复</span></label>
            {domainEnabled ? <label className="field"><span>目标域最低分</span><input aria-label="目标域最低分" disabled={creating || previewLoading} max="1" min="0" onChange={(event) => { setDomainMinimum(event.target.value); invalidatePreview() }} step="0.01" type="number" value={domainMinimum} /></label> : null}
            <label className="field"><span>画风离群筛选</span><select aria-label="画风离群筛选" disabled={creating || previewLoading} onChange={(event) => { setStyleOutlierMode(event.target.value as ExportRunSettings['style_outlier_mode']); invalidatePreview() }} value={styleOutlierMode}><option value="off">关闭</option><option value="strong">仅强离群</option><option value="all">离群与强离群</option></select></label>
            <label className="repeat-aesthetic-toggle"><input aria-label="启用美学最低分" checked={aestheticEnabled} disabled={creating || previewLoading} onChange={(event) => { setAestheticEnabled(event.target.checked); invalidatePreview() }} type="checkbox" /><span>按美学最低分筛选</span></label>
            <label className="repeat-aesthetic-toggle"><input aria-label="增加 repeat 前缀" checked={addRepeatPrefix} disabled={creating || previewLoading} onChange={(event) => { setAddRepeatPrefix(event.target.checked); invalidatePreview() }} type="checkbox" /><span>增加 repeat 前缀</span></label>
            <label className="repeat-aesthetic-toggle"><input aria-label="导出被筛除的图片" checked={exportExcluded} disabled={creating || previewLoading} onChange={(event) => { setExportExcluded(event.target.checked); invalidatePreview() }} type="checkbox" /><span>导出被筛除的图片（原格式平铺到 _excluded，是否附带标注跟随「保留同名标注文件」设置）</span></label>
            {aestheticEnabled ? <label className="field"><span>美学最低分</span><input aria-label="美学最低分" disabled={creating || previewLoading} max="5" min="1" onChange={(event) => { setAestheticMinimum(event.target.value); invalidatePreview() }} step="0.5" type="number" value={aestheticMinimum} /></label> : null}
            <label className="field"><span>sample seen 配平</span><select aria-label="sample seen 配平" disabled={creating || previewLoading} onChange={(event) => { setSampleSeenMode(event.target.value as ExportRunSettings['sample_seen_mode']); invalidatePreview() }} value={sampleSeenMode}><option value="off">关闭</option><option value="auto">自动</option><option value="manual">手动</option></select></label>
            {sampleSeenMode === 'manual' ? <label className="field"><span>手动 sample seen 目标</span><input aria-label="手动 sample seen 目标" disabled={creating || previewLoading} min="1" onChange={(event) => { setSampleSeenTarget(event.target.value); invalidatePreview() }} step="1" type="number" value={sampleSeenTarget} /></label> : null}
            {domainError ?? aestheticError ?? folderImagesError ?? sampleTargetError ? <ErrorBlock message={domainError ?? aestheticError ?? folderImagesError ?? sampleTargetError ?? ''} /> : null}
            {previewError ? <ErrorBlock message={previewError} /> : null}
            {formError ? <ErrorBlock message={formError} /> : null}
            <div className="repeat-export-actions span-2"><button className="button secondary" disabled={creating || previewLoading} onClick={() => void requestPreview()} type="button">{previewLoading ? '正在预览' : '预览导出'}</button><button className="button primary" disabled={creating || previewLoading || preview === null || domainError !== null || aestheticError !== null || folderImagesError !== null || sampleTargetError !== null} onClick={() => void create()} type="button"><FolderOutput size={16} />{isFirstCopy ? '完成复核并创建导出' : '创建重复导出'}</button></div>
          </div>
          {preview ? <ExportPreview exportExcluded={exportExcluded} imageFormat={imageFormat} preview={preview} /> : null}
        </section>
      ) : null}

      {firstRunCreated ? <section className="panel"><header className="panel-header"><div><h2>首次导出已创建</h2><span>任务已完成复核，导出在后台执行。</span></div></header></section> : null}

      {!isCopy && task.status === 'evidence_review' ? (
        <RewritePreviewPanel task={task} onChanged={onChanged} onConfirmed={onRewriteConfirmed} />
      ) : null}
      {!isCopy ? <section className="panel table-panel"><header className="panel-header"><div><h2>复写备份</h2><span>复写路径保留独立预览、确认与备份恢复流程。</span></div><button className="button secondary" disabled={restoreBusy || !['completed', 'failed', 'terminated', 'paused'].includes(task.status)} onClick={() => void restore()} type="button"><RotateCcw size={16} />恢复最近复写备份</button></header></section> : null}

      <section className="panel repeat-export-history">
        <header className="panel-header"><div><h2>导出历史</h2><span>{runs.length.toLocaleString()} 条记录</span></div></header>
        {runsError ? <ErrorBlock message={runsError} /> : null}
        {runsLoading && runs.length === 0 ? <LoadingBlock label="正在读取导出历史" /> : null}
        {!runsLoading && !runsError && runs.length === 0 ? <EmptyState title="尚无导出记录" /> : null}
        <div className="repeat-export-run-list">{runs.map((run) => <ExportRunHistory key={run.id} run={run} />)}</div>
      </section>
    </div>
  )
}

function ExportPreview({ exportExcluded, imageFormat, preview }: { exportExcluded: boolean; imageFormat: ExportRunSettings['image_format']; preview: ExportRunPreview }) {
  const excluded = exclusionText(preview.exclusion_counts)
  return <section className="export-preview" aria-live="polite"><header><strong>预览</strong><span>纳入 {preview.included_count.toLocaleString()}，{excluded}</span></header><div className="export-preview-settings"><span>图像 {imageFormatLabel(imageFormat)}</span>{exportExcluded ? <span>筛除图片 {count(preview.excluded_image_count).toLocaleString()} 张，原格式平铺到 _excluded{excludedAnnotationText(preview.settings)}</span> : null}<span>目标域 {preview.domain_minimum ?? '关闭'}</span><span>重复 {preview.exclude_exact_visual_duplicates ? '完全和视觉' : '关闭'}</span><span>画风 {styleOutlierLabel(preview.style_outlier_mode)}</span><span>美学 {preview.aesthetic_minimum ?? '关闭'}</span></div><div className="export-preview-folders">{preview.folders.map((folder, index) => { const item = record(folder); const name = text(item?.source_identifier) ?? `文件夹 ${index + 1}`; const imageCount = count(item?.image_count); const excludedFolder = item?.excluded === true; const warningCodes = Array.isArray(item?.warning_codes) ? item.warning_codes.filter((code): code is string => typeof code === 'string') : []; return <div className="export-preview-folder" key={`${name}:${index}`}><strong>{name}</strong><span>{excludedFolder ? '排除' : '纳入'} {imageCount.toLocaleString()} 张</span>{warningCodes.length > 0 ? <small>{warningCodes.join('，')}</small> : null}</div> })}</div>{preview.warnings.length > 0 ? <div className="export-preview-warnings">{preview.warnings.map((warning) => <span key={warning}>{warningLabel(warning)}</span>)}</div> : null}</section>
}

function ExportRunHistory({ run }: { run: ExportRun }) {
  const summary = record(run.summary)
  const imageFormat = imageFormatLabel(run.settings.image_format)
  const domainMinimum = asDomainMinimum(run.settings.domain_minimum)
  const excludeExactVisualDuplicates = run.settings.exclude_exact_visual_duplicates === true
  const styleOutlierMode = asStyleOutlierMode(run.settings.style_outlier_mode)
  const total = summary ? { included: count(summary.included_count), exclusions: record(summary.exclusion_counts), warnings: Array.isArray(summary.warnings) ? summary.warnings.filter((item): item is string => typeof item === 'string') : [] } : null
  return <article className="repeat-export-run"><header><div><strong title={run.output_root}>{run.output_root}</strong><span>最低分辨率 {run.minimum_resolution}</span></div><StatusPill value={run.status} /></header><dl><div><dt>进度</dt><dd>{run.progress_current.toLocaleString()} / {run.progress_total?.toLocaleString() ?? '未知'} 个文件</dd></div><div><dt>大小</dt><dd>{formatBytes(run.bytes_current)} / {run.bytes_total === null ? '未知' : formatBytes(run.bytes_total)}</dd></div><div><dt>图像格式</dt><dd>{imageFormat}</dd></div>{run.settings.export_excluded === true ? <div><dt>筛除导出</dt><dd>已启用，原格式平铺到 _excluded{excludedAnnotationText(run.settings)}</dd></div> : null}<div><dt>清单</dt><dd title={run.manifest_sha256 ?? ''}>{run.manifest_sha256 ?? '尚未生成'}</dd></div>{run.aesthetic_minimum !== null ? <div><dt>美学最低分</dt><dd>{run.aesthetic_minimum}</dd></div> : null}</dl><div className="repeat-export-summary"><strong>筛除设置</strong><span>目标域 {domainMinimum ?? '关闭'}，重复 {excludeExactVisualDuplicates ? '完全和视觉' : '关闭'}，画风 {styleOutlierLabel(styleOutlierMode)}</span></div>{run.error_code || run.error_message ? <ErrorBlock message={[run.error_code, run.error_message].filter(Boolean).join('：')} /> : null}{total ? <div className="repeat-export-summary"><strong>汇总</strong><span>导出 {total.included.toLocaleString()}，{exclusionText(total.exclusions ?? {})}</span>{run.settings.export_excluded === true ? <span>筛除区 {count(summary?.excluded_image_count).toLocaleString()} 张</span> : null}{total.warnings.length > 0 ? <span>警告 {total.warnings.map(warningLabel).join('，')}</span> : null}</div> : null}</article>
}

function excludedAnnotationText(settings: Record<string, unknown> | undefined): string {
  // Excluded images carry sidecars exactly when the task keeps annotation files.
  if (settings?.keep_annotation_files === true) return '，附带同名标注'
  if (settings?.keep_annotation_files === false) return '，不附带标注'
  return ''
}

function positiveIntegerError(value: string, label: string): string | null {
  const numeric = Number(value)
  return Number.isInteger(numeric) && numeric > 0 ? null : `${label}必须为正整数`
}

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : null
}

function text(value: unknown): string | null {
  return typeof value === 'string' ? value : null
}

function count(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

// Known reasons keep the canonical order so the line reads the same across runs; any reason this
// build does not know yet is appended verbatim instead of being silently dropped.
function exclusionText(summary: Record<string, unknown> | Record<string, number>): string {
  const known = exclusionKeys.filter((key) => count(summary[key]) > 0)
  const unknown = Object.keys(summary).filter((key) => !exclusionKeys.includes(key) && key !== 'included' && count(summary[key]) > 0)
  const ordered = [...known, ...unknown]
  return ordered.length === 0
    ? '无排除'
    : ordered.map((key) => `${exclusionReasonLabels[key] ?? key} ${count(summary[key]).toLocaleString()}`).join('，')
}

// `ExportRun` only carries the raw `settings` blob, so these narrow the untyped values back into
// the settings contract; anything unrecognised falls back to the disabled default.
function asDomainMinimum(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function asStyleOutlierMode(value: unknown): ExportRunSettings['style_outlier_mode'] {
  return value === 'strong' || value === 'all' ? value : 'off'
}

function styleOutlierLabel(mode: ExportRunSettings['style_outlier_mode']): string {
  return mode === 'all' ? '离群与强离群' : mode === 'strong' ? '仅强离群' : '关闭'
}

function imageFormatLabel(value: unknown): string {
  if (value === 'jpeg') return 'JPEG'
  if (value === 'png') return 'PNG'
  if (value === 'webp') return 'WebP'
  return '保持原格式'
}

export function formatBytes(value: number) {
  if (value < 1024) return `${value} B`
  if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} MB`
  return `${(value / 1024 ** 3).toFixed(2)} GB`
}
