import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AutoComplete,
  Button,
  Checkbox,
  Drawer,
  Input,
  Modal,
  Popconfirm,
  Progress,
  Space,
  Table,
  Tag,
  Tooltip,
  message,
} from 'antd'
import type { AutoCompleteProps } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  CloseCircleOutlined,
  CopyOutlined,
  DeleteOutlined,
  FileTextOutlined,
  LockOutlined,
  RadarChartOutlined,
  ReloadOutlined,
  RetweetOutlined,
  SendOutlined,
  StopOutlined,
  SwapOutlined,
  SyncOutlined,
} from '@ant-design/icons'

import { usePermissions } from '../hooks/usePermissions'
import {
  cancelImageTransferTask,
  createImageTransferTask,
  deleteImageTransferTask,
  getImageTransferRuntime,
  getImageTransferTask,
  inspectTransferSource,
  listImageTransferTasks,
  retryImageTransferTask,
  type ImageInspectResponse,
  type ImageTransferStatus,
  type ImageTransferTask,
  type RegistryPreset,
} from '../services/imageTransfer'
import { responseErrorText } from '../utils/requestError'
import { formatTimezone } from '../utils/timezone'
import {
  formatTransferBytes,
  formatTransferDuration,
  trySplitFullImageRef,
  validateImagePathInput,
  validateRegistryInput,
} from './imageTransferUtils'
import './ImageTransfer.css'

type StatusFilter = 'all' | 'active' | 'succeeded' | 'failed'

const STATUS_META: Record<
  ImageTransferStatus,
  { label: string; color: string; icon: ReactNode }
> = {
  queued: { label: '排队中', color: 'default', icon: <ClockCircleOutlined /> },
  running: { label: '传递中', color: 'processing', icon: <SyncOutlined spin /> },
  succeeded: { label: '已完成', color: 'success', icon: <CheckCircleOutlined /> },
  failed: { label: '失败', color: 'error', icon: <CloseCircleOutlined /> },
  cancelled: { label: '已取消', color: 'default', icon: <StopOutlined /> },
}

const DEFAULT_PAGE_SIZE = 15

interface FieldErrors {
  sourceRegistry?: string
  sourceImage?: string
  destRegistry?: string
  destImage?: string
}

async function copyText(text: string, successTip: string) {
  try {
    await navigator.clipboard.writeText(text)
    message.success(successTip)
  } catch {
    message.error('复制失败，请手动复制')
  }
}

function filterPresetOption(
  input: string,
  option?: { value?: string | number | null; label?: ReactNode },
): boolean {
  const value = option?.value
  if (typeof value !== 'string') return false
  return value.toLowerCase().includes(input.trim().toLowerCase())
}

function buildPresetOptions(presets: RegistryPreset[]): AutoCompleteProps['options'] {
  const grouped = new Map<string, RegistryPreset[]>()
  for (const preset of presets) {
    const bucket = grouped.get(preset.group) ?? []
    bucket.push(preset)
    grouped.set(preset.group, bucket)
  }
  return Array.from(grouped.entries()).map(([group, items]) => ({
    label: group,
    options: items.map((item) => ({
      value: item.registry,
      label: (
        <div className="it-preset-option">
          <span className="it-preset-option__host">{item.registry}</span>
          <span className="it-preset-option__desc">{item.label}</span>
        </div>
      ),
    })),
  }))
}

export default function ImageTransfer() {
  const queryClient = useQueryClient()
  const can = usePermissions()
  const canRun = can('image.transfer.run')
  const canDelete = can('image.transfer.delete')

  const formUid = useId()
  const srcRegRef = useRef<HTMLDivElement>(null)
  const srcImgRef = useRef<HTMLDivElement>(null)
  const dstRegRef = useRef<HTMLDivElement>(null)
  const dstImgRef = useRef<HTMLDivElement>(null)
  const logPreRef = useRef<HTMLPreElement>(null)

  // Transfer composer form state (credentials stay in memory only, never persisted)
  const [sourceRegistry, setSourceRegistry] = useState('quay.io')
  const [sourceImage, setSourceImage] = useState('')
  const [destRegistry, setDestRegistry] = useState('swr.cn-north-12.myhuaweicloud.com')
  const [destImage, setDestImage] = useState('')
  const [copyAll, setCopyAll] = useState(true)
  const [tlsVerify, setTlsVerify] = useState(true)

  const [srcAuthOpen, setSrcAuthOpen] = useState(false)
  const [srcUsername, setSrcUsername] = useState('')
  const [srcPassword, setSrcPassword] = useState('')

  const [dstAuthOpen, setDstAuthOpen] = useState(false)
  const [dstUsername, setDstUsername] = useState('')
  const [dstPassword, setDstPassword] = useState('')

  const [errors, setErrors] = useState<FieldErrors>({})
  const [inspectResult, setInspectResult] = useState<ImageInspectResponse | null>(null)
  const [submitAnnouncement, setSubmitAnnouncement] = useState('')

  // Task list filter & pagination state
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [searchInput, setSearchInput] = useState('')
  const [appliedSearch, setAppliedSearch] = useState('')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE)

  // Detail drawer & retry auth modal
  const [activeTaskId, setActiveTaskId] = useState<number | null>(null)
  const [autoScrollLog, setAutoScrollLog] = useState(true)
  const [retryTarget, setRetryTarget] = useState<ImageTransferTask | null>(null)
  const [retrySrcUser, setRetrySrcUser] = useState('')
  const [retrySrcPass, setRetrySrcPass] = useState('')
  const [retryDstUser, setRetryDstUser] = useState('')
  const [retryDstPass, setRetryDstPass] = useState('')

  const runtimeQuery = useQuery({
    queryKey: ['image-transfer-runtime'],
    queryFn: getImageTransferRuntime,
    staleTime: 60_000,
  })

  const tasksQuery = useQuery({
    queryKey: ['image-transfer-tasks', statusFilter, appliedSearch, page, pageSize],
    queryFn: () =>
      listImageTransferTasks({
        status: statusFilter,
        q: appliedSearch || undefined,
        page,
        page_size: pageSize,
      }),
    refetchInterval: (query) => {
      const data = query.state.data
      if (!data) return false
      return data.summary.active > 0 ? 2000 : false
    },
  })

  const detailQuery = useQuery({
    queryKey: ['image-transfer-task-detail', activeTaskId],
    queryFn: () => getImageTransferTask(activeTaskId!),
    enabled: activeTaskId !== null,
    refetchInterval: (query) => {
      const status = query.state.data?.status
      return status === 'queued' || status === 'running' ? 2000 : false
    },
  })

  useEffect(() => {
    if (autoScrollLog && logPreRef.current) {
      logPreRef.current.scrollTop = logPreRef.current.scrollHeight
    }
  }, [detailQuery.data?.log_text, autoScrollLog])

  const presetOptions = useMemo(
    () => buildPresetOptions(runtimeQuery.data?.presets ?? []),
    [runtimeQuery.data?.presets],
  )

  const invalidateTasks = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ['image-transfer-tasks'] })
    queryClient.invalidateQueries({ queryKey: ['image-transfer-runtime'] })
    if (activeTaskId !== null) {
      queryClient.invalidateQueries({ queryKey: ['image-transfer-task-detail', activeTaskId] })
    }
  }, [queryClient, activeTaskId])

  const validateField = useCallback(
    (field: keyof FieldErrors, val: string) => {
      const msg =
        field === 'sourceRegistry' || field === 'destRegistry'
          ? validateRegistryInput(val)
          : validateImagePathInput(val)
      setErrors((prev) => ({ ...prev, [field]: msg ?? undefined }))
      return msg
    },
    [],
  )

  const handleSourceRegistryChange = (value: string) => {
    const split = trySplitFullImageRef(value)
    if (split) {
      setSourceRegistry(split.registry)
      setSourceImage(split.image)
      setErrors((prev) => ({ ...prev, sourceRegistry: undefined, sourceImage: undefined }))
    } else {
      setSourceRegistry(value)
      setErrors((prev) => ({ ...prev, sourceRegistry: undefined }))
    }
    setInspectResult(null)
  }

  const handleSourceImageChange = (value: string) => {
    const split = trySplitFullImageRef(value)
    if (split) {
      setSourceRegistry(split.registry)
      setSourceImage(split.image)
      setErrors((prev) => ({ ...prev, sourceRegistry: undefined, sourceImage: undefined }))
    } else {
      setSourceImage(value)
      setErrors((prev) => ({ ...prev, sourceImage: undefined }))
    }
    setInspectResult(null)
  }

  const handleDestRegistryChange = (value: string) => {
    const split = trySplitFullImageRef(value)
    if (split) {
      setDestRegistry(split.registry)
      setDestImage(split.image)
      setErrors((prev) => ({ ...prev, destRegistry: undefined, destImage: undefined }))
    } else {
      setDestRegistry(value)
      setErrors((prev) => ({ ...prev, destRegistry: undefined }))
    }
  }

  const handleDestImageChange = (value: string) => {
    const split = trySplitFullImageRef(value)
    if (split) {
      setDestRegistry(split.registry)
      setDestImage(split.image)
      setErrors((prev) => ({ ...prev, destRegistry: undefined, destImage: undefined }))
    } else {
      setDestImage(value)
      setErrors((prev) => ({ ...prev, destImage: undefined }))
    }
  }

  const handleSwapEndpoints = () => {
    setSourceRegistry(destRegistry)
    setSourceImage(destImage)
    setDestRegistry(sourceRegistry)
    setDestImage(sourceImage)
    setSrcUsername(dstUsername)
    setSrcPassword(dstPassword)
    setDstUsername(srcUsername)
    setDstPassword(srcPassword)
    setSrcAuthOpen(dstAuthOpen)
    setDstAuthOpen(srcAuthOpen)
    setErrors({})
    setInspectResult(null)
  }

  const inspectMutation = useMutation({
    mutationFn: inspectTransferSource,
    onSuccess: (data) => {
      setInspectResult(data)
      message.success('源镜像可达，已读取 Manifest 信息')
    },
    onError: (err) => {
      setInspectResult(null)
      message.error(responseErrorText(err) ?? '探测源镜像失败')
    },
  })

  const createMutation = useMutation({
    mutationFn: createImageTransferTask,
    onSuccess: (task) => {
      message.success(`传递任务 #${task.id} 已启动`)
      setSubmitAnnouncement(`传递任务 #${task.id} 已启动`)
      setActiveTaskId(task.id)
      // Immediately clear ephemeral passwords after handoff
      setSrcPassword('')
      setDstPassword('')
      setPage(1)
      invalidateTasks()
    },
    onError: (err) => {
      const msg = responseErrorText(err) ?? '启动镜像传递失败'
      message.error(msg)
      setSubmitAnnouncement(msg)
    },
  })

  const cancelMutation = useMutation({
    mutationFn: cancelImageTransferTask,
    onSuccess: (task) => {
      message.success(`任务 #${task.id} 已取消`)
      invalidateTasks()
    },
    onError: (err) => message.error(responseErrorText(err) ?? '取消任务失败'),
  })

  const retryMutation = useMutation({
    mutationFn: ({
      taskId,
      payload,
    }: {
      taskId: number
      payload?: { src_username?: string; src_password?: string; dst_username?: string; dst_password?: string }
    }) => retryImageTransferTask(taskId, payload),
    onSuccess: (task) => {
      message.success(`已重新发起传递任务 #${task.id}`)
      setRetryTarget(null)
      setRetrySrcUser('')
      setRetrySrcPass('')
      setRetryDstUser('')
      setRetryDstPass('')
      setActiveTaskId(task.id)
      invalidateTasks()
    },
    onError: (err) => message.error(responseErrorText(err) ?? '重试任务失败'),
  })

  const deleteMutation = useMutation({
    mutationFn: deleteImageTransferTask,
    onSuccess: (_res, deletedId) => {
      message.success('已删除传递记录')
      if (activeTaskId === deletedId) {
        setActiveTaskId(null)
      }
      invalidateTasks()
    },
    onError: (err) => message.error(responseErrorText(err) ?? '删除记录失败'),
  })

  const handleInspect = () => {
    const srcRegErr = validateRegistryInput(sourceRegistry)
    const srcImgErr = validateImagePathInput(sourceImage)
    if (srcRegErr || srcImgErr) {
      setErrors((prev) => ({
        ...prev,
        sourceRegistry: srcRegErr ?? undefined,
        sourceImage: srcImgErr ?? undefined,
      }))
      const target = srcRegErr ? srcRegRef.current : srcImgRef.current
      target?.querySelector('input')?.focus()
      return
    }
    inspectMutation.mutate({
      source_registry: sourceRegistry.trim(),
      source_image: sourceImage.trim(),
      src_username: srcUsername.trim() || undefined,
      src_password: srcPassword || undefined,
      src_tls_verify: tlsVerify,
    })
  }

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!canRun || createMutation.isPending) return

    const nextErrors: FieldErrors = {
      sourceRegistry: validateRegistryInput(sourceRegistry) ?? undefined,
      sourceImage: validateImagePathInput(sourceImage) ?? undefined,
      destRegistry: validateRegistryInput(destRegistry) ?? undefined,
      destImage: validateImagePathInput(destImage) ?? undefined,
    }
    setErrors(nextErrors)

    const firstInvalid = nextErrors.sourceRegistry
      ? srcRegRef.current
      : nextErrors.sourceImage
        ? srcImgRef.current
        : nextErrors.destRegistry
          ? dstRegRef.current
          : nextErrors.destImage
            ? dstImgRef.current
            : null

    if (firstInvalid) {
      firstInvalid.querySelector('input')?.focus()
      return
    }

    const srcFull = `${sourceRegistry.trim().toLowerCase()}/${sourceImage.trim()}`
    const dstFull = `${destRegistry.trim().toLowerCase()}/${destImage.trim()}`
    if (srcFull === dstFull) {
      message.warning('源镜像与目标镜像地址相同，请修改目标地址或标签')
      dstImgRef.current?.querySelector('input')?.focus()
      return
    }

    createMutation.mutate({
      source_registry: sourceRegistry.trim(),
      source_image: sourceImage.trim(),
      dest_registry: destRegistry.trim(),
      dest_image: destImage.trim(),
      copy_all: copyAll,
      src_tls_verify: tlsVerify,
      dst_tls_verify: tlsVerify,
      src_username: srcUsername.trim() || undefined,
      src_password: srcPassword || undefined,
      dst_username: dstUsername.trim() || undefined,
      dst_password: dstPassword || undefined,
    })
  }

  const handleReuseTask = (record: ImageTransferTask) => {
    setSourceRegistry(record.source_registry)
    setSourceImage(record.source_image)
    setDestRegistry(record.dest_registry)
    setDestImage(record.dest_image)
    setCopyAll(record.copy_all)
    setTlsVerify(record.src_tls_verify && record.dst_tls_verify)
    setSrcAuthOpen(record.src_auth_used)
    setDstAuthOpen(record.dst_auth_used)
    setErrors({})
    setInspectResult(null)
    message.success(
      record.src_auth_used || record.dst_auth_used
        ? '已填入镜像地址，如需私仓认证请重新填写凭据'
        : '已填入表单',
    )
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }

  const handleRequestRetry = (record: ImageTransferTask) => {
    if (record.src_auth_used || record.dst_auth_used) {
      setRetryTarget(record)
      setRetrySrcUser('')
      setRetrySrcPass('')
      setRetryDstUser('')
      setRetryDstPass('')
      return
    }
    retryMutation.mutate({ taskId: record.id })
  }

  const summary = tasksQuery.data?.summary ?? {
    total: 0,
    active: 0,
    succeeded: 0,
    failed: 0,
    cancelled: 0,
  }

  const columns: ColumnsType<ImageTransferTask> = [
    {
      title: '状态',
      dataIndex: 'status',
      width: 118,
      render: (status: ImageTransferStatus, record) => {
        const meta = STATUS_META[status] ?? STATUS_META.queued
        return (
          <div className="it-status-cell">
            <Tag color={meta.color} icon={meta.icon} className="it-status-tag">
              {meta.label}
            </Tag>
            {status === 'running' && (
              <span className="it-progress-num">{record.progress_percent}%</span>
            )}
          </div>
        )
      },
    },
    {
      title: '源镜像 → 目标镜像',
      key: 'refs',
      minWidth: 360,
      render: (_, record) => (
        <div className="it-ref-cell">
          <div className="it-ref-line">
            <span className="it-ref-badge it-ref-badge--src">源</span>
            <code className="it-ref-code" title={record.source_ref}>
              {record.source_ref}
            </code>
            <Tooltip title="复制源镜像地址">
              <Button
                type="text"
                size="small"
                icon={<CopyOutlined />}
                aria-label="复制源镜像地址"
                onClick={() => void copyText(record.source_ref, '已复制源镜像地址')}
              />
            </Tooltip>
          </div>
          <div className="it-ref-line">
            <span className="it-ref-badge it-ref-badge--dst">目标</span>
            <code className="it-ref-code" title={record.dest_ref}>
              {record.dest_ref}
            </code>
            <Tooltip title="复制 docker pull 命令">
              <Button
                type="text"
                size="small"
                icon={<CopyOutlined />}
                aria-label="复制目标镜像拉取命令"
                onClick={() => void copyText(`docker pull ${record.dest_ref}`, '已复制 docker pull 命令')}
              />
            </Tooltip>
          </div>
          {record.error_message && record.status === 'failed' && (
            <div className="it-ref-error" title={record.error_message}>
              {record.error_message}
            </div>
          )}
        </div>
      ),
    },
    {
      title: '模式 / 引擎',
      key: 'mode',
      width: 126,
      render: (_, record) => (
        <div className="it-mode-cell">
          <Tag bordered={false}>{record.copy_all ? '多架构 --all' : '单架构'}</Tag>
          <span className="it-engine-label">
            {record.engine === 'skopeo' ? 'skopeo' : 'OCI v2'}
          </span>
        </div>
      ),
    },
    {
      title: '发起人',
      dataIndex: 'created_by_username',
      width: 112,
      render: (name: string) => name || '—',
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      width: 162,
      render: (val: string | null) => (
        <span className="it-tabular">{val ? formatTimezone(val) : '—'}</span>
      ),
    },
    {
      title: '耗时',
      dataIndex: 'duration_seconds',
      width: 84,
      render: (sec: number | null) => (
        <span className="it-tabular">{formatTransferDuration(sec)}</span>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 210,
      fixed: 'right',
      render: (_, record) => {
        const isActive = record.status === 'queued' || record.status === 'running'
        return (
          <Space size={4} wrap={false}>
            <Button
              type="link"
              size="small"
              icon={<FileTextOutlined />}
              onClick={() => setActiveTaskId(record.id)}
            >
              日志
            </Button>
            {canRun && (
              <Button
                type="link"
                size="small"
                onClick={() => handleReuseTask(record)}
              >
                复用
              </Button>
            )}
            {canRun && isActive && (
              <Popconfirm
                title="确认取消该传递任务？"
                okText="取消任务"
                cancelText="保留"
                okButtonProps={{ danger: true }}
                onConfirm={() => cancelMutation.mutate(record.id)}
              >
                <Button type="link" size="small" danger>
                  终止
                </Button>
              </Popconfirm>
            )}
            {canRun && !isActive && (
              <Button
                type="link"
                size="small"
                icon={<RetweetOutlined />}
                loading={retryMutation.isPending && retryMutation.variables?.taskId === record.id}
                onClick={() => handleRequestRetry(record)}
              >
                重试
              </Button>
            )}
            {canDelete && !isActive && (
              <Popconfirm
                title="确认删除该传递记录？"
                okText="删除"
                cancelText="取消"
                okButtonProps={{ danger: true }}
                onConfirm={() => deleteMutation.mutate(record.id)}
              >
                <Button
                  type="text"
                  size="small"
                  danger
                  icon={<DeleteOutlined />}
                  aria-label="删除传递记录"
                />
              </Popconfirm>
            )}
          </Space>
        )
      },
    },
  ]

  const detailTask = detailQuery.data

  return (
    <div className="it-page">
      <div className="it-sr-only" role="status" aria-live="polite">
        {submitAnnouncement}
      </div>

      {canRun && (
        <section className="ws-section-card it-composer-card" aria-label="发起镜像传递">
          <form onSubmit={handleSubmit} noValidate>
            <div className="it-composer-grid">
              {/* Source Registry Fieldset */}
              <fieldset className="it-endpoint-box">
                <legend className="it-endpoint-legend">
                  <span className="it-ref-badge it-ref-badge--src">源镜像</span>
                  <button
                    type="button"
                    className="it-auth-toggle"
                    aria-expanded={srcAuthOpen}
                    aria-controls={`${formUid}-src-auth`}
                    onClick={() => setSrcAuthOpen((v) => !v)}
                  >
                    <LockOutlined />
                    <span>{srcAuthOpen ? '收起认证' : srcUsername ? '已填认证' : '私仓认证'}</span>
                  </button>
                </legend>

                <div className="it-field" ref={srcRegRef}>
                  <label className="it-field-label" htmlFor={`${formUid}-src-reg`}>
                    镜像源 <span className="it-required" aria-hidden="true">*</span>
                  </label>
                  <AutoComplete
                    id={`${formUid}-src-reg`}
                    value={sourceRegistry}
                    options={presetOptions}
                    onChange={handleSourceRegistryChange}
                    onBlur={() => validateField('sourceRegistry', sourceRegistry)}
                    filterOption={filterPresetOption}
                    placeholder="如 quay.io 或 swr.cn-north-12.myhuaweicloud.com"
                    status={errors.sourceRegistry ? 'error' : undefined}
                    className="it-full-width"
                  >
                    <Input
                      name="source_registry"
                      autoCorrect="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      aria-invalid={Boolean(errors.sourceRegistry)}
                      aria-describedby={errors.sourceRegistry ? `${formUid}-src-reg-err` : undefined}
                    />
                  </AutoComplete>
                  {errors.sourceRegistry && (
                    <div id={`${formUid}-src-reg-err`} className="it-field-error">
                      {errors.sourceRegistry}
                    </div>
                  )}
                </div>

                <div className="it-field" ref={srcImgRef}>
                  <label className="it-field-label" htmlFor={`${formUid}-src-img`}>
                    镜像路径与标签 <span className="it-required" aria-hidden="true">*</span>
                  </label>
                  <Input
                    id={`${formUid}-src-img`}
                    name="source_image"
                    value={sourceImage}
                    onChange={(e) => handleSourceImageChange(e.target.value)}
                    onBlur={() => validateField('sourceImage', sourceImage)}
                    placeholder="如 atlas-ci/vllm-atlas-temp:tag（支持直接粘贴完整镜像地址）"
                    status={errors.sourceImage ? 'error' : undefined}
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    aria-invalid={Boolean(errors.sourceImage)}
                    aria-describedby={errors.sourceImage ? `${formUid}-src-img-err` : undefined}
                  />
                  {errors.sourceImage && (
                    <div id={`${formUid}-src-img-err`} className="it-field-error">
                      {errors.sourceImage}
                    </div>
                  )}
                </div>

                {srcAuthOpen && (
                  <div id={`${formUid}-src-auth`} className="it-auth-grid">
                    <div className="it-field">
                      <label className="it-field-label" htmlFor={`${formUid}-src-user`}>
                        源仓用户名
                      </label>
                      <Input
                        id={`${formUid}-src-user`}
                        name="src_username"
                        value={srcUsername}
                        onChange={(e) => setSrcUsername(e.target.value)}
                        placeholder="公开源可留空"
                        autoComplete="off"
                        autoCorrect="off"
                        autoCapitalize="none"
                        spellCheck={false}
                      />
                    </div>
                    <div className="it-field">
                      <label className="it-field-label" htmlFor={`${formUid}-src-pass`}>
                        源仓密码 / Token
                      </label>
                      <Input.Password
                        id={`${formUid}-src-pass`}
                        name="src_password"
                        value={srcPassword}
                        onChange={(e) => setSrcPassword(e.target.value)}
                        placeholder="仅本次使用，不落库"
                        autoComplete="new-password"
                      />
                    </div>
                  </div>
                )}
              </fieldset>

              {/* Center Swap Action */}
              <div className="it-swap-col">
                <Tooltip title="互换源与目标">
                  <Button
                    type="default"
                    icon={<SwapOutlined />}
                    onClick={handleSwapEndpoints}
                    aria-label="互换源镜像与目标镜像"
                  />
                </Tooltip>
              </div>

              {/* Destination Registry Fieldset */}
              <fieldset className="it-endpoint-box">
                <legend className="it-endpoint-legend">
                  <span className="it-ref-badge it-ref-badge--dst">目标镜像</span>
                  <button
                    type="button"
                    className="it-auth-toggle"
                    aria-expanded={dstAuthOpen}
                    aria-controls={`${formUid}-dst-auth`}
                    onClick={() => setDstAuthOpen((v) => !v)}
                  >
                    <LockOutlined />
                    <span>{dstAuthOpen ? '收起认证' : dstUsername ? '已填认证' : '私仓认证'}</span>
                  </button>
                </legend>

                <div className="it-field" ref={dstRegRef}>
                  <label className="it-field-label" htmlFor={`${formUid}-dst-reg`}>
                    目标镜像源 <span className="it-required" aria-hidden="true">*</span>
                  </label>
                  <AutoComplete
                    id={`${formUid}-dst-reg`}
                    value={destRegistry}
                    options={presetOptions}
                    onChange={handleDestRegistryChange}
                    onBlur={() => validateField('destRegistry', destRegistry)}
                    filterOption={filterPresetOption}
                    placeholder="如 swr.cn-north-12.myhuaweicloud.com"
                    status={errors.destRegistry ? 'error' : undefined}
                    className="it-full-width"
                  >
                    <Input
                      name="dest_registry"
                      autoCorrect="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      aria-invalid={Boolean(errors.destRegistry)}
                      aria-describedby={errors.destRegistry ? `${formUid}-dst-reg-err` : undefined}
                    />
                  </AutoComplete>
                  {errors.destRegistry && (
                    <div id={`${formUid}-dst-reg-err`} className="it-field-error">
                      {errors.destRegistry}
                    </div>
                  )}
                </div>

                <div className="it-field" ref={dstImgRef}>
                  <label className="it-field-label" htmlFor={`${formUid}-dst-img`}>
                    目标路径与标签 <span className="it-required" aria-hidden="true">*</span>
                  </label>
                  <Input
                    id={`${formUid}-dst-img`}
                    name="dest_image"
                    value={destImage}
                    onChange={(e) => handleDestImageChange(e.target.value)}
                    onBlur={() => validateField('destImage', destImage)}
                    placeholder="如 atlas_inference/vllm-ascend:tag"
                    status={errors.destImage ? 'error' : undefined}
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    aria-invalid={Boolean(errors.destImage)}
                    aria-describedby={errors.destImage ? `${formUid}-dst-img-err` : undefined}
                  />
                  {errors.destImage && (
                    <div id={`${formUid}-dst-img-err`} className="it-field-error">
                      {errors.destImage}
                    </div>
                  )}
                </div>

                {dstAuthOpen && (
                  <div id={`${formUid}-dst-auth`} className="it-auth-grid">
                    <div className="it-field">
                      <label className="it-field-label" htmlFor={`${formUid}-dst-user`}>
                        目标仓用户名
                      </label>
                      <Input
                        id={`${formUid}-dst-user`}
                        name="dst_username"
                        value={dstUsername}
                        onChange={(e) => setDstUsername(e.target.value)}
                        placeholder="如 cn-north-12@AK"
                        autoComplete="off"
                        autoCorrect="off"
                        autoCapitalize="none"
                        spellCheck={false}
                      />
                    </div>
                    <div className="it-field">
                      <label className="it-field-label" htmlFor={`${formUid}-dst-pass`}>
                        目标仓密码 / Token
                      </label>
                      <Input.Password
                        id={`${formUid}-dst-pass`}
                        name="dst_password"
                        value={dstPassword}
                        onChange={(e) => setDstPassword(e.target.value)}
                        placeholder="仅本次使用，不落库"
                        autoComplete="new-password"
                      />
                    </div>
                  </div>
                )}
              </fieldset>
            </div>

            {inspectResult && (
              <div className="it-inspect-strip">
                <CheckCircleOutlined className="it-inspect-strip__icon" />
                <span className="it-inspect-strip__item">
                  <strong>{inspectResult.is_multi_arch ? '多架构索引' : '单架构镜像'}</strong>
                </span>
                {inspectResult.is_multi_arch && inspectResult.platforms.length > 0 && (
                  <span className="it-inspect-strip__item">
                    平台：{inspectResult.platforms.join('、')}
                  </span>
                )}
                {!inspectResult.is_multi_arch && (
                  <span className="it-inspect-strip__item">
                    {inspectResult.layer_count ?? 0} 层 · {formatTransferBytes(inspectResult.total_size_bytes)}
                  </span>
                )}
                <code className="it-inspect-strip__digest">{inspectResult.digest}</code>
              </div>
            )}

            <div className="it-composer-footer">
              <Space size={16} wrap>
                <Checkbox checked={copyAll} onChange={(e) => setCopyAll(e.target.checked)}>
                  多架构同步 (--all)
                </Checkbox>
                <Checkbox checked={tlsVerify} onChange={(e) => setTlsVerify(e.target.checked)}>
                  TLS 校验
                </Checkbox>
              </Space>

              <Space size={8} wrap>
                <Button
                  type="default"
                  icon={<RadarChartOutlined />}
                  loading={inspectMutation.isPending}
                  onClick={handleInspect}
                >
                  探测源镜像
                </Button>
                <Button
                  type="primary"
                  htmlType="submit"
                  icon={<SendOutlined />}
                  loading={createMutation.isPending}
                >
                  开始传递
                </Button>
              </Space>
            </div>
          </form>
        </section>
      )}

      {/* History & Live Status Table */}
      <section className="ws-section-card ws-section-card--flush it-history-card">
        <div className="it-history-toolbar">
          <div className="it-filter-pills" role="group" aria-label="按状态筛选传递任务">
            {(
              [
                ['all', `全部 ${summary.total}`],
                ['active', `进行中 ${summary.active}`],
                ['succeeded', `已完成 ${summary.succeeded}`],
                ['failed', `失败 ${summary.failed}`],
              ] as const
            ).map(([key, label]) => (
              <Button
                key={key}
                size="small"
                type="default"
                aria-pressed={statusFilter === key}
                className={`it-filter-pill${statusFilter === key ? ' is-active' : ''}`}
                onClick={() => {
                  setStatusFilter(key)
                  setPage(1)
                }}
              >
                {label}
              </Button>
            ))}
          </div>

          <search className="it-history-controls">
            <Input.Search
              allowClear
              placeholder="搜索源/目标镜像或发起人"
              value={searchInput}
              onChange={(e) => {
                setSearchInput(e.target.value)
                if (!e.target.value) {
                  setAppliedSearch('')
                  setPage(1)
                }
              }}
              onSearch={(val) => {
                setAppliedSearch(val.trim())
                setPage(1)
              }}
              className="it-search-input"
            />
            {runtimeQuery.data && (
              <Tooltip
                title={
                  runtimeQuery.data.skopeo_available
                    ? runtimeQuery.data.skopeo_version || 'skopeo 已就绪'
                    : '当前容器未安装 skopeo，自动使用内置 OCI Registry v2 流式传输引擎'
                }
              >
                <Tag className="it-engine-chip">
                  {runtimeQuery.data.skopeo_available ? 'skopeo' : 'OCI v2 引擎'}
                </Tag>
              </Tooltip>
            )}
            <Button
              icon={<ReloadOutlined />}
              loading={tasksQuery.isFetching}
              onClick={invalidateTasks}
            >
              刷新
            </Button>
          </search>
        </div>

        <div className="ws-section-body" role="region" aria-label="镜像传递记录列表">
          <Table<ImageTransferTask>
            rowKey="id"
            columns={columns}
            dataSource={tasksQuery.data?.items ?? []}
            loading={tasksQuery.isLoading}
            scroll={{ x: 1080 }}
            pagination={{
              current: page,
              pageSize,
              total: tasksQuery.data?.total ?? 0,
              showSizeChanger: true,
              pageSizeOptions: ['10', '15', '30', '50'],
              showTotal: (total) => `共 ${total} 条记录`,
              onChange: (nextPage, nextSize) => {
                if (nextSize !== pageSize) {
                  setPageSize(nextSize)
                  setPage(1)
                } else {
                  setPage(nextPage)
                }
              },
            }}
            locale={{ emptyText: '暂无镜像传递记录' }}
          />
        </div>
      </section>

      {/* Live Execution Log & Detail Drawer */}
      <Drawer
        title={
          detailTask ? (
            <Space size={8}>
              <span>传递任务 #{detailTask.id}</span>
              <Tag
                color={STATUS_META[detailTask.status]?.color}
                icon={STATUS_META[detailTask.status]?.icon}
              >
                {STATUS_META[detailTask.status]?.label}
              </Tag>
            </Space>
          ) : (
            '传递任务详情'
          )
        }
        placement="right"
        width={680}
        open={activeTaskId !== null}
        onClose={() => setActiveTaskId(null)}
        extra={
          detailTask && canRun && (
            <Space size={8}>
              {(detailTask.status === 'queued' || detailTask.status === 'running') && (
                <Popconfirm
                  title="确认取消该传递任务？"
                  okText="取消任务"
                  cancelText="保留"
                  okButtonProps={{ danger: true }}
                  onConfirm={() => cancelMutation.mutate(detailTask.id)}
                >
                  <Button size="small" danger>
                    终止任务
                  </Button>
                </Popconfirm>
              )}
              {canRun && detailTask.status !== 'queued' && detailTask.status !== 'running' && (
                <Button
                  size="small"
                  icon={<RetweetOutlined />}
                  onClick={() => handleRequestRetry(detailTask)}
                >
                  重试
                </Button>
              )}
            </Space>
          )
        }
      >
        {detailTask && (
          <div className="it-drawer-body">
            <div className="it-drawer-meta">
              <div className="it-drawer-row">
                <span className="it-drawer-label">源镜像</span>
                <code className="it-drawer-value">{detailTask.source_ref}</code>
              </div>
              <div className="it-drawer-row">
                <span className="it-drawer-label">目标镜像</span>
                <div className="it-drawer-value-group">
                  <code className="it-drawer-value">{detailTask.dest_ref}</code>
                  <Button
                    type="text"
                    size="small"
                    icon={<CopyOutlined />}
                    onClick={() =>
                      void copyText(`docker pull ${detailTask.dest_ref}`, '已复制 docker pull 命令')
                    }
                  />
                </div>
              </div>
              <div className="it-drawer-stats">
                <span>引擎：{detailTask.engine === 'skopeo' ? 'skopeo' : 'OCI v2 流式'}</span>
                <span>模式：{detailTask.copy_all ? '多架构 (--all)' : '单架构'}</span>
                <span>耗时：{formatTransferDuration(detailTask.duration_seconds)}</span>
                <span>发起人：{detailTask.created_by_username || '—'}</span>
              </div>
              {detailTask.digest && (
                <div className="it-drawer-row">
                  <span className="it-drawer-label">Digest</span>
                  <code className="it-drawer-value">{detailTask.digest}</code>
                </div>
              )}
              <Progress
                percent={detailTask.progress_percent}
                size="small"
                status={
                  detailTask.status === 'failed'
                    ? 'exception'
                    : detailTask.status === 'succeeded'
                      ? 'success'
                      : detailTask.status === 'running'
                        ? 'active'
                        : 'normal'
                }
              />
              {detailTask.error_message && (
                <div className="it-drawer-error">{detailTask.error_message}</div>
              )}
            </div>

            <div className="it-log-header">
              <span>执行日志</span>
              <Space size={8}>
                <Checkbox
                  checked={autoScrollLog}
                  onChange={(e) => setAutoScrollLog(e.target.checked)}
                >
                  自动滚动
                </Checkbox>
                <Button
                  size="small"
                  icon={<CopyOutlined />}
                  onClick={() => void copyText(detailTask.log_text || '', '已复制日志')}
                >
                  复制日志
                </Button>
              </Space>
            </div>
            <pre ref={logPreRef} className="it-log-terminal">
              {detailTask.log_text || (detailTask.status === 'queued' ? '等待调度执行…' : '暂无日志输出')}
            </pre>
          </div>
        )}
      </Drawer>

      {/* Ephemeral Credentials Modal when retrying an authenticated transfer */}
      <Modal
        title={`重试传递任务 #${retryTarget?.id ?? ''}`}
        open={retryTarget !== null}
        onCancel={() => setRetryTarget(null)}
        okText="开始重试"
        cancelText="取消"
        confirmLoading={retryMutation.isPending}
        onOk={() => {
          if (!retryTarget) return
          retryMutation.mutate({
            taskId: retryTarget.id,
            payload: {
              src_username: retrySrcUser.trim() || undefined,
              src_password: retrySrcPass || undefined,
              dst_username: retryDstUser.trim() || undefined,
              dst_password: retryDstPass || undefined,
            },
          })
        }}
      >
        {retryTarget && (
          <div className="it-retry-modal">
            <div className="it-retry-refs">
              <div>
                <span className="it-ref-badge it-ref-badge--src">源</span>{' '}
                <code>{retryTarget.source_ref}</code>
              </div>
              <div>
                <span className="it-ref-badge it-ref-badge--dst">目标</span>{' '}
                <code>{retryTarget.dest_ref}</code>
              </div>
            </div>
            {retryTarget.src_auth_used && (
              <div className="it-auth-grid">
                <div className="it-field">
                  <label className="it-field-label" htmlFor={`${formUid}-retry-su`}>
                    源仓用户名
                  </label>
                  <Input
                    id={`${formUid}-retry-su`}
                    value={retrySrcUser}
                    onChange={(e) => setRetrySrcUser(e.target.value)}
                    autoComplete="off"
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                  />
                </div>
                <div className="it-field">
                  <label className="it-field-label" htmlFor={`${formUid}-retry-sp`}>
                    源仓密码 / Token
                  </label>
                  <Input.Password
                    id={`${formUid}-retry-sp`}
                    value={retrySrcPass}
                    onChange={(e) => setRetrySrcPass(e.target.value)}
                    autoComplete="new-password"
                  />
                </div>
              </div>
            )}
            {retryTarget.dst_auth_used && (
              <div className="it-auth-grid">
                <div className="it-field">
                  <label className="it-field-label" htmlFor={`${formUid}-retry-du`}>
                    目标仓用户名
                  </label>
                  <Input
                    id={`${formUid}-retry-du`}
                    value={retryDstUser}
                    onChange={(e) => setRetryDstUser(e.target.value)}
                    autoComplete="off"
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                  />
                </div>
                <div className="it-field">
                  <label className="it-field-label" htmlFor={`${formUid}-retry-dp`}>
                    目标仓密码 / Token
                  </label>
                  <Input.Password
                    id={`${formUid}-retry-dp`}
                    value={retryDstPass}
                    onChange={(e) => setRetryDstPass(e.target.value)}
                    autoComplete="new-password"
                  />
                </div>
              </div>
            )}
          </div>
        )}
      </Modal>
    </div>
  )
}
