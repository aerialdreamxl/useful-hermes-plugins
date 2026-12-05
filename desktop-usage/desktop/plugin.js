/**
 * desktop-usage v0.5.2 — DSH-style usage board for Hermes Desktop.
 * The home board stays in the React-owned composer contribution and is
 * positioned above the composer only while the normal greeting is present.
 * Usage ranking keeps distinct routes and displays configured provider labels.
 * Range pills filter stats and ranking; the heatmap always covers 26 weeks.
 */

import {
  COMPOSER_AREAS,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  ScrollArea,
  host
} from '@hermes/plugin-sdk'
import { useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'desktop-usage'

// ---------------------------------------------------------------------------
// shared report store
// ---------------------------------------------------------------------------

const EMPTY_REPORT = { status: 'idle', data: null, error: null, updatedAt: null, requestedAt: null }
const REPORT_TTL_MS = 60_000
const FALLBACK_CONNECTION = { get: () => null, listen: () => () => {} }
const connectionAtom = host.state.connectionId || FALLBACK_CONNECTION
const profileAtom = host.state.profile
let activeReport = null
const listeners = new Set()

function reportKey(connection, profile) {
  return JSON.stringify([connection || null, profile || 'default'])
}

function currentReportKey() {
  // The active gateway route takes precedence over the window's descriptor.
  return reportKey(host.activeConnectionId?.() || connectionAtom.get(), profileAtom.get())
}

function subscribeReportScope(fn) {
  const offConnection = connectionAtom.listen(fn)
  const offProfile = profileAtom.listen(fn)
  const offGateway = host.state.gateway?.listen(fn)
  return () => { offConnection(); offProfile(); offGateway?.() }
}

function setReport(entry, snap) {
  entry.snap = snap
  for (const fn of listeners) fn()
}

function subscribeReport(fn) {
  listeners.add(fn)
  return () => listeners.delete(fn)
}

let ctxRef = null
let ctxAddListener = null

function loadReport(force) {
  if (!ctxRef) return
  const key = currentReportKey()
  if (activeReport?.key !== key) activeReport = { key, snap: EMPTY_REPORT, pending: false }
  const entry = activeReport
  const previous = entry.snap
  const age = Date.now() - previous.updatedAt
  if (entry.pending || (!force && previous.status === 'ready' && age >= 0 && age < REPORT_TTL_MS)) return

  entry.pending = true
  setReport(entry, { ...previous, status: 'loading', error: null })
  fetchReport(ctxRef, entry, previous)
}

async function fetchReport(ctx, entry, previous) {
  let next
  const requestedAt = Date.now()
  try {
    const data = await ctx.rest('/report')
    next = { status: 'ready', data, error: null, updatedAt: Date.now(), requestedAt }
  } catch (err) {
    next = { ...previous, status: 'error', error: String(err?.message || err) }
  }
  entry.pending = false
  if (ctxRef !== ctx || activeReport !== entry) return
  if (currentReportKey() !== entry.key) {
    activeReport = null
    for (const fn of listeners) fn()
    return
  }
  setReport(entry, next)
}

function useReport() {
  const key = useSyncExternalStore(subscribeReportScope, currentReportKey)
  const [connection, profile] = JSON.parse(key)
  const snap = useSyncExternalStore(subscribeReport, () => {
    const entry = activeReport
    return entry?.key === key ? entry.snap : EMPTY_REPORT
  })
  useEffect(() => { loadReport(false) }, [key])
  return { snap, connection, profile }
}

// ---------------------------------------------------------------------------
// formatters
// ---------------------------------------------------------------------------

function fmtInt(n) {
  if (n == null || Number.isNaN(n)) return '—'
  return Math.round(n).toLocaleString('en-US')
}

function fmtCompact(n) {
  if (n == null || Number.isNaN(n) || n < 0) return '—'
  if (n < 1000) return String(Math.round(n))
  const units = [
    [1e9, 'B'],
    [1e6, 'M'],
    [1e3, 'K']
  ]
  for (const [scale, suffix] of units) {
    if (n >= scale) {
      const v = n / scale
      const s = v >= 100 ? String(Math.round(v)) : v.toFixed(1).replace(/\.0$/, '')
      return s + suffix
    }
  }
  return String(n)
}

function fmtHour(h) {
  if (h == null) return '—'
  const zh = h < 6 ? '凌晨' : h < 12 ? '上午' : h === 12 ? '中午' : h < 18 ? '下午' : '晚上'
  if (h === 12) return '中午 12 点'
  const display = h > 12 ? h - 12 : h
  return `${zh} ${display} 点`
}

const DAY_MS = 86_400_000
const BEIJING_OFFSET_MS = 8 * 3_600_000
function dayKey(d) {
  return d.toISOString().slice(0, 10)
}
function beijingDay() {
  return dayKey(new Date(Date.now() + BEIJING_OFFSET_MS))
}
function useBeijingDay() {
  const [today, setToday] = useState(beijingDay)
  useEffect(() => {
    const ctx = ctxRef
    if (!ctx) return
    let cancel
    function update() {
      cancel?.()
      setToday(beijingDay())
      const afterMidnight = DAY_MS - (Date.now() + BEIJING_OFFSET_MS) % DAY_MS + 25
      cancel = ctx.setTimeout(update, afterMidnight)
    }
    const offFocus = ctx.addEventListener(window, 'focus', update)
    const offVisible = ctx.addEventListener(document, 'visibilitychange', update)
    update()
    return () => { cancel?.(); offFocus(); offVisible() }
  }, [])
  return today
}
function fmtDateTip(key) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(key)
  if (!m) return key
  return `${Number(m[2])}月${Number(m[3])}日`
}

// ---------------------------------------------------------------------------
// folding
// ---------------------------------------------------------------------------

function foldDays(data) {
  const days = new Map()
  for (const r of data.usageRows) {
    const [day, model, task, inp, outp, cr, cw, reason, calls, provider = null, route = ''] = r
    let d = days.get(day)
    if (!d) {
      d = { tokens: 0, inp: 0, outp: 0, calls: 0, modelCalls: new Map(), routeTokens: new Map() }
      days.set(day, d)
    }
    const t = inp + outp + cr + cw
    d.tokens += t
    d.inp += inp
    d.outp += outp
    d.calls += calls
    const key = JSON.stringify([model, route])
    const current = d.routeTokens.get(key)
    d.routeTokens.set(key, { model, provider, tokens: (current?.tokens || 0) + t })
    if (task === '') {
      d.modelCalls.set(model, (d.modelCalls.get(model) || 0) + calls)
    }
  }
  const sessions = new Map()
  for (const [day, n] of data.sessionRows) sessions.set(day, (sessions.get(day) || 0) + n)
  const hours = new Map()
  for (const [day, hour, n] of data.messageRows) {
    let arr = hours.get(day)
    if (!arr) {
      arr = new Array(24).fill(0)
      hours.set(day, arr)
    }
    if (hour >= 0 && hour < 24) arr[hour] += n
  }
  return { days, sessions, hours }
}

function windowStart(range, today) {
  if (range === 'all') return '0000-01-01'
  const n = range === '7d' ? 7 : 30
  const d = new Date(today)
  d.setUTCDate(d.getUTCDate() - (n - 1))
  return dayKey(d)
}

function cardsFor(fold, range, today) {
  const from = windowStart(range, today)
  let sessions = 0,
    messages = 0,
    tokens = 0,
    inp = 0,
    outp = 0,
    activeDays = 0,
    peakHour = null,
    peakHourN = 0,
    topModel = null,
    topModelCalls = 0

  const hourTotals = new Array(24).fill(0)
  const callsByModel = new Map()

  for (const [day, d] of fold.days) {
    if (day < from || day > today) continue
    tokens += d.tokens
    inp += d.inp
    outp += d.outp
    for (const [model, calls] of d.modelCalls) {
      callsByModel.set(model, (callsByModel.get(model) || 0) + calls)
    }
  }
  for (const [model, calls] of callsByModel) {
    if (calls > topModelCalls || (calls > 0 && calls === topModelCalls && model < topModel)) {
      topModelCalls = calls
      topModel = model
    }
  }
  for (const [day, n] of fold.sessions) {
    if (day >= from && day <= today) {
      sessions += n
      activeDays += 1
    }
  }
  for (const [day, arr] of fold.hours) {
    if (day < from || day > today) continue
    for (let h = 0; h < 24; h++) hourTotals[h] += arr[h]
  }
  messages = hourTotals.reduce((a, b) => a + b, 0)
  for (let h = 0; h < 24; h++) {
    if (hourTotals[h] > peakHourN) {
      peakHourN = hourTotals[h]
      peakHour = h
    }
  }
  return { sessions, messages, tokens, inp, outp, activeDays, peakHour, topModel, topModelCalls }
}

function modelsFor(fold, range, today) {
  const from = windowStart(range, today)
  const totals = new Map()
  for (const [day, d] of fold.days) {
    if (day < from || day > today) continue
    for (const [key, row] of d.routeTokens) {
      const current = totals.get(key)
      totals.set(key, { ...row, key, tokens: (current?.tokens || 0) + row.tokens })
    }
  }
  const rows = [...totals.values()]
    .filter(row => row.tokens > 0)
    .sort((a, b) => b.tokens - a.tokens || a.model.localeCompare(b.model) || a.key.localeCompare(b.key))
  const whole = rows.reduce((a, r) => a + r.tokens, 0)
  return { rows, whole }
}

// ---------------------------------------------------------------------------
// heat grid
// ---------------------------------------------------------------------------

const HEAT_WEEKS = 26
const HEAT_RAMP = [24, 44, 64, 82, 100]

function heatCells(dayTokens, todayKey) {
  const today = new Date(todayKey)
  const sundayOfThisWeek = new Date(today)
  sundayOfThisWeek.setUTCDate(today.getUTCDate() - today.getUTCDay())
  const firstSunday = new Date(sundayOfThisWeek)
  firstSunday.setUTCDate(sundayOfThisWeek.getUTCDate() - (HEAT_WEEKS - 1) * 7)

  let peak = 0
  for (let i = 0; i < HEAT_WEEKS * 7; i++) {
    const d = new Date(firstSunday)
    d.setUTCDate(firstSunday.getUTCDate() + i)
    if (d > today) continue
    const t = dayTokens.get(dayKey(d)) || 0
    if (t > peak) peak = t
  }

  const cells = []
  for (let w = 0; w < HEAT_WEEKS; w++) {
    const col = []
    for (let dow = 0; dow < 7; dow++) {
      const d = new Date(firstSunday)
      d.setUTCDate(firstSunday.getUTCDate() + w * 7 + dow)
      if (d > today) {
        col.push(null)
        continue
      }
      const key = dayKey(d)
      const t = dayTokens.get(key) || 0
      let level = 0
      if (t > 0 && peak > 0) level = Math.max(1, Math.min(5, Math.ceil((t / peak) * 5)))
      col.push({ key, tokens: t, level })
    }
    cells.push(col)
  }
  return { cells, peak }
}

const HEAT_EMPTY = 'color-mix(in srgb, var(--foreground, currentColor) 11%, transparent)'
function heatBg(level) {
  return level === 0
    ? HEAT_EMPTY
    : `color-mix(in srgb, var(--ui-accent) ${HEAT_RAMP[level - 1]}%, ${HEAT_EMPTY})`
}

// ---------------------------------------------------------------------------
// model avatar colors (FNV-1a, DSH model-colors.ts parity)
// ---------------------------------------------------------------------------

const MODEL_COLOUR_COUNT = 10
function modelHue(id) {
  let hash = 2166136261
  for (let i = 0; i < id.length; i += 1) hash = Math.imul(hash ^ id.charCodeAt(i), 16777619)
  return ((hash >>> 0) % MODEL_COLOUR_COUNT) * (360 / MODEL_COLOUR_COUNT)
}
function modelColor(id) {
  return `hsl(${modelHue(id)} 62% 52%)`
}

// ---------------------------------------------------------------------------
// UI atoms
// ---------------------------------------------------------------------------

function StatTile({ label, value, sub, loading, plain }) {
  return jsxs('div', {
    className: 'flex min-w-0 flex-col',
    style: {
      gap: 2,
      padding: '5px 8px',
      borderRadius: 8,
      background: 'color-mix(in srgb, var(--foreground, currentColor) 7%, transparent)'
    },
    children: [
      jsx('span', {
        className: 'truncate',
        style: { color: 'var(--ui-text-tertiary)', fontSize: 12, lineHeight: '16px' },
        children: label
      }),
      loading
        ? jsx('span', {
            className: 'animate-pulse rounded',
            style: { height: 14, width: 48, marginTop: 2, background: 'var(--ui-stroke-secondary)' }
          })
        : jsx('span', {
            className: 'truncate tabular-nums',
            title: sub || undefined,
            style: {
              color: 'var(--ui-text-primary, var(--foreground))',
              fontSize: 13,
              fontWeight: plain ? 400 : 600,
              lineHeight: '18px'
            },
            children: value
          })
    ]
  })
}

function SixTiles({ cards, loading, failed }) {
  const v = fmt => (loading ? '' : failed || !cards ? '—' : fmt(cards))
  return jsx('div', {
    style: { display: 'grid', gridTemplateColumns: 'repeat(3, minmax(0, 1fr))', gap: 4 },
    children: [
      jsx(StatTile, { key: 's', label: '会话数', value: v(c => fmtInt(c.sessions)), loading }),
      jsx(StatTile, { key: 'm', label: '消息数', value: v(c => fmtInt(c.messages)), loading }),
      jsx(StatTile, {
        key: 't',
        label: 'Token 总量',
        value: v(c => fmtCompact(c.tokens)),
        sub: loading || failed || !cards ? undefined : `${fmtInt(cards.tokens)} Tokens（含缓存） · fresh I/O ${fmtInt(cards.inp)} in / ${fmtInt(cards.outp)} out`,
        loading
      }),
      jsx(StatTile, { key: 'd', label: '活跃天数', value: v(c => fmtInt(c.activeDays)), loading }),
      jsx(StatTile, { key: 'p', label: '高峰时段', value: v(c => fmtHour(c.peakHour)), loading }),
      jsx(StatTile, { key: 'x', label: '最常用模型', value: v(c => c.topModel || '—'), plain: true, loading })
    ]
  })
}

function attachHeatTipHandlers(gridEl, tipEl) {
  const onMove = e => {
    const cell = e.target instanceof Element ? e.target.closest('[data-du-tip]') : null
    if (!cell) {
      tipEl.style.opacity = '0'
      return
    }
    const gRect = gridEl.getBoundingClientRect()
    const cRect = cell.getBoundingClientRect()
    tipEl.textContent = cell.getAttribute('data-du-tip') || ''
    const cx = cRect.left - gRect.left + cRect.width / 2
    const tipW = tipEl.offsetWidth
    const clampedX = Math.max(4, Math.min(cx - tipW / 2, gRect.width - tipW - 4))
    const below = cRect.bottom - gRect.top + 6 + tipEl.offsetHeight <= gRect.height
    tipEl.style.setProperty('--du-tip-x', `${Math.round(clampedX)}px`)
    tipEl.style.setProperty(
      '--du-tip-y',
      `${Math.round(below ? cRect.bottom - gRect.top + 6 : cRect.top - gRect.top - tipEl.offsetHeight - 6)}px`
    )
    tipEl.style.opacity = '1'
  }
  const onLeave = () => {
    tipEl.style.opacity = '0'
  }
  gridEl.addEventListener('pointermove', onMove)
  gridEl.addEventListener('pointerleave', onLeave)
  return () => {
    gridEl.removeEventListener('pointermove', onMove)
    gridEl.removeEventListener('pointerleave', onLeave)
  }
}

function HeatGrid({ dayTokens, cellPx, today, dataThrough, loading }) {
  const [gridEl, setGridEl] = useState(null)
  const [tipEl, setTipEl] = useState(null)
  const { cells } = useMemo(() => heatCells(dayTokens, today), [dayTokens, today])

  useEffect(() => {
    if (!gridEl || !tipEl || !dataThrough) return
    tipEl.style.opacity = '0'
    return attachHeatTipHandlers(gridEl, tipEl)
  }, [gridEl, tipEl, dayTokens, today, dataThrough])

  const fixed = typeof cellPx === 'number'
  const gap = fixed && cellPx <= 8 ? 2 : 3
  return jsx('div', {
    ref: setGridEl,
    'data-desktop-usage-heat-grid': '',
    className: 'relative',
    'aria-hidden': true,
    style: fixed ? { width: HEAT_WEEKS * cellPx + (HEAT_WEEKS - 1) * gap } : { width: '100%', maxWidth: 439 },
    children: jsxs('div', {
      style: {
        display: 'grid',
        gridAutoFlow: 'column',
        gridTemplateRows: fixed ? `repeat(7, ${cellPx}px)` : 'repeat(7, auto)',
        gridAutoColumns: fixed ? `${cellPx}px` : 'minmax(0, 1fr)',
        gap,
        contain: 'layout style'
      },
      children: [
        ...cells.flatMap((col, w) =>
          col.map((cell, i) => {
            const square = fixed ? undefined : '1 / 1'
            if (!cell) return jsx('div', { key: `x${w}-${i}`, style: { aspectRatio: square } })
            const hasValue = dataThrough && cell.key <= dataThrough
            return jsx('div', {
              key: cell.key,
              'data-du-day': cell.key,
              'data-du-tip': hasValue ? `${fmtDateTip(cell.key)} — ${fmtInt(cell.tokens)} Tokens` : undefined,
              className: loading ? 'animate-pulse' : undefined,
              style: { borderRadius: fixed && cellPx <= 8 ? 2 : 3, aspectRatio: square, background: heatBg(hasValue ? cell.level : 0) }
            })
          })
        ),
        jsx('div', {
          key: 'tip',
          ref: setTipEl,
          className: 'pointer-events-none absolute z-10 whitespace-nowrap rounded px-2 py-1 opacity-0 transition-opacity duration-75',
          style: {
            fontSize: 11,
            background: 'var(--ui-bg-elevated, var(--ui-card-background, var(--background, Canvas)))',
            color: 'var(--ui-text-primary, var(--foreground))',
            border: '1px solid var(--ui-stroke-secondary)',
            left: 'var(--du-tip-x, 0px)',
            top: 'var(--du-tip-y, 0px)'
          },
          children: ''
        })
      ]
    })
  })
}

function DayLookup({ dayTokens, today, dataThrough }) {
  const [day, setDay] = useState('')
  const selected = day || today
  const first = new Date(today)
  first.setUTCDate(first.getUTCDate() - first.getUTCDay() - (HEAT_WEEKS - 1) * 7)
  const min = dayKey(first)
  const value = dataThrough && selected >= min && selected <= today && selected <= dataThrough
    ? `${fmtInt(dayTokens.get(selected) || 0)} Tokens` : '—'
  return jsx('details', {
    style: { fontSize: 12, color: 'var(--ui-text-secondary)' },
    children: [
      jsx('summary', { children: '按日期查看 Token' }, 'summary'),
      jsxs('label', { children: [
        '北京时间 ',
        jsx('input', { type: 'date', min, max: today, value: selected, onChange: event => setDay(event.target.value) })
      ] }, 'date'),
      jsx('output', { 'aria-live': 'polite', children: ` · ${value}` }, 'value')
    ]
  })
}

function RangePills({ range, setRange }) {
  const opts = [
    ['all', '全部'],
    ['30d', '30 天'],
    ['7d', '7 天']
  ]
  return jsx('div', {
    className: 'flex gap-1',
    children: opts.map(([key, label]) =>
      jsx(
        'button',
        {
          type: 'button',
          onClick: () => setRange(key),
          className: 'cursor-pointer rounded-md px-2.5 py-0.5 transition-colors',
          style: {
            fontSize: 12,
            color: range === key ? 'var(--ui-text-primary, var(--foreground))' : 'var(--ui-text-tertiary)',
            background:
              range === key ? 'color-mix(in srgb, var(--foreground, currentColor) 10%, transparent)' : 'transparent'
          },
          children: label
        },
        key
      )
    )
  })
}

// ---------------------------------------------------------------------------
// model ranking rows
// ---------------------------------------------------------------------------

const MODEL_ROWS = 6

function ModelRow({ row, whole, max }) {
  const share = whole > 0 ? row.tokens / whole : 0
  const barPct = max > 0 ? Math.max(2, (row.tokens / max) * 100) : 0
  const provider = `(${row.provider || '未知来源'})`
  return jsxs('div', {
    className: 'flex min-w-0 cursor-pointer items-center',
    'data-usage-model': row.model,
    style: { gap: 10, padding: '5px 0' },
    title: '点击在下方点云中定位该模型（斩杀区/被斩杀区）',
    onClick: () => clickRankingModel(row.model),
    children: [
      jsx('div', {
        className: 'flex shrink-0 items-center justify-center rounded-full',
        style: { width: 30, height: 30, background: modelColor(row.model), color: '#fff', fontSize: 13, fontWeight: 700 },
        children: (row.model[0] || '?').toUpperCase()
      }),
      jsxs('div', {
        className: 'flex min-w-0 flex-1 flex-col',
        style: { gap: 3 },
        children: [
          jsxs('div', {
            className: 'flex min-w-0 items-baseline gap-1',
            title: `${row.model} ${provider}`,
            style: { fontSize: 12.5, lineHeight: '16px' },
            children: [
              jsx('span', {
                className: 'truncate',
                style: { fontWeight: 700, color: 'var(--ui-text-primary, var(--foreground))' },
                children: row.model
              }, 'model'),
              jsx('em', {
                className: 'truncate',
                style: { color: 'var(--ui-text-tertiary)', fontStyle: 'italic', flex: '0 0 auto', maxWidth: '50%' },
                children: provider
              }, 'provider')
            ]
          }),
          jsxs('div', {
            className: 'flex min-w-0 items-center',
            style: { gap: 8 },
            children: [
              jsx('div', {
                className: 'min-w-0 flex-1 overflow-hidden rounded-full',
                style: { height: 5, background: HEAT_EMPTY },
                children: jsx('div', {
                  style: { height: '100%', width: `${barPct}%`, borderRadius: 999, background: modelColor(row.model) }
                })
              }),
              jsx('span', {
                className: 'shrink-0 tabular-nums',
                title: `${fmtInt(row.tokens)} tokens · ${(share * 100).toFixed(1)}%`,
                style: { fontSize: 11, color: 'var(--ui-text-tertiary)' },
                children: `${fmtCompact(row.tokens)} Tokens`
              })
            ]
          })
        ]
      })
    ]
  })
}

function ModelRanking({ fold, range, today, loading, failed }) {
  const [expanded, setExpanded] = useState(false)
  const ranking = useMemo(() => (fold ? modelsFor(fold, range, today) : { rows: [], whole: 0 }), [fold, range, today])
  const rows = ranking.rows
  const shown = expanded ? rows : rows.slice(0, MODEL_ROWS)
  const max = rows.length > 0 ? rows[0].tokens : 0

  return jsxs('div', {
    className: 'flex min-w-0 flex-col',
    style: { gap: 2 },
    children: [
      jsx('div', {
        style: { fontSize: 12, color: 'var(--ui-text-tertiary)', padding: '2px 0 4px' },
        children: '模型用量排行'
      }),
      loading
        ? jsx('div', {
            className: 'flex flex-col',
            style: { gap: 10, paddingTop: 4 },
            children: [0, 1, 2, 3].map(i =>
              jsx(
                'div',
                { className: 'animate-pulse rounded', style: { height: 30, background: 'var(--ui-stroke-secondary)' } },
                i
              )
            )
          })
        : failed || rows.length === 0
          ? jsx('div', {
              style: { fontSize: 12, color: 'var(--ui-text-tertiary)', padding: '6px 0' },
              children: '—'
            })
          : jsxs('div', {
              children: [
                ...shown.map(row => jsx(ModelRow, { row, whole: ranking.whole, max }, row.key)),
                rows.length > MODEL_ROWS
                  ? jsx('button', {
                      key: 'fold',
                      type: 'button',
                      onClick: () => setExpanded(e => !e),
                      className: 'cursor-pointer self-start rounded px-1 py-0.5',
                      style: { fontSize: 11.5, color: 'var(--ui-text-tertiary)' },
                      children: expanded ? '收起' : `展开更多（${rows.length - MODEL_ROWS}）`
                    })
                  : null
              ]
            })
    ]
  })
}

// ---------------------------------------------------------------------------
// board frame
// ---------------------------------------------------------------------------

function BoardPanel({ range, setRange, fold, cards, dayTokens, today, dataThrough, loading, failed, gridCellPx, showRanking, error, compact }) {
  return jsxs('div', {
    className: 'flex min-w-0 flex-col',
    style: {
      gap: compact ? 6 : 10,
      padding: compact ? 10 : 14,
      borderRadius: 14,
      background: 'color-mix(in srgb, var(--foreground, currentColor) 4%, transparent)',
      border: '1px solid var(--ui-stroke-secondary)'
    },
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between',
        children: [
          jsx('span', {
            style: { fontSize: 12.5, fontWeight: 600, color: 'var(--ui-text-secondary)' },
            title: '北京时间 · 按用量记录首次调用日归属 · 含缓存',
            children: compact ? '概览' : '概览 · 首次调用日归属'
          }),
          jsx(RangePills, { key: 'pills', range, setRange })
        ]
      }),
      error
        ? jsx('div', {
            style: { fontSize: 11.5, color: 'var(--ui-text-tertiary)' },
            role: 'status',
            children: `刷新失败，${failed ? '数字暂不可用' : '保留上次成功的数据'}（${error}）`
          })
        : null,
      jsxs('div', {
        className: 'flex min-w-0',
        style: { gap: 18, alignItems: 'flex-start', flexWrap: 'wrap' },
        children: [
          jsxs('div', {
            className: 'flex min-w-0 flex-col',
            style: { gap: compact ? 6 : 8, flex: showRanking ? '1 1 380px' : '1 1 auto', maxWidth: showRanking ? 560 : undefined },
            children: [
              jsx(SixTiles, { key: 'tiles', cards, loading, failed }),
              jsx(HeatGrid, { key: 'grid', dayTokens, today, dataThrough, loading, cellPx: gridCellPx }),
              showRanking ? jsx(DayLookup, { key: 'date', dayTokens, today, dataThrough }) : null
            ]
          }),
          showRanking
            ? jsx('div', {
                className: 'min-w-0',
                style: { flex: '1 1 260px', maxWidth: 420 },
                children: jsx(ModelRanking, { key: 'rank', fold, range, today, loading, failed })
              })
            : null
        ]
      })
    ]
  })
}

function useBoardState(range) {
  const { snap, connection, profile } = useReport()
  const today = useBeijingDay()
  const fold = useMemo(() => (snap.data ? foldDays(snap.data) : null), [snap.data])
  const cards = useMemo(() => (fold ? cardsFor(fold, range, today) : null), [fold, range, today])
  const dayTokens = useMemo(() => {
    if (!fold) return new Map()
    const m = new Map()
    for (const [day, d] of fold.days) m.set(day, d.tokens)
    return m
  }, [fold])
  return {
    snap,
    connection,
    profile,
    today,
    dataThrough: snap.requestedAt === null ? null : dayKey(new Date(snap.requestedAt + BEIJING_OFFSET_MS)),
    fold,
    cards,
    dayTokens,
    refreshing: snap.status === 'loading' || snap.status === 'idle',
    loading: !snap.data && snap.status !== 'error',
    failed: !snap.data && snap.status === 'error'
  }
}

// ---------------------------------------------------------------------------
// /usage page
// ---------------------------------------------------------------------------

function UsagePage() {
  const [range, setRange] = useState('30d')
  const st = useBoardState(range)

  return jsx(ScrollArea, {
    className: 'h-full',
    children: jsxs('div', {
      className: 'mx-auto flex w-full max-w-[1060px] flex-col gap-4 px-6 py-6',
      children: [
        jsxs('div', {
          className: 'flex items-baseline justify-between',
          children: [
            jsxs('div', {
              className: 'flex items-baseline gap-3',
              children: [
                jsx('h1', { className: 'text-[1.05rem] font-semibold', children: 'Usage' }),
                jsx('span', {
                  style: { fontSize: 12, color: 'var(--ui-text-tertiary)' },
                  children: `${st.connection === 'local' ? '本机网关' : st.connection ? '已连接网关' : '当前网关'} · ${st.profile || 'default'} · 只读`
                })
              ]
            }),
            jsx('button', {
              type: 'button',
              onClick: () => loadReport(true),
              disabled: st.refreshing,
              className: 'cursor-pointer rounded-md border px-2.5 py-1',
              style: {
                fontSize: 12,
                borderColor: 'var(--ui-stroke-secondary)',
                color: 'var(--ui-text-tertiary)',
                opacity: st.refreshing ? 0.5 : 1
              },
              children: st.refreshing ? '刷新中…' : '刷新'
            })
          ]
        }),
        st.snap.updatedAt !== null ? jsx('small', {
          style: { color: 'var(--ui-text-tertiary)' },
          children: `上次更新 ${new Date(st.snap.updatedAt).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })}（北京时间）`
        }) : null,
        jsx(BoardPanel, {
          key: 'board',
          range,
          setRange,
          fold: st.fold,
          cards: st.cards,
          dayTokens: st.dayTokens,
          today: st.today,
          dataThrough: st.dataThrough,
          loading: st.loading,
          failed: st.failed,
          error: st.snap.error,
          showRanking: true
        }),
        jsx(LeaderboardScatter, { key: 'leaderboards' })
      ]
    })
  })
}

// ---------------------------------------------------------------------------
// hero board — positioned above the composer without moving its DOM node
// ---------------------------------------------------------------------------

function HeroBoard({ cellPx }) {
  const [range, setRange] = useState('all')
  const st = useBoardState(range)
  return jsx(BoardPanel, {
    key: 'b',
    range,
    setRange,
    fold: st.fold,
    cards: st.cards,
    dayTokens: st.dayTokens,
    today: st.today,
    dataThrough: st.dataThrough,
    loading: st.loading,
    failed: st.failed,
    error: st.snap.error,
    gridCellPx: cellPx,
    showRanking: false,
    compact: true
  })
}

/** Keep the React node in its contributed slot. Only its visual position moves. */
function HeroDock() {
  const wrapRef = useRef(null)
  const [layout, setLayout] = useState(null)

  useLayoutEffect(() => {
    const node = wrapRef.current
    if (!node) return

    let frame = 0
    let observed = []
    let watchedRoot = null
    const resize = new ResizeObserver(() => schedule())
    const observe = new MutationObserver(records => {
      if (watchedRoot === document.body) {
        if (node.closest('[data-chat-surface]')) schedule()
      } else if (records.some(record => !node.contains(record.target))) {
        schedule()
      }
    })

    function watchSurface(surface) {
      // The host mounts a React portal into a detached container first, and
      // only attaches the container in its own layout effect. It can move
      // again when the composer pops out, without remounting this component.
      const root = surface || document.body
      if (root === watchedRoot) return
      observed = []
      resize.disconnect()
      observe.disconnect()
      watchedRoot = root
      if (surface) {
        observe.observe(root, { childList: true, subtree: true, attributes: true,
          attributeFilter: ['data-slot', 'data-popped-out', 'hidden', 'data-pane-hidden', 'style', 'class'] })
      } else {
        observe.observe(root, { childList: true, subtree: true })
      }
    }

    function schedule() {
      if (!frame) frame = requestAnimationFrame(() => {
        frame = 0
        measure()
      })
    }
    function measure() {
      const surface = node.closest('[data-chat-surface]')
      watchSurface(surface)
      if (!surface) {
        setLayout(null)
        return
      }
      const bounds = surface.querySelector('[data-slot="composer-bounds"]')
      // The host mounts `aui_intro` only for a normal fresh draft.
      // `data-intro-holding` describes the separate first-run animation.
      const intro = bounds?.querySelector('[data-slot="aui_intro"]')
      const greeting = intro?.firstElementChild || intro
      const composer = node.closest('[data-slot="composer-dock"]')
        || surface.querySelector('[data-slot="composer-root"]')
      const parent = node.offsetParent
      const targets = [surface, bounds, greeting, composer, parent].filter(Boolean)
      if (targets.length !== observed.length || targets.some((el, i) => el !== observed[i])) {
        resize.disconnect()
        for (const el of new Set(targets)) resize.observe(el)
        observed = targets
      }
      if (!bounds || !greeting || !composer || !parent || composer.hasAttribute('data-popped-out')) {
        setLayout(null)
        return
      }
      const b = bounds.getBoundingClientRect()
      const g = greeting.getBoundingClientRect()
      const c = composer.getBoundingClientRect()
      const p = parent.getBoundingClientRect()
      const width = Math.floor(Math.min(720, b.width - 48))
      const gapBefore = 14
      const top = Math.max(b.top, g.bottom) + gapBefore
      const room = Math.floor(Math.min(c.top, b.bottom) - top - 12)
      if (!b.height || !g.height || !c.height || width < 228 || room < 54) {
        setLayout(null)
        return
      }
      const next = {
        top: Math.round(top - p.top - parent.clientTop + parent.scrollTop),
        left: Math.round(b.left + (b.width - width) / 2 - p.left - parent.clientLeft + parent.scrollLeft),
        width,
        room
      }
      setLayout(prev => prev && prev.top === next.top && prev.left === next.left &&
        prev.width === next.width && prev.room === next.room ? prev : next)
    }

    measure()
    const offResize = ctxAddListener?.(window, 'resize', schedule)
    if (!offResize) window.addEventListener('resize', schedule)
    return () => {
      if (frame) cancelAnimationFrame(frame)
      observe.disconnect()
      resize.disconnect()
      if (offResize) offResize()
      else window.removeEventListener('resize', schedule)
    }
  }, [])

  return jsx('div', {
    ref: wrapRef,
    style: {
      position: 'absolute',
      left: layout?.left ?? 0,
      top: layout?.top ?? 0,
      width: layout?.width ?? 0,
      zIndex: 6,
      visibility: 'hidden',
      pointerEvents: 'none'
    },
    children: layout ? jsx(FittedHeroBoard, { width: layout.width, room: layout.room }) : null
  })
}

function FittedHeroBoard({ width, room }) {
  const boardRef = useRef(null)
  const [fit, setFit] = useState({ cell: 6, visible: false })

  useLayoutEffect(() => {
    const board = boardRef.current
    const heat = board?.querySelector('[data-desktop-usage-heat-grid]')
    if (!heat) return
    function measure() {
      const chrome = board.getBoundingClientRect().height - heat.getBoundingClientRect().height
      let cell = 14
      for (; cell >= 6; cell--) {
        const gap = cell <= 8 ? 2 : 3
        if (26 * cell + 25 * gap + 22 <= width && 7 * cell + 6 * gap + chrome <= room) break
      }
      const next = { cell: Math.max(cell, 6), visible: cell >= 6 }
      setFit(prev => prev.cell === next.cell && prev.visible === next.visible ? prev : next)
    }
    measure()
    const resize = new ResizeObserver(measure)
    resize.observe(board)
    return () => resize.disconnect()
  }, [width, room, fit.cell])

  return jsx('div', {
    ref: boardRef,
    'data-desktop-usage-hero': '',
    style: { visibility: fit.visible ? 'visible' : 'hidden', pointerEvents: fit.visible ? 'auto' : 'none' },
    children: jsx(HeroBoard, { cellPx: fit.cell })
  })
}

// ---------------------------------------------------------------------------
// leaderboards store — cost × score scatter (independent of the report store)
// ---------------------------------------------------------------------------

const EMPTY_LEADERBOARDS = { status: 'idle', data: null, error: null, updatedAt: null, requestedAt: null }
const LEADERBOARDS_TTL_MS = 86_400_000
let activeLeaderboards = null
const lbListeners = new Set()

function setLeaderboards(entry, snap) {
  entry.snap = snap
  for (const fn of lbListeners) fn()
}

function subscribeLeaderboards(fn) {
  lbListeners.add(fn)
  return () => lbListeners.delete(fn)
}

function loadLeaderboards(force) {
  if (!ctxRef) return
  // Data is global, but scope discipline matches the report store: a
  // connection/profile switch revalidates against the new gateway.
  const key = currentReportKey()
  if (activeLeaderboards?.key !== key) {
    activeLeaderboards = { key, snap: EMPTY_LEADERBOARDS, pending: false }
    setLbSelection(null)
  }
  const entry = activeLeaderboards
  const previous = entry.snap
  const age = Date.now() - previous.updatedAt
  if (entry.pending || (!force && previous.status === 'ready' && age >= 0 && age < LEADERBOARDS_TTL_MS)) return
  entry.pending = true
  setLeaderboards(entry, { ...previous, status: 'loading', error: null })
  fetchLeaderboards(ctxRef, entry, previous, force)
}

async function fetchLeaderboards(ctx, entry, previous, force) {
  let next
  const requestedAt = Date.now()
  try {
    const data = await ctx.rest(force ? '/leaderboards?refresh=1' : '/leaderboards')
    next = { status: 'ready', data, error: null, updatedAt: Date.now(), requestedAt }
  } catch (err) {
    next = { ...previous, status: 'error', error: String(err?.message || err) }
  }
  entry.pending = false
  if (ctxRef !== ctx || activeLeaderboards !== entry) return
  if (currentReportKey() !== entry.key) {
    activeLeaderboards = null
    for (const fn of lbListeners) fn()
    return
  }
  if (next.status === 'ready' && lbSelection.value && !selectedLbPoint(next.data, lbSelection.value)) {
    setLbSelection(null)
  }
  setLeaderboards(entry, next)
}

function useLeaderboards() {
  const key = useSyncExternalStore(subscribeReportScope, currentReportKey)
  const snap = useSyncExternalStore(subscribeLeaderboards, () => {
    const entry = activeLeaderboards
    return entry?.key === key ? entry.snap : EMPTY_LEADERBOARDS
  })
  useEffect(() => { loadLeaderboards(false) }, [key])
  return { key, snap }
}

function refreshLeaderboards() {
  loadLeaderboards(true)
}

// v0.5.2 selection store: one source of truth shared by the scatter card, the
// right-side list AND the usage ranking rows (module-level, no props drilling).
const lbSelection = { value: null, listeners: new Set() }

function setLbSelection(value) {
  if (lbSelection.value === value) return
  lbSelection.value = value
  for (const fn of lbSelection.listeners) fn()
}

function lbPointIdentity(point) {
  // pN is only unique in one response. Keep the exact board label (including
  // version/effort), not the folded name used for fuzzy joins.
  return JSON.stringify([point.arena ? 'arena' : 'aa', point.name, point.org])
}

function selectedLbPoint(data, selection) {
  const matches = data?.points?.filter(p => lbPointIdentity(p) === selection.identity)
  return matches?.length === 1 ? matches[0] : null
}

function toggleLbSelection(point, data) {
  const entry = activeLeaderboards
  if (entry?.key !== currentReportKey() || entry.snap.data !== data) return
  const value = { scope: entry.key, identity: lbPointIdentity(point) }
  if (!selectedLbPoint(data, value)) return
  const previous = lbSelection.value
  setLbSelection(previous?.scope === value.scope && previous.identity === value.identity ? null : value)
}

function subscribeLbSelection(fn) {
  lbSelection.listeners.add(fn)
  return () => lbSelection.listeners.delete(fn)
}

// A ranking row knows its raw local model name; find the point whose local
// payload attached that exact raw name (backend echoes them in local.models).
function clickRankingModel(name) {
  const entry = activeLeaderboards
  const data = entry?.key === currentReportKey() ? entry.snap.data : null
  const point = data?.points?.find(p => Array.isArray(p.local?.models) && p.local.models.includes(name))
  if (!point) {
    host.notify?.({ kind: 'info', message: `${name} 不在榜单点云中（两源皆无分数）` })
    return
  }
  toggleLbSelection(point, data)
}

// ---------------------------------------------------------------------------
// scatter geometry + tooltip text
// ---------------------------------------------------------------------------

const LB_W = 720
const LB_H = 340
const LB_AXIS_L = 52
const LB_LANE_W = 116
const LB_PAD_T = 16
const LB_PAD_B = 34
const LB_PAD_R = 16
const LB_SOURCE_NAMES = {
  arena: 'LMArena Text Overall（人类偏好 Elo）',
  aa: 'Artificial Analysis Intelligence Index'
}
const LB_COST_NAMES = { blended: 'blended $/1M tokens（3:1）', task: 'USD/任务' }

function lbWeak(p) {
  return p.match === 'base-only' || p.local?.match === 'base-only'
}

function lbNum(n) {
  return n == null || Number.isNaN(n) ? '—' : String(n)
}

function lbEpoch(sec) {
  if (sec == null) return '—'
  return new Date(sec * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}

function lbTipText(p) {
  const a = p.arena
  const aa = p.aa
  const loc = p.local
  const elo = a
    ? `${lbNum(a.rating)}（CI ${lbNum(a.lower)}–${lbNum(a.upper)} · ${fmtInt(a.votes)} 票）`
    : '—'
  const blended = aa && aa.blended != null ? `$${aa.blended}/1M` : '—'
  const task = aa && aa.task != null ? `$${aa.task}/任务` : '—'
  const localLine = loc
    ? `${fmtInt(loc.tokens)} tokens · ${fmtInt(loc.calls)} 次调用（${loc.match || '—'}）`
    : '—'
  const configLine = p.config ? `${(p.config.providers || []).map(n => n || '未知线路').join(' · ')}（${p.config.match || '—'}）` : '—'
  const routes = loc && loc.routes?.length
    ? loc.routes.map(r => `${r.name || '未知来源'} ${fmtCompact(r.tokens)} tokens/${fmtInt(r.calls)}次`).join(' · ')
    : '—'
  return [
    p.name,
    `org：${p.org || '—'}`,
    `Elo：${elo}`,
    `Index：${aa ? lbNum(aa.index) : '—'}`,
    `blended：${blended} · task：${task}`,
    `榜单匹配：${p.match || '—'}`,
    `本机：${localLine}`,
    `已配置：${configLine}`,
    `线路：${routes}`
  ].join('\n')
}

function scatterLayout(points, source, cost) {
  const dots = []
  for (const p of points) {
    const score = source === 'arena' ? p.arena?.rating : p.aa?.index
    if (score == null || !Number.isFinite(score)) continue
    const raw = p.aa ? p.aa[cost] : null
    dots.push({ p, score, cost: raw != null && Number.isFinite(raw) ? raw : null })
  }
  if (dots.length === 0) return null
  const lane = dots.filter(d => d.cost == null)
  const valued = dots.filter(d => d.cost != null)
  const plotB = LB_H - LB_PAD_B
  const plotR = LB_W - LB_PAD_R
  const laneL = LB_AXIS_L + 6
  const plotL = lane.length > 0 ? laneL + LB_LANE_W + 14 : LB_AXIS_L + 10

  let sMin = Infinity
  let sMax = -Infinity
  for (const d of dots) {
    if (d.score < sMin) sMin = d.score
    if (d.score > sMax) sMax = d.score
  }
  const sPad = (sMax - sMin || 2) * 0.08
  const yMin = sMin - sPad
  const yMax = sMax + sPad
  const yFor = s => LB_PAD_T + (1 - (s - yMin) / (yMax - yMin)) * (plotB - LB_PAD_T)

  // log10 cost axis over positive values; real zeros clamp to the left edge.
  const positives = valued.filter(d => d.cost > 0).map(d => d.cost)
  let logMin = 0
  let logMax = 1
  if (positives.length > 0) {
    logMin = Math.log10(Math.min(...positives)) - 0.08
    logMax = Math.log10(Math.max(...positives)) + 0.08
    if (logMax - logMin < 0.5) {
      const mid = (logMin + logMax) / 2
      logMin = mid - 0.5
      logMax = mid + 0.5
    }
  }
  const xFor = c => {
    const t = (Math.log10(Math.max(c, 10 ** logMin)) - logMin) / (logMax - logMin)
    return plotL + Math.max(0, Math.min(1, t)) * (plotR - plotL)
  }

  const placed = []
  let laneIndex = 0
  for (const d of dots) {
    let x
    if (d.cost == null) {
      x = laneL + 24 + (laneIndex % 3) * ((LB_LANE_W - 48) / 2)
      laneIndex += 1
    } else {
      x = xFor(d.cost)
    }
    placed.push({ ...d, x, y: yFor(d.score), lane: d.cost == null, weak: lbWeak(d.p), local: d.p.local != null, configured: d.p.config != null })
  }

  // Pareto frontier (v0.5.2): among cost-carrying points, keep those not
  // dominated by any cheaper-or-equal-cost point with a strictly higher score.
  const pareto = placed
    .filter(d => d.cost != null)
    .sort((a, b) => a.cost - b.cost)
    .filter((d, i, arr) => {
      for (let j = 0; j < i; j += 1) {
        if (arr[j].score >= d.score) return false
      }
      return true
    })

  const yTicks = [0, 1, 2, 3].map(i => {
    const v = yMin + ((yMax - yMin) * i) / 3
    return { v, y: yFor(v), label: v.toFixed(yMax - yMin < 8 ? 1 : 0) }
  })
  const xTicks = []
  if (positives.length > 0) {
    for (let k = Math.ceil(logMin); k <= Math.floor(logMax); k += 1) {
      const v = 10 ** k
      xTicks.push({ v, x: xFor(v), label: `$${Number(v.toPrecision(3))}` })
    }
  }
  return { placed, yTicks, xTicks, laneCount: lane.length, laneL, plotL, plotR, plotB, hasLane: lane.length > 0, pareto }
}

function attachScatterTipHandlers(wrapEl, tipEl) {
  const onMove = e => {
    const dot = e.target instanceof Element ? e.target.closest('[data-du-lb-tip]') : null
    if (!dot) {
      tipEl.style.opacity = '0'
      return
    }
    const wRect = wrapEl.getBoundingClientRect()
    const dRect = dot.getBoundingClientRect()
    tipEl.textContent = dot.getAttribute('data-du-lb-tip') || ''
    const cx = dRect.left - wRect.left + dRect.width / 2
    const tipW = tipEl.offsetWidth
    const clampedX = Math.max(4, Math.min(cx - tipW / 2, wRect.width - tipW - 4))
    const below = dRect.bottom - wRect.top + 6 + tipEl.offsetHeight <= wRect.height
    tipEl.style.setProperty('--du-lb-tip-x', `${Math.round(clampedX)}px`)
    tipEl.style.setProperty(
      '--du-lb-tip-y',
      `${Math.round(below ? dRect.bottom - wRect.top + 6 : dRect.top - wRect.top - tipEl.offsetHeight - 6)}px`
    )
    tipEl.style.opacity = '1'
  }
  const onLeave = () => {
    tipEl.style.opacity = '0'
  }
  wrapEl.addEventListener('pointermove', onMove)
  wrapEl.addEventListener('pointerleave', onLeave)
  return () => {
    wrapEl.removeEventListener('pointermove', onMove)
    wrapEl.removeEventListener('pointerleave', onLeave)
  }
}

// ---------------------------------------------------------------------------
// scatter card (Usage page only — never in the hero widget)
// ---------------------------------------------------------------------------

function LbPills({ options, value, onChange, attr }) {
  return jsx('div', {
    className: 'flex gap-1',
    children: options.map(([key, label]) =>
      jsx(
        'button',
        {
          type: 'button',
          [attr]: key,
          onClick: () => onChange(key),
          className: 'cursor-pointer rounded-md px-2.5 py-0.5 transition-colors',
          style: {
            fontSize: 12,
            color: value === key ? 'var(--ui-text-primary, var(--foreground))' : 'var(--ui-text-tertiary)',
            background:
              value === key ? 'color-mix(in srgb, var(--foreground, currentColor) 10%, transparent)' : 'transparent'
          },
          children: label
        },
        key
      )
    )
  })
}

function LeaderboardScatter() {
  const { key, snap } = useLeaderboards()
  const selection = useSyncExternalStore(subscribeLbSelection, () => lbSelection.value)
  const [source, setSource] = useState('aa')
  const [cost, setCost] = useState('blended')
  const [onlyLocal, setOnlyLocal] = useState(false)
  const [query, setQuery] = useState('')
  const [hover, setHover] = useState(null)
  const [wrapEl, setWrapEl] = useState(null)
  const [tipEl, setTipEl] = useState(null)

  const data = snap.data
  const selectedKey = selection?.scope === key ? selectedLbPoint(data, selection)?.key : null
  const hoverKey = hover?.data === data ? hover.key : null
  const refreshing = snap.status === 'loading' || snap.status === 'idle'
  const loading = !data && snap.status !== 'error'
  const failed = !data && snap.status === 'error'
  const unavailable = !!data && ((!data.arena && !data.aa) || !(data.points || []).length)
  const filtered = useMemo(() => {
    if (!data || unavailable) return []
    return (data.points || []).filter(p => {
      if (source === 'arena' ? p.arena == null : !(p.aa != null && p.aa.index != null)) return false
      // 仅显示本机：本机用过 ∪ 本机已配置（v0.5.1）
      if (onlyLocal && p.local == null && p.config == null) return false
      return true
    })
  }, [data, source, unavailable, onlyLocal])
  const layout = useMemo(() => scatterLayout(filtered, source, cost), [filtered, source, cost])
  const rows = useMemo(() => {
    const q = query.trim().toLowerCase()
    return filtered
      .map(p => ({ p, score: source === 'arena' ? p.arena?.rating : p.aa?.index }))
      .sort((a, b) => (b.score ?? -Infinity) - (a.score ?? -Infinity) || a.p.name.localeCompare(b.p.name))
      .filter(r => !q || r.p.name.toLowerCase().includes(q))
  }, [filtered, source, query])

  useEffect(() => {
    if (!wrapEl || !tipEl || !layout) return
    tipEl.style.opacity = '0'
    return attachScatterTipHandlers(wrapEl, tipEl)
  }, [wrapEl, tipEl, layout])

  // List-row hover/focus drives the same single tooltip pill, positioned over
  // the matching dot (SVG viewBox scales, so map through the rendered width).
  useEffect(() => {
    if (!wrapEl || !tipEl || !layout) return
    if (!hoverKey) return
    const d = layout.placed.find(x => x.p.key === hoverKey)
    if (!d) return
    const scale = wrapEl.getBoundingClientRect().width / LB_W
    tipEl.textContent = lbTipText(d.p)
    const cx = d.x * scale
    const cy = d.y * scale
    const tipW = tipEl.offsetWidth
    const clampedX = Math.max(4, Math.min(cx - tipW / 2, wrapEl.clientWidth - tipW - 4))
    tipEl.style.setProperty('--du-lb-tip-x', `${Math.round(clampedX)}px`)
    tipEl.style.setProperty('--du-lb-tip-y', `${Math.round(Math.max(4, cy - tipEl.offsetHeight - 10))}px`)
    tipEl.style.opacity = '1'
  }, [hoverKey, layout, wrapEl, tipEl])

  const localCount = filtered.filter(p => p.local != null).length
  const configuredCount = filtered.filter(p => p.config != null).length
  const selectedDot = layout ? layout.placed.find(d => d.p.key === selectedKey) || null : null
  // Killline semantics on the current plane: A kills B iff A.score > B.score
  // AND A.cost < B.cost. Lane points (no cost) cannot be compared.
  const killCount = selectedDot && selectedDot.cost != null
    ? layout.placed.filter(d => d.cost != null && d.score < selectedDot.score && d.cost > selectedDot.cost).length
    : 0
  const deadCount = selectedDot && selectedDot.cost != null
    ? layout.placed.filter(d => d.cost != null && d.score > selectedDot.score && d.cost < selectedDot.cost).length
    : 0
  const weakCount = filtered.filter(lbWeak).length
  const laneCount = layout ? layout.laneCount : 0
  const staleNotes = []
  if (data?.arena?.stale) staleNotes.push({ label: 'Arena', at: data.arena.fetchedAt, errors: data.arena.errors || [] })
  if (data?.aa?.stale) staleNotes.push({ label: 'AA', at: data.aa.fetchedAt, errors: data.aa.errors || [] })

  const caption = data
    ? jsxs('div', {
        'data-lb-caption': '',
        className: 'flex flex-col',
        style: { gap: 2, fontSize: 11.5, color: 'var(--ui-text-tertiary)' },
        children: [
          jsx('span', {
            style: { color: 'var(--ui-text-secondary)' },
            children: `${LB_SOURCE_NAMES[source]} · 成本口径：${LB_COST_NAMES[cost]}`
          }, 'name'),
          jsx('span', {
            children: `Arena 发布 ${data.arena?.publishDate || '—'} · AA 快照 ${
              data.aa?.snapshotAt ? data.aa.snapshotAt.replace('T', ' ').replace(/\.\d+Z$/, ' UTC') : '—'
            }`
          }, 'dates'),
          jsx('span', {
            children: `当前 ${filtered.length} 点 · 本机 ${localCount} · 弱匹配 ${weakCount} · 无成本泳道 ${laneCount} · 已配置 ${configuredCount}`
          }, 'counts'),
          jsx('span', {
            'data-lb-legend': '',
            children: '实心=本机用过 · 外圈=本机已配置 · 虚线=帕累托前沿 · 点列表/排行选中模型显示斩杀区（右下=被它斩杀，左上=斩杀它）'
          }, 'legend'),
          data.stats
            ? jsx('span', {
                children: `Arena ${fmtInt(data.stats.arenaCount)} 行 · AA ${fmtInt(data.stats.aaCount)} 模型 · 双源匹配 ${fmtInt(data.stats.joined)} · 本机 ${fmtInt(data.stats.localModels)}（匹配 ${fmtInt(data.stats.localMatched)} / 未匹配 ${fmtInt(data.stats.localUnmatched)}）`
              }, 'stats')
            : null,
          ...staleNotes.map(n =>
            jsx('span', {
              key: `stale-${n.label}`,
              role: 'status',
              style: { color: 'var(--ui-text-secondary)' },
              children: `⚠ 陈旧缓存（${n.label} 数据时点 ${lbEpoch(n.at)}）${n.errors.length ? ` · ${n.errors.slice(0, 2).join('；')}` : ''}`
            })
          ),
          selectedDot
            ? jsx('span', {
                key: 'selection',
                'data-lb-selection-note': '',
                style: { color: 'var(--ui-text-secondary)' },
                children: selectedDot.cost != null
                  ? `选中：${selectedDot.p.name} · 斩杀 ${killCount} · 被斩杀 ${deadCount}（无成本点不参与比较）`
                  : `选中：${selectedDot.p.name}（无成本数据，不画斩杀区）`
              })
            : null
        ]
      })
    : null

  let body
  if (loading) {
    body = jsxs('div', {
      className: 'flex flex-col',
      style: { gap: 8 },
      children: [
        jsx('div', { className: 'animate-pulse rounded', style: { height: 280, background: 'var(--ui-stroke-secondary)' } }),
        jsx('div', { className: 'animate-pulse rounded', style: { height: 12, width: '60%', background: 'var(--ui-stroke-secondary)' } })
      ]
    })
  } else if (failed) {
    body = jsxs('div', {
      className: 'flex items-center',
      role: 'status',
      style: { gap: 10, fontSize: 12, color: 'var(--ui-text-tertiary)', padding: '8px 0' },
      children: [
        jsx('span', { children: `榜单数据不可用（${snap.error}）` }),
        jsx('button', {
          type: 'button',
          onClick: () => refreshLeaderboards(),
          className: 'cursor-pointer rounded-md border px-2.5 py-0.5',
          style: { fontSize: 12, borderColor: 'var(--ui-stroke-secondary)', color: 'var(--ui-text-secondary)' },
          children: '重试'
        })
      ]
    })
  } else if (unavailable) {
    body = jsx('div', {
      style: { fontSize: 12, color: 'var(--ui-text-tertiary)', padding: '8px 0' },
      children: '榜单数据不可用：两个分数源均无数据，无法绘制点云。'
    })
  } else if (!layout) {
    body = jsx('div', {
      style: { fontSize: 12, color: 'var(--ui-text-tertiary)', padding: '8px 0' },
      children: '当前榜单源没有可用分数点，切换纵轴源试试。'
    })
  } else {
    const axisColor = 'var(--ui-stroke-secondary)'
    const labelColor = 'var(--ui-text-tertiary)'
    const listPanel = jsxs('div', {
      'data-lb-list': '',
      className: 'flex min-w-0 flex-col',
      style: { flex: '1 1 190px', maxWidth: 300, gap: 6 },
      children: [
        jsx('input', {
          'data-lb-search': '',
          value: query,
          onChange: e => setQuery(e.target.value),
          placeholder: `搜索模型（${rows.length}/${filtered.length}）`,
          className: 'rounded-md border px-2 py-1',
          style: {
            fontSize: 12,
            borderColor: 'var(--ui-stroke-secondary)',
            background: 'transparent',
            color: 'var(--ui-text-primary, var(--foreground))'
          }
        }, 'search'),
        jsxs('div', {
          className: 'flex flex-col',
          style: { overflowY: 'auto', maxHeight: 340, gap: 1 },
          children: rows.length
            ? rows.map(({ p, score }) =>
                jsxs('button', {
                  type: 'button',
                  'data-lb-row': '',
                  'data-model-key': p.key,
                  'data-local': p.local != null ? '1' : undefined,
                  'data-configured': p.config != null ? '1' : undefined,
                  onPointerEnter: () => setHover({ data, key: p.key }),
                  onPointerLeave: () => setHover(null),
                  onFocus: () => setHover({ data, key: p.key }),
                  onBlur: () => setHover(null),
                  onClick: () => toggleLbSelection(p, data),
                  className: 'flex items-center cursor-pointer rounded',
                  style: {
                    gap: 6,
                    padding: '3px 4px',
                    textAlign: 'left',
                    fontSize: 11.5,
                    background: p.key === hoverKey || p.key === selectedKey ? 'color-mix(in srgb, var(--foreground, currentColor) 9%, transparent)' : 'transparent',
                    opacity: lbWeak(p) ? 0.55 : 1
                  },
                  children: [
                    jsx('span', {
                      style: {
                        width: 7,
                        height: 7,
                        borderRadius: '50%',
                        flexShrink: 0,
                        background: p.local != null ? modelColor(p.name) : 'transparent',
                        border: `1.5px solid ${p.local != null ? 'var(--ui-accent)' : modelColor(p.name)}`,
                        outline: p.config != null ? '1px solid var(--ui-accent)' : 'none',
                        outlineOffset: 1.5
                      }
                    }, 'swatch'),
                    jsx('span', {
                      className: 'truncate',
                      style: { flex: 1, minWidth: 0, color: 'var(--ui-text-secondary)' },
                      title: p.name,
                      children: p.name
                    }, 'name'),
                    jsx('span', {
                      className: 'tabular-nums',
                      style: { flexShrink: 0, color: 'var(--ui-text-tertiary)', fontSize: 11 },
                      children: source === 'arena' ? Number(score).toFixed(1) : String(score)
                    }, 'score')
                  ]
                }, p.key)
              )
            : [jsx('div', {
                key: 'empty',
                role: 'status',
                style: { fontSize: 11.5, color: 'var(--ui-text-tertiary)', padding: '6px 2px' },
                children: filtered.length ? '没有匹配搜索的模型' : '当前筛选下没有模型（试试关闭「仅显示本机」或切换纵轴源）'
              })]
        }, 'rows')
      ]
    })
    body = jsxs('div', {
      className: 'flex',
      style: { gap: 12, flexWrap: 'wrap', alignItems: 'flex-start' },
      children: [
        jsxs('div', {
          key: 'chart',
          ref: setWrapEl,
          className: 'relative',
          style: { flex: '3 1 420px', minWidth: 0 },
      children: [
        jsxs('svg', {
          viewBox: `0 0 ${LB_W} ${LB_H}`,
          style: { width: '100%', height: 'auto', display: 'block' },
          children: [
            jsx('line', { x1: LB_AXIS_L, y1: LB_PAD_T, x2: LB_AXIS_L, y2: layout.plotB, stroke: axisColor }, 'yaxis'),
            jsx('line', { x1: LB_AXIS_L, y1: layout.plotB, x2: layout.plotR, y2: layout.plotB, stroke: axisColor }, 'xaxis'),
            ...layout.yTicks.map((t, i) =>
              jsxs('g', {
                key: `yt${i}`,
                children: [
                  jsx('line', { x1: LB_AXIS_L, y1: t.y, x2: layout.plotR, y2: t.y, stroke: axisColor, strokeOpacity: 0.35 }),
                  jsx('text', {
                    x: LB_AXIS_L - 6,
                    y: t.y + 3,
                    textAnchor: 'end',
                    fontSize: 10,
                    fill: labelColor,
                    children: t.label
                  })
                ]
              })
            ),
            ...layout.xTicks.map((t, i) =>
              jsxs('g', {
                key: `xt${i}`,
                children: [
                  jsx('line', { x1: t.x, y1: LB_PAD_T, x2: t.x, y2: layout.plotB, stroke: axisColor, strokeOpacity: 0.35 }),
                  jsx('text', {
                    x: t.x,
                    y: layout.plotB + 16,
                    textAnchor: 'middle',
                    fontSize: 10,
                    fill: labelColor,
                    children: t.label
                  })
                ]
              })
            ),
            jsx('text', {
              x: LB_AXIS_L,
              y: LB_PAD_T - 4,
              fontSize: 10,
              fill: labelColor,
              children: source === 'arena' ? 'Elo' : 'Index'
            }, 'ytitle'),
            jsx('text', {
              x: layout.plotR,
              y: LB_H - 4,
              textAnchor: 'end',
              fontSize: 10,
              fill: labelColor,
              children: cost === 'blended' ? '$/1M tokens（log）' : 'USD/任务（log）'
            }, 'xtitle'),
            layout.hasLane
              ? jsxs('g', {
                  key: 'lane',
                  children: [
                    jsx('line', {
                      x1: layout.laneL + LB_LANE_W + 7,
                      y1: LB_PAD_T,
                      x2: layout.laneL + LB_LANE_W + 7,
                      y2: layout.plotB,
                      stroke: axisColor,
                      strokeDasharray: '3 3'
                    }),
                    jsx('text', {
                      x: layout.laneL + LB_LANE_W / 2,
                      y: layout.plotB + 16,
                      textAnchor: 'middle',
                      fontSize: 10,
                      fill: labelColor,
                      children: `无成本数据（${layout.laneCount}）`
                    })
                  ]
                })
              : null,
            layout.pareto.length > 1
              ? jsx('polyline', {
                  key: 'pareto',
                  'data-lb-pareto': '',
                  'data-lb-pareto-count': String(layout.pareto.length),
                  points: layout.pareto.map(d => `${d.x},${d.y}`).join(' '),
                  fill: 'none',
                  stroke: 'var(--ui-accent)',
                  strokeWidth: 1.2,
                  strokeDasharray: '6 4',
                  opacity: 0.55
                })
              : null,
            selectedDot && selectedDot.cost != null
              ? jsxs('g', {
                  key: 'zones',
                  children: [
                    jsxs('g', {
                      'data-lb-deadzone': '',
                      'data-count': String(deadCount),
                      children: [
                        jsx('rect', {
                          x: layout.plotL,
                          y: LB_PAD_T,
                          width: Math.max(0, selectedDot.x - layout.plotL),
                          height: Math.max(0, selectedDot.y - LB_PAD_T),
                          fill: 'color-mix(in srgb, var(--foreground, currentColor) 6%, transparent)',
                          stroke: 'none'
                        }),
                        jsx('text', {
                          x: layout.plotL + 8,
                          y: LB_PAD_T + 14,
                          fontSize: 10,
                          fill: labelColor,
                          children: `被斩杀区（${deadCount}）`
                        })
                      ]
                    }),
                    jsxs('g', {
                      'data-lb-killzone': '',
                      'data-count': String(killCount),
                      children: [
                        jsx('rect', {
                          x: selectedDot.x,
                          y: selectedDot.y,
                          width: Math.max(0, layout.plotR - selectedDot.x),
                          height: Math.max(0, layout.plotB - selectedDot.y),
                          fill: 'color-mix(in srgb, var(--ui-accent) 9%, transparent)',
                          stroke: 'none'
                        }),
                        jsx('text', {
                          x: selectedDot.x + 8,
                          y: Math.min(layout.plotB - 8, selectedDot.y + 16),
                          fontSize: 10,
                          fill: labelColor,
                          children: `斩杀区（${killCount}）`
                        })
                      ]
                    }),
                    jsx('line', {
                      'data-lb-guide': '',
                      x1: LB_AXIS_L,
                      y1: selectedDot.y,
                      x2: selectedDot.x,
                      y2: selectedDot.y,
                      stroke: 'var(--ui-accent)',
                      strokeWidth: 1,
                      strokeDasharray: '3 3',
                      opacity: 0.5
                    }),
                    jsx('line', {
                      'data-lb-guide': '',
                      x1: selectedDot.x,
                      y1: selectedDot.y,
                      x2: selectedDot.x,
                      y2: layout.plotB,
                      stroke: 'var(--ui-accent)',
                      strokeWidth: 1,
                      strokeDasharray: '3 3',
                      opacity: 0.5
                    })
                  ]
                })
              : null,
            ...layout.placed.map(d => {
              const active = d.p.key === hoverKey || d.p.key === selectedKey
              const selected = d.p.key === selectedKey
              const dimmed = !!query.trim() && !d.p.name.toLowerCase().includes(query.trim().toLowerCase()) && !active
              return jsxs('g', {
                key: d.p.key,
                children: [
                  d.configured
                    ? jsx('circle', {
                        'data-config-ring': '1',
                        'data-ring-for': d.p.key,
                        cx: d.x,
                        cy: d.y,
                        r: active ? 8.5 : 6,
                        fill: 'none',
                        stroke: 'var(--ui-accent)',
                        strokeWidth: 1,
                        opacity: dimmed ? 0.08 : active ? 1 : 0.8
                      }, 'ring')
                    : null,
                  jsx('circle', {
                    'data-model-key': d.p.key,
                    'data-local': d.local ? '1' : undefined,
                    'data-configured': d.configured ? '1' : undefined,
                    'data-weak': d.weak ? '1' : undefined,
                    'data-lb-nocost': d.lane ? '1' : undefined,
                    'data-lb-active': active ? '1' : undefined,
                    'data-lb-selected': selected ? '1' : undefined,
                    'data-lb-dim': dimmed ? '1' : undefined,
                    'data-du-lb-tip': lbTipText(d.p),
                    cx: d.x,
                    cy: d.y,
                    r: active ? 6 : 3.5,
                    fill: d.local ? modelColor(d.p.name) : 'transparent',
                    stroke: d.local ? 'var(--ui-accent)' : modelColor(d.p.name),
                    strokeWidth: active ? 2.5 : d.local ? 1.8 : 1.2,
                    opacity: dimmed ? 0.08 : d.weak ? 0.45 : d.local ? 1 : 0.75
                  }, 'dot')
                ]
              })
            })
          ]
        }),
        jsx('div', {
          ref: setTipEl,
          'data-lb-tip': '',
          className: 'pointer-events-none absolute z-10 rounded px-2 py-1 opacity-0 transition-opacity duration-75',
          style: {
            fontSize: 11,
            lineHeight: '15px',
            whiteSpace: 'pre-line',
            maxWidth: 320,
            background: 'var(--ui-bg-elevated, var(--ui-card-background, var(--background, Canvas)))',
            color: 'var(--ui-text-primary, var(--foreground))',
            border: '1px solid var(--ui-stroke-secondary)',
            left: 'var(--du-lb-tip-x, 0px)',
            top: 'var(--du-lb-tip-y, 0px)'
          },
          children: ''
        })
          ]
        }),
        listPanel
      ]
    })
  }

  return jsxs('div', {
    'data-desktop-usage-leaderboards': '',
    className: 'flex min-w-0 flex-col',
    style: {
      gap: 10,
      padding: 14,
      borderRadius: 14,
      background: 'color-mix(in srgb, var(--foreground, currentColor) 4%, transparent)',
      border: '1px solid var(--ui-stroke-secondary)'
    },
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between',
        style: { gap: 8, flexWrap: 'wrap' },
        children: [
          jsx('span', {
            style: { fontSize: 12.5, fontWeight: 600, color: 'var(--ui-text-secondary)' },
            children: '成本 × 榜单分数'
          }),
          jsxs('div', {
            className: 'flex items-center',
            style: { gap: 8, flexWrap: 'wrap' },
            children: [
              jsx(LbPills, {
                key: 'src',
                attr: 'data-lb-source',
                options: [['aa', 'AA Index'], ['arena', 'Arena Elo']],
                value: source,
                onChange: setSource
              }),
              jsx(LbPills, {
                key: 'cost',
                attr: 'data-lb-cost',
                options: [['blended', '$/1M tokens'], ['task', 'USD/任务']],
                value: cost,
                onChange: setCost
              }),
              jsx('button', {
                key: 'onlylocal',
                type: 'button',
                'data-lb-only-local': onlyLocal ? '1' : '0',
                'aria-pressed': onlyLocal,
                onClick: () => setOnlyLocal(v => !v),
                className: 'cursor-pointer rounded-md border px-2.5 py-0.5',
                style: {
                  fontSize: 12,
                  borderColor: onlyLocal ? 'var(--ui-accent)' : 'var(--ui-stroke-secondary)',
                  color: onlyLocal ? 'var(--ui-accent)' : 'var(--ui-text-tertiary)',
                  background: onlyLocal ? 'color-mix(in srgb, var(--ui-accent) 10%, transparent)' : 'transparent'
                },
                children: '仅显示本机'
              }),
              jsx('button', {
                key: 'refresh',
                type: 'button',
                onClick: () => refreshLeaderboards(),
                disabled: refreshing,
                className: 'cursor-pointer rounded-md border px-2.5 py-0.5',
                style: {
                  fontSize: 12,
                  borderColor: 'var(--ui-stroke-secondary)',
                  color: 'var(--ui-text-tertiary)',
                  opacity: refreshing ? 0.5 : 1
                },
                children: refreshing ? '刷新中…' : '刷新榜单'
              })
            ]
          })
        ]
      }),
      snap.error && data
        ? jsx('div', {
            role: 'status',
            style: { fontSize: 11.5, color: 'var(--ui-text-tertiary)' },
            children: `刷新失败，保留上次成功的数据（${snap.error}）`
          })
        : null,
      body,
      caption
    ]
  })
}

// ---------------------------------------------------------------------------
// registration
// ---------------------------------------------------------------------------

export default {
  id: ID,
  name: 'Desktop Usage',
  defaultEnabled: true,
  register(ctx) {
    ctxRef = ctx
    ctxAddListener =
      typeof ctx.addEventListener === 'function' ? (t, ev, fn) => ctx.addEventListener(t, ev, fn) : null
    const offLbScope = subscribeReportScope(() => {
      if (lbSelection.value && lbSelection.value.scope !== currentReportKey()) setLbSelection(null)
    })

    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: '/usage' },
      render: () => jsx(UsagePage, {})
    })

    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      data: { path: '/usage', label: 'Usage', codicon: 'graph' }
    })

    ctx.register({
      id: 'hero',
      area: COMPOSER_AREAS.underside,
      order: 40,
      render: () => jsx(HeroDock, {})
    })

    ctx.onDispose(() => {
      offLbScope()
      ctxRef = null
      ctxAddListener = null
      activeReport = null
      activeLeaderboards = null
      setLbSelection(null)
      lbSelection.listeners.clear()
    })
  }
}
