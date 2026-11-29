import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  fetchBoardPicks,
  fetchBoardDates,
  fetchBoardPreselection,
  fetchBoardBacktest,
  fetchBoardReport,
  fetchBoardReports,
  syncBoardPicks,
} from '../api/client';

// 「打板」默认视图（盘中为最终，其余为下一交易日预选）
export function useBoardPreselection() {
  return useQuery({
    queryKey: ['board', 'preselection'],
    queryFn: fetchBoardPreselection,
    staleTime: 60 * 1000,
  });
}

// 历史最终选股（按日期只读）
export function useBoardPicks(date?: string) {
  return useQuery({
    queryKey: ['board', 'picks', date ?? 'latest'],
    queryFn: () => fetchBoardPicks(date as string),
    enabled: !!date,
    staleTime: 5 * 60 * 1000,
  });
}

export function useBoardDates() {
  return useQuery({
    queryKey: ['board', 'dates'],
    queryFn: fetchBoardDates,
    staleTime: 5 * 60 * 1000,
  });
}

export function useSyncBoardPicks() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: syncBoardPicks,
    onSuccess: (result) => {
      queryClient.setQueryData(['board', 'preselection'], result);
      queryClient.invalidateQueries({ queryKey: ['board', 'dates'] });
      queryClient.invalidateQueries({ queryKey: ['board', 'picks'] });
      queryClient.invalidateQueries({ queryKey: ['board', 'backtest'] });
    },
  });
}

// 「打板 → 回测」：T+1/3/5/10 前向收益
export function useBoardBacktest(days: number) {
  return useQuery({
    queryKey: ['board', 'backtest', days],
    queryFn: () => fetchBoardBacktest(days),
    staleTime: 5 * 60 * 1000,
  });
}

// 「打板 → 每日报告」：各道门槛剔除数量
export function useBoardReports() {
  return useQuery({
    queryKey: ['board', 'reports'],
    queryFn: fetchBoardReports,
    staleTime: 2 * 60 * 1000,
  });
}

export function useBoardReport(date?: string, stage: 'pre' | 'final' = 'final') {
  return useQuery({
    queryKey: ['board', 'report', date ?? 'latest', stage],
    queryFn: () => fetchBoardReport(date ?? '', stage),
    staleTime: 2 * 60 * 1000,
  });
}
