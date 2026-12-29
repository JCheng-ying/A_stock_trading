"""AKShare 数据源封装层。

设计原则：
- 优先尝试东方财富（em）接口：字段最全（换手率、板块成分股等）。
- 东方财富在部分网络环境（尤其境外/云端IP）会被限制访问而连接失败，此时自动
  降级到新浪 / 同花顺接口，保证核心功能（实时报价、历史K线、行业板块强度排名）
  仍可用；仅"按板块拉取成分股列表"这一项在降级模式下不可用，会返回 None，
  调用方需接受该信号不标注所属板块，而不是整条信号作废。
- 所有函数失败时不抛异常导致页面崩溃，而是返回空 DataFrame / None，并把最后一次
  错误信息记录在 LAST_ERROR，供调用方判断"是否真的失败"（区别于降级但仍拿到数据）。
"""

from __future__ import annotations

import time

import akshare as ak
import pandas as pd
import requests

# akshare 内部几乎都是直接用 requests 发请求，很多函数的 timeout 参数默认是 None——
# 也就是完全不设超时。正常情况下连不上会很快报 ConnectionError/RemoteDisconnected，
# 但偶尔会遇到那种"连上了但一直不回应"的连接，这种情况下请求会永久挂起，把整个扫描
# 卡死在某一只股票上（实测遇到过，daily_scan.py 卡住不动）。
# 在这里统一给 requests.Session.request 打个补丁：调用方没显式传 timeout（包括传了
# timeout=None 的情况，比如 akshare 很多函数的默认值）时，强制补上一个兜底超时。
_DEFAULT_HTTP_TIMEOUT = 12  # 秒

_orig_requests_session_request = requests.Session.request


def _patched_requests_session_request(self, method, url, **kwargs):
    if kwargs.get("timeout") is None:
        kwargs["timeout"] = _DEFAULT_HTTP_TIMEOUT
    return _orig_requests_session_request(self, method, url, **kwargs)


requests.Session.request = _patched_requests_session_request

LAST_ERROR: str | None = None

# 全市场快照 / 板块排名在东方财富不可用时会降级为新浪全市场分页拉取，耗时可达
# 30~60秒。同一次页面交互里经常会被调用好几次（例如"板块排名"和"生成候选"各触发
# 一次），因此做一个很短的进程内 TTL 缓存，避免同一分钟内重复拉取整张全市场快照。
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_TTL_SECONDS = 45.0


def _cached(key: str, fn):
    hit = _CACHE.get(key)
    now = time.time()
    if hit and (now - hit[0]) < _CACHE_TTL_SECONDS:
        return hit[1]
    value = fn()
    _CACHE[key] = (now, value)
    return value


def _record_error(e: Exception, where: str):
    global LAST_ERROR
    LAST_ERROR = f"[{where}] {type(e).__name__}: {e}"


def _retry(fn, tries=2, delay=1.0):
    last_exc = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            last_exc = e
            if i < tries - 1:
                time.sleep(delay)
    if last_exc:
        raise last_exc


def to_market_prefixed_symbol(code: str) -> str:
    """6位代码 -> 带市场前缀的新浪/同花顺格式代码，如 600519 -> sh600519。"""
    code = str(code).strip().zfill(6)
    if code.startswith(("60", "68", "9")):
        return f"sh{code}"
    if code.startswith(("00", "30", "20")):
        return f"sz{code}"
    if code.startswith(("8", "4", "92")):
        return f"bj{code}"
    return f"sh{code}"


def is_st(name: str) -> bool:
    return "ST" in (name or "").upper()


def limit_up_threshold_for(code: str) -> float:
    """按代码判断涨停幅度基准：创业板/科创板/北交所 20%，主板 10%（含ST 5%另处理）。"""
    code = str(code)
    if code.startswith(("300", "301", "688", "689")):
        return 19.5
    if code.startswith(("8", "4", "92")):
        return 29.0
    return 9.5


# ---------------------------------------------------------------------------
# 1. 全市场股票代码
# ---------------------------------------------------------------------------

def get_all_codes() -> pd.DataFrame:
    """返回全市场 A 股代码/名称（含北交所/ST），列：code, name。"""
    try:
        df = _retry(lambda: ak.stock_info_a_code_name())
        df = df.rename(columns={"code": "code", "name": "name"})
        return df[["code", "name"]]
    except Exception as e:  # noqa: BLE001
        _record_error(e, "get_all_codes")
    # 上面那个接口要同时访问沪、深、北三个交易所，任何一个超时就整体失败（2026-12-21 就因为
    # 北交所网站超时，股票池二整个没跑）。北交所本来就不在选股范围里，退一步只取沪深两家。
    try:
        parts = [_retry(lambda: ak.stock_info_sh_name_code(symbol=sym))[["证券代码", "证券简称"]]
                 .rename(columns={"证券代码": "code", "证券简称": "name"}) for sym in ("主板A股", "科创板")]
        sz = _retry(lambda: ak.stock_info_sz_name_code(symbol="A股列表"))[["A股代码", "A股简称"]]
        parts.append(sz.rename(columns={"A股代码": "code", "A股简称": "name"}))
        df = pd.concat(parts, ignore_index=True)
        df["code"] = df["code"].astype(str).str.zfill(6)
        df["name"] = df["name"].astype(str).str.replace(" ", "")
        return df.drop_duplicates(subset="code").reset_index(drop=True)
    except Exception as e:  # noqa: BLE001
        _record_error(e, "get_all_codes(沪深兜底)")
        return pd.DataFrame(columns=["code", "name"])


# 沪深主板 / 创业板 / 科创板代码前缀；不含北交所（8/4/92 开头）
_UNIVERSE_PREFIXES = (
    "600", "601", "603", "605",  # 沪市主板
    "000", "001", "002", "003",  # 深市主板（含原中小板）
    "300", "301",                 # 创业板
    "688", "689",                 # 科创板
)


def get_a_share_universe(exclude_st: bool = True) -> pd.DataFrame:
    """返回选股范围内的股票：沪深主板 + 创业板 + 科创板，不含北交所。

    列：code, name。exclude_st=True 时同时剔除名称含"ST"的股票（默认排除，见
    config.UNIVERSE_EXCLUDE_ST）。
    """
    df = get_all_codes()
    if df.empty:
        return df
    mask = df["code"].astype(str).str.startswith(_UNIVERSE_PREFIXES)
    df = df[mask].copy()
    if exclude_st:
        df = df[~df["name"].apply(is_st)]
    return df.reset_index(drop=True)


# ---------------------------------------------------------------------------
# 1b. 涨停股池——快速拿到"近N个交易日涨停过的股票"候选名单，不用全市场逐只扫描。
#     仅东方财富独有接口；官方文档明确注明"不含ST股票及科创板股票"。
# ---------------------------------------------------------------------------

def get_limit_up_pool(date: str) -> pd.DataFrame:
    """返回某交易日的涨停股池（东方财富），已过滤到选股范围内（沪深主板+创业板+科创板，
    不含北交所）。date 格式 YYYYMMDD。

    统一列：code, name, pct_chg, price, turnover_rate, board_count(连板数), industry(所属行业)。
    非交易日 / 当天数据尚未生成 / 接口不可用时返回空 DataFrame（不算错误，调用方应跳过）。
    注意：官方接口本身不含 ST 股票和科创板股票，但**会包含北交所股票**（比如"92"开头的
    新编码）——这里额外用 _UNIVERSE_PREFIXES 过滤掉，不能假设接口已经排除了北交所。
    """
    try:
        df = _retry(lambda: ak.stock_zt_pool_em(date=date), tries=1)
        if df is None or df.empty:
            return pd.DataFrame(columns=["code", "name", "pct_chg", "price", "turnover_rate",
                                          "board_count", "industry"])
        out = pd.DataFrame({
            "code": df["代码"],
            "name": df["名称"],
            "pct_chg": df["涨跌幅"],
            "price": df["最新价"],
            "turnover_rate": df["换手率"],
            "board_count": df["连板数"],
            "industry": df["所属行业"],
        })
        out = out[out["code"].astype(str).str.startswith(_UNIVERSE_PREFIXES)].reset_index(drop=True)
        return out
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_limit_up_pool({date})")
        return pd.DataFrame(columns=["code", "name", "pct_chg", "price", "turnover_rate",
                                      "board_count", "industry"])


def _in_theme_scope(df: pd.DataFrame) -> pd.DataFrame:
    """第三个股票池的范围：沪深主板+创业板+科创板，排除北交所和ST（按名称判断）。"""
    if df is None or df.empty:
        return df
    mask = df["代码"].astype(str).str.startswith(_UNIVERSE_PREFIXES) & ~df["名称"].astype(str).map(is_st)
    # 接口偶尔会把同一只股票原样返回两行（实测 2026-12-16 涨停池里智度股份出现两次），按代码去重。
    return df[mask].drop_duplicates(subset="代码").reset_index(drop=True)


def get_theme_pools(date: str) -> dict | None:
    """某交易日的"题材短线"原始数据：涨停池、炸板池、跌停池、昨日涨停池（东方财富，
    都已排除ST/北交所）。date 格式 YYYYMMDD。

    返回 {"zt": df, "zb": df|None, "dt": df|None, "prev": df|None}：
      - 涨停池为空（非交易日 / 数据已过期回溯不到 / 接口挂了）→ 整体返回 None，调用方跳过这天；
      - 其它三个池子单独取，取失败（超时等，实测跌停池偶尔会）是 None，取到但确实为空
        是空 DataFrame——区别很重要：None=没拿到，不能当成"0只跌停"。
    官方只能回溯最近大约两周的交易日，更早的日期返回空。
    """
    def pull(fn):
        try:
            return _in_theme_scope(_retry(lambda: fn(date=date), tries=3, delay=2.0))
        except Exception as e:  # noqa: BLE001
            _record_error(e, f"get_theme_pools({fn.__name__}, {date})")
            return None

    zt = pull(ak.stock_zt_pool_em)
    if zt is None or zt.empty:
        return None
    return {"zt": zt, "zb": pull(ak.stock_zt_pool_zbgc_em), "dt": pull(ak.stock_zt_pool_dtgc_em),
            "prev": pull(ak.stock_zt_pool_previous_em)}


def get_vol_ratio_map_via_tencent(codes: list[str], date: str, batch_size: int = 80) -> dict[str, float]:
    """批量查量比（腾讯实时行情下标49）。只收行情时间戳日期正好等于 date（YYYY-MM-DD）的，
    否则那是别的交易日的量比，不能张冠李戴。
    """
    result: dict[str, float] = {}
    for i in range(0, len(codes), batch_size):
        batch = codes[i: i + batch_size]
        try:
            url = "https://qt.gtimg.cn/q=" + ",".join(to_market_prefixed_symbol(c) for c in batch)
            text = _retry(lambda: requests.get(url)).content.decode("gbk", errors="ignore")
            for line in text.split(";"):
                parts = line.split("~")
                if len(parts) < 50 or parts[30][:8] != date.replace("-", ""):
                    continue
                try:
                    result[parts[2]] = float(parts[49])
                except ValueError:
                    continue
        except Exception as e:  # noqa: BLE001
            _record_error(e, f"get_vol_ratio_map_via_tencent(batch starting {batch[0]})")
    return result


def get_ths_limit_up(date: str) -> list[dict] | None:
    """同花顺涨停池某交易日（YYYYMMDD）的原始记录（沪深主板+创业板+科创板，含ST）。
    非公开网页接口，历史大约只能回溯一年；超出范围/非交易日返回空列表，请求失败返回 None。
    字段：code/name/reason_type/first_limit_up_time(时间戳)/open_num(炸板次数)/
    order_amount(封单额)/currency_value(流通市值)/turnover_rate/change_rate/is_new 等。
    """
    out: list[dict] = []
    try:
        page = 1
        while True:
            body = _retry(lambda: requests.get(
                "https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool",
                params={"page": page, "limit": 200, "filter": "HS,GEM2STAR", "order_field": "330324",
                        "order_type": 0, "date": date,
                        "field": "199112,10,9001,330323,330324,330325,9002,133971,133970,1968584,3475914,9003,9004"},
                headers={"User-Agent": "Mozilla/5.0"}), tries=3).json()
            if body.get("status_code") != 0:
                return []
            data = body["data"]
            out.extend(data["info"])
            if page >= data["page"]["count"]:
                return out
            page += 1
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_ths_limit_up({date})")
        return None


def get_limit_up_reasons(date: str) -> dict[str, str] | None:
    """某交易日（YYYYMMDD）每只涨停股的"涨停原因" {code: "题材A+题材B"}（同花顺编辑归纳）。
    取不到返回 None。
    """
    rows = get_ths_limit_up(date)
    return {x["code"]: x["reason_type"] for x in (rows or []) if x.get("reason_type")} or None


def get_qfq_daily(code: str, start_date: str, end_date: str) -> list[tuple] | None:
    """前复权日K [(date, open, close, high, low, volume)]，给回测用：东财优先，新浪兜底。
    跟 get_daily_history 的区别是新浪兜底也要前复权（不复权的话除权日会出现假暴跌）。
    新浪那条路内部用 V8，只能在多进程里并发，不能用线程。取不到返回 None。
    """
    try:
        df = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start_date, end_date=end_date,
                                adjust="qfq", timeout=10)
        cols = ["日期", "开盘", "收盘", "最高", "最低", "成交量"]
        if df is None or df.empty:
            raise ValueError("empty result")
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_qfq_daily(em,{code})")
        try:
            df = ak.stock_zh_a_daily(symbol=to_market_prefixed_symbol(code), start_date=start_date,
                                     end_date=end_date, adjust="qfq")
            cols = ["date", "open", "close", "high", "low", "volume"]
            if df is None or df.empty:
                raise ValueError("empty result")
        except Exception as e2:  # noqa: BLE001
            _record_error(e2, f"get_qfq_daily(sina,{code})")
            return None
    return [(str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
            for r in df[cols].itertuples(index=False, name=None)]


def get_announcements(code: str) -> list[tuple[str, str]] | None:
    """个股最近50条公告 [(公告日期YYYY-MM-DD, 标题)]，东方财富公告接口。取不到返回 None
    （跟"没有公告"的空列表区分开）。
    """
    try:
        resp = _retry(lambda: requests.get(
            "https://np-anotice-stock.eastmoney.com/api/security/ann",
            params={"sr": -1, "page_size": 50, "page_index": 1, "ann_type": "A",
                    "client_source": "web", "stock_list": code}))
        return [(x["notice_date"][:10], x["title"]) for x in resp.json()["data"]["list"]]
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_announcements({code})")
        return None


def get_unlock_map(start: str, end: str) -> dict | None:
    """start~end（YYYYMMDD）之间的限售股解禁 {code: [(解禁日期, 占解禁前流通市值比例, 限售股类型)]}，
    东方财富，一次取全市场。取不到返回 None。
    """
    try:
        df = _retry(lambda: ak.stock_restricted_release_detail_em(start_date=start, end_date=end))
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_unlock_map({start},{end})")
        return None
    out: dict = {}
    for _, r in df.iterrows():
        if pd.notna(r["占解禁前流通市值比例"]):
            out.setdefault(r["股票代码"], []).append(
                (str(r["解禁时间"])[:10], float(r["占解禁前流通市值比例"]), str(r["限售股类型"])))
    return out


def get_lhb_board(start: str, end: str) -> list[dict]:
    """龙虎榜榜单（东方财富），start/end 格式 YYYYMMDD，一次取一段日期。同一只股票同一天
    可能因多个上榜原因占多行（金额是当天合计、各行相同），这里合并成一行，原因用 | 连接。
    取不到返回空列表（调用方当"榜单还没出/接口挂了"处理）。当天的榜单一般傍晚才发布。
    """
    try:
        df = _retry(lambda: ak.stock_lhb_detail_em(start_date=start, end_date=end), tries=3, delay=2.0)
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_lhb_board({start},{end})")
        return []
    if df is None or df.empty:
        return []
    rows = []
    for (day, code), g in df.groupby([df["上榜日"].astype(str), "代码"]):
        r = g.iloc[0]
        def nz(v):
            return None if pd.isna(v) else float(v)
        rows.append({
            "date": day, "code": code, "name": r["名称"],
            "net_buy": nz(r["龙虎榜净买额"]), "buy_amt": nz(r["龙虎榜买入额"]), "sell_amt": nz(r["龙虎榜卖出额"]),
            "net_ratio": nz(r["净买额占总成交比"]),
            "reasons": "|".join(dict.fromkeys(g["上榜原因"].astype(str))),
            "interp": None if pd.isna(r["解读"]) else str(r["解读"]),
            "after1": nz(r["上榜后1日"]), "after2": nz(r["上榜后2日"]),
            "after5": nz(r["上榜后5日"]), "after10": nz(r["上榜后10日"]),
        })
    return rows


def get_lhb_seats(code: str, date: str, known_seats: list[str]) -> dict | None:
    """某只股票某天龙虎榜的席位明细（买入前五 + 卖出前五，东财只公布这十个名额），汇总成：
    机构专用席位数/净买额、沪深股通席位净买额、命中 known_seats 的席位数/净买额、前几大席位。
    date 格式 YYYYMMDD。任何一次请求失败、或拿到的是空表（可能还没发布）都返回 None，
    调用方下次再试。净额 = 该席位买入 - 卖出，仅覆盖进入买卖前五的席位，不是全部成交。
    """
    # 创业板/科创板的榜单里，买入前五那张表的"卖出金额"是空值（NaN），卖出前五同理——要当0处理，
    # 否则净额会算成 NaN。（NaN 在 Python 里是"真值"，`x or 0` 拦不住它。）
    amt = lambda v: 0.0 if pd.isna(v) else float(v)  # noqa: E731
    seats: dict = {}
    inst_per_list = []
    try:
        for flag in ("买入", "卖出"):
            x = _retry(lambda: ak.stock_lhb_stock_detail_em(symbol=code, date=date, flag=flag), tries=2, delay=1.5)
            if x is None or x.empty:
                return None
            keys = {(str(r["交易营业部名称"]), amt(r["买入金额"]), amt(r["卖出金额"])) for _, r in x.iterrows()}
            inst_per_list.append(sum(1 for k in keys if k[0] == "机构专用"))
            seats.update(dict.fromkeys(keys))  # 同一席位会同时出现在两张表里（以及多个上榜原因），去重
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_lhb_seats({code},{date})")
        return None
    inst = [k for k in seats if k[0] == "机构专用"]
    hk = [k for k in seats if "股通专用" in k[0]]
    known = [k for k in seats if any(w in k[0] for w in known_seats)]
    net = lambda ks: sum(k[1] - k[2] for k in ks)  # noqa: E731
    import json
    top = sorted(seats, key=lambda k: -(k[1] + k[2]))[:8]
    # 机构席位都叫"机构专用"，空值那种表里没法把同一家机构的买、卖两行对上，席位数取两张表里较多的那个
    return {"inst_n": max(inst_per_list), "inst_net": net(inst), "hk_net": net(hk),
            "known_n": len(known), "known_net": net(known),
            "seats_json": json.dumps([[k[0], k[1], k[2]] for k in top], ensure_ascii=False)}


def get_index_context() -> dict:
    """上证指数/创业板指最近约60个交易日的日K（腾讯 fqkline 接口），按日期给出
    收盘、涨跌幅、20日均线：{"YYYY-MM-DD": {"sh_close", "sh_pct", "sh_ma20", "cyb_pct"}}。
    取不到返回空 dict（情绪面板里指数这一项留空，不影响别的）。
    """
    def klines(symbol):
        resp = _retry(lambda: requests.get(
            f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,70,qfq"))
        node = resp.json()["data"][symbol]
        return node.get("day") or node.get("qfqday") or []

    out: dict = {}
    try:
        sh = klines("sh000001")
        closes = [float(r[2]) for r in sh]
        for i, r in enumerate(sh):
            if i == 0:
                continue
            out[r[0]] = {"sh_close": closes[i], "sh_pct": round((closes[i] / closes[i - 1] - 1) * 100, 2),
                         "sh_ma20": round(sum(closes[max(0, i - 19): i + 1]) / min(20, i + 1), 2)}
        cyb = klines("sz399006")
        cc = [float(r[2]) for r in cyb]
        for i, r in enumerate(cyb):
            if i > 0 and r[0] in out:
                out[r[0]]["cyb_pct"] = round((cc[i] / cc[i - 1] - 1) * 100, 2)
    except Exception as e:  # noqa: BLE001
        _record_error(e, "get_index_context")
    return out


def get_market_amount_today() -> tuple[str, float] | None:
    """沪深两市"当天"成交额（上证指数+深证成指，腾讯行情下标35里的"价/量/额"，单位元），
    返回 (日期YYYY-MM-DD, 亿元)。只有实时的当天能取到，历史日期取不到。
    """
    try:
        text = _retry(lambda: requests.get("https://qt.gtimg.cn/q=sh000001,sz399001")).content.decode("gbk", errors="ignore")
        total, day = 0.0, None
        for sym in ("sh000001", "sz399001"):
            parts = text[text.index(f'v_{sym}="') + len(f'v_{sym}="'):].split("~")
            total += float(parts[35].split("/")[2])
            day = f"{parts[30][:4]}-{parts[30][4:6]}-{parts[30][6:8]}"
        return day, round(total / 1e8, 1)
    except Exception as e:  # noqa: BLE001
        _record_error(e, "get_market_amount_today")
        return None


def get_recent_limit_up_candidates(trading_days: int = 7, max_calendar_days_back: int = 16) -> pd.DataFrame:
    """近 trading_days 个交易日涨停股池的并集（同一只股票在窗口内每涨停一次占一行）。

    列：code, name, trigger_date(YYYY-MM-DD), board_count, industry, pct_chg。
    按日历日往前找交易日（非交易日该接口返回空，自动跳过），最多回溯
    max_calendar_days_back 个日历日，凑够 trading_days 个有数据的交易日为止。
    """
    from datetime import datetime, timedelta

    rows = []
    seen_trading_days = 0
    d = datetime.now()
    for _ in range(max_calendar_days_back):
        date_str = d.strftime("%Y%m%d")
        pool = get_limit_up_pool(date_str)
        if not pool.empty:
            pool = pool.copy()
            pool["trigger_date"] = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
            rows.append(pool)
            seen_trading_days += 1
            if seen_trading_days >= trading_days:
                break
        d -= timedelta(days=1)

    if not rows:
        return pd.DataFrame(columns=["code", "name", "trigger_date", "board_count", "industry", "pct_chg"])
    return pd.concat(rows, ignore_index=True)


# ---------------------------------------------------------------------------
# 2. 实时快照（全市场）
# ---------------------------------------------------------------------------

def get_spot_snapshot() -> pd.DataFrame:
    """返回全市场实时快照（进程内短期缓存，见 _CACHE_TTL_SECONDS，避免同一分钟内重复拉取
    整张全市场快照）。统一列：code, name, price, pct_chg, open, prev_close, high, low,
    volume, amount, turnover_rate, market_cap(总市值，可能为空), pb_ratio(市净率，可能为空，
    用于反推每股净资产=price/pb_ratio)。优先东方财富（含换手率、总市值、市净率），
    失败降级新浪（无换手率、无总市值、无市净率，且分页拉取较慢）。
    """
    return _cached("spot_snapshot", _get_spot_snapshot_uncached)


def _get_spot_snapshot_uncached() -> pd.DataFrame:
    try:
        df = _retry(lambda: ak.stock_zh_a_spot_em())
        out = pd.DataFrame({
            "code": df["代码"],
            "name": df["名称"],
            "price": df["最新价"],
            "pct_chg": df["涨跌幅"],
            "open": df.get("今开"),
            "prev_close": df.get("昨收"),
            "high": df.get("最高"),
            "low": df.get("最低"),
            "volume": df.get("成交量"),
            "amount": df.get("成交额"),
            "turnover_rate": df.get("换手率"),
            "market_cap": df.get("总市值"),
            "pb_ratio": df.get("市净率"),
        })
        return out
    except Exception as e:  # noqa: BLE001
        _record_error(e, "get_spot_snapshot(em)")

    try:
        df = _retry(lambda: ak.stock_zh_a_spot())
        out = pd.DataFrame({
            "code": df["代码"].str.replace(r"^(sh|sz|bj)", "", regex=True),
            "name": df["名称"],
            "price": df["最新价"],
            "pct_chg": df["涨跌幅"],
            "open": df.get("今开"),
            "prev_close": df.get("昨收"),
            "high": df.get("最高"),
            "low": df.get("最低"),
            "volume": df.get("成交量"),
            "amount": df.get("成交额"),
            "turnover_rate": None,
            "market_cap": None,
            "pb_ratio": None,
        })
        return out
    except Exception as e:  # noqa: BLE001
        _record_error(e, "get_spot_snapshot(sina)")
        return pd.DataFrame(columns=["code", "name", "price", "pct_chg", "open", "prev_close",
                                      "high", "low", "volume", "amount", "turnover_rate",
                                      "market_cap", "pb_ratio"])


def get_fundamental_report_data(code: str) -> dict | None:
    """查单只股票财报披露的真实基本面数据（不是股价/市净率反推的近似值、也不是
    拿年度数据简单除以2估算的）：每股净资产、半年报营业总收入、净利润、毛利率、
    销售净利率、净资产收益率(ROE)、资产负债率，以及最近几期净利润的趋势序列。

    用的是 `stock_financial_abstract` 这个按财报科目查询的接口，跟实时快照走的
    是不同的数据源/host，实测在东方财富主快照接口连不上的环境下这个接口仍然可用。
    是按单只股票查的（不是批量快照），所以只适合"扫描候选名单里这几百只"这种规模，
    不适合每天对全市场做。财报按季度披露，不会天天变，查到后应该缓存起来长期复用
    （见 db.get_book_value_cached / check_book_value.py），不需要每天重新查。

    返回字典，取不到的字段是 None，整张表都查不到时返回 None：
      - book_value_per_share, report_period：每股净资产及其报告期（最新一期，
        不管是不是半年报）
      - h1_revenue, h1_revenue_period：半年报（报告期固定是"0630"结尾）营业总收入，
        不是"最新一期"——最新一期可能是季报
      - net_profit, gross_margin, net_margin, roe, debt_ratio：最新一期的净利润
        （元）、毛利率(%)、销售净利率(%)、净资产收益率(%)、资产负债率(%)，都取
        "常用指标"那个分类下的版本（同一指标在"盈利能力"等分类下可能重复出现，
        统一取"常用指标"的，避免不同分类里数值口径不一致）
      - profit_trend：最近几期净利润趋势，[{"period": "20260630", "net_profit":
        float}, ...] 按报告期从早到晚排列，用于画趋势图
    """
    try:
        df = _retry(lambda: ak.stock_financial_abstract(code))
        if df is None or df.empty:
            return None
        date_cols = [c for c in df.columns if c not in ("选项", "指标")]
        if not date_cols:
            return None
        latest_col = date_cols[0]  # 按报告期倒序排列，第一列就是最新一期

        def latest_value(option, indicator):
            row = df[(df["选项"] == option) & (df["指标"] == indicator)]
            if row.empty:
                return None
            val = row[latest_col].values[0]
            return None if pd.isna(val) else float(val)

        result = {
            "book_value_per_share": latest_value("常用指标", "每股净资产"),
            "report_period": None,
            "h1_revenue": None,
            "h1_revenue_period": None,
            "net_profit": latest_value("常用指标", "净利润"),
            "gross_margin": latest_value("常用指标", "毛利率"),
            "net_margin": latest_value("常用指标", "销售净利率"),
            "roe": latest_value("常用指标", "净资产收益率(ROE)"),
            "debt_ratio": latest_value("常用指标", "资产负债率"),
            "profit_trend": None,
        }
        if result["book_value_per_share"] is not None:
            result["report_period"] = str(latest_col)

        revenue_row = df[df["指标"] == "营业总收入"]
        if not revenue_row.empty:
            h1_cols = [c for c in date_cols if str(c).endswith("0630")]
            if h1_cols:
                latest_h1 = h1_cols[0]  # 同样按倒序排列，取最近的半年报
                val = revenue_row[latest_h1].values[0]
                if not pd.isna(val):
                    result["h1_revenue"] = float(val)
                    result["h1_revenue_period"] = str(latest_h1)

        profit_row = df[(df["选项"] == "常用指标") & (df["指标"] == "净利润")]
        if not profit_row.empty:
            trend = []
            for col in date_cols[:8]:  # 最近8期，倒序（最新在前）
                val = profit_row[col].values[0]
                if not pd.isna(val):
                    trend.append({"period": str(col), "net_profit": float(val)})
            trend.reverse()  # 画图要从早到晚，左到右
            if trend:
                result["profit_trend"] = trend

        if all(v is None for k, v in result.items() if k not in ("report_period", "h1_revenue_period")):
            return None
        return result
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_fundamental_report_data({code})")
        return None


def get_market_cap_map_via_tencent(codes: list[str], batch_size: int = 80) -> dict[str, float]:
    """批量查总市值（元），东方财富批量快照连不上时的备用市值来源。

    用的是腾讯的实时行情接口（qt.gtimg.cn，跟网页K线图那个"实时快照"用的是同一个
    接口），不是东方财富，两边互相独立，一边连不上不影响另一边。这个接口本身支持
    一次查多只（用逗号分隔的代码列表），按 batch_size 只一批分批请求，避免单次
    URL 太长。字段格式是 `~` 分隔的一长串，经过实测核对：下标45是总市值（单位"亿
    元"，比如"3110.77"表示3110.77亿元），跟"股价×总股本"（下标3、73）算出来的结果
    互相印证过，是准的。

    返回 {code: 总市值(元)}，查不到 / 解析失败的股票不会出现在结果里（调用方按
    "这只股票的市值未知"处理，不要当成0或者报错）。
    """
    result: dict[str, float] = {}
    for i in range(0, len(codes), batch_size):
        batch = codes[i : i + batch_size]
        prefixed = [to_market_prefixed_symbol(c) for c in batch]
        url = "https://qt.gtimg.cn/q=" + ",".join(prefixed)
        try:
            resp = _retry(lambda: requests.get(url))
            text = resp.content.decode("gbk", errors="ignore")
            for code, pfx in zip(batch, prefixed):
                marker = f'v_{pfx}="'
                idx = text.find(marker)
                if idx == -1:
                    continue
                parts = text[idx + len(marker):].split("~")
                if len(parts) < 46:
                    continue
                try:
                    total_cap_yi = float(parts[45])
                except (ValueError, IndexError):
                    continue
                if total_cap_yi > 0:
                    result[code] = total_cap_yi * 1e8
        except Exception as e:  # noqa: BLE001
            _record_error(e, f"get_market_cap_map_via_tencent(batch starting {batch[0]})")
            continue
    return result


def get_pe_map_via_tencent(codes: list[str], batch_size: int = 80) -> dict[str, float]:
    """批量查市盈率（腾讯实时行情接口下标39，跟 get_market_cap_map_via_tencent 同一个
    接口、同样的解析方式）。返回 {code: 市盈率}，查不到 / 接口返回空（比如亏损股没有
    市盈率）的股票不会出现在结果里；亏损股如果接口给了负数就原样返回，由调用方决定怎么显示。
    """
    result: dict[str, float] = {}
    for i in range(0, len(codes), batch_size):
        batch = codes[i : i + batch_size]
        prefixed = [to_market_prefixed_symbol(c) for c in batch]
        url = "https://qt.gtimg.cn/q=" + ",".join(prefixed)
        try:
            resp = _retry(lambda: requests.get(url))
            text = resp.content.decode("gbk", errors="ignore")
            for code, pfx in zip(batch, prefixed):
                marker = f'v_{pfx}="'
                idx = text.find(marker)
                if idx == -1:
                    continue
                parts = text[idx + len(marker):].split("~")
                if len(parts) < 40:
                    continue
                try:
                    result[code] = float(parts[39])
                except (ValueError, IndexError):
                    continue
        except Exception as e:  # noqa: BLE001
            _record_error(e, f"get_pe_map_via_tencent(batch starting {batch[0]})")
            continue
    return result


def get_hot_rank_change(code: str) -> dict | None:
    """东方财富个股人气榜（"热度"）排名变化：最近一个交易日的排名 vs 前一个交易日。

    直接调东方财富 app 端的 `stockrank/getHisList` 接口（akshare 的
    stock_hot_rank_detail_em 底层用的就是它，但 akshare 那层偶尔会卡住不返回，
    这里自己带超时调更稳）。返回 {rank, prev_rank, change, date, prev_date}，
    change = prev_rank - rank：正数=排名往前提高了N名（热度上升），负数=下降。
    查不到返回 None。
    """
    prefixed = to_market_prefixed_symbol(code).upper()
    try:
        resp = _retry(lambda: requests.post(
            "https://emappdata.eastmoney.com/stockrank/getHisList",
            json={"appId": "appId01", "globalId": "786e4c21-70dc-435a-93bb-38",
                  "marketType": "", "srcSecurityCode": prefixed},
            timeout=10))
        data = resp.json().get("data") or []
        if len(data) < 2:
            return None
        prev, last = data[-2], data[-1]
        return {"rank": last["rank"], "prev_rank": prev["rank"],
                "change": prev["rank"] - last["rank"],
                "date": last["calcTime"], "prev_date": prev["calcTime"]}
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_hot_rank_change({code})")
        return None


# ---------------------------------------------------------------------------
# 3. 行业板块实时强度排名
# ---------------------------------------------------------------------------

def get_industry_board_ranking() -> pd.DataFrame:
    """返回行业板块实时涨跌幅排名（进程内短期缓存），统一列：board, pct_chg, leader_name,
    leader_pct_chg。优先东方财富，失败降级同花顺板块概况接口。
    """
    return _cached("industry_board_ranking", _get_industry_board_ranking_uncached)


def _get_industry_board_ranking_uncached() -> pd.DataFrame:
    try:
        df = _retry(lambda: ak.stock_board_industry_name_em())
        out = pd.DataFrame({
            "board": df["板块名称"],
            "pct_chg": df["涨跌幅"],
            "leader_name": df.get("领涨股票"),
            "leader_pct_chg": None,
        }).sort_values("pct_chg", ascending=False).reset_index(drop=True)
        return out
    except Exception as e:  # noqa: BLE001
        _record_error(e, "get_industry_board_ranking(em)")

    try:
        df = _retry(lambda: ak.stock_board_industry_summary_ths())
        out = pd.DataFrame({
            "board": df["板块"],
            "pct_chg": pd.to_numeric(df["涨跌幅"], errors="coerce"),
            "leader_name": df.get("领涨股"),
            "leader_pct_chg": pd.to_numeric(df.get("领涨股-涨跌幅"), errors="coerce"),
        }).sort_values("pct_chg", ascending=False).reset_index(drop=True)
        return out
    except Exception as e:  # noqa: BLE001
        _record_error(e, "get_industry_board_ranking(ths)")
        return pd.DataFrame(columns=["board", "pct_chg", "leader_name", "leader_pct_chg"])


# 板块成分股只有东方财富一个数据源，没有备用降级。如果连续失败好几次，大概率是
# 整个东方财富接口在当前网络下都不通（daily_scan.py 里会连续对20个板块调用这个函数），
# 与其让每一个都重试再失败、白白浪费几十秒，不如在同一次进程里先记下来，后面直接跳过。
_board_cons_consecutive_failures = 0
_BOARD_CONS_GIVE_UP_AFTER = 3


def get_board_constituents(board_name: str) -> pd.DataFrame | None:
    """返回某行业板块的成分股实时行情，统一列：code, name, pct_chg。
    仅东方财富接口支持，若不可用返回 None（调用方应接受"这条信号不标注板块"）。
    """
    global _board_cons_consecutive_failures
    if _board_cons_consecutive_failures >= _BOARD_CONS_GIVE_UP_AFTER:
        _record_error(
            RuntimeError(f"已连续失败{_board_cons_consecutive_failures}次，本次运行内不再尝试"),
            f"get_board_constituents({board_name})/skipped",
        )
        return None
    try:
        df = _retry(lambda: ak.stock_board_industry_cons_em(symbol=board_name), tries=1)
        out = pd.DataFrame({
            "code": df["代码"],
            "name": df["名称"],
            "pct_chg": df["涨跌幅"],
            "turnover_rate": df.get("换手率"),
        })
        _board_cons_consecutive_failures = 0
        return out
    except Exception as e:  # noqa: BLE001
        _board_cons_consecutive_failures += 1
        _record_error(e, f"get_board_constituents({board_name})")
        return None


# ---------------------------------------------------------------------------
# 4. 个股历史日线（含换手率）—— 用于低位地量涨停战法扫描
# ---------------------------------------------------------------------------

_hist_em_consecutive_failures = 0
_HIST_EM_GIVE_UP_AFTER = 5  # 连续失败这么多次后，本次进程内不再尝试东方财富历史接口


def get_daily_history(code: str, start_date: str, end_date: str) -> pd.DataFrame:
    """返回统一列：date, open, high, low, close, volume, turnover_rate, pct_chg（升序）。
    优先东方财富，失败降级新浪。两边都必须是前复权——写进同一张 price_cache 表，混入不复权
    数据的话除权日会出现假暴跌。volume 单位统一是"股"（东财原始单位是"手"）。

    daily_scan.py 经常在一次运行里对成百上千只股票依次调用这个函数——如果东方财富在
    当前网络下整体不通，没必要每一只都重试再等它失败，连续失败几次后就直接跳过东方财富、
    只走新浪，省下大量浪费在必败请求上的时间。
    """
    global _hist_em_consecutive_failures
    if _hist_em_consecutive_failures < _HIST_EM_GIVE_UP_AFTER:
        try:
            df = _retry(lambda: ak.stock_zh_a_hist(
                symbol=code, period="daily", start_date=start_date, end_date=end_date, adjust="qfq"
            ), tries=1)
            if df is None or df.empty:
                raise ValueError("empty result")
            _hist_em_consecutive_failures = 0
            out = pd.DataFrame({
                "date": df["日期"].astype(str),
                "open": df["开盘"],
                "high": df["最高"],
                "low": df["最低"],
                "close": df["收盘"],
                "volume": df["成交量"] * 100,
                "turnover_rate": df["换手率"],
                "pct_chg": df["涨跌幅"],
            })
            return out.sort_values("date").reset_index(drop=True)
        except Exception as e:  # noqa: BLE001
            _hist_em_consecutive_failures += 1
            _record_error(e, f"get_daily_history(em,{code})")
    else:
        _record_error(
            RuntimeError(f"东方财富历史接口已连续失败{_hist_em_consecutive_failures}次，本次运行内不再尝试"),
            f"get_daily_history(em,{code})/skipped",
        )

    try:
        sina_symbol = to_market_prefixed_symbol(code)
        df = _retry(lambda: ak.stock_zh_a_daily(symbol=sina_symbol, start_date=start_date,
                                                 end_date=end_date, adjust="qfq"))
        if df is None or df.empty:
            raise ValueError("empty result")
        df = df.sort_values("date").reset_index(drop=True)
        close = pd.to_numeric(df["close"], errors="coerce")
        pct_chg = close.pct_change() * 100
        out = pd.DataFrame({
            "date": df["date"].astype(str),
            "open": df["open"],
            "high": df["high"],
            "low": df["low"],
            "close": df["close"],
            "volume": df["volume"],
            "turnover_rate": pd.to_numeric(df["turnover"], errors="coerce") * 100,
            "pct_chg": pct_chg,
        })
        return out
    except Exception as e:  # noqa: BLE001
        _record_error(e, f"get_daily_history(sina,{code})")
        return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume",
                                      "turnover_rate", "pct_chg"])


# ---------------------------------------------------------------------------
# 5. 数据源自检（在"设置"页展示，帮助判断当前网络下哪些数据源可用）
# ---------------------------------------------------------------------------

def selftest() -> list[dict]:
    """依次探测各数据源的可用性，返回 [{name, ok, detail}, ...]。用于设置页排查网络问题。"""
    results = []

    spot = get_spot_snapshot()
    has_turnover = spot["turnover_rate"].notna().any() if not spot.empty else False
    results.append({
        "name": "全市场实时快照 (spot)",
        "ok": not spot.empty,
        "detail": f"{len(spot)} 只，{'含换手率(东方财富)' if has_turnover else '无换手率(降级为新浪)' if not spot.empty else '获取失败'}",
    })

    ranking = get_industry_board_ranking()
    results.append({
        "name": "行业板块强度排名",
        "ok": not ranking.empty,
        "detail": f"{len(ranking)} 个板块" if not ranking.empty else "获取失败",
    })

    cons = get_board_constituents("有色金属") if not ranking.empty else None
    results.append({
        "name": "板块成分股 (东方财富专属)",
        "ok": cons is not None and not cons.empty,
        "detail": (f"{len(cons)} 只成分股" if cons is not None and not cons.empty
                   else "不可用，daily_scan.py 会跳过板块热门度标注（信号本身仍照常产出）"),
    })

    hist = get_daily_history("600519", "20250101", pd.Timestamp.now().strftime("%Y%m%d"))
    results.append({
        "name": "个股历史日线（含换手率）",
        "ok": not hist.empty,
        "detail": f"{len(hist)} 条（600519 贵州茅台测试）" if not hist.empty else "获取失败",
    })

    return results
