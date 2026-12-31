export interface SplitImageRefResult {
  registry: string
  image: string
}

const DOCKER_PREFIX_RE = /^docker:\/\//i
const REGISTRY_HOST_RE = /^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::\d{1,5})?$/i
const REPO_SEGMENT_RE = /^[a-z0-9]+(?:(?:[._-]|__)[a-z0-9]+)*$/
const TAG_RE = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$/
const DIGEST_RE = /^sha256:[a-f0-9]{64}$/

/**
 * If the user pastes a full container image reference (with or without `docker://`),
 * split it into `{ registry, image }` so both form fields populate automatically.
 */
export function trySplitFullImageRef(rawInput: string): SplitImageRefResult | null {
  const trimmed = rawInput.trim().replace(DOCKER_PREFIX_RE, '').replace(/^\/+/, '')
  const slashIdx = trimmed.indexOf('/')
  if (slashIdx <= 0) return null

  const candidateHost = trimmed.slice(0, slashIdx)
  const rest = trimmed.slice(slashIdx + 1)
  if (!rest) return null

  const looksLikeRegistry =
    candidateHost.includes('.') ||
    candidateHost.includes(':') ||
    candidateHost.toLowerCase() === 'localhost'

  if (!looksLikeRegistry || !REGISTRY_HOST_RE.test(candidateHost)) {
    return null
  }
  return {
    registry: candidateHost.toLowerCase(),
    image: rest,
  }
}

export function validateRegistryInput(rawRegistry: string): string | null {
  const cleaned = rawRegistry.trim().replace(DOCKER_PREFIX_RE, '').replace(/\/+$/, '')
  if (!cleaned) return '请填写镜像源域名'
  if (/[\s/?#@]/.test(cleaned) || /^[a-z]+:\/\//i.test(cleaned) || cleaned.startsWith('-')) {
    return '仅填写仓库域名或 域名:端口（如 quay.io）'
  }
  if (!REGISTRY_HOST_RE.test(cleaned)) {
    return '仓库域名格式无效'
  }
  if (!cleaned.includes('.') && !cleaned.includes(':') && cleaned.toLowerCase() !== 'localhost') {
    return '请填写完整的仓库域名'
  }
  return null
}

export function validateImagePathInput(rawImage: string): string | null {
  const cleaned = rawImage.trim().replace(/^\/+/, '')
  if (!cleaned) return '请填写镜像路径与标签'
  if (/[\s?#\\]/.test(cleaned) || cleaned.startsWith('-')) {
    return '镜像路径包含非法字符'
  }

  let repo = ''
  if (cleaned.includes('@')) {
    const [left, digest] = cleaned.split('@', 2)
    if (!DIGEST_RE.test(digest)) {
      return '摘要格式应为 @sha256:<64位十六进制>'
    }
    repo = left.includes(':') ? left.split(':', 1)[0] : left
  } else if (cleaned.includes(':')) {
    const lastColon = cleaned.lastIndexOf(':')
    repo = cleaned.slice(0, lastColon)
    const tag = cleaned.slice(lastColon + 1)
    if (!TAG_RE.test(tag)) {
      return '镜像标签格式无效'
    }
  } else {
    return '请包含明确标签（如 :tag）或摘要（@sha256:...）'
  }

  const segments = repo.split('/')
  if (!segments.length || segments.some((seg) => !seg || !REPO_SEGMENT_RE.test(seg))) {
    return '仓库路径仅支持小写字母、数字、.、_、- 与 /'
  }
  return null
}

export function formatTransferBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GiB`
}

export function formatTransferDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '—'
  if (seconds < 60) return `${seconds.toFixed(seconds < 10 ? 1 : 0)}s`
  const mins = Math.floor(seconds / 60)
  const secs = Math.round(seconds % 60)
  if (mins < 60) return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`
  const hours = Math.floor(mins / 60)
  const remMins = mins % 60
  return remMins > 0 ? `${hours}h ${remMins}m` : `${hours}h`
}

function shellQuote(value: string): string {
  return /^[A-Za-z0-9_./:@-]+$/.test(value) ? value : `'${value.replace(/'/g, `'\\''`)}'`
}

export function buildClientSkopeoScript(params: {
  sourceRegistry: string
  sourceImage: string
  destRegistry: string
  destImage: string
  copyAll: boolean
  srcTlsVerify: boolean
  dstTlsVerify: boolean
}): string {
  const srcReg = params.sourceRegistry.trim().replace(DOCKER_PREFIX_RE, '').replace(/\/+$/, '')
  const srcImg = params.sourceImage.trim().replace(/^\/+/, '')
  const dstReg = params.destRegistry.trim().replace(DOCKER_PREFIX_RE, '').replace(/\/+$/, '')
  const dstImg = params.destImage.trim().replace(/^\/+/, '')

  const flags: string[] = []
  if (params.copyAll) flags.push('--all')
  if (!params.srcTlsVerify) flags.push('--src-tls-verify=false')
  if (!params.dstTlsVerify) flags.push('--dest-tls-verify=false')
  const flagPart = flags.length ? ` ${flags.join(' ')}` : ''

  return [
    '#!/bin/bash',
    '# 跨源同步容器镜像',
    'set -euo pipefail',
    '',
    `export SRC_REG=${shellQuote(srcReg)}`,
    `export SRC_IMAGE=${shellQuote(srcImg)}`,
    `export DST_REG=${shellQuote(dstReg)}`,
    `export DST_IMAGE=${shellQuote(dstImg)}`,
    '',
    'SRC_REF="docker://${SRC_REG}/${SRC_IMAGE}"',
    'DST_REF="docker://${DST_REG}/${DST_IMAGE}"',
    '',
    '# 私有仓库请先登录：',
    '# skopeo login "${SRC_REG}"',
    '# skopeo login "${DST_REG}"',
    '',
    `skopeo copy${flagPart} "\${SRC_REF}" "\${DST_REF}"`,
  ].join('\n')
}
