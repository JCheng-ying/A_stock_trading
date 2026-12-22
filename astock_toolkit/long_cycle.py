"""题材短线的"大周期"：这只涨停股过去几年有没有暴涨过一轮、跌下来没有、人走了多久、
月线/季线/年线现在什么状态——"暴涨过、跌透了、沉寂很久，又有人回来炒"。

数据：新浪按比例前复权日K（上市日起），汇总成月线存进 data/long_history.sqlite3。
不能用腾讯/东财的前复权做长周期——它们是减法复权，早年价格可能变成负数，涨跌幅全错。

打分和回测都只用"信号日之前已经走完的月份"（at），两边口径一致，也没有用到未来数据。
按比例复权下，之后再发生分红送股只会把整段历史同乘一个系数，比例类指标不变。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta

import numpy as np

from . import concurrency, config, data_source as ds

# 从"最像二次启动"到"最不像"排列，页面排序和分组都按这个顺序
STAGES = ["启动迹象", "有苗头", "沉寂", "已拉升", "高位未深跌", "近期暴涨", "无暴涨史"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS monthly (
    code TEXT, month TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, turnover REAL,
    PRIMARY KEY (code, month));
CREATE TABLE IF NOT EXISTS meta (
    code TEXT PRIMARY KEY, fetched_at TEXT, first_date TEXT, last_date TEXT,
    last_close REAL, ma60 REAL, ma250 REAL);
"""


@contextmanager
def _conn():
    conn = sqlite3.connect(config.LONG_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------

def _fetch_worker(code: str):
    """顶层函数（多进程要 pickle）。成功返回 (code, 月线行, meta)，失败返回 None。"""
    import akshare as ak
    try:
        df = ak.stock_zh_a_daily(symbol=ds.to_market_prefixed_symbol(code), adjust="qfq")
    except Exception:  # noqa: BLE001
        return None
    if df is None or df.empty:
        return None
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df[df["close"] > 0]
    if df.empty:
        return None
    dates = df["date"].astype(str)
    g = df.assign(month=dates.str[:7]).groupby("month", sort=True)
    m = g.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
              close=("close", "last"), volume=("volume", "sum"), turnover=("turnover", "mean"))
    rows = [(code, idx, float(r.open), float(r.high), float(r.low), float(r.close),
             float(r.volume), float(r.turnover or 0) * 100) for idx, r in m.iterrows()]
    closes = df["close"].to_numpy(float)
    meta = (code, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), dates.iloc[0], dates.iloc[-1],
            float(closes[-1]),
            float(closes[-60:].mean()) if len(closes) >= 60 else None,
            float(closes[-250:].mean()) if len(closes) >= 250 else None)
    return code, rows, meta


def refresh(codes: list[str], max_age_hours: float, workers: int = 6, log=print) -> int:
    """重抓缓存超过 max_age_hours 的股票，返回失败数。分批抓、分批落库；整批大面积失败
    （多半被限流了）就停手，已经抓到的保留，下次接着补。"""
    cutoff = (datetime.now() - timedelta(hours=max_age_hours)).strftime("%Y-%m-%d %H:%M:%S")
    with _conn() as c:
        fresh = {r["code"] for r in c.execute("SELECT code FROM meta WHERE fetched_at > ?", (cutoff,))}
    todo = [x for x in codes if x not in fresh]
    if not todo:
        return 0
    log(f"    长周期月线需要抓取 {len(todo)} 只（{len(codes) - len(todo)} 只缓存还新鲜）")
    failed = 0
    for i in range(0, len(todo), 300):
        chunk = todo[i:i + 300]
        results = concurrency.run_concurrent(chunk, _fetch_worker, max_workers=workers)
        with _conn() as c:
            for code, rows, meta in results:
                c.execute("DELETE FROM monthly WHERE code=?", (code,))
                c.executemany("INSERT INTO monthly VALUES (?,?,?,?,?,?,?,?)", rows)
                c.execute("INSERT OR REPLACE INTO meta VALUES (?,?,?,?,?,?,?)", meta)
        bad = len(chunk) - len(results)
        failed += bad
        log(f"    进度 {min(i + 300, len(todo))}/{len(todo)}，累计失败 {failed}")
        if bad > max(5, len(chunk) * 0.5):
            log("    这一批超过一半失败，多半被数据源限流了，停止继续抓。")
            failed += len(todo) - (i + len(chunk))
            break
    return failed


# ---------------------------------------------------------------------------
# 读取 + 识别
# ---------------------------------------------------------------------------

def load(codes) -> dict[str, dict]:
    """{code: {months, n(月序号), open, high, low, close, volume, turnover, last_date, flags}}"""
    codes = sorted(set(codes))
    buf: dict[str, list] = {}
    with _conn() as c:
        last = {r["code"]: r["last_date"] for r in c.execute("SELECT code, last_date FROM meta")}
        for i in range(0, len(codes), 500):
            part = codes[i:i + 500]
            q = f"SELECT * FROM monthly WHERE code IN ({','.join('?' * len(part))}) ORDER BY code, month"
            for r in c.execute(q, part):
                buf.setdefault(r["code"], []).append(tuple(r)[1:])
    out = {}
    for code, rows in buf.items():
        cols = list(zip(*rows))
        months = list(cols[0])
        s = {"months": months, "n": np.array([int(m[:4]) * 12 + int(m[5:7]) for m in months]),
             **{k: np.array(cols[i], float) for i, k in
                enumerate(["open", "high", "low", "close", "volume", "turnover"], start=1)},
             "last_date": last.get(code)}
        s["flags"] = _surge_flags(s)
        out[code] = s
    return out


def _surge_flags(s: dict) -> np.ndarray:
    """每个月是否处在"12个月内涨到N倍"的状态（只看当月及之前）。"""
    hi, lo = s["high"], s["low"]
    w, skip = config.LONG_SURGE_WINDOW_MONTHS, config.LONG_SKIP_IPO_MONTHS
    flags = np.zeros(len(hi), bool)
    for j in range(skip, len(hi)):
        flags[j] = hi[j] >= config.LONG_SURGE_MULTIPLE * lo[max(skip, j - w + 1):j + 1].min()
    return flags


def _rounds(idx: np.ndarray) -> list[list[int]]:
    """把"暴涨状态"的月份合并成一轮一轮的行情（相隔不超过6个月算同一轮）。"""
    out: list[list[int]] = []
    for j in idx:
        if out and j - out[-1][-1] <= 6:
            out[-1].append(int(j))
        else:
            out.append([int(j)])
    return out


def _period_ma_above(s: dict, t: int, period_of, k: int) -> bool | None:
    """收盘是否站上最近 k 个周期（季/年）收盘价的均值。周期收盘 = 该周期内最后一个月的收盘。"""
    closes: dict = {}
    for i in range(t + 1):
        closes[period_of(int(s["n"][i]))] = s["close"][i]
    values = list(closes.values())
    if len(values) < k:
        return None
    return bool(values[-1] > sum(values[-k:]) / k)


def features(s: dict, t: int) -> dict | None:
    """截止第 t 根月线（含）的大周期特征。上市不满两年返回 None。"""
    if t < 2 * 12 - 1:
        return None
    n, hi, lo, close, turn = s["n"], s["high"], s["low"], s["close"], s["turnover"]
    m = config.LONG_TREND_MA_MONTHS
    five_years = close[max(0, t - 59):t + 1]
    ratio = None
    if turn[t - 14:t - 2].mean() > 0:
        ratio = float(turn[t - 2:t + 1].mean() / turn[t - 14:t - 2].mean())
    f = {
        "through": s["months"][t],
        "above_m": bool(close[t] > close[t - m + 1:t + 1].mean()),
        "above_q": _period_ma_above(s, t, lambda x: (x - 1) // 3, 5),
        "above_y": _period_ma_above(s, t, lambda x: (x - 1) // 12, 5),
        "pos5y": round(float((five_years[:-1] < close[t]).mean()) * 100, 1),
        "vol_ratio": None if ratio is None else round(ratio, 2),
        "rounds": 0, "stage": "无暴涨史",
    }
    rounds = [r for r in _rounds(np.flatnonzero(s["flags"][:t + 1]))
              if n[t] - n[r[-1]] <= config.LONG_LOOKBACK_MONTHS]
    if not rounds:
        return f
    start, last = rounds[-1][0], rounds[-1][-1]
    peak = start + int(np.argmax(hi[start:min(t, last + 6) + 1]))
    base_from = max(config.LONG_SKIP_IPO_MONTHS, peak - config.LONG_SURGE_WINDOW_MONTHS + 1)
    base = lo[base_from:peak + 1].min()
    post_low = lo[peak + 1:t + 1].min() if t > peak else close[t]
    age = int(n[t] - n[peak])
    drawdown = float(1 - post_low / hi[peak])
    from_peak = float(close[t] / hi[peak] - 1)
    off_low = float(close[t] / post_low - 1)
    vol_up = ratio is not None and ratio >= config.LONG_VOL_UP_RATIO

    if age < config.LONG_MIN_MONTHS_SINCE_PEAK:
        stage = "近期暴涨"
    elif drawdown < config.LONG_MIN_DRAWDOWN:
        stage = "高位未深跌"
    elif off_low >= config.LONG_RALLIED_OFF_LOW or from_peak > config.LONG_RALLIED_FROM_PEAK:
        stage = "已拉升"
    elif vol_up and f["above_m"]:
        stage = "启动迹象"
    elif vol_up or f["above_m"]:
        stage = "有苗头"
    else:
        stage = "沉寂"
    f.update({
        "stage": stage, "rounds": len(rounds), "surge_pct": round((float(hi[peak] / base) - 1) * 100),
        "peak_month": s["months"][peak], "months_since_peak": age,
        "drawdown": round(drawdown * 100, 1), "from_peak": round(from_peak * 100, 1),
        "off_low": round(off_low * 100, 1),
    })
    return f


def at(data: dict, code: str, date: str) -> dict | None:
    """date 这天看得到的大周期：只用 date 所在月份之前、已经走完的月线。"""
    s = data.get(code)
    if s is None:
        return None
    t = int(np.searchsorted(s["n"], int(date[:4]) * 12 + int(date[5:7]))) - 1
    return features(s, t) if t >= 0 else None


def score(f: dict | None) -> float | None:
    """"大周期"子分(0~10)，按 config.THEME_CYCLE_SCORE。上市太短或没数据返回 None，不参与计分。"""
    return None if f is None else config.THEME_CYCLE_SCORE.get(f["stage"])
