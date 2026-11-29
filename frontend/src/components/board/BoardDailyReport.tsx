import { Card, Select, Table, Tag } from 'antd';
import { useState } from 'react';
import { ReloadOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import {
  useBoardReport,
  useBoardReports,
} from '../../hooks/useBoardData';
import { useIsMobile } from '../../hooks/useIsMobile';
import { COLORS } from '../../constants/colors';
import { LoadingState, EmptyState, ErrorState } from '../common/StatusStates';
import type { BoardReportGate } from '../../types';

const stageLabel = (stage: 'pre' | 'final') => (stage === 'final' ? '最终' : '预选');

const columns = [
  {
    title: '门槛',
    dataIndex: 'label',
    key: 'label',
    render: (v: string) => <span style={{ fontSize: 13, color: COLORS.textPrimary }}>{v}</span>,
  },
  {
    title: '本层剔除',
    dataIndex: 'removed',
    key: 'removed',
    width: 110,
    align: 'right' as const,
    render: (v: number) => {
      if (v < 0) {
        return <span style={{ color: COLORS.rise, fontWeight: 700 }}>+{-v}</span>;
      }
      return (
        <span
          style={{
            color: v > 0 ? COLORS.fall : COLORS.textMuted,
            fontWeight: v > 0 ? 700 : 400,
            fontVariantNumeric: 'tabular-nums',
          }}
        >
          {v > 0 ? `-${v}` : '0'}
        </span>
      );
    },
  },
  {
    title: '剩余',
    dataIndex: 'remaining',
    key: 'remaining',
    width: 100,
    align: 'right' as const,
    render: (v: number) => (
      <span style={{ color: COLORS.textSecondary, fontVariantNumeric: 'tabular-nums' }}>{v}</span>
    ),
  },
  {
    title: '留存率',
    key: 'keep',
    width: 150,
    render: (_: unknown, r: BoardReportGate, index: number) => {
      if (r.removed < 0) {
        return <span style={{ fontSize: 11, color: COLORS.textMuted }}>补入</span>;
      }
      const base = r.remaining + r.removed;
      const pct = base > 0 ? Math.round((r.remaining / base) * 100) : 0;
      return (
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <div
            style={{
              flex: 1,
              height: 4,
              background: 'var(--c-border)',
              borderRadius: 2,
              overflow: 'hidden',
            }}
          >
            <div
              style={{
                width: `${pct}%`,
                height: '100%',
                background: index === 0 || pct > 50 ? COLORS.chartBlue : COLORS.chartGold,
              }}
            />
          </div>
          <span style={{ fontSize: 11, color: COLORS.textMuted, width: 34, textAlign: 'right' }}>
            {pct}%
          </span>
        </div>
      );
    },
  },
];

/**
 * 「打板 → 每日报告」Tab —— 列出每日各道选股门槛剔除的股票数量
 */
export default function BoardDailyReport() {
  const isMobile = useIsMobile();
  const { data: reports, isLoading: listLoading, isError: listError, refetch } = useBoardReports();
  const [picked, setPicked] = useState<string | undefined>(undefined);

  const current = picked
    ? reports?.find((r) => `${r.date}|${r.stage}` === picked)
    : reports?.[0];
  const { data: report, isLoading, isError } = useBoardReport(current?.date, current?.stage ?? 'final');

  const options =
    reports?.map((r) => ({
      value: `${r.date}|${r.stage}`,
      label: `${r.date} → ${r.targetDate}（${stageLabel(r.stage)}）`,
    })) ?? [];

  const gates = (report?.gates ?? []).filter(
    (g) => !(report?.stage === 'pre' && g.key === 'open_pct'),
  );
  const passed = report?.passed ?? 0;
  const poolTotal = report?.poolTotal ?? 0;
  const candidateTotal = report?.candidateTotal ?? 0;

  return (
    <div>
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: isMobile ? 'flex-start' : 'center',
          marginBottom: isMobile ? 12 : 18,
          flexWrap: 'wrap',
          gap: 8,
        }}
      >
        <div>
          <div style={{ fontSize: isMobile ? 16 : 20, fontWeight: 700, color: COLORS.textPrimary, marginBottom: 4 }}>
            每日报告
          </div>
          <div style={{ fontSize: 12, color: COLORS.textMuted }}>
            {report && report.date
              ? `${report.date} 首板 → ${report.targetDate || report.date} ${stageLabel(report.stage)}｜涨停池 ${poolTotal} → 候选 ${candidateTotal} → 入选 ${passed}`
              : '每道门槛各剔除多少支股票'}
          </div>
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          {options.length > 0 && (
            <Select
              size={isMobile ? 'small' : 'middle'}
              style={{ minWidth: 210 }}
              value={picked ?? options[0].value}
              options={options}
              onChange={(v) => setPicked(v)}
            />
          )}
          <Button
            size={isMobile ? 'small' : 'middle'}
            icon={<ReloadOutlined />}
            onClick={() => refetch()}
            style={{ borderColor: COLORS.chartRed, color: COLORS.chartRed, background: 'rgba(255,77,79,0.08)' }}
          >
            刷新
          </Button>
        </div>
      </div>

      {listLoading || isLoading ? (
        <LoadingState height={280} tip="加载每日报告..." />
      ) : listError || isError ? (
        <ErrorState message="报告加载失败" onRetry={() => refetch()} />
      ) : options.length === 0 ? (
        <EmptyState description="暂无报告数据（服务端每交易日 20:00 预选、次日 09:30 最终计算后生成）" height={220} />
      ) : (
        <>
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: isMobile ? 'repeat(3, 1fr)' : 'repeat(3, 1fr)',
              gap: 10,
              marginBottom: 14,
            }}
          >
            {[
              ['涨停池', `${poolTotal}`, COLORS.textPrimary],
              ['候选池', `${candidateTotal}`, COLORS.chartBlue],
              ['最终入选', `${passed}`, COLORS.rise],
            ].map(([label, value, color]) => (
              <Card
                key={label}
                size="small"
                style={{ background: COLORS.bgCard, border: '1px solid var(--c-border)' }}
                styles={{ body: { padding: '10px 12px' } }}
              >
                <div style={{ fontSize: 11, color: COLORS.textMuted, marginBottom: 4 }}>{label}</div>
                <div style={{ fontSize: 20, fontWeight: 700, color }}>{value}</div>
              </Card>
            ))}
          </div>

          <Card
            size="small"
            title={
              <span style={{ fontSize: 13 }}>
                门槛漏斗
                <Tag color={report?.stage === 'final' ? 'red' : 'gold'} style={{ marginInlineStart: 8 }}>
                  {stageLabel(report?.stage ?? 'final')}
                </Tag>
              </span>
            }
            style={{ background: COLORS.bgCard, border: '1px solid var(--c-border)' }}
            styles={{ body: { padding: 0 } }}
          >
            <Table<BoardReportGate>
              rowKey="key"
              size="small"
              columns={columns}
              dataSource={gates}
              pagination={false}
              scroll={{ x: 620 }}
              locale={{ emptyText: '暂无门槛数据' }}
            />
          </Card>
        </>
      )}

      <div
        style={{
          marginTop: 16,
          padding: '12px 16px',
          background: COLORS.bgCard,
          borderRadius: 8,
          fontSize: 12,
          color: COLORS.textMuted,
          lineHeight: 1.8,
        }}
      >
        <strong style={{ color: COLORS.textSecondary }}>口径说明</strong>
        ：起点为当日涨停池（含全部板块）；「本层剔除」按选股顺序逐层累计（先被前一道门槛剔除的股票不会重复计入后续门槛），
        「剩余」为该门槛通过后的数量。「补入」= 全市场快照中收盘涨停、但未被东财涨停池收录的主板股票（仅当日计算可用）。
        「14:05 后首次触板」用分钟线最高价判定（与 QMT 触板口径一致）；预选不应用开盘涨幅与排序。
      </div>
    </div>
  );
}
