/** 直方图分箱（纯函数，便于单测；不依赖 echarts）。 */
export interface HistogramBin {
  label: string
  count: number
  start: number
  end: number
}

function decimalsForStep(step: number): number {
  if (!Number.isFinite(step) || step <= 0) {
    return 2
  }
  if (step >= 1) {
    return 2
  }
  return Math.min(6, Math.max(2, Math.ceil(-Math.log10(step)) + 1))
}

function formatBinBound(value: number, step: number): string {
  if (value === 0) {
    return '0'
  }
  const abs = Math.abs(value)
  if (abs < 1e-4) {
    return value.toExponential(1)
  }
  return Number(value.toFixed(decimalsForStep(step))).toString()
}

export function buildHistogram(values: number[], binCount = 10): HistogramBin[] {
  const finite = values.filter(value => Number.isFinite(value))
  if (!finite.length) {
    return []
  }

  const count = Math.max(1, Math.floor(binCount))
  const min = Math.min(...finite)
  const max = Math.max(...finite)

  if (min === max) {
    return [{ label: formatBinBound(min, 1), count: finite.length, start: min, end: max }]
  }

  const width = (max - min) / count
  const buckets = Array.from({ length: count }, (_, index) => ({
    start: min + index * width,
    end: min + (index + 1) * width,
    count: 0
  }))

  for (const value of finite) {
    let index = Math.floor((value - min) / width)
    if (index >= count) {
      index = count - 1
    }
    if (index < 0) {
      index = 0
    }
    const bucket = buckets[index]
    if (bucket) {
      bucket.count += 1
    }
  }

  return buckets.map(bucket => ({
    label: `${formatBinBound(bucket.start, width)}–${formatBinBound(bucket.end, width)}`,
    count: bucket.count,
    start: bucket.start,
    end: bucket.end
  }))
}

/** 找到某个数值（如中位数）在直方图类别轴上对应的分箱索引。 */
export function findHistogramBinIndex(bins: HistogramBin[], value: number): number {
  if (!bins.length || !Number.isFinite(value)) {
    return -1
  }
  if (value <= bins[0]!.start) {
    return 0
  }
  for (let i = 0; i < bins.length; i += 1) {
    const bin = bins[i]!
    const isLast = i === bins.length - 1
    if (value >= bin.start && (isLast ? value <= bin.end : value < bin.end)) {
      return i
    }
  }
  return bins.length - 1
}

/** 判断某列是否为数值列（至少一个非空值，且所有非空值都可解析为有限数字）。 */
export function isNumericColumn(rows: Array<Record<string, string>>, key: string): boolean {
  let seen = 0
  for (const row of rows) {
    const raw = (row[key] ?? '').trim()
    if (!raw) {
      continue
    }
    seen += 1
    if (!Number.isFinite(Number(raw))) {
      return false
    }
  }
  return seen > 0
}

export function toNumericValues(rows: Array<Record<string, string>>, key: string): number[] {
  return rows
    .map(row => Number((row[key] ?? '').trim()))
    .filter(value => Number.isFinite(value))
}
