"""题材短线的历史回测和权重校准。

问的问题：某天收盘后看到这张涨停股榜单，**第二天开盘买入**，之后拿得到什么收益？榜单上的
各个因子/综合分能不能把好的和差的分开？

口径（刻意保守，跟实盘能做到的一致）：
  - 当天收盘涨停通常买不进，所以入场价 = 次日开盘价；次日开盘就在涨停价的视为买不到，剔除
    （单独统计比例）。
  - A股 T+1：次日买入最早后天卖，所以持有期从 T+2 起（T+2/T+3/T+5/T+10 收盘卖出）。
  - 扣 config.BACKTEST_COST_PCT 的往返成本。
  - 因子只用当天及以前的数据；打分直接调用线上的 theme_scanner 函数，校准的就是页面上那套分。
已知做不到的（结论要打折看）：见 LIMITATIONS。
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import config, data_source as ds, long_cycle as lc, theme_scanner as ts
from .concurrency import run_concurrent

HOLD_DAYS = (2, 3, 5, 10)
# "大周期"即使没计进综合分也照样检验
FACTORS = list(config.THEME_SCORE_WEIGHTS) + ([] if "大周期" in config.THEME_SCORE_WEIGHTS else ["大周期"])

LIMITATIONS = [
    "只有约一年数据（同花顺涨停池的回溯上限），只覆盖了这一段行情风格。",
    "龙虎榜只用了净买额占比，没有席位明细（机构/知名席位那部分加减分没有回测）。",
    "风险项扣分没有回测（历史公告拿不到完整的时点数据）。",
    "概念题材缺失时，回测里题材/身位两项按缺失处理（线上是退回按行业算）。",
    "涨停原因是同花顺编辑归纳的，可能事后修订过（有轻微“事后诸葛”的风险）。",
    "卖出时默认能按收盘价成交，没考虑跌停卖不掉，实际亏损可能更大。",
    "已退市、拿不到K线的股票被丢掉了（幸存者偏差）。",
    "大周期只用信号日之前走完的月份计算；它的阶段划分和打分是看结果之前定的，没有按回测调过。",
]


# ---------------------------------------------------------------------------
# 一、历史数据抓取（缓存在单独的 sqlite 文件里）
# ---------------------------------------------------------------------------

def _conn():
    c = sqlite3.connect(config.BACKTEST_DB_PATH, timeout=30)
    c.executescript(
        "CREATE TABLE IF NOT EXISTS ths(date TEXT PRIMARY KEY, json TEXT);"
        "CREATE TABLE IF NOT EXISTS kline(code TEXT, date TEXT, open REAL, close REAL, high REAL, low REAL,"
        " volume REAL, PRIMARY KEY(code,date));"
        "CREATE TABLE IF NOT EXISTS kline_meta(code TEXT PRIMARY KEY, fetched_end TEXT);"
        "CREATE TABLE IF NOT EXISTS lhb(date TEXT, code TEXT, net_buy REAL, net_ratio REAL, PRIMARY KEY(date,code));"
        "CREATE TABLE IF NOT EXISTS lhb_meta(month TEXT PRIMARY KEY, fetched_end TEXT);")
    return c


def last_complete_day() -> date:
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    d = now.date() if (now.hour, now.minute) >= (15, 30) else now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def fetch_pools(end: date, log=print) -> list[str]:
    """从 end 往回抓同花顺涨停池，直到接口给不出数据（约一年）。返回有数据的交易日（升序）。"""
    with _conn() as c:
        have = {r[0] for r in c.execute("SELECT date FROM ths")}
    todo = [d for d in (end - timedelta(days=i) for i in range(430))
            if d.weekday() < 5 and d.isoformat() not in have]
    if todo:
        log(f"  抓涨停池：{len(todo)} 个工作日（节假日和超出回溯范围的会是空的）...")
        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(lambda d: (d, ds.get_ths_limit_up(d.strftime("%Y%m%d"))), todo))
        with _conn() as c:
            c.executemany("INSERT OR REPLACE INTO ths VALUES (?,?)",
                          [(d.isoformat(), json.dumps(rows, ensure_ascii=False)) for d, rows in results if rows])
        failed = sum(1 for _, rows in results if rows is None)
        if failed:
            log(f"  ⚠️ {failed} 天请求失败，重跑本脚本会补。")
    with _conn() as c:
        return [r[0] for r in c.execute("SELECT date FROM ths WHERE date<=? ORDER BY date", (end.isoformat(),))]


def _kline_worker(args):
    code, end = args
    return code, ds.get_qfq_daily(code, "20240601", end.replace("-", ""))


def fetch_klines(codes: list[str], end: str, log=print) -> None:
    """分批抓，一批里失败过半就停手——多半是数据源在限流，硬冲只会让封得更久。
    已经抓到的留在缓存里，过一会儿重跑本脚本接着补。
    """
    with _conn() as c:
        done = {r[0] for r in c.execute("SELECT code FROM kline_meta WHERE fetched_end>=?", (end,))}
    todo = [x for x in codes if x not in done]
    if not todo:
        return
    log(f"  抓日K：{len(todo)} 只股票 ...")
    for start in range(0, len(todo), 200):
        chunk = todo[start:start + 200]
        got = run_concurrent([(x, end) for x in chunk], _kline_worker, max_workers=4)
        good = [(code, rows) for code, rows in got if rows]
        with _conn() as c:
            for code, rows in good:  # 前复权价会随除权整体变化，整只覆盖
                c.execute("DELETE FROM kline WHERE code=?", (code,))
                c.executemany("INSERT OR REPLACE INTO kline VALUES (?,?,?,?,?,?,?)",
                              [(code, *r) for r in rows if r[0] <= end])
                c.execute("INSERT OR REPLACE INTO kline_meta VALUES (?,?)", (code, end))
        log(f"    {start + len(chunk)}/{len(todo)}（本批成功 {len(good)}/{len(chunk)}）")
        if len(good) < len(chunk) / 2:
            log("  ⚠️ 失败过半，停止抓取（数据源可能在限流），过一会儿重跑接着补。")
            return


def fetch_lhb(dates: list[str], log=print) -> None:
    months: dict[str, list[str]] = {}
    for d in dates:
        months.setdefault(d[:7], []).append(d)
    with _conn() as c:
        have = dict(c.execute("SELECT month, fetched_end FROM lhb_meta"))
    for month, ds_ in sorted(months.items()):
        if have.get(month, "") >= ds_[-1]:
            continue
        rows = ds.get_lhb_board(ds_[0].replace("-", ""), ds_[-1].replace("-", ""))
        if not rows:
            log(f"  ⚠️ {month} 龙虎榜没取到，重跑会补。")
            continue
        with _conn() as c:
            c.executemany("INSERT OR REPLACE INTO lhb VALUES (?,?,?,?)",
                          [(r["date"], r["code"], r["net_buy"], r["net_ratio"]) for r in rows])
            c.execute("INSERT OR REPLACE INTO lhb_meta VALUES (?,?)", (month, ds_[-1]))
        log(f"  龙虎榜 {month}：{len(rows)} 条")


# ---------------------------------------------------------------------------
# 二、逐日复盘：打分（调用线上函数） + 打标签（之后实际涨跌）
# ---------------------------------------------------------------------------

def _limit(code: str) -> float:
    return 20.0 if code.startswith(("300", "301", "688", "689")) else 10.0


def _hhmmss(stamp) -> str | None:
    if not stamp:
        return None
    return datetime.fromtimestamp(int(stamp), ZoneInfo("Asia/Shanghai")).strftime("%H%M%S")


def build_samples(dates: list[str], log=print) -> tuple[pd.DataFrame, dict]:
    with _conn() as c:
        pools = {r[0]: json.loads(r[1]) for r in c.execute("SELECT date, json FROM ths")}
        bars: dict[str, list[dict]] = {}
        for code, d, o, cl, h, low, v in c.execute("SELECT * FROM kline ORDER BY code, date"):
            bars.setdefault(code, []).append({"date": d, "open": o, "close": cl, "high": h, "low": low, "volume": v})
        lhb: dict[str, list[dict]] = {}
        for d, code, nb, nr in c.execute("SELECT * FROM lhb"):
            lhb.setdefault(d, []).append({"date": d, "code": code, "net_buy": nb, "net_ratio": nr,
                                          "inst_net": None, "known_net": None, "reasons": "", "interp": None,
                                          "seats_fetched": 0, "inst_n": None, "hk_net": None, "known_n": None,
                                          "seats_json": None})
    cycle_data = lc.load(bars)
    index = {code: {b["date"]: i for i, b in enumerate(bs)} for code, bs in bars.items()}

    day_rows: dict[str, list[dict]] = {}
    dropped = 0
    for d in dates:
        rows = []
        for x in {r["code"]: r for r in pools.get(d, [])}.values():
            code = x["code"]
            if "ST" in x["name"].upper() or x.get("is_new") or (x.get("change_rate") or 0) < 9:
                continue
            i = index.get(code, {}).get(d)
            if i is None:
                dropped += 1
                continue
            b, boards = bars[code], 0
            while i - boards > 0 and b[i - boards]["close"] / b[i - boards - 1]["close"] - 1 >= (_limit(code) - 0.5) / 100:
                boards += 1
            cap, to = x.get("currency_value"), x.get("turnover_rate")
            rows.append({"date": d, "code": code, "name": x["name"], "industry": "无题材-" + code,
                         "board_count": max(1, boards), "first_seal": _hhmmss(x.get("first_limit_up_time")),
                         "break_count": int(x.get("open_num") or 0), "seal_amount": x.get("order_amount"),
                         "float_cap": cap, "turnover_rate": to, "amount": cap * to / 100 if cap and to else None,
                         "reason": x.get("reason_type"), "price": b[i]["close"], "pct_chg": x.get("change_rate")})
        day_rows[d] = rows

    samples = []
    for n, d in enumerate(dates):
        window = dates[max(0, n - config.THEME_FADE_LOOKBACK + 1): n + 1]
        wrows = [r for w in window for r in day_rows[w]]
        concepts = ts.build_concept_view(wrows, window)
        lhb_today = lhb.get(d, [])
        scored = ts.build_stock_view(wrows, [], d, hist_of=lambda c: bars.get(c, []), lhb_rows=lhb_today,
                                     lhb_ready=bool(lhb_today), concept_view=concepts,
                                     long_of=lambda c, day=d: lc.at(cycle_data, c, day))
        raw = {r["code"]: r for r in day_rows[d]}
        max_board = max((r["board_count"] for r in day_rows[d]), default=0)
        for s in scored:
            code = s["code"]
            sub = dict(s["sub_scores"])
            no_theme = s["theme"].endswith("（行业）")
            if no_theme:
                sub.pop("题材", None)
                sub.pop("身位", None)
            b, i = bars[code], index[code][d]
            row = {"date": d, "code": code, **{f: sub.get(f, np.nan) for f in FACTORS}}
            ch = s["character"] or {}
            lb = s["lhb"]
            row.update({
                "boards": s["board_count"], "first_seal": raw[code]["first_seal"], "breaks": s["break_count"],
                "seal_ratio": s["seal_ratio"], "turnover": s["turnover_rate"], "vol_ratio": s["vol_ratio"],
                "amount_yi": s["amount_yi"], "stage": None if no_theme else s["theme_stage"],
                "rank": None if no_theme else s["rank_in_theme"], "n_lu": ch.get("n_limit_up"),
                "pos250": ch.get("pos250"), "gain10": ch.get("gain10"),
                "lhb_state": None if not lhb_today else "未上榜" if lb is None else
                             "上榜净买" if (lb["net_ratio"] or 0) > 0 else "上榜净卖",
                "emotion": next(nm for up, nm in config.THEME_EMOTION_BOARD_BANDS if max_board <= up),
                "zt_count": len(day_rows[d]),
                "cycle": (s["cycle"] or {}).get("stage"),
            })
            row["next_close"] = row["open_gap"] = np.nan
            row["fillable"] = None
            for h in HOLD_DAYS:
                row[f"r{h}"] = np.nan
            if i + 1 < len(b):
                t, nx = b[i], b[i + 1]
                row["next_close"] = (nx["close"] / t["close"] - 1) * 100
                row["open_gap"] = (nx["open"] / t["close"] - 1) * 100
                row["fillable"] = bool(row["open_gap"] < _limit(code) - 0.3)
                if row["fillable"]:
                    for h in HOLD_DAYS:
                        if i + h < len(b):
                            row[f"r{h}"] = (b[i + h]["close"] / nx["open"] - 1) * 100 - config.BACKTEST_COST_PCT
            samples.append(row)
        if (n + 1) % 50 == 0:
            log(f"    复盘 {n + 1}/{len(dates)} 个交易日")
    if dropped > 0.03 * (dropped + len(samples)):
        raise RuntimeError(f"日K缺得太多（{dropped} 个样本没有K线，拿到 {len(samples)} 个），这样算出来的结论不可信。"
                           "过一会儿重跑本脚本补齐。")
    return pd.DataFrame(samples), {"dropped_no_kline": dropped}


# ---------------------------------------------------------------------------
# 三、统计与校准
# ---------------------------------------------------------------------------

def _f(v, nd=2):
    return None if v is None or pd.isna(v) else round(float(v), nd)


def stats_of(df: pd.DataFrame) -> dict:
    """一组样本的表现。next_close 是"次日收盘相对涨停收盘"（手里已经有才吃得到，仅供参考）；
    r2/r5 是"次日开盘买入"扣成本后的收益，只算买得到的。
    """
    known = df[df["fillable"].notna()]
    out = {"n": int(len(df)), "fill_rate": _f(known["fillable"].astype(float).mean(), 3) if len(known) else None,
           "next_close": _f(df["next_close"].mean())}
    for h in (2, 5):
        r = df[f"r{h}"].dropna()
        wins, losses = r[r > 0], r[r <= 0]
        out.update({f"n{h}": int(len(r)), f"mean{h}": _f(r.mean()), f"median{h}": _f(r.median()),
                    f"win{h}": _f((r > 0).mean(), 3) if len(r) else None,
                    f"pl{h}": _f(wins.mean() / -losses.mean()) if len(wins) and len(losses) and losses.mean() else None,
                    f"p5_{h}": _f(r.quantile(0.05)) if len(r) else None})
    return out


def daily_ic(df: pd.DataFrame, col: str, target: str = "r2") -> dict:
    """每个交易日在当天样本里算 col 和之后收益的秩相关，再对所有交易日取平均。
    这正是"同一天内用它排序有没有用"。t = 均值/标准差*√天数（持有期有重叠，t 偏乐观）。
    """
    ics = []
    for _, g in df[["date", col, target]].dropna().groupby("date"):
        if len(g) >= 10 and g[col].nunique() > 1:
            ics.append(g[col].rank().corr(g[target].rank()))
    ics = pd.Series(ics, dtype=float).dropna()
    if len(ics) < 5:
        return {"ic": None, "t": None, "days": int(len(ics)), "pos": None}
    return {"ic": _f(ics.mean(), 4), "t": _f(ics.mean() / ics.std() * np.sqrt(len(ics))) if ics.std() else None,
            "days": int(len(ics)), "pos": _f((ics > 0).mean(), 3)}


def composite(df: pd.DataFrame, weights: dict) -> pd.Series:
    """跟线上一样：缺失的子项不计入、权重重新归一。"""
    cols = [f for f in FACTORS if weights.get(f, 0) > 0]
    w = np.array([weights[f] for f in cols], dtype=float)
    x = df[cols].to_numpy(dtype=float)
    present = ~np.isnan(x)
    denom = (present * w).sum(axis=1)
    return pd.Series(np.where(denom > 0, np.nansum(x * w, axis=1) / np.where(denom > 0, denom, 1) * 10, np.nan),
                     index=df.index)


def evaluate_weights(df: pd.DataFrame, weights: dict) -> dict:
    d = df.assign(score=composite(df, weights))
    pct = d.groupby("date")["score"].rank(pct=True)
    top, bottom = d[pct > 0.8], d[pct <= 0.2]
    return {"ic2": daily_ic(d, "score", "r2"), "ic5": daily_ic(d, "score", "r5"),
            "top": stats_of(top), "bottom": stats_of(bottom), "all": stats_of(d)}


BUCKETS = {
    "连板数": ("boards", [0, 1, 2, 3, 100], ["首板", "2板", "3板", "4板及以上"]),
    "首次封板时间": ("first_seal_n", [0, 93000, 100000, 113000, 140000, 999999],
                  ["9:30前", "9:30~10:00", "10:00~11:30", "13:00~14:00", "14:00以后"]),
    "炸板次数": ("breaks", [-1, 0, 1, 3, 1000], ["0次", "1次", "2~3次", "4次以上"]),
    "封单占流通市值": ("seal_ratio", [-1, 0.5, 2, 5, 1000], ["<0.5%", "0.5~2%", "2~5%", "≥5%"]),
    "换手率": ("turnover", [-1, 3, 5, 15, 25, 1000], ["<3%", "3~5%", "5~15%", "15~25%", ">25%"]),
    "量比": ("vol_ratio", [-1, 0.8, 1.2, 1.5, 3, 5, 10000], ["<0.8", "0.8~1.2", "1.2~1.5", "1.5~3", "3~5", ">5"]),
    "成交额(亿)": ("amount_yi", [-1, 1, 2, 5, 20, 1e9], ["<1", "1~2", "2~5", "5~20", ">20"]),
    "近250日涨停次数": ("n_lu", [-1, 0, 1, 3, 7, 1000], ["0次", "1次", "2~3次", "4~7次", "8次以上"]),
    "一年价格分位": ("pos250", [-1, 30, 60, 85, 101], ["≤30%", "30~60%", "60~85%", ">85%"]),
    "近10日涨幅": ("gain10", [-100, 15, 30, 50, 10000], ["≤15%", "15~30%", "30~50%", ">50%"]),
    "题材内身位": ("rank", [0, 1, 2, 3, 1000], ["龙头", "第2", "第3", "第4及以后"]),
    "当日涨停家数": ("zt_count", [-1, 40, 60, 90, 10000], ["≤40", "41~60", "61~90", ">90"]),
}
CATEGORIES = {"题材阶段": ("stage", ["萌芽", "发酵", "高潮", "分歧", "退潮"]),
              "大周期阶段": ("cycle", lc.STAGES),
              "龙虎榜": ("lhb_state", ["未上榜", "上榜净买", "上榜净卖"]),
              "情绪阶段(最高连板)": ("emotion", [n for _, n in config.THEME_EMOTION_BOARD_BANDS])}


def bucket_tables(df: pd.DataFrame) -> dict:
    df = df.assign(first_seal_n=pd.to_numeric(df["first_seal"], errors="coerce"))
    out = {}
    for name, (col, edges, labels) in BUCKETS.items():
        cut = pd.cut(pd.to_numeric(df[col], errors="coerce"), edges, labels=labels)
        out[name] = [{"bucket": lb, **stats_of(df[cut == lb])} for lb in labels if (cut == lb).any()]
    for name, (col, labels) in CATEGORIES.items():
        out[name] = [{"bucket": lb, **stats_of(df[df[col] == lb])} for lb in labels if (df[col] == lb).any()]
    return out


def calibrate(df: pd.DataFrame, dates: list[str]) -> dict:
    """前 70% 交易日定权重（权重 ∝ 训练段的正 IC），后 30% 检验。只有检验段里新权重的排序能力
    和前20%收益都优于现行权重、IC 的 t>1、且前20%比全部股票平均至少高0.1个百分点，才建议采用。
    """
    cut = int(len(dates) * config.BACKTEST_TRAIN_FRACTION)
    train_dates, test_dates = dates[:max(0, cut - config.BACKTEST_EMBARGO_DAYS)], dates[cut:]
    train, test = df[df["date"].isin(set(train_dates))], df[df["date"].isin(set(test_dates))]

    factors = {}
    for f in FACTORS:
        factors[f] = {"train": daily_ic(train, f), "test": daily_ic(test, f), "all": daily_ic(df, f),
                      "all5": daily_ic(df, f, "r5"), "next": daily_ic(df, f, "next_close")}
    pos = {f: max(0.0, factors[f]["train"]["ic"] or 0.0) for f in FACTORS}
    total = sum(pos.values())
    current = dict(config.THEME_SCORE_WEIGHTS)
    candidates = {"现行权重": current, "等权": {f: 10 for f in FACTORS}}
    candidates["现行去掉封板质量"] = {**current, "封板质量": 0}
    if "大周期" not in current:
        candidates["现行加大周期"] = {**current, "大周期": 10}
    else:
        candidates["现行去掉大周期"] = {**current, "大周期": 0}
    if total > 0:
        candidates["按训练段IC"] = {f: int(round(v / total * 100)) for f, v in pos.items()}
    results = {k: {"weights": w, "train": evaluate_weights(train, w), "test": evaluate_weights(test, w)}
               for k, w in candidates.items()}

    recommend = False
    if "按训练段IC" in results:
        new, cur = results["按训练段IC"]["test"], results["现行权重"]["test"]
        recommend = bool((new["ic2"]["ic"] or -1) > (cur["ic2"]["ic"] or -1)
                         and (new["top"]["mean2"] or -99) > (cur["top"]["mean2"] or -99)
                         and (new["ic2"]["t"] or 0) > 1
                         # 排序指标好看但挑出来的不比全部股票强，换了也没用
                         and (new["top"]["mean2"] or -99) > (new["all"]["mean2"] or -99) + 0.1)
    return {"train_range": [train_dates[0], train_dates[-1]], "test_range": [test_dates[0], test_dates[-1]],
            "factors": factors, "candidates": results, "recommend_new": recommend}


def run(log=print, offline: bool = False) -> dict:
    end = last_complete_day()
    log(f"[{datetime.now():%H:%M:%S}] 回测截止日 {end}")
    if offline:   # 只用缓存里已有的数据重算（改了打分规则时用），区间沿用上一次的结果
        with open(config.BACKTEST_RESULT_PATH, encoding="utf-8") as f:
            first, last = json.load(f)["range"]
        with _conn() as c:
            dates = [r[0] for r in c.execute("SELECT date FROM ths WHERE date BETWEEN ? AND ? ORDER BY date", (first, last))]
    else:
        dates = fetch_pools(end, log)
    log(f"[{datetime.now():%H:%M:%S}] 涨停池覆盖 {len(dates)} 个交易日（{dates[0]} ~ {dates[-1]}）")
    with _conn() as c:
        codes = sorted({x["code"] for r in c.execute("SELECT json FROM ths") for x in json.loads(r[0])})
    if not offline:
        fetch_klines(codes, end.isoformat(), log)
        lc.refresh(codes, 24 * 7, log=log)
        fetch_lhb(dates, log)
    log(f"[{datetime.now():%H:%M:%S}] 逐日复盘打分 ...")
    df, info = build_samples(dates, log)
    log(f"[{datetime.now():%H:%M:%S}] 样本 {len(df)} 个，做统计和校准 ...")
    used = sorted(df["date"].unique())
    result = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "range": [used[0], used[-1]], "days": len(used), "samples": int(len(df)),
        "cost": config.BACKTEST_COST_PCT, "dropped_no_kline": info["dropped_no_kline"],
        "overall": stats_of(df), "buckets": bucket_tables(df),
        "calibration": calibrate(df, used), "limitations": LIMITATIONS,
    }
    with open(config.BACKTEST_RESULT_PATH, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    df.to_csv("data/backtest_samples.csv", index=False)
    return result
