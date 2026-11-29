"""
「打板」路由 —— 打板策略选股（预选 / 最终两阶段）

算法口径来自 QMT 打板策略（打板1）的选股层，只保留可用于日线复现的部分：
  1. 股票池：主板（600/601/603/605/000/001/002/003），剔除科创板 688、创业板
     300/301、北交所与 ST。
  2. 首板：涨停日当天涨停、前一交易日未涨停（连板数 = 1）。
     剔除首板日 14:05 之后才首次「触板」的股票（QMT「14:05 后触板」规则）：
     用东财 1 分钟 K 线最高价判断首次触板，分钟数据缺失时回退涨停池的「首次封板时间」。
  3. 剔除一字板（开盘与收盘均贴在涨停价）。
  4. 黑名单：首板日收盘偏离 MA20 > 30%；近 10 个交易日涨停次数 >= 4。
  5. 剔除：首板日实际换手率（成交量/流通股本）> 40% 且 当日龙虎榜净卖出（取交集）。

两阶段：
  - 预选（pre）：收盘后基于「当日首板」套用规则 1~5，给出下一交易日的预选池，
    不应用开盘涨幅过滤与排序（规则 6、7 需要次日开盘价，尚不可知）。
  - 最终（final）：次日 09:30 后基于「昨日首板」+ 当日开盘价，套用规则 1~7，
    开盘涨幅 ∈ [-10%, -4%)，并按开盘涨幅升序排名，第 1 名为策略首选。
    用户点击「重新计算」会立即触发最终计算；未点击时服务端 09:30 后自动计算。
    只有最终结果落库（SQLite），保留最近 10 个交易日。

说明：
  - 候选池 = 东财涨停池（主板、非 ST、连板数 = 1）∪ 全市场快照中收盘涨停但未进涨停池的
    主板股票（对应 QMT「实层口径 ∪ 涨停池」；快照仅对当日有效，历史日期只取涨停池）。
    换手率/龙虎榜任一数据缺失时一律保留（与 QMT 策略兜底口径一致）：
    akshare 未提供「自由流通股本」，分母回退为「已上市流通A股」，与流通换手率同口径。
  - 价格口径使用腾讯日线（不复权），对绝大多数交易日与 QMT 前复权判定一致。
"""
import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta
from statistics import median
from typing import List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter

import board_store
from models import (
    BoardPick,
    BoardStageResult,
    BoardBacktest,
    BoardBacktestStock,
    BoardReport,
    BoardReportGate,
    BoardReportSummary,
    BacktestStats,
)
from routers.screening import _fetch_hist_tencent, _HIST_CACHE
from routers.trend import _get_session_date, _get_universe

try:
    from zoneinfo import ZoneInfo

    _TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # 本地缺少 tzdata 时退回服务器本地时间
    _TZ = None

logger = logging.getLogger(__name__)
router = APIRouter()

# 主板前缀（与 QMT 策略 Cfg.MAIN_BOARD 一致）
MAIN_BOARD_PREFIX = ("600", "601", "603", "605", "000", "001", "002", "003")

# 算法阈值（与 QMT 策略 Cfg 对齐）
LIMIT_PCT_MAIN = 0.10
LIMIT_TOL = 0.001
YIZI_TOL = 0.001
BAN_HIGH_DEV_THR = 0.30
BAN_HIGH_DEV_N = 20
BAN_MANY_BOARDS_N = 10
BAN_MANY_BOARDS_THR = 4
BAN_LIMIT_TICK = 0.005
OPEN_PCT_MIN = -0.10
OPEN_PCT_MAX = -0.040
OPEN_PCT_TOL = 1e-6

# 首板日首次触板时间上限：14:05（QMT「14:05 后触板」规则）
FIRST_SEAL_MAX_MIN = 14 * 60 + 5
MIN_TOUCH_TTL = 6 * 3600      # 分钟线触板结果缓存
SPOT_TTL = 3600               # 全市场快照缓存，避免重复拉取（单次约 70 秒）

# 首板日「实际换手率 > 40% 且 龙虎榜净卖出」剔除（取交集，两条同时满足才剔除）
TURN_FILTER_ON = True
TURN_FILTER_THR = 40.0
LHB_CACHE_TTL = 3600          # 龙虎榜按日缓存 1 小时
FLOAT_CACHE_TTL = 24 * 3600   # 股本变动极少，按代码缓存 1 天

# 回测持有周期（T+1 / T+3 / T+5 / T+10）
BT_HORIZONS = (1, 3, 5, 10)
BT_CACHE_TTL = 60  # 秒（数据量小，短缓存即可，便于手动刷新看到最新结果）

# 每日报告：每道门槛的剔除统计（顺序即展示顺序）
GATE_KEYS = [
    ("st", "剔除 ST"),
    ("non_main", "剔除创业板 / 科创板 / 北交所"),
    ("not_first_pool", "剔除连板（连板数 > 1，非首板）"),
    ("no_data", "日线数据不足 / 停牌 / 当日无 K 线"),
    ("not_first_board", "首板复核不通过（T-1 未涨停或 T-2 已涨停）"),
    ("late_seal", "剔除 14:05 后首次触板"),
    ("yizi", "一字板"),
    ("ma20_dev", "收盘偏离 MA20 > 30%"),
    ("many_boards", "近 10 个交易日涨停 ≥ 4 次"),
    ("turn_lhb", "实际换手率 > 40% 且龙虎榜净卖出"),
    ("open_pct", "次日开盘涨幅不在 [-10%, -4%)"),
]
GATE_LABELS = dict(GATE_KEYS)
_stats_lock = threading.Lock()
_cal_cache: dict = {"ts": 0.0, "value": None}
_min_cache: dict = {}          # (code, date) -> (ts, 分钟数|None)
_spot_cache: dict = {"date": None, "ts": 0.0, "value": None}
CAL_TTL = 3600

# 交易时段（北京时间，分钟数）：09:30 开盘、15:00 收盘；20:00 自动计算次日预选
OPEN_TIME_MIN = 9 * 60 + 30
CLOSE_TIME_MIN = 15 * 60
PRE_AUTO_TIME_MIN = 20 * 60
AUTO_CHECK_INTERVAL = 60  # 秒

MAX_WORKERS = 20
PRE_CACHE_TTL = 60  # 预选结果短缓存，避免同一分钟内重复全量扫描

# 自动最终计算完成后标记日期，避免同一天重复扫描
_auto_finalized_date: Optional[str] = None
# 自动预选计算完成后标记日期，避免同一天重复扫描
_auto_pre_date: Optional[str] = None
_pre_cache: dict = {"key": None, "ts": 0.0, "value": None}
_lhb_cache: dict = {}    # 交易日 -> (ts, {代码: 龙虎榜净买额} / None)
_float_cache: dict = {}  # 代码 -> (ts, 流通股本(股) / None)


def _is_main_board(code: str) -> bool:
    return str(code)[:3] in MAIN_BOARD_PREFIX


def _new_stats() -> dict:
    return {k: 0 for k, _ in GATE_KEYS}


def _bump(stats: Optional[dict], key: str) -> None:
    """累加某道门槛的剔除数量（评估在多个线程中并发执行）。"""
    if stats is None:
        return
    with _stats_lock:
        stats[key] = stats.get(key, 0) + 1


def _is_st_name(name: str) -> bool:
    return "ST" in str(name).upper()


def _safe_int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _seal_minutes(v) -> Optional[int]:
    """解析涨停池「首次封板时间」（HHMMSS / HH:MM:SS）为分钟数；无法解析返回 None。"""
    if v is None:
        return None
    s = "".join(ch for ch in str(v).split(".")[0] if ch.isdigit())
    if len(s) != 6:
        return None
    hh, mm = int(s[:2]), int(s[2:4])
    if hh > 23 or mm > 59:
        return None
    return hh * 60 + mm


def _limit_up_price(base_close: float) -> float:
    if base_close <= 0:
        return 0.0
    return round(base_close * (1.0 + LIMIT_PCT_MAIN) + 1e-9, 2)


def _is_limit_up(close_px: float, base_close: float) -> bool:
    if close_px <= 0 or base_close <= 0:
        return False
    lu = _limit_up_price(base_close)
    return close_px >= lu * (1.0 - LIMIT_TOL)


def _is_limit_up_tick(close_px: float, base_close: float) -> bool:
    if close_px <= 0 or base_close <= 0:
        return False
    lu = _limit_up_price(base_close)
    return close_px >= lu - BAN_LIMIT_TICK - 1e-9


def _now_cn() -> datetime:
    return datetime.now(_TZ) if _TZ else datetime.now()


def _next_weekday(date_str: str) -> str:
    """下一交易日（仅跳过周末；法定节假日无法预知，按最近工作日估算）。"""
    d = datetime.strptime(date_str, "%Y-%m-%d").date()
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _fresh_session_date() -> str:
    """绕过 1 小时日线缓存，确保盘中能及时识别当日 K 线。"""
    _HIST_CACHE.pop("600000", None)
    return _get_session_date()


def _last_two_sessions() -> Optional[Tuple[str, str]]:
    """返回 (T-1, T) 两个交易日（以 600000 最后一根日线为最新交易日）。"""
    df = _fetch_hist_tencent("600000", days=8)
    if df is None or df.empty or len(df) < 2:
        return None
    dates = [str(x) for x in df["日期"].tolist()]
    return dates[-2], dates[-1]


def _trading_calendar() -> Optional[List[str]]:
    """交易日历（以 600000 日线日期为准），供「近 10 日涨停」按交易日对齐。"""
    now = time.time()
    if _cal_cache["value"] is not None and now - _cal_cache["ts"] < CAL_TTL:
        return _cal_cache["value"]
    df = _fetch_hist_tencent("600000", days=30)
    if df is None or df.empty or len(df) < BAN_MANY_BOARDS_N + 1:
        # 缓存里可能是短周期/失败状态，清掉后重试一次，避免整体回退到下标口径
        _HIST_CACHE.pop("600000", None)
        df = _fetch_hist_tencent("600000", days=30)
    if df is None or df.empty or len(df) < BAN_MANY_BOARDS_N + 1:
        return _cal_cache["value"]
    dates = [str(x) for x in df["日期"].tolist()]
    _cal_cache.update(ts=now, value=dates)
    return dates


def _first_touch_minute(code: str, date: str, limit_price: float) -> Optional[int]:
    """
    指定交易日首次触及涨停价的分钟数（如 846 表示 14:06）。

    与 QMT「14:05 后触板」口径一致：用东财 1 分钟 K 线的最高价判断「触板」，
    而不是涨停池的「首次封板（封住）时间」——很多股票 14:05 前触板、之后才封住。
    数据不可得返回 None，由调用方回退到涨停池的封板时间。
    """
    if limit_price <= 0:
        return None
    key = (code, date)
    now = time.time()
    hit = _min_cache.get(key)
    if hit is not None and now - hit[0] < MIN_TOUCH_TTL:
        return hit[1]

    minutes: Optional[int] = None
    try:
        import akshare as ak

        df = ak.stock_zh_a_hist_min_em(
            symbol=code,
            start_date=f"{date} 09:30:00",
            end_date=f"{date} 15:00:00",
            period="1",
            adjust="",
        )
        if df is not None and not df.empty:
            thresh = limit_price * (1.0 - YIZI_TOL)
            touched = df[df["最高"].astype(float) >= thresh]
            if not touched.empty:
                ts = str(touched.iloc[0]["时间"])   # 2026-11-27 10:53:00
                minutes = int(ts[11:13]) * 60 + int(ts[14:16])
    except Exception as e:
        logger.debug(f"打板：{code} {date} 分钟线获取失败 {e}")
    _min_cache[key] = (now, minutes)
    return minutes


def _spot_supplement(
    board_date: str, known: set, stats: Optional[dict] = None
) -> List[Tuple[str, str, Optional[str], Optional[int]]]:
    """
    补池：收盘涨停但未被东财涨停池收录的主板股票（对应 QMT 的「实层口径 ∪ 涨停池」）。

    全市场快照只能反映当前交易日，因此仅在 board_date 为今天时生效；
    补入的股票封板时间未知，后续由分钟线判断是否 14:05 后触板。
    """
    if board_date != _now_cn().strftime("%Y-%m-%d"):
        return []

    now = time.time()
    df = _spot_cache["value"]
    if df is None or _spot_cache["date"] != board_date or now - _spot_cache["ts"] > SPOT_TTL:
        try:
            import akshare as ak

            df = ak.stock_zh_a_spot_em()
            _spot_cache.update(date=board_date, ts=now, value=df)
        except Exception as e:
            logger.warning(f"打板：全市场快照获取失败，跳过补池 {e}")
            return []
    if df is None or getattr(df, "empty", True):
        return []

    extra: List[Tuple[str, str, Optional[str], Optional[int]]] = []
    for _, r in df.iterrows():
        code = str(r.get("代码", "")).strip().zfill(6)
        name = str(r.get("名称", "")).strip()
        if not code or code in known:
            continue
        if _is_st_name(name) or not _is_main_board(code):
            continue
        try:
            pct = float(r.get("涨跌幅", 0) or 0)
            amount = float(r.get("成交额", 0) or 0)
        except (TypeError, ValueError):
            continue
        # 停牌/退市股在快照里是 NaN 报价，用「成交额 > 0」剔除（写成 not(...) 以排除 NaN）
        if not (pct >= 9.8) or not (amount > 0):
            continue
        extra.append((code, name, None, None))
    if stats is not None:
        stats["supplement"] = len(extra)
    return extra


def _count_boards_by_calendar(
    close_map: dict, anchor_date: str, cal: Optional[List[str]]
) -> Optional[int]:
    """
    按交易日历统计「截至 anchor_date（含）的近 10 个交易日」涨停次数。

    停牌日不进 close_map，窗口仍按日历推进，不会因个别停牌把窗口整体错一格
    （与 QMT 派生版「按交易日历日期对齐」口径一致）。无法对齐时返回 None，由调用方回退。
    """
    n = BAN_MANY_BOARDS_N
    if not cal or anchor_date not in cal:
        return None
    idx = cal.index(anchor_date)
    if idx + 1 < n:
        return None
    count = 0
    for i in range(n):
        cur_day = cal[idx - n + 1 + i]
        prev_day = cal[idx - n + i]
        cur = close_map.get(cur_day)
        prv = close_map.get(prev_day)
        if not cur or not prv or cur <= 0 or prv <= 0:
            continue
        if (cur / prv - 1.0) > LIMIT_PCT_MAIN + 0.05:
            continue
        if _is_limit_up_tick(cur, prv):
            count += 1
    return count


def _count_boards_by_index(closes: List[float], start: int) -> int:
    """回退口径：按 bar 下标回溯 10 根（停牌会造成窗口错位）。"""
    count = 0
    for k in range(start, start + BAN_MANY_BOARDS_N):
        cur = closes[-1 - k]
        prv = closes[-2 - k]
        if cur <= 0 or prv <= 0:
            continue
        if (cur / prv - 1.0) > LIMIT_PCT_MAIN + 0.05:
            continue
        if _is_limit_up_tick(cur, prv):
            count += 1
    return count


def _market_phase() -> Tuple[str, str, bool]:
    """
    返回 (最新交易日, 今天, 是否处于「当日最终」窗口)。
    最终窗口：最新交易日 = 今天，且 09:30 <= 当前时间 < 15:00。
    其余时间展示下一交易日的预选。
    """
    now = _now_cn()
    today = now.strftime("%Y-%m-%d")
    hm = now.hour * 60 + now.minute
    session = _fresh_session_date()
    final_window = (session == today and OPEN_TIME_MIN <= hm < CLOSE_TIME_MIN)
    return session, today, final_window


def _get_candidate_pool(
    board_date: str, stats: Optional[dict] = None
) -> Optional[List[Tuple[str, str, Optional[str]]]]:
    """
    取指定交易日的涨停池，筛出主板首板（连板数 == 1）作为候选。
    同时剔除当日 14:05 之后才首次封板的股票。
    传入 stats 时会累计各层剔除数量（供每日报告展示）。
    数据源异常返回 None，由调用方决定是否回退全市场扫描。
    """
    try:
        import akshare as ak

        df = ak.stock_zt_pool_em(date=str(board_date).replace("-", ""))
    except Exception as e:
        logger.warning(f"打板：涨停池获取失败 {board_date}: {e}")
        return None
    if df is None or df.empty:
        return None

    pool: List[Tuple[str, str, Optional[str], Optional[int]]] = []
    if stats is not None:
        stats["zt_total"] = len(df)
    known = {str(r.get("代码", "")).strip().zfill(6) for _, r in df.iterrows()}
    for _, r in df.iterrows():
        code = str(r.get("代码", "")).strip().zfill(6)
        name = str(r.get("名称", "")).strip()
        if not code:
            continue
        if _is_st_name(name):
            _bump(stats, "st")
            continue
        if not _is_main_board(code):
            _bump(stats, "non_main")
            continue
        if _safe_int(r.get("连板数", 0)) != 1:
            _bump(stats, "not_first_pool")
            continue
        industry = str(r.get("所属行业", "") or "").strip() or None
        # 涨停池的「首次封板时间」仅作兜底，14:05 判定在评估阶段用分钟线触板时间
        pool.append((code, name, industry, _seal_minutes(r.get("首次封板时间"))))

    pool.extend(_spot_supplement(board_date, known, stats))
    if stats is not None:
        stats["candidate_total"] = len(pool)
    return pool


def _full_market_pool() -> List[Tuple[str, str, Optional[str], Optional[int]]]:
    """回退：用全市场股票池（已剔除创业板/科创板/ST），只保留主板。"""
    return [
        (code, name, None, None)
        for code, name in _get_universe()
        if _is_main_board(code) and not _is_st_name(name)
    ]


def _fetch_hist_full(code: str, days: int = 30):
    """取足够长的日线；若缓存里只有短周期数据（如交易日判定用的 5 日），清缓存重取。"""
    need = BAN_HIGH_DEV_N + 1
    df = _fetch_hist_tencent(code, days=days)
    if df is not None and len(df) >= need:
        return df
    _HIST_CACHE.pop(code, None)
    return _fetch_hist_tencent(code, days=days)


def _get_lhb_net(date: str) -> Optional[dict]:
    """
    指定交易日的龙虎榜「净买额」（元），返回 {代码: 净额}；未上榜的股票不在字典中。

    同一只股票当日可能因多个上榜原因出现多行，这里取「龙虎榜成交额」最大的那条，
    避免同一份席位数据被重复计入。整日数据取不到时返回 None（调用方按「数据缺失不剔除」处理）。
    """
    now = time.time()
    cached = _lhb_cache.get(date)
    if cached and now - cached[0] < LHB_CACHE_TTL:
        return cached[1]

    d = str(date).replace("-", "")
    try:
        import akshare as ak

        df = ak.stock_lhb_detail_em(start_date=d, end_date=d)
    except Exception as e:
        logger.warning(f"打板：龙虎榜获取失败 {date}: {e}")
        _lhb_cache[date] = (now, None)
        return None

    if df is None or df.empty:
        _lhb_cache[date] = (now, None)
        return None

    nets: dict = {}
    amounts: dict = {}
    for _, r in df.iterrows():
        code = str(r.get("代码", "")).strip().zfill(6)
        try:
            net = float(r.get("龙虎榜净买额"))
        except (TypeError, ValueError):
            continue
        if net != net:  # NaN
            continue
        try:
            amt = float(r.get("龙虎榜成交额") or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if code not in nets or amt > amounts.get(code, -1.0):
            nets[code] = net
            amounts[code] = amt
    _lhb_cache[date] = (now, nets)
    return nets


def _float_shares(code: str) -> Optional[float]:
    """
    首板日流通股本（股）。

    akshare 未提供「自由流通股本」数据源，这里回退到「已上市流通A股」口径，
    与 QMT 策略中「自由流通股本取不到时回退流通口径」的兜底逻辑一致。
    """
    now = time.time()
    cached = _float_cache.get(code)
    if cached and now - cached[0] < FLOAT_CACHE_TTL:
        return cached[1]

    shares = None
    try:
        import akshare as ak

        df = ak.stock_zh_a_gbjg_em(symbol=code)
        if df is not None and not df.empty and "已上市流通A股" in df.columns:
            sub = df.copy()
            if "变更日期" in sub.columns:
                sub = sub.sort_values("变更日期")
            vals = sub["已上市流通A股"].dropna()
            if len(vals):
                shares = float(vals.iloc[-1])
    except Exception as e:
        logger.debug(f"打板：流通股本获取失败 {code}: {e}")

    _float_cache[code] = (now, shares)
    return shares


def _reject_high_turn_net_sell(code: str, vol_lots: float, lhb: Optional[dict]) -> bool:
    """
    剔除条件（取交集）：首板日实际换手率 > 40% 且 龙虎榜净卖出。

    实际换手率 = 成交量 / 流通股本（腾讯日线成交量单位为「手」，1 手 = 100 股）。
    数据缺失时一律保留：未上龙虎榜 / 净买入 / 换手率或股本取不到，都不剔除。
    """
    if not TURN_FILTER_ON or lhb is None:
        return False
    net = lhb.get(code)
    if net is None or net >= 0:
        return False
    shares = _float_shares(code)
    if not shares or shares <= 0 or not vol_lots or vol_lots <= 0:
        return False
    turn = vol_lots * 100.0 / shares * 100.0
    if turn > TURN_FILTER_THR + 1e-9:
        logger.info(
            f"打板：剔除 {code}（换手率 {turn:.1f}% > {TURN_FILTER_THR:.0f}%，"
            f"龙虎榜净卖出 {net / 1e8:.2f} 亿）"
        )
        return True
    return False


def _evaluate_final(
    code: str,
    name: str,
    industry: Optional[str],
    t_date: str,
    seal_min: Optional[int] = None,
    lhb: Optional[dict] = None,
    stats: Optional[dict] = None,
) -> Optional[dict]:
    """最终口径：首板日 = T-1，按 T 日开盘涨幅筛选。"""
    df = _fetch_hist_full(code)
    if df is None or df.empty or len(df) < BAN_HIGH_DEV_N + 1:
        _bump(stats, "no_data")
        return None

    dates = [str(x) for x in df["日期"].tolist()]
    # 当日无 K 线（停牌/未开盘）直接跳过
    if dates[-1] != t_date:
        _bump(stats, "no_data")
        return None

    closes = [float(x) for x in df["收盘"].tolist()]
    opens = [float(x) for x in df["开盘"].tolist()]
    volumes = [float(x) for x in df["成交量"].tolist()]

    c_t1 = closes[-2]   # T-1 收盘（首板日）
    c_t2 = closes[-3]   # T-2 收盘
    c_t3 = closes[-4]   # T-3 收盘
    if c_t1 <= 0 or c_t2 <= 0 or c_t3 <= 0:
        _bump(stats, "no_data")
        return None

    # 1) 昨日首板：T-1 涨停，T-2 未涨停
    if not _is_limit_up(c_t1, c_t2) or _is_limit_up(c_t2, c_t3):
        _bump(stats, "not_first_board")
        return None

    # 2) 剔除昨日一字板（开盘、收盘双封）
    lu_t1 = _limit_up_price(c_t2)
    o_t1 = opens[-2]
    if lu_t1 > 0 and o_t1 >= lu_t1 * (1.0 - YIZI_TOL) and c_t1 >= lu_t1 * (1.0 - YIZI_TOL):
        _bump(stats, "yizi")
        return None

    # 2.5) 剔除首板日 14:05 后首次触板（分钟线优先，缺失时用涨停池封板时间兜底）
    touch = _first_touch_minute(code, dates[-2], lu_t1)
    if touch is None:
        touch = seal_min
    if touch is not None and touch >= FIRST_SEAL_MAX_MIN:
        _bump(stats, "late_seal")
        return None

    # 3) 黑名单 1：T-1 收盘偏离 MA20 超过 30%
    ma20 = sum(closes[-(BAN_HIGH_DEV_N + 1):-1]) / float(BAN_HIGH_DEV_N)
    if ma20 > 0 and c_t1 / ma20 - 1.0 > BAN_HIGH_DEV_THR + 1e-9:
        _bump(stats, "ma20_dev")
        return None

    # 4) 黑名单 2：近 10 个交易日（截至 T-1）涨停次数 >= 4（按交易日历对齐）
    close_map = dict(zip(dates, closes))
    boards = _count_boards_by_calendar(close_map, dates[-2], _trading_calendar())
    if boards is None:
        boards = _count_boards_by_index(closes, start=1)
    if boards >= BAN_MANY_BOARDS_THR:
        _bump(stats, "many_boards")
        return None

    # 5) 剔除：首板日（T-1）实际换手率 > 40% 且 龙虎榜净卖出
    if _reject_high_turn_net_sell(code, volumes[-2], lhb):
        _bump(stats, "turn_lhb")
        return None

    # 6) 今日开盘涨幅区间 [-10%, -4%)
    o_t = opens[-1]
    if o_t <= 0:
        _bump(stats, "no_data")
        return None
    open_pct = o_t / c_t1 - 1.0
    if open_pct < OPEN_PCT_MIN - OPEN_PCT_TOL:
        _bump(stats, "open_pct")
        return None
    if open_pct >= OPEN_PCT_MAX - OPEN_PCT_TOL:
        _bump(stats, "open_pct")
        return None

    change_pct = closes[-1] / c_t1 - 1.0 if c_t1 > 0 else 0.0
    return {
        "code": code,
        "name": name,
        "industry": industry,
        "open_pct": round(open_pct * 100, 2),
        "price": round(o_t, 2),
        "close": round(closes[-1], 2) if closes[-1] > 0 else None,
        "prev_close": round(c_t1, 2),
        "change_pct": round(change_pct * 100, 2),
        "volume": volumes[-1] if volumes else None,
        "limit_up_date": dates[-2],
    }


def _evaluate_pre(
    code: str,
    name: str,
    industry: Optional[str],
    t_date: str,
    seal_min: Optional[int] = None,
    lhb: Optional[dict] = None,
    stats: Optional[dict] = None,
) -> Optional[dict]:
    """预选口径：首板日 = t_date（最新交易日），只套用规则 1~5，不应用开盘涨幅与排序。"""
    df = _fetch_hist_full(code)
    if df is None or df.empty or len(df) < BAN_HIGH_DEV_N + 1:
        _bump(stats, "no_data")
        return None

    dates = [str(x) for x in df["日期"].tolist()]
    closes = [float(x) for x in df["收盘"].tolist()]
    opens = [float(x) for x in df["开盘"].tolist()]
    volumes = [float(x) for x in df["成交量"].tolist()]

    # 若日线已包含 t_date 之后的 K 线（如开盘前拿到了当日占位 K 线），回溯截断
    if dates[-1] > t_date:
        cut = sum(1 for d in dates if d <= t_date)
        if cut < BAN_HIGH_DEV_N + 1:
            _bump(stats, "no_data")
            return None
        dates, closes, opens, volumes = dates[:cut], closes[:cut], opens[:cut], volumes[:cut]
    if dates[-1] != t_date:
        _bump(stats, "no_data")
        return None

    c_t = closes[-1]    # T 收盘（首板日）
    c_t1 = closes[-2]   # T-1 收盘
    c_t2 = closes[-3]   # T-2 收盘
    if c_t <= 0 or c_t1 <= 0 or c_t2 <= 0:
        _bump(stats, "no_data")
        return None

    # 1) 首板：T 涨停，T-1 未涨停
    if not _is_limit_up(c_t, c_t1) or _is_limit_up(c_t1, c_t2):
        _bump(stats, "not_first_board")
        return None

    # 2) 剔除一字板（T 开盘、收盘双封）
    lu_t = _limit_up_price(c_t1)
    if lu_t > 0 and opens[-1] >= lu_t * (1.0 - YIZI_TOL) and c_t >= lu_t * (1.0 - YIZI_TOL):
        _bump(stats, "yizi")
        return None

    # 2.5) 剔除首板日 14:05 后首次触板（分钟线优先，缺失时用涨停池封板时间兜底）
    touch = _first_touch_minute(code, t_date, lu_t)
    if touch is None:
        touch = seal_min
    if touch is not None and touch >= FIRST_SEAL_MAX_MIN:
        _bump(stats, "late_seal")
        return None

    # 3) 黑名单 1：T 收盘偏离 MA20 超过 30%
    ma20 = sum(closes[-(BAN_HIGH_DEV_N + 1):-1]) / float(BAN_HIGH_DEV_N)
    if ma20 > 0 and c_t / ma20 - 1.0 > BAN_HIGH_DEV_THR + 1e-9:
        _bump(stats, "ma20_dev")
        return None

    # 4) 黑名单 2：近 10 个交易日（截至 T）涨停次数 >= 4（按交易日历对齐）
    close_map = dict(zip(dates, closes))
    boards = _count_boards_by_calendar(close_map, dates[-1], _trading_calendar())
    if boards is None:
        boards = _count_boards_by_index(closes, start=0)
    if boards >= BAN_MANY_BOARDS_THR:
        _bump(stats, "many_boards")
        return None

    # 5) 剔除：首板日（T）实际换手率 > 40% 且 龙虎榜净卖出
    if _reject_high_turn_net_sell(code, volumes[-1], lhb):
        _bump(stats, "turn_lhb")
        return None

    change_pct = c_t / c_t1 - 1.0 if c_t1 > 0 else 0.0
    return {
        "code": code,
        "name": name,
        "industry": industry,
        "open_pct": None,
        "price": None,
        "close": round(c_t, 2),
        "prev_close": round(c_t1, 2),
        "change_pct": round(change_pct * 100, 2),
        "volume": volumes[-1] if volumes else None,
        "limit_up_date": dates[-1],
    }


def _batch_evaluate(
    cands: List[Tuple[str, str, Optional[str], Optional[int]]],
    t_date: str,
    mode: str,
    lhb: Optional[dict] = None,
    stats: Optional[dict] = None,
) -> List[dict]:
    results: List[dict] = []
    if not cands:
        return results
    fn = _evaluate_pre if mode == "pre" else _evaluate_final
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futs = {}
        for code, name, industry, seal_min in cands:
            fut = pool.submit(fn, code, name, industry, t_date, seal_min, lhb, stats)
            futs[fut] = code
        for fut in futs:
            try:
                m = fut.result()
                if m:
                    results.append(m)
            except Exception as e:
                logger.debug(f"打板评估失败 {futs[fut]}: {e}")
    return results


def _compute_board_picks() -> Optional[Tuple[str, List[BoardPick]]]:
    """最终选股：最新交易日 T 的最终结果。返回 (选股日, 结果)；无法确定交易日返回 None。"""
    sessions = _last_two_sessions()
    if not sessions:
        return None
    t1_date, t_date = sessions

    stats = _new_stats()
    pool = _get_candidate_pool(t1_date, stats)
    if pool is None:
        logger.info("打板：涨停池不可用，回退全市场扫描")
        stats = _new_stats()
        pool = _full_market_pool()
        stats["zt_total"] = len(pool)
        stats["candidate_total"] = len(pool)

    # 预热交易日历：避免并发评估时取不到日历而回退到「按 K 线下标」的旧口径
    _trading_calendar()
    matches = _batch_evaluate(
        pool, t_date, mode="final", lhb=_get_lhb_net(t1_date), stats=stats
    )
    matches.sort(key=lambda m: m["open_pct"])
    _save_report(
        date=t1_date,
        target_date=t_date,
        stage="final",
        stats=stats,
        passed=len(matches),
    )

    picks: List[BoardPick] = []
    for i, m in enumerate(matches, start=1):
        desc = (
            f"{m['limit_up_date']} 首板涨停；今日开盘涨幅 {m['open_pct']:+.2f}%；"
            f"按开盘涨幅升序排名第 {i} 名"
        )
        if i == 1:
            desc += "（策略首选）"
        picks.append(
            BoardPick(
                date=t_date,
                stage="final",
                code=m["code"],
                name=m["name"],
                rank=i,
                is_top=(i == 1),
                open_pct=m["open_pct"],
                price=m["price"],
                close=m["close"],
                prev_close=m["prev_close"],
                change_pct=m["change_pct"],
                volume=m["volume"],
                industry=m["industry"],
                limit_up_date=m["limit_up_date"],
                description=desc,
            )
        )
    return t_date, picks


def _compute_pre_picks(force: bool = False) -> Optional[Tuple[str, str, List[BoardPick]]]:
    """
    预选：基于最新交易日 T 的首板，套用规则 1~5，给出下一交易日的预选池。
    返回 (下一交易日, T, 结果)。

    结果优先取内存缓存，其次取收盘后落库的预选快照；只有两者都没有（或 20:00 计算时
    当日龙虎榜尚未发布、现已可用）才会重新扫描。
    """
    sessions = _last_two_sessions()
    if not sessions:
        return None
    t1_date, t_date = sessions

    now_dt = _now_cn()
    hm = now_dt.hour * 60 + now_dt.minute
    # 开盘前若已出现今日占位 K 线，预选应基于上一交易日首板
    source_date = t1_date if (t_date == now_dt.strftime("%Y-%m-%d") and hm < OPEN_TIME_MIN) else t_date

    now = time.time()
    if (
        not force
        and _pre_cache["key"] == source_date
        and _pre_cache["value"] is not None
        and now - _pre_cache["ts"] < PRE_CACHE_TTL
    ):
        return _pre_cache["value"]

    # 收盘后落库的预选快照：直接复用，避免重复全市场扫描
    if not force:
        saved = board_store.load_pre(source_date)
        if saved is not None:
            target_date, picks, lhb_ready = saved
            if lhb_ready or _get_lhb_net(source_date) is None:
                result = (target_date, source_date, picks)
                _pre_cache.update(key=source_date, ts=now, value=result)
                return result
            logger.info(f"打板预选：{source_date} 龙虎榜已发布，重新计算以应用换手率/净卖出过滤")

    stats = _new_stats()
    pool = _get_candidate_pool(source_date, stats)
    if pool is None:
        logger.info("打板预选：涨停池不可用，回退全市场扫描")
        stats = _new_stats()
        pool = _full_market_pool()
        stats["zt_total"] = len(pool)
        stats["candidate_total"] = len(pool)

    lhb = _get_lhb_net(source_date)
    # 预热交易日历：避免并发评估时取不到日历而回退到「按 K 线下标」的旧口径
    _trading_calendar()
    matches = _batch_evaluate(
        pool, source_date, mode="pre", lhb=lhb, stats=stats
    )
    # 规则 6（按开盘涨幅排序）不应用于预选，这里按代码稳定排序便于展示
    matches.sort(key=lambda m: m["code"])
    if not matches and pool:
        logger.warning(
            f"打板预选：{source_date} 候选 {len(pool)} 只全部被过滤，"
            f"门槛命中 {stats}"
        )

    target_date = _next_weekday(source_date)
    picks: List[BoardPick] = []
    for i, m in enumerate(matches, start=1):
        picks.append(
            BoardPick(
                date=target_date,
                stage="pre",
                code=m["code"],
                name=m["name"],
                rank=i,
                is_top=False,
                open_pct=None,
                price=None,
                close=m["close"],
                prev_close=m["prev_close"],
                change_pct=m["change_pct"],
                volume=m["volume"],
                industry=m["industry"],
                limit_up_date=m["limit_up_date"],
                description=(
                    f"{m['limit_up_date']} 首板涨停；预选未应用次日开盘涨幅过滤，"
                    f"待 {target_date} 09:30 后自动确认"
                ),
            )
        )
    result = (target_date, source_date, picks)
    _pre_cache.update(key=source_date, ts=now, value=result)
    _save_report(
        date=source_date,
        target_date=target_date,
        stage="pre",
        stats=stats,
        passed=len(matches),
    )
    # 已收盘或针对历史交易日的计算：落库预选快照，保证「选股」与「每日报告」口径一致
    today = now_dt.strftime("%Y-%m-%d")
    if hm >= CLOSE_TIME_MIN or source_date < today:
        board_store.save_pre(source_date, target_date, picks, lhb_ready=lhb is not None)
    return result


def _save_report(
    date: str,
    target_date: str,
    stage: str,
    stats: dict,
    passed: int,
) -> None:
    """把本次计算的各道门槛剔除数量落库，供「每日报告」页签展示。"""
    pool_total = int(stats.get("zt_total", 0))
    candidate_total = int(stats.get("candidate_total", pool_total))
    supplement = int(stats.get("supplement", 0))
    gates: List[BoardReportGate] = []
    remaining = pool_total
    for key, label in GATE_KEYS:
        if key == "no_data" and supplement > 0:
            # 补池（收盘涨停但未进涨停池）属于「加回」，放在评估门槛之前展示
            remaining += supplement
            gates.append(
                BoardReportGate(
                    key="supplement",
                    label="补入：收盘涨停但未进东财涨停池",
                    removed=-supplement,
                    remaining=remaining,
                )
            )
        removed = int(stats.get(key, 0))
        remaining = max(0, remaining - removed)
        gates.append(
            BoardReportGate(key=key, label=label, removed=removed, remaining=remaining)
        )
    report = BoardReport(
        date=date,
        target_date=target_date,
        stage=stage,
        pool_total=pool_total,
        candidate_total=candidate_total,
        passed=passed,
        gates=gates,
        generated_at=_now_cn().strftime("%Y-%m-%d %H:%M:%S"),
    )
    board_store.save_report(date, stage, report.model_dump())


def _auto_precompute_if_due() -> None:
    """交易日 20:00 后自动计算下一交易日预选并落库（每天最多一次）。"""
    global _auto_pre_date

    now = _now_cn()
    hm = now.hour * 60 + now.minute
    today = now.strftime("%Y-%m-%d")
    if now.weekday() >= 5 or hm < PRE_AUTO_TIME_MIN:
        return
    if _auto_pre_date == today:
        return
    # 当日行情未更新（非交易日或数据源延迟）时不做计算
    if _fresh_session_date() != today:
        return

    result = _compute_pre_picks(force=True)
    if result is None:
        return
    target_date, source_date, picks = result
    _auto_pre_date = today
    logger.info(
        f"打板：20:00 后自动完成 {source_date} 预选，"
        f"下一交易日 {target_date} 共 {len(picks)} 只"
    )


async def auto_pre_loop() -> None:
    """后台任务：每隔 60 秒检查是否到达预选自动计算时间（20:00）。"""
    while True:
        try:
            await asyncio.to_thread(_auto_precompute_if_due)
        except Exception as e:
            logger.warning(f"打板预选自动计算异常: {e}")
        await asyncio.sleep(AUTO_CHECK_INTERVAL)


def _auto_finalize_if_due() -> None:
    """09:30 后自动完成当日最终计算并落库（每天最多一次）。"""
    global _auto_finalized_date

    now = _now_cn()
    hm = now.hour * 60 + now.minute
    # 只在交易时段附近做网络检查，避免全天无谓请求
    if now.weekday() >= 5 or not (OPEN_TIME_MIN - 5 <= hm <= CLOSE_TIME_MIN + 5):
        return
    if _auto_finalized_date == now.strftime("%Y-%m-%d"):
        return

    _session, today, final_window = _market_phase()
    if not final_window:
        return
    if _auto_finalized_date == today:
        return
    if board_store.has_snapshot(today):
        _auto_finalized_date = today
        return

    computed = _compute_board_picks()
    if computed is None:
        return
    trade_date, picks = computed
    board_store.save_snapshot(trade_date, picks)
    _auto_finalized_date = trade_date
    logger.info(f"打板：09:30 后自动完成 {trade_date} 最终选股，{len(picks)} 只")


async def auto_final_loop() -> None:
    """后台任务：每隔 60 秒检查是否到达最终计算时间。"""
    while True:
        try:
            await asyncio.to_thread(_auto_finalize_if_due)
        except Exception as e:
            logger.warning(f"打板自动计算异常: {e}")
        await asyncio.sleep(AUTO_CHECK_INTERVAL)


# ---------------------------------------------------------------------------
# 回测：对每日最终选出的每只股票做 T+1 / T+3 / T+5 / T+10 前向收益
# ---------------------------------------------------------------------------
_bt_cache: dict = {"key": None, "ts": 0.0, "value": None}


def _fetch_hist_bt(code: str):
    """回测用日线：需要覆盖选股日之后至少 10 个交易日。"""
    df = _fetch_hist_tencent(code, days=60)
    if df is None or len(df) < 20:
        _HIST_CACHE.pop(code, None)
        df = _fetch_hist_tencent(code, days=60)
    return df


def _forward_returns(df, date: str, entry: float) -> dict:
    """T 日开盘买入，T+h 收盘卖出（h 为 date 之后的第 h 个交易日）的收益 %。"""
    if entry <= 0:
        return {}
    dates = [str(x) for x in df["日期"].tolist()]
    if date not in dates:
        return {}
    i = dates.index(date)
    closes = [float(x) for x in df["收盘"].tolist()]
    out = {}
    for h in BT_HORIZONS:
        j = i + h
        out[h] = round((closes[j] / entry - 1) * 100, 2) if j < len(closes) else None
    return out


def _bt_agg(horizon: int, rets: List[float]) -> BacktestStats:
    n = len(rets)
    if n == 0:
        return BacktestStats(horizon=horizon, samples=0)
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    avg_win = sum(wins) / len(wins) if wins else None
    avg_loss = sum(losses) / len(losses) if losses else None
    win_rate = len(wins) / n * 100
    profit_factor = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else None
    payoff = (avg_win / abs(avg_loss)) if (avg_win is not None and avg_loss) else None
    expectancy = (win_rate / 100) * (avg_win or 0.0) + (1 - win_rate / 100) * (avg_loss or 0.0)
    return BacktestStats(
        horizon=horizon,
        samples=n,
        win_rate=round(win_rate, 1),
        avg_ret=round(sum(rets) / n, 2),
        median_ret=round(median(rets), 2),
        avg_win=round(avg_win, 2) if avg_win is not None else None,
        avg_loss=round(avg_loss, 2) if avg_loss is not None else None,
        payoff_ratio=round(payoff, 2) if payoff is not None else None,
        profit_factor=round(profit_factor, 2) if profit_factor is not None else None,
        expectancy=round(expectancy, 2),
        best=round(max(rets), 2),
        worst=round(min(rets), 2),
    )


def run_board_backtest(days: int = 10) -> BoardBacktest:
    """对最近的最终快照逐票回测；只读本地快照，不触发全市场扫描。"""
    days = max(1, min(board_store.KEEP_DAYS, int(days or board_store.KEEP_DAYS)))
    now = time.time()
    cached = _bt_cache["value"]
    if cached is not None and _bt_cache["key"] == days and now - _bt_cache["ts"] < BT_CACHE_TTL:
        return cached

    dates = sorted(board_store.list_dates(limit=days))
    if not dates:
        return BoardBacktest(
            generated_at=_now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            horizons=list(BT_HORIZONS),
            note="本地暂无最终选股快照，无法回测",
        )

    snapshots = {d: board_store.load_snapshot(d) for d in dates}
    codes = {p.code for picks in snapshots.values() for p in picks}

    hist = {}
    if codes:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futs = {pool.submit(_fetch_hist_bt, c): c for c in codes}
            for fut in futs:
                try:
                    hist[futs[fut]] = fut.result()
                except Exception as e:
                    logger.debug(f"回测日线获取失败 {futs[fut]}: {e}")
                    hist[futs[fut]] = None

    stocks: List[BoardBacktestStock] = []
    for d in dates:
        for p in snapshots[d]:
            df = hist.get(p.code)
            entry = p.price
            rets = {}
            if df is not None and not df.empty:
                row = df[df["日期"].astype(str) == d]
                if not row.empty:
                    entry = float(row["开盘"].iloc[0])
                rets = _forward_returns(df, d, entry or 0.0)
            stocks.append(
                BoardBacktestStock(
                    date=d,
                    code=p.code,
                    name=p.name,
                    industry=p.industry,
                    is_top=p.is_top,
                    open_pct=p.open_pct,
                    entry=round(entry, 2) if entry else None,
                    ret1=rets.get(1),
                    ret3=rets.get(3),
                    ret5=rets.get(5),
                    ret10=rets.get(10),
                )
            )

    stats = [
        _bt_agg(h, [getattr(s, f"ret{h}") for s in stocks if getattr(s, f"ret{h}") is not None])
        for h in BT_HORIZONS
    ]

    result = BoardBacktest(
        generated_at=_now_cn().strftime("%Y-%m-%d %H:%M:%S"),
        date_from=dates[0],
        date_to=dates[-1],
        sessions=len(dates),
        pick_total=len(stocks),
        horizons=list(BT_HORIZONS),
        stats=stats,
        stocks=stocks,
        note=(
            "回测基于本地每日最终选股快照 + 腾讯日线：T 日开盘买入（策略入场价），"
            "T+h 收盘卖出（h=1/3/5/10 表示 T 之后的第 h 个交易日）。收益未计手续费与滑点；"
            "T+10 等较长周期需要足够的后续交易日，越近的选股日样本越少。"
        ),
    )
    _bt_cache.update(key=days, ts=now, value=result)
    return result


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

def _stage_result(stage: str, target: str, source: str, picks: List[BoardPick]) -> BoardStageResult:
    return BoardStageResult(
        stage=stage, target_date=target, source_date=source, picks=picks
    )


@router.get("/preselection", response_model=BoardStageResult)
async def get_board_preselection():
    """
    默认视图：
    - 盘中 09:30~15:00（当日 K 线已生成）：返回当日最终选股（规则 1~6）。
    - 其余时间（开盘前 / 收盘后 / 非交易日）：返回下一交易日的预选（规则 1~4）。
    """
    session, today, final_window = _market_phase()

    if final_window:
        if board_store.has_snapshot(today):
            return _stage_result("final", today, today, board_store.load_snapshot(today))
        computed = _compute_board_picks()
        if computed:
            trade_date, picks = computed
            board_store.save_snapshot(trade_date, picks)
            return _stage_result("final", trade_date, trade_date, picks)
        return _stage_result("final", today, today, [])

    computed_pre = _compute_pre_picks()
    if computed_pre is None:
        return _stage_result("pre", _next_weekday(session), session, [])
    target_date, source_date, picks = computed_pre
    return _stage_result("pre", target_date, source_date, picks)


@router.get("/candidates", response_model=List[BoardPick])
async def get_board_candidates(date: Optional[str] = None):
    """
    历史最终选股。

    - 传 date=YYYY-MM-DD：只读历史快照，不触发扫描。
    - 不传 date：取数据库中最新的最终快照；没有则按当日最终计算并落库。
    """
    if date:
        return board_store.load_snapshot(date)

    session = _get_session_date()
    if board_store.has_snapshot(session):
        return board_store.load_snapshot(session)

    computed = _compute_board_picks()
    if computed is None:
        return []
    trade_date, picks = computed
    board_store.save_snapshot(trade_date, picks)
    return picks


@router.post("/sync", response_model=BoardStageResult)
async def sync_board_candidates():
    """
    手动重新计算。
    - 盘中：立即按规则 1~6 计算当日最终结果并覆盖落库。
    - 非盘中：重新计算下一交易日的预选（不应用规则 5、6，不落库）。
    """
    session, today, final_window = _market_phase()

    if final_window:
        computed = _compute_board_picks()
        if computed:
            trade_date, picks = computed
            board_store.save_snapshot(trade_date, picks)
            return _stage_result("final", trade_date, trade_date, picks)
        return _stage_result("final", today, today, [])

    computed_pre = _compute_pre_picks(force=True)
    if computed_pre is None:
        return _stage_result("pre", _next_weekday(session), session, [])
    target_date, source_date, picks = computed_pre
    return _stage_result("pre", target_date, source_date, picks)


@router.get("/dates", response_model=List[str])
async def get_board_dates():
    """最近 10 个有最终快照的交易日（倒序）。"""
    return board_store.list_dates(limit=board_store.KEEP_DAYS)


@router.get("/reports", response_model=List[BoardReportSummary])
async def get_board_reports():
    """每日报告摘要列表（最近 10 个首板日），供前端下拉选择。"""
    return [BoardReportSummary(**d) for d in board_store.list_reports()]


@router.get("/report", response_model=BoardReport)
async def get_board_report(date: Optional[str] = None, stage: str = "final"):
    """
    「每日报告」：某首板日每道门槛剔除的股票数量。

    - 不传 date：取已有报告中最新的一条（优先所请求的阶段）。
    - 只读已落库的报告，不触发扫描；无记录时返回空门槛列表。
    """
    summaries = board_store.list_reports()
    if not summaries:
        return BoardReport(
            date=date or "", target_date="", stage=stage, gates=[],
            generated_at="",
        )

    if date:
        chosen = next(
            (s for s in summaries if s["date"] == date and s["stage"] == stage),
            next((s for s in summaries if s["date"] == date), None),
        )
    else:
        chosen = next((s for s in summaries if s["stage"] == stage), summaries[0])

    if chosen is None:
        return BoardReport(
            date=date or "", target_date="", stage=stage, gates=[], generated_at="",
        )

    payload = board_store.load_report(chosen["date"], chosen["stage"])
    if payload is None:
        return BoardReport(
            date=chosen["date"], target_date=chosen["target_date"],
            stage=chosen["stage"], gates=[], generated_at="",
        )
    return BoardReport(**payload)


@router.get("/backtest", response_model=BoardBacktest)
async def get_board_backtest(days: int = 10):
    """
    「打板 → 回测」：对本地每个最终快照日的每只入选股票，统计 T+1/3/5/10 前向收益。

    只读已落库的快照，不触发全市场扫描；数据源异常时返回空结构保障前端可渲染。
    """
    try:
        return run_board_backtest(days=days)
    except Exception as e:
        logger.warning(f"打板回测失败: {e}")
        return BoardBacktest(
            generated_at=_now_cn().strftime("%Y-%m-%d %H:%M:%S"),
            horizons=list(BT_HORIZONS),
            note="回测数据源异常，请稍后重试",
        )
