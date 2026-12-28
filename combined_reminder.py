#!/usr/bin/env python3
"""
中证红利偏离度策略提醒脚本
  信号源：000922 中证红利指数（腾讯源日线 + 腾讯实时价）
  实盘标的：515080 中证红利ETF
  策略：偏离度首次 ≤ -7% 满仓买入 → 持有到偏离度首次 ≥ 0% 全部卖出（不看持有时长）
  附：纳斯达克100指数 + PE/PB 估值
推送渠道：PushDeer（markdown格式）

每轮对话强制流程：
  Skill检查 → 编码 → 语法验证 → 导入验证 → 环境自检
"""

import pkgutil
if not hasattr(pkgutil, 'ImpImporter'):
    pkgutil.ImpImporter = pkgutil.zipimporter

import requests
import pandas as pd
import numpy as np
import logging
import os
import sys
import json
import time
from datetime import datetime, timezone, timedelta

# ============================================================
# 配置常量
# ============================================================

PUSHDEER_KEY = os.environ.get("PUSHDEER_KEY", "")
PUSHDEER_URL = "https://api2.pushdeer.com/message/push"

# --- 中证红利策略（信号源 = 000922 指数，实盘标的 = 515080 ETF）---
ZZ_INDEX_CODE = "sh000922"          # 000922 中证红利指数（信号源）
ZZ_INDEX_NAME = "中证红利指数(000922)"
ZZ_ETF_CODE = "sh515080"            # 515080 中证红利ETF（实盘下单标的）
ZZ_ETF_NAME = "515080中证红利ETF"
ZZ_MA_DAYS = 250                    # 250 日均线
ZZ_BUY_THRESHOLD = -7.0             # 买入阈值：偏离度首次 ≤ -7%
ZZ_SELL_THRESHOLD = 0.0             # 卖出阈值：偏离度首次 ≥ 0%
ZZ_PRICE_UNIT = "点"
ZZ_ETF_PRICE_UNIT = "元"
# 腾讯行情请求头（000922 / 512480 / 515450 前复权日线均用腾讯接口，经 akshare index_zh_daily_tx 封装）
TX_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
              "Referer": "https://gu.qq.com/"}
# 腾讯实时行情（收盘后兜底：日线K线入库前，用它补当日收盘价）
TX_QUOTE_BASE = "http://qt.gtimg.cn/q="

# --- 512480 / 515450 MACD 轮动策略（只看 512480 日线标准 MACD 收盘信号）---
MACD_ETF_512_CODE = "sh512480"
MACD_ETF_512_NAME = "512480 半导体ETF"
MACD_512_SHORT = "半导体"
MACD_ETF_515_CODE = "sh515450"
MACD_ETF_515_NAME = "515450 红利低波50ETF"
MACD_515_SHORT = "红利"
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
# 「临近交叉」提示阈值：柱按当前缩小速度外推，eta ≤ 2 个交易日算临近（仅显示提醒，不改信号触发）
MACD_NEAR_CROSS_DAYS = 2.0

# --- 持仓状态存放：GitHub Repository Variable（仓库公开，状态不入库）---
GH_REPO = os.environ.get("GITHUB_REPOSITORY", "zhenggongze/auto-invest-reminder")
GH_VAR_NAME = "ZZ_POSITION"
GH_PAT = os.environ.get("GH_PAT", "")   # 由 workflow 通过 Secrets 注入

# 空状态模板（收盘后确认版：不再有"待确认/复核"字段）
EMPTY_POSITION = {
    "状态": "空仓",          # 空仓 / 持仓
    "买入日": None,          # 信号日（收盘确认日）
    "买入价": None,          # 买入价（指数点位，按信号日收盘）
    "买入偏离度": None,
    "更新于": None,
}

NASDAQ_CODE = ".NDX"
NASDAQ_NAME = "纳斯达克100指数"
NASDAQ_MA_DAYS = 200
NASDAQ_PRICE_UNIT = "点"
NASDAQ_YEAR_DAYS = 252

MAX_RETRIES = 3
RETRY_DELAYS = [1, 2, 4]
REQUEST_TIMEOUT = 10

# DRY_RUN=1 时：不推送、不写变量，只打印（本地测试用）
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOGS_DIR = os.path.join(BASE_DIR, "logs")
BEIJING_TZ = timezone(timedelta(hours=8))

# 推送时间窗（北京时间）：仅 15:00 之后允许推送。
# 背景：A股 15:00 收盘，推送改为收盘后 15:10 触发，用当日收盘日线判定信号。
#       cron-job.org 曾存在上午/14:40 的旧任务，此处用时间窗兜底，
#       确保只有收盘后的正确调度才会真正发出通知。
PUSH_WINDOW_START_HOUR = 15


# ============================================================
# 日志配置
# ============================================================

def setup_logging():
    os.makedirs(LOGS_DIR, exist_ok=True)

    logger = logging.getLogger("combined_reminder")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    log_file = os.path.join(LOGS_DIR, "combined_notifications.log")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


# ============================================================
# 通用重试函数
# ============================================================

def fetch_with_retry(fetch_func, code, name, logger):
    for attempt in range(MAX_RETRIES):
        try:
            df = fetch_func(code)
            if df is None or df.empty:
                raise ValueError(f"{name} 返回了空数据")
            logger.info(f"{name} 数据获取成功，共 {len(df)} 条记录（第 {attempt + 1} 次尝试）")
            return df, None
        except Exception as e:
            logger.warning(f"{name} 第 {attempt + 1} 次获取失败: {e}")
            if attempt < MAX_RETRIES - 1:
                delay = RETRY_DELAYS[attempt]
                logger.info(f"{name} 将在 {delay} 秒后重试...")
                time.sleep(delay)
    return None, f"获取失败，已重试 {MAX_RETRIES} 次"


# ============================================================
# 数据获取
# ============================================================

def fetch_zz_daily(code):
    """000922 日线（腾讯源）。云端实测：东财断连、新浪停在 2019，只有腾讯可用。"""
    import akshare as ak
    # akshare 1.20.44 更名 stock_zh_index_daily_tx -> index_zh_daily_tx，新旧版本兼容取用
    fn = getattr(ak, "index_zh_daily_tx", None) or ak.stock_zh_index_daily_tx
    df = fn(symbol=code)
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)


def fetch_tx_kline_qfq(symbol):
    """腾讯前复权日线（512480 / 515450 用，akshare 封装，与 000922 同一数据源）。"""
    import akshare as ak
    fn = getattr(ak, "index_zh_daily_tx", None) or ak.stock_zh_index_daily_tx
    df = fn(symbol=symbol)
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)


def fetch_tx_quote(code, logger=None):
    """腾讯实时行情（收盘后 15:00 起即为当日收盘价，当日K线入库前先用它补数）。

    2026-12-28 实测：日线K线接口收盘后约 15~30 分钟才补当日K线，
    而本接口 15:13 即返回当日收盘价，用于日线滞后时的当日数据兜底。
    """
    resp = requests.get(TX_QUOTE_BASE + code, timeout=REQUEST_TIMEOUT, headers=TX_HEADERS)
    resp.encoding = "gbk"
    txt = resp.text.strip()
    if "=" not in txt:
        raise ValueError(f"腾讯行情格式异常: {txt[:80]}")
    fields = txt.split("=", 1)[1].strip('";').split("~")
    if len(fields) < 35:
        raise ValueError(f"腾讯行情字段不足({len(fields)})，代码可能无效: {code}")
    quote = {
        "name": fields[1],
        "price": float(fields[3]),
        "prev_close": float(fields[4]) if fields[4] else 0.0,
        "ts": fields[30],              # 形如 20261228151331
        "day": fields[30][:8],         # YYYYMMDD
    }
    if logger:
        logger.debug(f"腾讯行情 {code}: {quote}")
    return quote


def fetch_nasdaq_data(code):
    import akshare as ak
    # akshare 1.20.45 更名 index_us_stock_sina -> index_us_daily_sina，新旧版本兼容取用
    fn = getattr(ak, "index_us_daily_sina", None) or ak.index_us_stock_sina
    df = fn(symbol=code)
    return df


# ============================================================
# 指标计算模块
# ============================================================

def calc_metrics(df, ma_days, price_unit, is_index, logger):
    if df is None or df.empty:
        raise ValueError("数据为空，无法计算指标")

    df_sorted = df.sort_values("date").reset_index(drop=True)
    if len(df_sorted) < 60:
        raise ValueError(f"数据不足60天（仅有 {len(df_sorted)} 天），无法计算可靠均线")

    latest = df_sorted.iloc[-1]
    current_price = float(latest["close"])
    analysis_date = str(latest.get("date", "未知"))

    actual_ma_days = min(ma_days, len(df_sorted))
    closes = df_sorted["close"].astype(float).tail(actual_ma_days)
    ma_value = float(np.mean(closes))

    deviation = (current_price - ma_value) / ma_value * 100

    should_invest = current_price < ma_value

    result = {
        "analysis_date": analysis_date,
        "current_price": round(current_price, 2),
        "ma_days": actual_ma_days,
        "ma_value": round(ma_value, 2),
        "deviation": round(deviation, 2),
        "should_invest": should_invest,
        "price_unit": price_unit,
    }

    if is_index:
        recent_year = df_sorted.tail(NASDAQ_YEAR_DAYS)
        high_1y = float(recent_year["close"].max())
        drawdown = (current_price - high_1y) / high_1y * 100
        result["high_1y"] = round(high_1y, 2)
        result["drawdown"] = round(drawdown, 2)

    logger.info(
        f"指标计算完成: 当前价格={current_price:.2f}{price_unit}, "
        f"{actual_ma_days}日均线={ma_value:.2f}{price_unit}, "
        f"偏离度={deviation:+.2f}%"
    )
    return result


def calc_zz_metrics(closes, analysis_date, logger):
    """中证红利偏离度（收盘后口径）。

    MA250 = 最近 250 个交易日收盘价（含当日收盘）的算术平均。
    closes 允许是「日线历史 + 当日实时行情补的收盘价」拼接序列（日线入库滞后时的兜底）。
    """
    if not closes or len(closes) < ZZ_MA_DAYS:
        raise ValueError(f"历史数据不足：仅 {len(closes or [])} 根，需要 {ZZ_MA_DAYS} 根")

    window = closes[-ZZ_MA_DAYS:]
    ma_value = float(np.mean(window))
    current_price = float(closes[-1])
    deviation = (current_price - ma_value) / ma_value * 100

    result = {
        "analysis_date": str(analysis_date),
        "current_price": round(current_price, 2),
        "ma_days": ZZ_MA_DAYS,
        "ma_value": round(ma_value, 2),
        "deviation": round(deviation, 2),
        "price_unit": ZZ_PRICE_UNIT,
        "daily_last_date": str(analysis_date),
    }
    logger.info(
        f"中证红利指标: 收盘价={current_price:.2f} 偏离度={deviation:+.2f}% "
        f"| MA250={ma_value:.2f} | 数据日期={analysis_date}"
    )
    return result


# ============================================================
# 持仓状态（GitHub Repository Variable，仓库公开故不入库）
# ============================================================

def _gh_headers():
    return {"Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + GH_PAT,
            "User-Agent": "combined-reminder"}


def read_position(logger):
    """读取持仓状态；不存在或失败时返回空状态模板。"""
    fallback = dict(EMPTY_POSITION)
    if not GH_PAT:
        logger.warning("未配置 GH_PAT，无法读持仓状态（按空仓处理）")
        return fallback
    url = f"https://api.github.com/repos/{GH_REPO}/actions/variables/{GH_VAR_NAME}"
    try:
        resp = requests.get(url, headers=_gh_headers(), timeout=REQUEST_TIMEOUT)
        if resp.status_code == 404:
            logger.info(f"持仓变量 {GH_VAR_NAME} 不存在，按空仓初始化")
            return fallback
        resp.raise_for_status()
        pos = json.loads(resp.json()["value"])
        merged = {k: pos.get(k, v) for k, v in EMPTY_POSITION.items()}
        logger.info(f"持仓状态: {merged['状态']} | 买入日={merged['买入日']} | 买入价={merged['买入价']}")
        return merged
    except Exception as e:
        logger.error(f"读取持仓状态失败（按空仓处理）: {e}")
        return fallback


def write_position(pos, logger):
    if DRY_RUN:
        logger.info(f"[DRY_RUN] 跳过写持仓变量，将写入: {json.dumps(pos, ensure_ascii=False)}")
        return True
    if not GH_PAT:
        logger.error("未配置 GH_PAT，无法写持仓状态")
        return False
    pos = dict(pos)
    pos["更新于"] = datetime.now(BEIJING_TZ).isoformat(timespec="seconds")
    url = f"https://api.github.com/repos/{GH_REPO}/actions/variables"
    name_url = f"{url}/{GH_VAR_NAME}"
    body = {"name": GH_VAR_NAME, "value": json.dumps(pos, ensure_ascii=False)}
    try:
        resp = requests.get(name_url, headers=_gh_headers(), timeout=REQUEST_TIMEOUT)
        if resp.status_code == 200:
            r2 = requests.patch(name_url, headers=_gh_headers(), json=body, timeout=REQUEST_TIMEOUT)
        else:
            r2 = requests.post(url, headers=_gh_headers(), json=body, timeout=REQUEST_TIMEOUT)
        if r2.status_code in (201, 204):
            logger.info(f"持仓状态已更新: {json.dumps(pos, ensure_ascii=False)}")
            return True
        logger.error(f"写持仓状态失败: HTTP {r2.status_code} {r2.text[:200]}")
        return False
    except Exception as e:
        logger.error(f"写持仓状态异常: {e}")
        return False


def judge_zz_signal(deviation, pos):
    """信号判定：空仓且偏离度 ≤ -7% → 买入；持仓且偏离度 ≥ 0% → 卖出；否则无信号。"""
    if pos["状态"] == "持仓":
        if deviation >= ZZ_SELL_THRESHOLD:
            return "卖出"
        return None
    if deviation <= ZZ_BUY_THRESHOLD:
        return "买入"
    return None


# ============================================================
# 状态判断模块
# ============================================================

def judge_status(should_invest, deviation):
    abs_dev = abs(deviation)
    if should_invest:
        if abs_dev > 10:
            status = "偏离度<-10%，达到梭哈档（历史级买点）"
            advice = "4000元/天定投 + 梭哈剩余资金"
        elif abs_dev > 2:
            status = "价格显著低于均线，定投良机"
            advice = "定投买入"
        elif abs_dev > 1:
            status = "价格低于均线，可考虑定投"
            advice = "定投买入"
        else:
            status = "价格略低于均线，正常区间"
            advice = "可小额定投"
    else:
        if abs_dev > 2:
            status = "价格显著高于均线，考虑减仓"
            advice = "持有不动"
        elif abs_dev > 1:
            status = "价格高于均线，正常区间"
            advice = "持有不动"
        else:
            status = "价格接近均线，正常区间"
            advice = "持有不动"

    return status, advice


# ============================================================
# 纳斯达克100 PE/PB 估值获取
# ============================================================

def get_nasdaq_valuation(logger):
    try:
        from nasdaq_valuation_fetcher import get_nasdaq_valuation as gnv
        logger.info("nasdaq_valuation_fetcher 模块已加载，尝试获取估值数据...")
        result = gnv()
        if result:
            return {
                "pe": result.get("pe"),
                "pe_pct": result.get("pe_pct"),
                "pb": result.get("pb"),
                "pb_pct": result.get("pb_pct"),
                "rating": result.get("rating"),
            }
        logger.warning("nasdaq_valuation_fetcher 返回空数据，尝试蛋卷基金API...")
    except ImportError:
        logger.info("nasdaq_valuation_fetcher 模块不可用，尝试蛋卷基金API...")
    except Exception as e:
        logger.warning(f"nasdaq_valuation_fetcher 调用异常: {e}，尝试蛋卷基金API...")

    return _fetch_nasdaq_pe_pb_from_danjuan(logger)


def _fetch_nasdaq_pe_pb_from_danjuan(logger):
    try:
        pe_history, current_pe = _get_danjuan_history("pe", "NDX", logger)
        pb_history, current_pb = _get_danjuan_history("pb", "NDX", logger)

        if pe_history is None and pb_history is None:
            return None

        pe_pct_val = _calc_percentile_from_history(pe_history, current_pe) if pe_history else None
        pb_pct_val = _calc_percentile_from_history(pb_history, current_pb) if pb_history else None
        rating = _calc_rating(pe_pct_val) if pe_pct_val is not None else "未知"

        return {
            "pe": round(current_pe, 2) if current_pe else None,
            "pe_pct": pe_pct_val,
            "pb": round(current_pb, 2) if current_pb else None,
            "pb_pct": pb_pct_val,
            "rating": rating,
        }
    except Exception as e:
        logger.warning(f"蛋卷基金API获取NAS100估值失败: {e}")
        return None


def _get_danjuan_history(data_type, dj_code, logger):
    field_map = {"pe": "index_eva_pe_growths", "pb": "index_eva_pb_growths"}
    url = f"https://danjuanfunds.com/djapi/index_eva/{data_type}_history/{dj_code}?day=all"
    try:
        logger.debug(f"请求蛋卷API: {url}")
        resp = requests.get(
            url, timeout=15,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("data", {}).get(field_map[data_type], [])
        history = []
        for item in items:
            ts = item.get("ts", 0)
            val = item.get(data_type, 0)
            if ts and val:
                history.append({"ts": ts, "value": val})
        history.sort(key=lambda x: x["ts"])
        current_val = history[-1]["value"] if history else None
        logger.info(f"蛋卷 NDX {data_type.upper()} 获取成功, {len(history)} 条记录, 当前值={current_val}")
        return history, current_val
    except Exception as e:
        logger.warning(f"蛋卷 NDX {data_type.upper()} 获取失败: {e}")
        return None, None


def _calc_percentile_from_history(history, current_value):
    if not history or current_value is None:
        return None
    lower_count = sum(1 for item in history if item["value"] < current_value)
    return round((lower_count / len(history)) * 100, 2)


def _calc_rating(pe_pct):
    if pe_pct is None:
        return "未知"
    if pe_pct > 90:
        return "极度高估"
    elif pe_pct >= 70:
        return "高估"
    elif pe_pct >= 30:
        return "合理"
    elif pe_pct >= 10:
        return "低估"
    else:
        return "极度低估"


# ============================================================
# 512480 / 515450 MACD 轮动策略（收盘后确认版）
# ============================================================

def calc_macd_hist(close):
    """标准 MACD(12,26,9)：柱 = 2 × (DIF − DEA)，DIF=EMA12−EMA26，DEA=DIF 的 9 日 EMA。"""
    ema_fast = close.ewm(span=MACD_FAST, adjust=False).mean()
    ema_slow = close.ewm(span=MACD_SLOW, adjust=False).mean()
    dif = ema_fast - ema_slow
    dea = dif.ewm(span=MACD_SIGNAL, adjust=False).mean()
    return 2 * (dif - dea)


def classify_hist_state(hist_prev, hist_today):
    """同号日的 MACD 柱状态文案（仅显示层提醒，策略触发仍以收盘翻号为准）。

    三态：动能加大（趋势延续）/ 动能缩小（暂未临近）/ 临近交叉（按当前缩小速度
    外推 eta ≤ MACD_NEAR_CROSS_DAYS 个交易日内归零）。
    """
    if hist_today > 0:
        side, cross = "多头", "死叉"
    else:
        side, cross = "空头", "金叉"
    if abs(hist_today) >= abs(hist_prev):
        return f"{side}动能加大，趋势延续"
    diff = abs(hist_prev) - abs(hist_today)
    if diff <= 0:
        return f"{side}动能持平，趋势延续"
    eta = abs(hist_today) / diff
    if eta <= MACD_NEAR_CROSS_DAYS:
        return f"{side}动能快速衰减，约{max(1, round(eta))}个交易日内可能{cross}，重点关注"
    return f"{side}动能缩小，暂未临近交叉"


def eval_macd_strategy(df512, df515, today, logger):
    """按 512480 前复权日线 MACD 柱翻号判断信号，并推导当前应持标的与盈亏。

    规则：柱由 ≤0 翻正 = 金叉（次日开盘满仓 512480）；由 ≥0 翻负 = 死叉（次日开盘换 515450）。
    当前持仓取「今天之前最近一次已执行信号」：金叉→512480，死叉→515450。
    """
    df512 = df512.copy()
    df512["hist"] = calc_macd_hist(df512["close"].astype(float))
    prev = df512["hist"].shift(1)
    df512["golden"] = (prev <= 0) & (df512["hist"] > 0)
    df512["death"] = (prev >= 0) & (df512["hist"] < 0)

    last = df512.iloc[-1]
    last_date = pd.Timestamp(last["date"]).date()
    if last_date != today:
        logger.warning(f"512480 日线最后一根 {last_date} != 今天 {today}，判定休市，不判定信号")
        return {"holiday": True, "analysis_date": today.strftime("%Y-%m-%d"),
                "daily_last_date": str(last_date)}

    m = df512[["date", "open", "close", "hist", "golden", "death"]].merge(
        df515[["date", "open", "close"]], on="date", suffixes=("_512", "_515")).reset_index(drop=True)
    n = len(m)
    idx_last = n - 1
    is_golden = bool(m.loc[idx_last, "golden"])
    is_death = bool(m.loc[idx_last, "death"])
    signal = "金叉" if is_golden else ("死叉" if is_death else None)

    cross_idx = m.index[m["golden"] | m["death"]].tolist()
    if is_golden or is_death:
        prior = [i for i in cross_idx if i < idx_last]
        ref_idx = prior[-1] if prior else None
    else:
        ref_idx = cross_idx[-1] if cross_idx else None

    hist_prev = round(float(m.loc[idx_last - 1, "hist"]), 4) if n > 1 else 0.0
    hist_today = round(float(last["hist"]), 4)
    result = {
        "holiday": False,
        "analysis_date": str(last_date),
        "close_512": round(float(last["close"]), 3),
        "hist_prev": hist_prev,
        "hist_today": hist_today,
        "signal": signal,
        "holding": None,
    }
    if not signal:
        result["hist_state"] = classify_hist_state(hist_prev, hist_today)
    if ref_idx is not None and ref_idx + 1 <= idx_last:
        held_512 = bool(m.loc[ref_idx, "golden"])
        exec_idx = ref_idx + 1
        buy_price = float(m.loc[exec_idx, "open_512" if held_512 else "open_515"])
        last_close = float(m.loc[idx_last, "close_512" if held_512 else "close_515"])
        result.update({
            "holding": "512480" if held_512 else "515450",
            "holding_name": MACD_ETF_512_NAME if held_512 else MACD_ETF_515_NAME,
            "buy_date": pd.Timestamp(m.loc[exec_idx, "date"]).strftime("%m-%d"),
            "hold_days": int(idx_last - exec_idx + 1),
            "return_pct": round((last_close / buy_price - 1) * 100, 1),
        })
    return result


def run_macd_strategy(beijing_now, logger, errors):
    """取 512480 / 515450 前复权日线 → 计算 MACD 信号。返回 (成功标志, 结果dict)。

    日线K线接口收盘后约 15~30 分钟才补当日K线（2026-12-28 实测），
    缺当日时用实时行情收盘价补一根（open/close 同价），两者都无今日数据才判休市。
    """
    today = beijing_now.date()

    def _patch_today(df, code, name):
        if pd.Timestamp(df["date"].iloc[-1]).date() >= today:
            return df
        try:
            q = fetch_tx_quote(code, logger)
        except Exception as e:
            logger.warning(f"{name} 实时行情获取失败: {e}")
            return df
        if q["day"] != today.strftime("%Y%m%d"):
            return df
        patched = df.copy()
        patched.loc[len(patched)] = {
            "date": pd.Timestamp(today), "open": q["price"], "close": q["price"],
            "high": q["price"], "low": q["price"], "volume": 0.0,
        }
        logger.info(f"{name} 日线未含今日，已用实时行情收盘价 {q['price']} 补一根")
        return patched

    df512, err = fetch_with_retry(fetch_tx_kline_qfq, MACD_ETF_512_CODE, MACD_ETF_512_NAME, logger)
    if df512 is None:
        errors.append(f"{MACD_ETF_512_NAME}: {err}")
        return False, None
    df512 = _patch_today(df512, MACD_ETF_512_CODE, MACD_ETF_512_NAME)
    df515, err = fetch_with_retry(fetch_tx_kline_qfq, MACD_ETF_515_CODE, MACD_ETF_515_NAME, logger)
    if df515 is None:
        errors.append(f"{MACD_ETF_515_NAME}: {err}")
        return False, None
    df515 = _patch_today(df515, MACD_ETF_515_CODE, MACD_ETF_515_NAME)
    try:
        return True, eval_macd_strategy(df512, df515, today, logger)
    except Exception as e:
        logger.error(f"MACD 轮动策略计算失败: {e}", exc_info=True)
        errors.append(f"MACD轮动: {e}")
        return False, None


# ============================================================
# 通用小工具
# ============================================================

WEEKDAY_CN = "一二三四五六日"


def next_trading_day(beijing_now):
    """下一交易日（按工作日近似，跳过周末）。返回 {'label': '12-28 周一', 'md': '12-28'}。"""
    d = beijing_now.date() + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return {"label": f"{d.strftime('%m-%d')} 周{WEEKDAY_CN[d.weekday()]}", "md": d.strftime("%m-%d")}


def calc_dca_amount(deviation):
    """纳指定投金额（元/天），与推送底部定投表一致。"""
    if deviation < -10:
        return 4000
    if deviation < -5:
        return 3000
    if deviation < 0:
        return 1500
    if deviation < 5:
        return 300
    if deviation < 15:
        return 150
    return 100


# ============================================================
# PushDeer 消息构造
# ============================================================

def build_message(zz_result, nasdaq_result, macd_result, pos, signal, next_day, logger):
    zz_date = _safe_get(zz_result, "analysis_date", "") if zz_result else ""
    nasdaq_date = _safe_get(nasdaq_result, "analysis_date", "") if nasdaq_result else ""
    title_date = zz_date or nasdaq_date or datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")

    lines = []
    lines.append(f"定投偏离度 - {title_date}")
    lines.append("")

    lines.append(_build_zz_section(zz_result, pos, signal, next_day))
    lines.append("---")
    lines.append(_build_nasdaq_section(nasdaq_result, next_day))
    lines.append("---")
    lines.append(_build_macd_section(macd_result, next_day))

    return "\n".join(lines)


def _safe_get(d, key, default="N/A"):
    if d is None:
        return default
    return d.get(key, default)


def _build_zz_section(result, pos, signal, next_day):
    lines = []
    lines.append(f"### {ZZ_INDEX_NAME}")
    lines.append("")
    lines.append("> 策略：收盘偏离度首次 ≤-7% → 次日开盘满仓买入 515080中证红利ETF；"
                 "收盘偏离度首次 ≥0% → 次日开盘全部卖出（不看持有时长）")
    lines.append("")

    if result is None:
        lines.append("- 状态：数据获取失败")
        return "\n".join(lines)

    if result.get("holiday"):
        lines.append(f"- 今日休市（日线最后一根为 {result.get('daily_last_date')}）")
        lines.append("")
        lines.append("**状态：休市，不判定信号**")
        return "\n".join(lines)

    price = result["current_price"]
    dev = result["deviation"]
    holding = pos["状态"] == "持仓"
    md = str(result["analysis_date"])[5:]

    lines.append(f"- 指数收盘：{price}{ZZ_PRICE_UNIT}（{md}）")
    lines.append(f"- 250日均线：{result['ma_value']}{ZZ_PRICE_UNIT}")
    lines.append(f"- **偏离度：{dev:+.2f}%**")

    if holding and pos.get("买入价"):
        cost = pos["买入价"]
        lines.append(f"- 持仓：{pos['买入日']} 买入 @{cost}{ZZ_PRICE_UNIT}，"
                     f"当前浮动 **{(price / cost - 1) * 100:+.2f}%**（按指数点位估算）")
    else:
        lines.append("- 持仓：空仓")

    lines.append("")

    if signal == "买入":
        lines.append("## 🔔 买入信号（收盘确认）")
        lines.append("")
        lines.append(f"偏离度 {dev:+.2f}% 首次 ≤ {ZZ_BUY_THRESHOLD:.0f}%（收盘已确认）")
        lines.append("")
        lines.append(f"**明日（{next_day['label']}）开盘：满仓买入 {ZZ_ETF_NAME}**")
    elif signal == "卖出":
        lines.append("## 🔔 卖出信号（收盘确认）")
        lines.append("")
        lines.append(f"偏离度 {dev:+.2f}% 首次 ≥ {ZZ_SELL_THRESHOLD:.0f}%（收盘已确认）")
        lines.append("")
        lines.append(f"**明日（{next_day['label']}）开盘：全部卖出 {ZZ_ETF_NAME}**")
    elif holding:
        lines.append(f"**明日（{next_day['label']}）：无操作，持仓等卖点**（离卖点还差 "
                     f"{ZZ_SELL_THRESHOLD - dev:.2f} 个百分点）")
    else:
        lines.append(f"**明日（{next_day['label']}）：无操作，空仓等信号**（离买点还需再跌 "
                     f"{dev - ZZ_BUY_THRESHOLD:.2f} 个百分点）")

    lines.append("")
    lines.append("> 近10年回测（000922，买-7%/卖0%）：10笔 / 胜率90% / 每笔平均+8.02% / "
                 "平均持有41个交易日 / 累计+114.98%")
    return "\n".join(lines)


def _build_nasdaq_section(result, next_day):
    lines = []
    lines.append("### 纳斯达克100指数")

    if result is None:
        lines.append("")
        lines.append("- 状态：数据获取失败")
        lines.append("- 建议：持有不动")
        return "\n".join(lines)

    price = result.get("current_price", "N/A")
    ma_val = result.get("ma_value", "N/A")
    dev = result.get("deviation", 0)
    high_1y = result.get("high_1y", "N/A")
    drawdown = result.get("drawdown", "N/A")
    status = result.get("status", "")
    date_str = str(result.get("analysis_date", ""))[:10]
    us_md = date_str[5:10] if len(date_str) >= 10 else date_str

    lines.append("")
    lines.append(f"- 当前价格：{price}点（美东 {us_md} 收盘）")
    lines.append(f"- 200日均线：{ma_val}点")

    if isinstance(dev, (int, float)):
        lines.append(f"- 偏离度：{dev:+.1f}%")
    else:
        lines.append(f"- 偏离度：{dev}")

    if high_1y != "N/A":
        lines.append(f"- 近1年最高：{high_1y}点")
    if drawdown != "N/A" and isinstance(drawdown, (int, float)):
        lines.append(f"- 回撤幅度：{drawdown:.1f}%")
    else:
        lines.append(f"- 回撤幅度：{drawdown}")

    pe_data = result.get("pe_data")
    if pe_data:
        pe_val = _safe_get(pe_data, "pe")
        pe_pct = _safe_get(pe_data, "pe_pct")
        pb_val = _safe_get(pe_data, "pb")
        pb_pct = _safe_get(pe_data, "pb_pct")
        lines.append(f"- PE：{pe_val}（近10年 {pe_pct}% 百分位）")
        lines.append(f"- PB：{pb_val}（近10年 {pb_pct}% 百分位）")
    else:
        lines.append("- PE/PB：暂无估值数据")

    lines.append(f"- 状态：{status}")
    lines.append("")

    if isinstance(dev, (int, float)):
        dca = calc_dca_amount(dev)
        action = f"定投 {dca}元 + 梭哈" if dev < -10 else f"定投 {dca}元"
        lines.append(f"**明日（{next_day['label']}）15:00 前：{action}**"
                     f"（按 {next_day['md']} 美股收盘净值成交）")
        lines.append("")

    lines.append("> 回撤：每年都会有15%~20%的回撤，重点关注")
    lines.append("> Allin：偏离度<-10% allin，持有2年最少赚+27.6%，持有4年最少+117%")
    lines.append(">")
    lines.append("> 定投：")
    lines.append(">")
    lines.append("> +15% → 100元/天")
    lines.append(">")
    lines.append("> +5% ~ +15% → 150元/天")
    lines.append(">")
    lines.append("> 0% ~ +5% → 300元/天")
    lines.append(">")
    lines.append("> -5% ~ 0% → 1500元/天")
    lines.append(">")
    lines.append("> -10% ~ -5% → 3000元/天")
    lines.append(">")
    lines.append("> < -10% → 4000元/天 + 梭哈")

    return "\n".join(lines)


def _build_macd_section(result, next_day):
    lines = []
    lines.append("### 512480半导体→515450 MACD轮动")
    lines.append("")
    lines.append("> 策略：只看半导体日线标准MACD收盘信号。"
                 "金叉 → 次日开盘半导体；死叉 → 次日开盘换红利。")
    lines.append("")

    if result is None:
        lines.append("- 状态：数据获取失败")
        return "\n".join(lines)

    if result.get("holiday"):
        lines.append(f"- 今日休市（日线最后一根为 {result.get('daily_last_date')}）")
        lines.append("")
        lines.append("**状态：休市，不判定信号**")
        return "\n".join(lines)

    signal = result.get("signal")
    if signal:
        lines.append(f"## 🔔 换仓信号：{signal}")
        lines.append("")

    md = str(result["analysis_date"])[5:]
    hp, ht = result["hist_prev"], result["hist_today"]
    if signal == "金叉":
        conclude = "由负转正，金叉"
    elif signal == "死叉":
        conclude = "由正转负，死叉"
    else:
        conclude = result.get("hist_state", "无交叉")

    lines.append(f"- 半导体收盘：{result['close_512']:.3f}元（{md}）")
    lines.append(f"- MACD柱：昨 {hp:+.4f} → 今 {ht:+.4f}（{conclude}）")
    if result.get("holding"):
        short = MACD_512_SHORT if result["holding"] == "512480" else MACD_515_SHORT
        lines.append(f"- **当前持仓：{short}，买入{result['buy_date']}，"
                     f"持有{result['hold_days']}天，收益{result['return_pct']:+.1f}%**")
    lines.append("")

    if signal == "金叉":
        lines.append(f"**明日（{next_day['label']}）9:15 前：红利挂跌停价卖、"
                     f"半导体挂涨停价买，开盘一次性满仓换入半导体**")
        lines.append("")
        lines.append("> 红利一字涨停买不进 → 空等，下个交易日重新看")
    elif signal == "死叉":
        lines.append(f"**明日（{next_day['label']}）9:15 前：半导体挂跌停价卖，"
                     f"同一开盘时点用卖出资金全部买入红利**")
        lines.append("")
        lines.append("> 红利买不进 → 拿现金等一天")
    else:
        hold = result.get("holding")
        if hold:
            short = MACD_512_SHORT if hold == "512480" else MACD_515_SHORT
            lines.append(f"**明日（{next_day['label']}）：无操作，继续满仓持有{short}**")
        else:
            lines.append(f"**明日（{next_day['label']}）：无操作**")
    return "\n".join(lines)


# ============================================================
# PushDeer 发送
# ============================================================

def send_pushdeer(full_text, logger):
    payload = {
        "pushkey": PUSHDEER_KEY,
        "text": full_text,
        "type": "markdown",
    }
    for attempt in range(MAX_RETRIES):
        try:
            logger.info(f"PushDeer 推送中...（第 {attempt + 1} 次尝试）")
            resp = requests.post(PUSHDEER_URL, data=payload, timeout=REQUEST_TIMEOUT)
            result = resp.json()
            success = (result.get("code") == 0 or
                       result.get("content", {}).get("result") == "success")
            if success:
                logger.info("PushDeer 推送成功")
                return True, result
            else:
                logger.warning(f"PushDeer 返回失败: {result}")
        except requests.exceptions.Timeout:
            logger.warning(f"PushDeer 请求超时（{REQUEST_TIMEOUT}s）")
        except requests.exceptions.ConnectionError as e:
            logger.warning(f"PushDeer 连接错误: {e}")
        except Exception as e:
            logger.warning(f"PushDeer 请求异常: {e}")

        if attempt < MAX_RETRIES - 1:
            delay = RETRY_DELAYS[attempt]
            logger.info(f"PushDeer 将在 {delay} 秒后重试...")
            time.sleep(delay)

    return False, "推送失败，已达最大重试次数"


# ============================================================
# 状态文件写入
# ============================================================

def write_status_file(date_str, zz_success, nasdaq_success, macd_success, push_success,
                      errors, summary, logger):
    status = {
        "任务名称": "定投偏离度每日策略提醒（000922 中证红利 + 纳斯达克100 + 512480/515450 MACD轮动）",
        "执行日期": date_str,
        "是否成功": zz_success and nasdaq_success and macd_success and push_success,
        "摘要信息": summary,
        "错误信息": errors if errors else None,
        "时间戳": datetime.now(BEIJING_TZ).isoformat(),
    }
    status_file = os.path.join(LOGS_DIR, f"combined_{date_str}_status.json")
    with open(status_file, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)
    logger.info(f"状态文件已保存: {status_file}")


def has_successful_push_today(date_str, logger):
    """检查当天是否已成功推送过（幂等保护：防止多个调度源同一天重复推送）。

    依据：状态文件 combined_{date_str}_status.json 中"是否成功"为 True。
    状态文件随 GitHub Actions 的"提交日志"步骤入库，下一次运行时能读到。
    """
    status_file = os.path.join(LOGS_DIR, f"combined_{date_str}_status.json")
    if not os.path.exists(status_file):
        return False
    try:
        with open(status_file, "r", encoding="utf-8") as f:
            status = json.load(f)
        return bool(status.get("是否成功", False))
    except Exception as e:
        logger.warning(f"读取状态文件失败（按未推送处理）: {e}")
        return False


def is_in_push_window(beijing_now, logger):
    """推送时间窗校验：仅北京时间 15:00 之后允许推送（A股收盘后口径）。

    拦截 cron-job.org 上可能残留的上午/14:40 旧调度任务，确保只有收盘后
    15:10 的正确调度才会真正发出通知。
    """
    if beijing_now.hour >= PUSH_WINDOW_START_HOUR:
        return True
    logger.warning(
        f"当前北京时间 {beijing_now.strftime('%H:%M')} 早于 "
        f"{PUSH_WINDOW_START_HOUR:02d}:00，属于非推送时段（拦截收盘前旧任务），跳过推送"
    )
    return False


def run_zz_strategy(pos, beijing_now, logger, errors):
    """收盘后口径：取日线 → 当日收盘偏离度 → 判信号 → 落库。

    日线K线接口收盘后约 15~30 分钟才补当日K线（2026-12-28 实测），
    若日线缺当日且实时行情已是当日，则用实时收盘价补齐再判信号；
    两者都没有今日数据才判定休市。

    返回 (成功标志, 日线df, 指标dict, 今日信号)
    """
    today = beijing_now.date()
    today_str = today.strftime("%Y-%m-%d")

    df_zz, err = fetch_with_retry(fetch_zz_daily, ZZ_INDEX_CODE, ZZ_INDEX_NAME, logger)
    if df_zz is None:
        errors.append(f"{ZZ_INDEX_NAME}: {err}")
        return False, None, None, None

    last_date = pd.Timestamp(df_zz["date"].iloc[-1]).date()
    closes = df_zz["close"].astype(float).tolist()
    eff_date = last_date

    if last_date < today:
        quote = None
        try:
            quote = fetch_tx_quote(ZZ_INDEX_CODE, logger)
        except Exception as e:
            logger.warning(f"{ZZ_INDEX_NAME} 实时行情获取失败: {e}")
        if quote and quote["day"] == beijing_now.strftime("%Y%m%d"):
            closes = closes + [quote["price"]]
            eff_date = today
            logger.info(f"日线未含今日({today})，已用实时行情收盘价 {quote['price']} 补齐")
        else:
            logger.warning(f"日线最后一根 {last_date} 且实时行情无今日数据，判定休市，不判定信号、不改持仓状态")
            stub = {"analysis_date": today_str, "holiday": True, "daily_last_date": str(last_date)}
            return True, df_zz, stub, None

    try:
        zz_result = calc_zz_metrics(closes, eff_date, logger)
    except Exception as e:
        logger.error(f"{ZZ_INDEX_NAME} 指标计算失败: {e}")
        errors.append(f"{ZZ_INDEX_NAME}: {e}")
        return False, df_zz, None, None

    # 收盘确认信号：空仓且 dev ≤ -7% → 买入；持仓且 dev ≥ 0% → 卖出
    signal = judge_zz_signal(zz_result["deviation"], pos)
    if signal == "买入":
        pos["状态"] = "持仓"
        pos["买入日"] = zz_result["analysis_date"]
        pos["买入价"] = zz_result["current_price"]
        pos["买入偏离度"] = zz_result["deviation"]
    elif signal == "卖出":
        pos["状态"] = "空仓"
        pos["买入日"] = None
        pos["买入价"] = None
        pos["买入偏离度"] = None

    # 落库（持仓状态是策略的唯一真相，先写库再推送，避免状态与推送脱节）
    write_position(pos, logger)
    return True, df_zz, zz_result, signal


# ============================================================
# 主流程
# ============================================================

def main():
    logger = setup_logging()
    beijing_now = datetime.now(BEIJING_TZ)
    date_str = beijing_now.strftime("%Y%m%d")

    logger.info("=" * 50)
    logger.info(f"合并定投提醒脚本启动 - {date_str}")
    logger.info("=" * 50)

    # --- 推送时间窗校验：仅 15:00 后（北京时间，A股收盘后）推送 ---
    if not is_in_push_window(beijing_now, logger):
        logger.info("=" * 50)
        logger.info(f"脚本执行完成 - 非推送时段（北京时间 {beijing_now.strftime('%H:%M')} 早于 15:00），跳过推送")
        logger.info("=" * 50)
        return 0

    errors = []
    zz_result = None
    nasdaq_result = None
    macd_result = None
    signal = None
    zz_success = False
    nasdaq_success = False
    macd_success = False
    push_success = False
    skip_reason = None
    next_day = next_trading_day(beijing_now)

    try:
        # --- 中证红利策略：读持仓 → 取日线收盘 → 判信号 → 落库 ---
        logger.info("--- 中证红利策略（000922 信号 / 515080 实盘）---")
        pos = read_position(logger)
        try:
            zz_success, _, zz_result, signal = run_zz_strategy(pos, beijing_now, logger, errors)
            if signal:
                logger.info(f"今日信号: {signal}")
            else:
                logger.info(f"今日无信号（状态={pos['状态']}）")
        except Exception as e:
            logger.error(f"{ZZ_INDEX_NAME} 策略执行失败: {e}", exc_info=True)
            errors.append(f"{ZZ_INDEX_NAME}: {e}")

        # --- 获取纳斯达克100指数数据 ---
        logger.info("--- 获取纳斯达克100指数数据 ---")
        df_nasdaq, err = fetch_with_retry(fetch_nasdaq_data, NASDAQ_CODE, NASDAQ_NAME, logger)
        if df_nasdaq is not None:
            try:
                metrics = calc_metrics(df_nasdaq, NASDAQ_MA_DAYS, NASDAQ_PRICE_UNIT, True, logger)
                status, advice = judge_status(metrics["should_invest"], metrics["deviation"])
                metrics["status"] = status
                metrics["advice"] = advice

                pe_data = get_nasdaq_valuation(logger)
                metrics["pe_data"] = pe_data

                nasdaq_result = metrics
                nasdaq_success = True
                logger.info(f"{NASDAQ_NAME} 分析完成: {status}")
            except Exception as e:
                logger.error(f"{NASDAQ_NAME} 指标计算失败: {e}")
                errors.append(f"{NASDAQ_NAME}: {e}")
        else:
            logger.error(f"{NASDAQ_NAME} 数据获取失败: {err}")
            errors.append(f"{NASDAQ_NAME}: {err}")

        # --- 512480 / 515450 MACD 轮动 ---
        logger.info("--- 512480 / 515450 MACD 轮动 ---")
        try:
            macd_success, macd_result = run_macd_strategy(beijing_now, logger, errors)
            if macd_result and macd_result.get("signal"):
                logger.info(f"MACD 信号: {macd_result['signal']}")
        except Exception as e:
            logger.error(f"MACD 轮动策略执行失败: {e}", exc_info=True)
            errors.append(f"MACD轮动: {e}")

        # --- 构建消息 ---
        message = build_message(zz_result, nasdaq_result, macd_result, pos, signal, next_day, logger)
        logger.info("推送消息已构建")
        logger.debug(f"消息内容:\n{message}")

        # --- 写入日志备用渠道 ---
        _write_log_backup(zz_result, nasdaq_result, macd_result, pos, logger)

        # --- 幂等保护：当日已成功推送过则跳过（防止多个调度源重复推送） ---
        # 说明：数据源返回最近收盘日数据，盘中无当日K线，
        #       因此不校验"数据日期==当天"，只保证每天最多推送一次。
        if has_successful_push_today(date_str, logger):
            skip_reason = f"今日({date_str})已成功推送过，跳过重复推送（幂等保护）"
            logger.warning(skip_reason)
        elif DRY_RUN:
            skip_reason = "[DRY_RUN] 跳过真实推送"
            logger.info(skip_reason)
        else:
            # --- PushDeer 推送 ---
            push_success, push_resp = send_pushdeer(message, logger)

            if not push_success:
                errors.append(f"PushDeer推送失败: {push_resp}")
                logger.warning("PushDeer 推送失败，已通过日志备用渠道保存完整分析结果")

    except Exception as e:
        logger.error(f"主流程异常: {e}", exc_info=True)
        errors.append(f"主流程异常: {e}")

    if skip_reason:
        if "已成功推送过" in skip_reason:
            # 幂等跳过：不覆盖状态文件，保留当日“已成功推送”记录，
            # 否则后续任何触发都会读到 False 而重复推送（2026-11-03 踩坑）。
            logger.info(f"脚本执行完成 - 跳过推送（原因: {skip_reason}），状态文件保留不动")
            return 0
        # 跳过推送（当日已推送过 或 DRY_RUN）：记录状态文件，优雅退出不算失败
        try:
            write_status_file(date_str, zz_success, nasdaq_success, macd_success,
                              push_success, errors, f"跳过推送: {skip_reason}", logger)
        except Exception as e:
            logger.error(f"状态文件写入失败: {e}")
        logger.info("=" * 50)
        logger.info(f"脚本执行完成 - 跳过推送（原因: {skip_reason}）")
        logger.info("=" * 50)
        return 0

    # --- 写入状态文件 ---
    summary_parts = []
    summary_parts.append(f"中证红利: {'成功' if zz_success else '失败'}")
    summary_parts.append(f"纳斯达克: {'成功' if nasdaq_success else '失败'}")
    summary_parts.append(f"MACD轮动: {'成功' if macd_success else '失败'}")
    summary_parts.append(f"推送: {'成功' if push_success else '失败'}")
    summary = " | ".join(summary_parts)

    try:
        write_status_file(date_str, zz_success, nasdaq_success, macd_success,
                          push_success, errors, summary, logger)
    except Exception as e:
        logger.error(f"状态文件写入失败: {e}")

    logger.info("=" * 50)
    final_status = "成功" if (zz_success and nasdaq_success and macd_success and push_success) else "部分失败"
    logger.info(f"脚本执行完成 - {final_status}")
    logger.info(f"摘要: {summary}")
    logger.info("=" * 50)

    return 0 if (zz_success and nasdaq_success and macd_success and push_success) else 1


def _write_log_backup(zz_result, nasdaq_result, macd_result, pos, logger):
    try:
        log_file = os.path.join(LOGS_DIR, "combined_notifications.log")
        with open(log_file, "a", encoding="utf-8") as f:
            f.write("=" * 60 + "\n")
            f.write(f"日志备用渠道 - {datetime.now(BEIJING_TZ).isoformat()}\n")
            f.write("=" * 60 + "\n")

            f.write(f"[持仓状态] {json.dumps(pos, ensure_ascii=False)}\n")

            if zz_result:
                if zz_result.get("holiday"):
                    f.write(f"[中证红利] 今日休市，最后一根={_safe_get(zz_result, 'daily_last_date')}\n")
                else:
                    f.write(f"[中证红利] 日期={_safe_get(zz_result, 'analysis_date')}, ")
                    f.write(f"收盘={_safe_get(zz_result, 'current_price')}{ZZ_PRICE_UNIT}, ")
                    f.write(f"MA250={_safe_get(zz_result, 'ma_value')}{ZZ_PRICE_UNIT}, ")
                    f.write(f"偏离度={_safe_get(zz_result, 'deviation')}%, ")
                    f.write(f"日线最后一根={_safe_get(zz_result, 'daily_last_date')}\n")
            else:
                f.write("[中证红利] 数据获取失败\n")

            if nasdaq_result:
                f.write(f"[纳斯达克100] 日期={_safe_get(nasdaq_result, 'analysis_date')}, ")
                f.write(f"价格={_safe_get(nasdaq_result, 'current_price')}{NASDAQ_PRICE_UNIT}, ")
                f.write(f"均线={_safe_get(nasdaq_result, 'ma_value')}{NASDAQ_PRICE_UNIT}, ")
                f.write(f"偏离度={_safe_get(nasdaq_result, 'deviation')}%, ")
                f.write(f"近1年最高={_safe_get(nasdaq_result, 'high_1y')}{NASDAQ_PRICE_UNIT}, ")
                f.write(f"回撤={_safe_get(nasdaq_result, 'drawdown')}%, ")
                pe_data = nasdaq_result.get("pe_data")
                if pe_data:
                    f.write(f"PE={_safe_get(pe_data, 'pe')}({_safe_get(pe_data, 'pe_pct')}%), ")
                    f.write(f"PB={_safe_get(pe_data, 'pb')}({_safe_get(pe_data, 'pb_pct')}%), ")
                    f.write(f"评级={_safe_get(pe_data, 'rating')}, ")
                f.write(f"状态={_safe_get(nasdaq_result, 'status')}, ")
                f.write(f"建议={_safe_get(nasdaq_result, 'advice')}\n")
            else:
                f.write("[纳斯达克100] 数据获取失败\n")

            if macd_result:
                if macd_result.get("holiday"):
                    f.write(f"[MACD轮动] 今日休市，最后一根={_safe_get(macd_result, 'daily_last_date')}\n")
                else:
                    f.write(f"[MACD轮动] 日期={_safe_get(macd_result, 'analysis_date')}, ")
                    f.write(f"512480收盘={_safe_get(macd_result, 'close_512')}, ")
                    f.write(f"柱={_safe_get(macd_result, 'hist_prev')}→{_safe_get(macd_result, 'hist_today')}, ")
                    f.write(f"信号={_safe_get(macd_result, 'signal', None)}, ")
                    f.write(f"持仓={_safe_get(macd_result, 'holding', None)}, ")
                    f.write(f"买入={_safe_get(macd_result, 'buy_date', None)}, ")
                    f.write(f"持有={_safe_get(macd_result, 'hold_days', None)}天, ")
                    f.write(f"收益={_safe_get(macd_result, 'return_pct', None)}%\n")
            else:
                f.write("[MACD轮动] 数据获取失败\n")

            f.write("\n")
        logger.info("日志备用渠道已记录")
    except Exception as e:
        logger.error(f"日志备用渠道写入失败: {e}")


if __name__ == "__main__":
    sys.exit(main())
