import { useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  Alert, Button, DatePicker, Empty, Input, Segmented, Table, Tag, Tooltip, Typography,
} from 'antd'
import type { TableColumnsType } from 'antd'
import {
  BranchesOutlined, CheckCircleOutlined, ClockCircleOutlined, CopyOutlined,
  InfoCircleOutlined, ReloadOutlined, SearchOutlined, SwapOutlined, TagOutlined,
} from '@ant-design/icons'
import { LoadingState } from '../components/LoadingFeedback'
import { QueryFailure } from '../components/QueryFailure'
import { getUpgrades, type UpgradeKind, type UpgradeRecord, type UpgradeTrack } from '../services/main2main'
import { commitLag, compareUrl, elapsed, historySummary, matchUpgrade, refUrl } from '../utils/main2main'
import { formatTimezone } from '../utils/timezone'
import './Main2MainUpgrades.css'

const labels = { commit: 'Commit 升级', tag: 'Tag 升级' }
const kinds = ['commit', 'tag'] as const

function Version({ kind, value, time }: { kind: UpgradeKind; value: string; time: string | null }) {
  const commit = kind === 'commit'
  return (
    <div className="m2m-version">
      <div className="m2m-ref">
        <a href={refUrl(kind, value, time)} title={value} target="_blank" rel="noreferrer">
          {commit ? value.slice(0, 8) : value}
        </a>
        {commit && (
          <Typography.Text copyable={{ text: value, icon: <CopyOutlined />, tooltips: ['复制完整 SHA', '已复制'] }} />
        )}
      </div>
      {time ? (
        <time className="m2m-time" dateTime={time} title={commit ? '上游提交时间' : '上游 Release 发布时间'}>
          {formatTimezone(time)}
        </time>
      ) : <span className="m2m-time">{commit ? '暂无提交时间' : '暂无 Release 发布时间'}</span>}
    </div>
  )
}

function PullRequest({ row }: { row: UpgradeRecord }) {
  return (
    <a href={`https://github.com/vllm-project/vllm-ascend/pull/${row.pr_number}`} target="_blank" rel="noreferrer">
      #{row.pr_number}
    </a>
  )
}

function Summary({ kind, track, history }: {
  kind: UpgradeKind; track: UpgradeTrack; history: UpgradeRecord[]
}) {
  const commit = kind === 'commit'
  const merged = history.find(row => row.kind === kind && row.to_ref === track.ref && row.merge_sha === track.merge_sha)
  const synced = track.ref === track.latest_ref
  const lag = commit ? commitLag(track) : null
  const difference = commit && track.behind != null ? `落后 ${track.behind} 个提交` : '与上游不同'
  return (
    <section className="ws-section-card m2m-summary" aria-label={labels[kind]}>
      <div className="m2m-summary-line">
        <h2 className="ws-section-title" title={`上游检查时间 ${formatTimezone(track.checked_at)}`}>
          {commit ? <BranchesOutlined /> : <TagOutlined />} {labels[kind]}
        </h2>
        {synced ? (
          <Tag color="success" icon={<CheckCircleOutlined />}>{commit ? '已同步最新提交' : '已同步最新正式版'}</Tag>
        ) : (
          <a href={compareUrl(track.ref, track.latest_ref)} target="_blank" rel="noreferrer"
            title={lag ? '落后时间为上游最新提交与当前已适配提交的时间差，点击查看代码差异' : '查看与上游的差异'}>
            <Tag color="warning" icon={<ClockCircleOutlined />}>
              {difference}{lag && ` · ${lag}`}
            </Tag>
          </a>
        )}
      </div>
      <div className="m2m-refs">
        <div>
          <div className="m2m-label">当前已同步至</div>
          <Version kind={kind} value={track.ref} time={track.time} />
        </div>
        <div>
          <div className="m2m-label">{commit ? '上游最新提交' : '上游最新正式版'}</div>
          <Version kind={kind} value={track.latest_ref} time={track.latest_time} />
        </div>
      </div>
      <div className="m2m-summary-line m2m-meta">
        {merged ? (
          <>
            <span>最近合入 <PullRequest row={merged} /> · {formatTimezone(merged.merged_at, 'MM/DD HH:mm')}</span>
            {merged.is_rollback
              ? <Tag color="orange">版本回退</Tag>
              : <span>适配耗时 <strong>{elapsed(merged)}</strong></span>}
          </>
        ) : <span>当前基线暂无关联的合入记录</span>}
      </div>
    </section>
  )
}

function History({ kind, rows }: { kind: UpgradeKind; rows: UpgradeRecord[] }) {
  const [search, setSearch] = useState('')
  const [dates, setDates] = useState<string[]>([])
  const [page, setPage] = useState(1)
  const filtered = rows.filter(row => matchUpgrade(row, search, dates))
  const columns: TableColumnsType<UpgradeRecord> = [
    { title: 'PR', key: 'pr', width: 88, render: (_, row) => (
      <>
        <PullRequest row={row} />
        {row.is_rollback && <div><Tag color="orange" title="回退不计入升级次数和适配耗时">回退</Tag></div>}
      </>
    ) },
    { title: '适配起点', key: 'from', width: 182, render: (_, row) =>
      <Version kind={kind} value={row.from_ref} time={row.from_time} /> },
    { title: '对比', key: 'compare', width: 54, align: 'center', render: (_, row) => (
      <Tooltip title="查看上游代码差异">
        <a href={compareUrl(row.from_ref, row.to_ref)} target="_blank" rel="noreferrer"
          aria-label={`对比 ${row.from_ref} 与 ${row.to_ref}`}><SwapOutlined /></a>
      </Tooltip>
    ) },
    { title: '适配终点', key: 'to', width: 182, render: (_, row) =>
      <Version kind={kind} value={row.to_ref} time={row.to_time} /> },
    { title: '作者', dataIndex: 'author', width: 127, ellipsis: true },
    { title: '合入时间', dataIndex: 'merged_at', width: 182, render: value =>
      <time dateTime={value}>{formatTimezone(value)}</time> },
    { title: (
      <Tooltip title={`Ascend PR 合入时间减去适配终点的上游${kind === 'commit' ? '提交' : '正式发布'}时间`}>
        适配耗时 <InfoCircleOutlined />
      </Tooltip>
    ), key: 'elapsed', width: 159, render: (_, row) =>
      <span className="m2m-elapsed">{elapsed(row)}</span> },
  ]
  return (
    <>
      <div className="m2m-tools">
        <Input allowClear prefix={<SearchOutlined />} placeholder="搜索 PR、作者或版本"
          aria-label="搜索 PR、作者或版本" value={search}
          onChange={event => { setSearch(event.target.value); setPage(1) }} />
        <DatePicker.RangePicker
          placeholder={['合入起始日期', '合入结束日期']}
          onChange={(value, strings) => { setDates(value ? strings : []); setPage(1) }}
        />
        <span className="m2m-time">{historySummary(filtered)} · 北京时间</span>
      </div>
      <Table<UpgradeRecord>
        size="middle" rowKey="merge_sha" columns={columns} dataSource={filtered}
        scroll={{ x: 974 }} pagination={{ current: page, onChange: setPage, showSizeChanger: false, pageSize: 10 }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={rows.length ? '没有匹配的升级记录' : '暂无已合入的升级记录'} /> }}
      />
    </>
  )
}

export default function Main2MainUpgrades() {
  const [params, setParams] = useSearchParams()
  const kind = params.get('type') === 'tag' ? 'tag' : 'commit'
  const query = useQuery({
    queryKey: ['project-dashboard', 'main2main', 'upgrades'],
    queryFn: getUpgrades,
    refetchInterval: 60000,
  })
  const data = query.data
  const stale = data?.synced_at && Date.now() - Date.parse(data.synced_at) > 30 * 60000
  return (
    <div className="ws-container-scope ws-stack m2m-page">
      <div className="m2m-header">
        <Typography.Title level={3} className="stripe-page-title">Main2Main 升级</Typography.Title>
        <div className="m2m-refresh">
          {data?.synced_at && <span>最近同步 {formatTimezone(data.synced_at)}</span>}
          <Button icon={<ReloadOutlined />} loading={query.isFetching} onClick={() => void query.refetch()}>刷新</Button>
        </div>
      </div>
      {query.isError && <QueryFailure subject="升级数据" error={query.error} retrying={query.isFetching}
        hasData={!!data} onRetry={query.refetch} />}
      {query.isLoading && <LoadingState label="正在加载升级记录" />}
      {(data?.sync_failed || stale) && <Alert showIcon type="warning"
        message={data?.sync_failed ? '上次采集未完成，已保留最近成功同步的数据' : '已超过 30 分钟未更新，请留意最近同步时间'} />}
      {data && !data.synced_at && !data.sync_failed && (
        <Empty description="等待后台首次同步升级数据" />
      )}
      {data?.synced_at && (
        <>
          <div className="m2m-summaries">
            {kinds.map(key => {
              const track = data.tracks[key]
              return track && <Summary key={key} kind={key} track={track} history={data.history} />
            })}
          </div>
          <section className="ws-section-card ws-section-card--flush m2m-history">
            <div className="ws-section-header">
              <div className="ws-section-header__copy">
                <h2 className="ws-section-title">历史合入记录</h2>
                {!data.reconciled_at && <span className="ws-section-subtitle">历史数据尚未补齐</span>}
              </div>
              <Segmented value={kind} options={kinds.map(key => ({ label: labels[key], value: key }))}
                onChange={value => setParams({ type: value })} />
            </div>
            <History key={kind} kind={kind} rows={data.history.filter(row => row.kind === kind)} />
          </section>
        </>
      )}
    </div>
  )
}
