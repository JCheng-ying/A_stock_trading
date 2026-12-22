"""第三个股票池"题材短线"：把每日涨停池/炸板池/跌停池/昨日涨停池存成按日累积的
原始数据（scan_theme.py 负责拉取和落库），再在生成网页时按 config 里的阈值现算出
派生指标——这样以后调阈值，历史每一天的阶段/警示都会跟着重算，不用重新抓数据。

分三层（对应页面上从上到下的三块）：
  1. 情绪：全市场涨停/跌停/炸板率/最高连板/昨日涨停今日溢价/指数趋势 -> 阶段 + 警示标签。
     情绪对同一天所有股票都一样，所以它只做"闸门/提示"，不参与个股打分。
  2. 题材：按涨停池自带的"所属行业"汇总（不是概念题材，概念题材留到第二阶段）
     -> 涨停家数、炸板率、最高连板、近几日趋势 -> 阶段（萌芽/发酵/高潮/分歧/退潮）。
  3. 个股：当日涨停的股票，算题材内身位、封单占流通市值比例等，再给一个初版综合分。

所有阈值来自 config.THEME_*，都只是研报/经验转述的起点值、没有回测过，见 config.py 里的说明。
"""

from __future__ import annotations

import json

import pandas as pd

from . import config, long_cycle

# ---------------------------------------------------------------------------
# 一、原始数据 -> 落库用的行
# ---------------------------------------------------------------------------


def _t(v) -> str | None:
    """封板时间统一成 6 位 HHMMSS 字符串（接口里可能被解析成数字，补零）。"""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    return str(int(v)).zfill(6) if not isinstance(v, str) else v.zfill(6)


def _f(v):
    return None if v is None or (isinstance(v, float) and pd.isna(v)) else float(v)


def zt_rows_from_df(df: pd.DataFrame) -> list[dict]:
    return [{
        "code": r["代码"], "name": r["名称"], "industry": r["所属行业"],
        "board_count": int(r["连板数"]), "first_seal": _t(r["首次封板时间"]),
        "last_seal": _t(r["最后封板时间"]), "break_count": int(r["炸板次数"]),
        "seal_amount": _f(r["封板资金"]), "turnover_rate": _f(r["换手率"]),
        "float_cap": _f(r["流通市值"]), "total_cap": _f(r["总市值"]),
        "amount": _f(r["成交额"]), "pct_chg": _f(r["涨跌幅"]), "price": _f(r["最新价"]),
    } for _, r in df.iterrows()]


def zb_rows_from_df(df: pd.DataFrame) -> list[dict]:
    return [{
        "code": r["代码"], "name": r["名称"], "industry": r["所属行业"],
        "break_count": int(r["炸板次数"]), "first_seal": _t(r["首次封板时间"]),
        "turnover_rate": _f(r["换手率"]), "amount": _f(r["成交额"]), "pct_chg": _f(r["涨跌幅"]),
    } for _, r in df.iterrows()]


def sentiment_from_pools(pools: dict) -> dict:
    """pools 是 data_source.get_theme_pools 的返回值。拿不到的池子对应的字段留 None。"""
    s = {"zt_count": len(pools["zt"]),
         "zb_count": None if pools["zb"] is None else len(pools["zb"]),
         "dt_count": None if pools["dt"] is None else len(pools["dt"])}
    prev = pools["prev"]
    if prev is not None:
        s["prev_count"] = len(prev)
        if len(prev):
            s["prev_avg_pct"] = round(float(prev["涨跌幅"].mean()), 2)
            s["prev_up_ratio"] = round(float((prev["涨跌幅"] > 0).mean()), 3)
            lb = prev[prev["昨日连板数"] >= 2]
            s["prev_lb_count"] = len(lb)
            s["prev_lb_avg_pct"] = round(float(lb["涨跌幅"].mean()), 2) if len(lb) else None
    return s


# ---------------------------------------------------------------------------
# 二、情绪：阶段 + 警示
# ---------------------------------------------------------------------------


def classify_emotion(sent: dict, max_board: int) -> dict:
    """返回 {stage, warnings[]}。阶段只看最高连板数（config.THEME_EMOTION_BOARD_BANDS）；
    警示是一组独立的标签，取不到数据的项直接跳过，不会因为缺数据而误报。
    """
    stage = next((name for upper, name in config.THEME_EMOTION_BOARD_BANDS if max_board <= upper),
                 config.THEME_EMOTION_BOARD_BANDS[-1][1])
    warnings = []
    zt, zb, dt = sent.get("zt_count"), sent.get("zb_count"), sent.get("dt_count")
    if zt is not None and zt < config.THEME_ZT_MIN_COUNT:
        warnings.append(f"涨停家数偏少(<{config.THEME_ZT_MIN_COUNT})")
    if dt is not None and dt > config.THEME_DT_MAX_COUNT:
        warnings.append(f"跌停偏多(>{config.THEME_DT_MAX_COUNT})")
    if zt is not None and zb is not None and zt + zb > 0 and zb / (zt + zb) > config.THEME_BREAK_RATE_HIGH:
        warnings.append(f"炸板率高(>{config.THEME_BREAK_RATE_HIGH:.0%})")
    pp = sent.get("prev_avg_pct")
    if pp is not None and pp < config.THEME_PREV_PREMIUM_MIN:
        warnings.append("昨日涨停股今日平均亏钱")
    if sent.get("sh_close") is not None and sent.get("sh_ma20") is not None and sent["sh_close"] < sent["sh_ma20"]:
        warnings.append("上证低于20日线")
    return {"stage": stage, "warnings": warnings}


def build_sentiment_view(sent_rows: list[dict], zt_rows: list[dict]) -> list[dict]:
    """sent_rows: db.list_sentiment() 升序；zt_rows: 同期涨停池，用来取每天的最高连板数。"""
    max_board = {}
    for r in zt_rows:
        max_board[r["date"]] = max(max_board.get(r["date"], 0), r["board_count"] or 0)
    out = []
    for s in sent_rows:
        mb = max_board.get(s["date"], 0)
        total = (s["zt_count"] or 0) + (s["zb_count"] or 0) if s.get("zb_count") is not None else None
        out.append({
            **s, "max_board": mb,
            "break_rate": round(s["zb_count"] / total, 3) if total else None,
            **classify_emotion(s, mb),
        })
    return out


# ---------------------------------------------------------------------------
# 三、题材：按"所属行业"汇总 + 阶段
# ---------------------------------------------------------------------------


def classify_theme_stage(counts: list[int], break_rate: float | None) -> str:
    """counts: 该题材最近几个交易日（升序，最后一个是今天）的涨停家数。

    规则（先匹配先得）：
      分歧：今日涨停>=发酵起点，且题材内炸板率超过阈值；
      高潮：今日涨停>=高潮起点；
      退潮：近N日峰值>=发酵起点，今天已经跌回<发酵起点，或者只剩峰值的一半以下；
      发酵：今日涨停>=发酵起点（且没在回落）；
      萌芽：其余（今天只有1~2家，近期也没形成过规模）。
    """
    today = counts[-1]
    peak = max(counts[-config.THEME_FADE_LOOKBACK:])
    if today >= config.THEME_FERMENT_MIN and break_rate is not None and break_rate > config.THEME_DIVERGE_BREAK_RATE:
        return "分歧"
    if today >= config.THEME_CLIMAX_MIN:
        return "高潮"
    if peak >= config.THEME_FERMENT_MIN and (today < config.THEME_FERMENT_MIN or today <= peak / 2):
        return "退潮"
    if today >= config.THEME_FERMENT_MIN:
        return "发酵"
    return "萌芽"


def build_theme_view(zt_rows: list[dict], zb_rows: list[dict], dates: list[str]) -> list[dict]:
    """dates: 升序的最近若干个交易日，最后一个是"今天"。只返回今天有涨停、或近期出现
    过规模（峰值>=发酵起点）的题材，按今日涨停家数降序。
    """
    today = dates[-1]
    zt_df = pd.DataFrame(zt_rows)
    zb_df = pd.DataFrame(zb_rows)
    if zt_df.empty:
        return []
    window = dates[-config.THEME_FADE_LOOKBACK:]
    hist = zt_df[zt_df["date"].isin(window)].groupby(["industry", "date"]).size()
    zb_today = zb_df[zb_df["date"] == today].groupby("industry").size() if not zb_df.empty else pd.Series(dtype=int)
    zt_today = zt_df[zt_df["date"] == today]

    out = []
    for industry in sorted(set(hist.index.get_level_values(0))):
        counts = [int(hist.get((industry, d), 0)) for d in window]
        if counts[-1] == 0 and max(counts) < config.THEME_FERMENT_MIN:
            continue
        zb_n = int(zb_today.get(industry, 0))
        n_today = counts[-1]
        break_rate = round(zb_n / (n_today + zb_n), 3) if (n_today + zb_n) else None
        sub = zt_today[zt_today["industry"] == industry]
        leader = None
        if len(sub):
            top = sub.sort_values(["board_count", "first_seal"], ascending=[False, True]).iloc[0]
            leader = f"{top['name']}({int(top['board_count'])}板)"
        out.append({
            "industry": industry, "zt_count": n_today, "delta": n_today - counts[-2] if len(counts) >= 2 else None,
            "history": counts, "zb_count": zb_n, "break_rate": break_rate,
            "max_board": int(sub["board_count"].max()) if len(sub) else 0,
            "amount_yi": round(float(sub["amount"].sum()) / 1e8, 1) if len(sub) else 0.0,
            "leader": leader, "stage": classify_theme_stage(counts, break_rate),
        })
    out.sort(key=lambda r: (-r["zt_count"], -r["max_board"]))
    return out


# ---------------------------------------------------------------------------
# 三之二、概念题材：按"涨停原因"标签汇总
# ---------------------------------------------------------------------------


def split_tags(reason: str | None) -> list[str]:
    """"AI智能硬件+端侧AI+股权激励" -> ["AI智能硬件", "端侧AI"]（公司事件类标签去掉）。"""
    tags = [t.strip() for t in (reason or "").split("+")]
    return list(dict.fromkeys(t for t in tags if t and not any(w in t for w in config.THEME_TAG_IGNORE)))


def _leader_order(r: dict):
    return (-(r["board_count"] or 0), r["first_seal"] or "999999")


def build_concept_view(zt_rows: list[dict], dates: list[str]) -> list[dict]:
    """一只股票有几个标签就算进几个题材。只用"取到了涨停原因"的交易日；今天没取到就返回空
    （页面和个股分退回按行业）。同义标签不合并（"机器人""人形机器人"分开算）。
    只返回今天至少 THEME_CONCEPT_MIN_STOCKS 只、或近期出现过规模的题材。
    """
    today = dates[-1]
    with_reason = {r["date"] for r in zt_rows if r.get("reason")}
    if today not in with_reason:
        return []
    window = [d for d in dates if d in with_reason][-config.THEME_FADE_LOOKBACK:]
    members: dict[str, dict[str, list[dict]]] = {}
    for r in zt_rows:
        if r["date"] in window:
            for t in split_tags(r.get("reason")):
                members.setdefault(t, {}).setdefault(r["date"], []).append(r)
    out = []
    for tag, by_date in members.items():
        counts = [len(by_date.get(d, [])) for d in window]
        if counts[-1] < config.THEME_CONCEPT_MIN_STOCKS and max(counts) < config.THEME_FERMENT_MIN:
            continue
        todays = sorted(by_date.get(today, []), key=_leader_order)
        out.append({
            "tag": tag, "zt_count": counts[-1], "history": counts,
            "delta": counts[-1] - counts[-2] if len(counts) >= 2 else None,
            "max_board": max((r["board_count"] or 0 for r in todays), default=0),
            "amount_yi": round(sum(r["amount"] or 0 for r in todays) / 1e8, 1),
            "leader": f"{todays[0]['name']}({todays[0]['board_count']}板)" if todays else None,
            "stage": classify_theme_stage(counts, None),   # 炸板池不带涨停原因，这里判不了"分歧"
        })
    out.sort(key=lambda r: (-r["zt_count"], -r["max_board"], -r["amount_yi"]))
    return out


# ---------------------------------------------------------------------------
# 四、个股：身位 + 封板质量 + 初版综合分
# ---------------------------------------------------------------------------


def _seal_time_score(t: str | None) -> float:
    if not t:
        return 5.0
    if t <= "093000":
        return 10.0   # 开盘/竞价就封死
    if t <= "100000":
        return 8.0
    if t <= "113000":
        return 6.0
    if t <= "140000":
        return 4.0
    return 2.0        # 尾盘偷袭


def _seal_ratio_score(ratio_pct: float | None) -> float:
    if ratio_pct is None:
        return 5.0
    return 10.0 if ratio_pct >= 5 else 8.0 if ratio_pct >= 2 else 6.0 if ratio_pct >= 0.5 else 3.0


def _turnover_score(t: float | None) -> float:
    if t is None:
        return 5.0
    if 5 <= t <= 15:
        return 10.0   # 资料里的"活跃健康区间"
    if 3 <= t < 5 or 15 < t <= 25:
        return 6.0
    return 4.0 if t < 3 else 3.0


def _liquidity_score(amount_yi: float | None) -> float:
    if amount_yi is None:
        return 5.0
    return 10.0 if amount_yi >= 5 else 8.0 if amount_yi >= 2 else 6.0 if amount_yi >= 1 else 4.0 if amount_yi >= 0.5 else 1.0


def _limit_pct(code: str) -> float:
    return 19.5 if str(code).startswith(("300", "301", "688", "689")) else 9.5


def stock_character_and_position(rows: list[dict], code: str, today: str,
                                 today_close: float | None = None) -> dict | None:
    """用本地 price_cache 的日K（升序）算"股性"和"位置"，截止到 today（含）。
    少于60个交易日（次新股等）返回 None——样本太少，算出来没意义。

    股性（过去250个交易日内，不含今天）：
      n_limit_up   涨停次数（涨幅>=主板9.5%/创业科创19.5%，用收盘价自己算涨跌幅，不信缓存里那列）；
      next_avg     涨停次日平均涨幅（次日收盘相对涨停日收盘）、next_up_rate 次日上涨占比、n_next 样本数；
      promote_rate 涨停次日继续涨停的占比（连板能力）。
    位置（截止今天）：
      pos250       今天收盘价在过去250日收盘价里的分位(0~100，越低越是低位)；
      gain10       近10个交易日累计涨幅(%)，含今天；
      dev_ma20     今天收盘相对20日均线的偏离(%)；
      from_high250 今天收盘距近250日最高价的跌幅(%，<=0)；
      ma_bull      5/10/20日均线多头排列（MA5>MA10>MA20 且收盘>MA5）。
    """
    rows = [r for r in rows if r["date"] <= today and r.get("close")]
    # 历史行情源偶尔比涨停池晚一天出当天的K线（东财连不上退到新浪时就会）。涨停池里的股票
    # 收盘就在涨停价，所以当天的收盘价=最高价=涨停池里的最新价，可以直接补一根"当天"的K线，
    # 不用等行情源。股性/位置只用到收盘价和最高价，开盘/最低/成交量用不到。
    if rows and rows[-1]["date"] < today and today_close:
        rows = rows + [{"date": today, "close": today_close, "high": today_close}]
    if len(rows) < 60 or rows[-1]["date"] != today:
        return None
    win = rows[-251:]
    closes = [r["close"] for r in win]
    thr = _limit_pct(code)
    pct = [None] + [(closes[i] / closes[i - 1] - 1) * 100 for i in range(1, len(closes))]
    is_lu = [p is not None and p >= thr for p in pct]
    past = range(1, len(win) - 1)                      # 不含今天；留出"次日"
    lu_days = [i for i in past if is_lu[i]]
    nexts = [pct[i + 1] for i in lu_days]
    out = {
        "n_limit_up": sum(1 for i in range(1, len(win) - 1) if is_lu[i]),
        "n_next": len(nexts),
        "next_avg": round(sum(nexts) / len(nexts), 2) if nexts else None,
        "next_up_rate": round(sum(1 for x in nexts if x > 0) / len(nexts), 3) if nexts else None,
        "promote_rate": round(sum(1 for i in lu_days if is_lu[i + 1]) / len(lu_days), 3) if lu_days else None,
    }
    c = closes[-1]
    out["pos250"] = round(sum(1 for x in closes[:-1] if x < c) / max(1, len(closes) - 1) * 100, 1)
    out["gain10"] = round((c / closes[-11] - 1) * 100, 2) if len(closes) >= 11 else None
    ma = lambda n: sum(closes[-n:]) / n  # noqa: E731
    out["dev_ma20"] = round((c / ma(20) - 1) * 100, 2)
    out["from_high250"] = round((c / max(r["high"] or r["close"] for r in win) - 1) * 100, 2)
    out["ma_bull"] = bool(ma(5) > ma(10) > ma(20) and c > ma(5))
    return out


def _character_score(ch: dict | None) -> float | None:
    """股性分(0~10)：涨停活跃度 40% + 次日溢价 35% + 连板晋级率 25%。样本不足3次的子项按中性5分。"""
    if ch is None:
        return None
    n = ch["n_limit_up"]
    activity = 10.0 if n >= 8 else 8.0 if n >= 4 else 6.0 if n >= 2 else 4.0 if n == 1 else 2.0
    enough = ch["n_next"] >= 3
    na = ch["next_avg"]
    premium = 5.0 if not enough else 10.0 if na >= 3 else 8.0 if na >= 1.5 else 6.0 if na >= 0 else 4.0 if na >= -2 else 2.0
    pr = ch["promote_rate"]
    promote = 5.0 if not enough else 10.0 if pr >= 0.35 else 8.0 if pr >= 0.2 else 6.0 if pr >= 0.1 else 4.0
    return round(0.4 * activity + 0.35 * premium + 0.25 * promote, 1)


def _position_score(ch: dict | None) -> float | None:
    """位置分(0~10)：低位、短期没涨太多更优（资料里"低位首板成功率高、高位接力风险大"）；均线多头+1。"""
    if ch is None:
        return None
    p = ch["pos250"]
    pos = 10.0 if p <= 30 else 8.0 if p <= 60 else 5.0 if p <= 85 else 3.0
    g = ch["gain10"]
    gain = 5.0 if g is None else 10.0 if g <= 15 else 7.0 if g <= 30 else 4.0 if g <= 50 else 2.0
    return min(10.0, 0.5 * pos + 0.5 * gain + (1.0 if ch["ma_bull"] else 0.0))


def _lhb_score(lhb: dict | None, lhb_ready: bool) -> float | None:
    """龙虎榜分(0~10)。榜单还没发布（lhb_ready=False）→ None，这一项不参与当天所有股票的计分；
    发布了但这只没上榜 → 中性5分（上不上榜本身不说明方向）；上榜按净买额占比定基准，
    机构净买/命中知名席位净买各+1，机构净卖-1。
    """
    if not lhb_ready:
        return None
    if lhb is None:
        return 5.0
    r = lhb.get("net_ratio")
    base = 5.0 if r is None else 9.0 if r >= 10 else 7.0 if r >= 3 else 6.0 if r > 0 else 3.0 if r > -5 else 1.0
    if (lhb.get("inst_net") or 0) > 0:
        base += 1
    elif (lhb.get("inst_net") or 0) < 0:
        base -= 1
    if (lhb.get("known_net") or 0) > 0:
        base += 1
    return max(0.0, min(10.0, base))


def _volume_ratio(rows: list[dict], today: str) -> float | None:
    """量比（日线口径）= 当天成交量 / 此前5个交易日平均成交量。本地日K还没有当天那根就返回 None。"""
    rows = [r for r in rows if r["date"] <= today]
    if len(rows) < 6 or rows[-1]["date"] != today or not rows[-1].get("volume"):
        return None
    prev = [r["volume"] for r in rows[-6:-1] if r.get("volume")]
    return round(rows[-1]["volume"] / (sum(prev) / len(prev)), 2) if len(prev) == 5 else None


def _volume_ratio_score(vr: float | None, sealed_early: bool) -> float | None:
    """量比分(0~10)：1.5~3 倍最好（资料："量比>1.5 说明资金抢筹"），超过3~5倍要警惕过度换手和
    分歧；缩量(<0.8)本身偏弱，但"早盘封死且没炸过板"的缩量涨停封得更牢（资料原话），给7分。
    """
    if vr is None:
        return None
    if vr < 0.8:
        return 7.0 if sealed_early else 4.0
    if vr < 1.2:
        return 5.0
    if vr < 1.5:
        return 8.0
    if vr <= 3:
        return 10.0
    return 6.0 if vr <= 5 else 3.0


# 标题关键词 -> 风险类型。每条：(类型, 命中任一, 排除任一)。按公告标题匹配，只能算提示：
# "不减持承诺""减持计划终止"这类不算减持；再融资的"审核问询函"是常规流程，不算监管问询。
_RISK_RULES = [
    ("退市风险", ("退市风险", "终止上市"), ("撤销", "消除", "不存在")),
    ("立案调查", ("立案",), ("结案", "撤销")),
    ("减持", ("减持",), ("不减持", "终止", "未减持", "未实施", "承诺", "回购股份减持")),
    ("监管函/问询", ("问询函", "关注函", "监管函", "警示函", "监管措施", "纪律处分", "行政处罚"),
     ("审核问询", "审核中心", "募集说明书", "发行股票", "非本公司")),
    ("严重异动/停牌核查", ("严重异常波动", "停牌核查"), ("复牌",)),
    ("诉讼/冻结/违约", ("诉讼", "仲裁", "冻结", "违约"), ("解除冻结", "解冻", "撤诉", "胜诉")),
]


def risk_flags_from(announcements: list[tuple[str, str]], unlocks: list[tuple], since: str) -> list[dict]:
    """announcements: [(日期, 标题)]，只看 since 之后的；unlocks: [(日期, 比例, 类型)]。
    同一类型只留最近的一条，避免一件事的多份公告重复扣分。
    """
    found: dict = {}
    for day, title in sorted(announcements, reverse=True):
        if day < since:
            continue
        for kind, hit, skip in _RISK_RULES:
            if kind not in found and any(k in title for k in hit) and not any(k in title for k in skip):
                found[kind] = {"type": kind, "date": day, "title": title}
    if unlocks:
        total = sum(u[1] for u in unlocks)
        if total >= config.THEME_UNLOCK_MIN_RATIO:
            kind = "大额解禁" if total >= config.THEME_UNLOCK_BIG_RATIO else "解禁"
            first = min(unlocks)
            found[kind] = {"type": kind, "date": first[0],
                           "title": f"未来{config.THEME_UNLOCK_AHEAD_DAYS}天解禁约占流通市值{total:.1%}（{first[2]}）"}
    return list(found.values())


def build_stock_view(zt_rows: list[dict], theme_view: list[dict], today: str,
                     hist_of=None, lhb_rows: list[dict] | None = None, lhb_ready: bool = False,
                     risk_of: dict | None = None, bvps_of: dict | None = None,
                     concept_view: list[dict] | None = None, long_of=None) -> list[dict]:
    """今日涨停个股榜。每只给：题材及阶段、题材内身位、封单占流通市值%、各项子分和综合分。
    综合分 = 各子分(0~10)按 config.THEME_SCORE_WEIGHTS 加权，换算成0~100；拿不到的子项
    （没有历史行情→股性/位置，龙虎榜还没发布）不参与计分，剩下的权重重新归一。
    hist_of(code)->日K行列表（用来算股性/位置）；lhb_rows 是 db.list_lhb 的结果。
    long_of(code)->大周期特征（long_cycle.at），没有就不参与计分。
    最后减去风险扣分（config.THEME_RISK_PENALTY）。没回测过，只用来排序参考。
    """
    stage_of = {t["industry"]: t["stage"] for t in theme_view}
    count_of = {t["industry"]: t["zt_count"] for t in theme_view}
    today_rows = [r for r in zt_rows if r["date"] == today]
    w = config.THEME_SCORE_WEIGHTS
    lhb_of = {r["code"]: r for r in (lhb_rows or []) if r["date"] == today}

    by_industry: dict[str, list[dict]] = {}
    for r in today_rows:
        by_industry.setdefault(r["industry"], []).append(r)
    rank_of: dict[str, int] = {}
    for rows in by_industry.values():
        rows.sort(key=lambda r: (-(r["board_count"] or 0), r["first_seal"] or "999999"))
        for i, r in enumerate(rows, 1):
            rank_of[r["code"]] = i

    # 主题材：这只股票的标签里今天涨停家数最多的那个（并列取同花顺排在前面的）；
    # 家数不够 THEME_CONCEPT_MIN_STOCKS 就退回按行业。
    concept = {t["tag"]: t for t in (concept_view or [])}
    by_tag: dict[str, list[dict]] = {}
    for r in today_rows:
        for t in split_tags(r.get("reason")):
            by_tag.setdefault(t, []).append(r)
    for rows in by_tag.values():
        rows.sort(key=_leader_order)

    out = []
    for r in today_rows:
        industry = r["industry"]
        tags = [t for t in split_tags(r.get("reason")) if t in concept
                and concept[t]["zt_count"] >= config.THEME_CONCEPT_MIN_STOCKS]
        if tags:
            theme = max(tags, key=lambda t: concept[t]["zt_count"])
            stage, theme_n = concept[theme]["stage"], concept[theme]["zt_count"]
            rank = [x["code"] for x in by_tag[theme]].index(r["code"]) + 1
        else:
            theme, stage = industry + "（行业）", stage_of.get(industry, "萌芽")
            theme_n, rank = count_of.get(industry, len(by_industry[industry])), rank_of[r["code"]]
        seal_ratio = (r["seal_amount"] / r["float_cap"] * 100) if r.get("seal_amount") is not None and r.get("float_cap") else None
        amount_yi = r["amount"] / 1e8 if r.get("amount") else None
        sub = {
            "题材": config.THEME_STAGE_SCORE.get(stage, 5),
            "身位": 10.0 if rank == 1 else 8.0 if rank == 2 else 6.0 if rank == 3 else 4.0,
            "封板质量": round(0.4 * _seal_ratio_score(seal_ratio) + 0.4 * _seal_time_score(r.get("first_seal"))
                         + 0.2 * (10.0 if not r.get("break_count") else 5.0 if r["break_count"] == 1 else 2.0), 1),
            "换手": _turnover_score(r.get("turnover_rate")),
            "流动性": _liquidity_score(amount_yi),
        }
        hist = hist_of(r["code"]) if hist_of else []
        ch = stock_character_and_position(hist, r["code"], today, r.get("price")) if hist_of else None
        vr = _volume_ratio(hist, today) or r.get("vol_ratio")
        sealed_early = not r.get("break_count") and (r.get("first_seal") or "999999") <= "093000"
        lhb = lhb_of.get(r["code"])
        extra = {"股性": _character_score(ch), "位置": _position_score(ch), "龙虎榜": _lhb_score(lhb, lhb_ready),
                 "量比": _volume_ratio_score(vr, sealed_early)}
        cycle = long_of(r["code"]) if long_of else None
        extra["大周期"] = long_cycle.score(cycle)
        sub.update({k: v for k, v in extra.items() if v is not None})
        used = {k: w[k] for k in sub if k in w}
        score = sum(sub[k] * used[k] for k in used) / (sum(used.values()) * 10) * 100
        # 风险扣分：公告/解禁的命中项（scan_theme.py 存的）+ 净资产偏低（财报缓存）。
        # risk_of 里没有这只股票 = 那天没查到，不等于没风险，页面显示"未查"。
        flags = None
        if risk_of is not None and r["code"] in risk_of:
            flags = json.loads(risk_of[r["code"]])
        bvps = (bvps_of or {}).get(r["code"])
        if bvps is not None and bvps <= config.MIN_BOOK_VALUE_PER_SHARE:
            flags = (flags or []) + [{"type": "净资产偏低", "date": "", "title": f"每股净资产 {bvps:.2f} 元"}]
        penalty = min(config.THEME_RISK_PENALTY_CAP,
                      sum(config.THEME_RISK_PENALTY.get(f["type"], 0) for f in (flags or [])))
        base_score, score = score, max(0.0, score - penalty)
        out.append({
            "base_score": round(base_score, 1), "penalty": penalty, "risks": flags,
            "code": r["code"], "name": r["name"], "industry": industry, "theme_stage": stage,
            "theme": theme, "theme_zt_count": theme_n, "reason": r.get("reason"),
            "rank_in_theme": rank, "board_count": r["board_count"], "first_seal": r["first_seal"],
            "break_count": r["break_count"], "seal_ratio": round(seal_ratio, 2) if seal_ratio is not None else None,
            "turnover_rate": r["turnover_rate"], "amount_yi": round(amount_yi, 2) if amount_yi is not None else None,
            "float_cap_yi": round(r["float_cap"] / 1e8, 1) if r.get("float_cap") else None,
            "pct_chg": r["pct_chg"], "score": round(score, 1), "sub_scores": sub, "trigger_date": today,
            "character": ch, "lhb_ready": lhb_ready, "vol_ratio": vr, "cycle": cycle,
            "lhb": None if lhb is None else {
                "net_buy_yi": round((lhb["net_buy"] or 0) / 1e8, 3), "net_ratio": lhb["net_ratio"],
                "reasons": lhb["reasons"], "interp": lhb["interp"], "seats_fetched": bool(lhb["seats_fetched"]),
                "inst_n": lhb["inst_n"], "inst_net_yi": None if lhb["inst_net"] is None else round(lhb["inst_net"] / 1e8, 3),
                "hk_net_yi": None if lhb["hk_net"] is None else round(lhb["hk_net"] / 1e8, 3),
                "known_n": lhb["known_n"], "known_net_yi": None if lhb["known_net"] is None else round(lhb["known_net"] / 1e8, 3),
                "seats": json.loads(lhb["seats_json"]) if lhb["seats_json"] else [],
            },
        })
    out.sort(key=lambda r: -r["score"])
    return out
