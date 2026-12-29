"""本地 SQLite 存储：底部首板信号池 / 历史行情缓存 / 扫描运行时设置。

全部本地文件，不上传任何数据。数据库文件路径见 config.DB_PATH。

本工具是"每天跑一次 daily_scan.py -> app.py 只读展示"的模式，数据库里不存
持仓、不存人工规则体检结果——那些都不是这个工具要做的事。

watchlist 表的主键是 (code, trigger_date) 而不是单独的 code：同一只股票完全可能
在不同时间分别符合一次"底部首板"（比如这次信号过期或已经买入很久之后，又跌回底部
再走出一次新的首板），每一次都是独立的信号，都要完整保留、不能互相覆盖——这也是
"每一轮扫描出来的信号都要完整记录"这个要求在数据层面的实现方式。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime

from . import config

WATCHLIST_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS watchlist (
    code TEXT,
    name TEXT,
    source TEXT,            -- 目前固定为 'bottom_reversal'（底部首板信号）
    trigger_date TEXT,      -- 首板涨停日
    trigger_price REAL,     -- 首板涨停日收盘价
    post_high REAL,         -- 首板后至今的最高收盘价（用于计算回调幅度）
    status TEXT,            -- 'watching'(观察中) | 'buy_signal'(回调至买点区间) | 'expired'(过期)
    note TEXT,
    board TEXT,             -- 所属热门板块名称（拿不到板块成分股数据时为空）
    board_pct_chg REAL,     -- 该板块当日涨跌幅（打分参考）
    macd_confirmed INTEGER, -- 仅在 status='buy_signal' 时才会计算：1=近30日金叉且向上发散，0=没有，NULL=还没算过
    macd_note TEXT,         -- MACD 判断的文字说明（金叉日期等）
    added_at TEXT,          -- 信号首次被扫描到并写入的时间（用于区分"哪一轮扫描新增的"）
    updated_at TEXT,
    PRIMARY KEY (code, trigger_date)
);
"""

VOLUME_SURGE_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS volume_surge_pool (
    code TEXT,
    name TEXT,
    trigger_date TEXT,        -- 命中"地量后放量"条件的那个交易日
    trigger_price REAL,       -- 当日收盘价
    avg_turnover_30d REAL,    -- 此前30日平均换手率(%)
    today_turnover REAL,      -- 当日换手率(%)
    avg_price_30d REAL,       -- 此前30日平均收盘价
    note TEXT,
    added_at TEXT,
    PRIMARY KEY (code, trigger_date)
);
"""

BOOK_VALUE_CACHE_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS book_value_cache (
    code TEXT PRIMARY KEY,
    book_value_per_share REAL,  -- 每股净资产（元），来自财报，不是股价/市净率反推的
    report_period TEXT,         -- 对应报告期，如 '20260630'
    h1_revenue REAL,            -- 最近一期半年报的营业总收入（元），用于算 总市值/半年营收
    h1_revenue_period TEXT,     -- 对应半年报报告期，如 '20260630'（固定是0630结尾）
    extra_json TEXT,            -- 净利润/毛利率/净利率/ROE/负债率/净利润趋势，JSON字符串
                                 -- （字段还在增加，用JSON存比每次都加新列灵活）
    fetched_at TEXT
);
"""


THEME_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS zt_daily (          -- 每日涨停池（已排除ST/北交所），按日期累积
    date TEXT, code TEXT, name TEXT, industry TEXT,
    board_count INTEGER,      -- 连板数
    first_seal TEXT,          -- 首次封板时间 HHMMSS
    last_seal TEXT,
    break_count INTEGER,      -- 炸板次数
    seal_amount REAL,         -- 封板资金（元）
    turnover_rate REAL, float_cap REAL, total_cap REAL,
    amount REAL,              -- 成交额（元）
    pct_chg REAL, price REAL,
    vol_ratio REAL,           -- 量比（腾讯行情，仅采集时正好是当天才有；历史行情够新时用不到它）
    reason TEXT,              -- 同花顺给的"涨停原因"，"+"分隔的题材标签
    PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS zb_daily (          -- 每日炸板池
    date TEXT, code TEXT, name TEXT, industry TEXT,
    break_count INTEGER, first_seal TEXT,
    turnover_rate REAL, amount REAL, pct_chg REAL,
    PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS sentiment_daily (   -- 每日全市场情绪原始数据（阶段/警示在生成网页时按config现算）
    date TEXT PRIMARY KEY,
    zt_count INTEGER, zb_count INTEGER,
    dt_count INTEGER,         -- 跌停池接口偶尔超时，取不到时为NULL，下次运行会重取
    prev_count INTEGER,       -- 昨日涨停股数量
    prev_avg_pct REAL,        -- 昨日涨停股今日平均涨跌幅(%)
    prev_up_ratio REAL,       -- 昨日涨停股今日上涨的占比
    prev_lb_count INTEGER,    -- 其中昨日连板(>=2板)的数量
    prev_lb_avg_pct REAL,     -- 昨日连板股今日平均涨跌幅(%)
    sh_close REAL, sh_pct REAL, sh_ma20 REAL, cyb_pct REAL,
    market_amount_yi REAL,    -- 沪深两市成交额(亿)，只有"当天实时跑"才取得到，回填的历史日为NULL
    fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS lhb_daily (         -- 每日龙虎榜（全部上榜股票，不只涨停的），按日期累积
    date TEXT, code TEXT, name TEXT,
    net_buy REAL, buy_amt REAL, sell_amt REAL,  -- 龙虎榜净买额/买入额/卖出额（元）
    net_ratio REAL,           -- 净买额占当日总成交额的比例(%)
    reasons TEXT,             -- 上榜原因（同一天可能多条，用 | 连接）
    interp TEXT,              -- 东财给的"解读"文字
    after1 REAL, after2 REAL, after5 REAL, after10 REAL,  -- 上榜后1/2/5/10日涨幅(%)，随时间逐步补全
    seats_fetched INTEGER DEFAULT 0,  -- 席位明细是否已取到（只对涨停股取）
    inst_n INTEGER, inst_net REAL,    -- 机构专用席位数 / 净买额（元，仅统计买卖前五席位）
    hk_net REAL,                      -- 沪深股通专用席位净买额（元）
    known_n INTEGER, known_net REAL,  -- 命中 config.THEME_KNOWN_SEATS 的席位数 / 净买额
    seats_json TEXT,                  -- 前几大席位 [[名称, 买入额, 卖出额], ...]
    PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS theme_risk (        -- 涨停股的风险项（公告关键词+解禁），按交易日存
    date TEXT, code TEXT,
    flags_json TEXT,          -- [{"type","date","title"}]，空列表=查过了、没命中
    PRIMARY KEY (date, code)
);
"""

SCHEMA = WATCHLIST_CREATE_SQL + VOLUME_SURGE_CREATE_SQL + BOOK_VALUE_CACHE_CREATE_SQL + THEME_CREATE_SQL + """
CREATE TABLE IF NOT EXISTS price_cache (
    code TEXT,
    date TEXT,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    turnover_rate REAL,
    pct_chg REAL,
    PRIMARY KEY (code, date)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def _ensure_dir():
    d = os.path.dirname(config.DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)


@contextmanager
def get_conn():
    """每次调用开一个新连接（不跨线程共享 sqlite3.Connection 对象，这样天然线程安全）。
    scan_volume_surge.py / daily_scan.py 用线程池并发拉取历史行情时，多个线程会同时
    写 price_cache——timeout=30 让某个线程写入时如果暂时锁住了，其它线程等一等而不是
    立刻报 "database is locked"；WAL 模式进一步减少读写互相阻塞。
    """
    _ensure_dir()
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _migrate(conn):
    """兼容旧版数据库文件。每一步都是幂等的，重复运行不会出错。"""
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(watchlist)")}
    for col, coltype in (("board", "TEXT"), ("board_pct_chg", "REAL"), ("updated_at", "TEXT"),
                         ("macd_confirmed", "INTEGER"), ("macd_note", "TEXT")):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE watchlist ADD COLUMN {col} {coltype}")
    for old_table in ("holdings", "journal"):
        conn.execute(f"DROP TABLE IF EXISTS {old_table}")

    zt_cols = {row[1] for row in conn.execute("PRAGMA table_info(zt_daily)")}
    if zt_cols and "vol_ratio" not in zt_cols:
        conn.execute("ALTER TABLE zt_daily ADD COLUMN vol_ratio REAL")
    if zt_cols and "reason" not in zt_cols:
        conn.execute("ALTER TABLE zt_daily ADD COLUMN reason TEXT")

    bvc_cols = {row[1] for row in conn.execute("PRAGMA table_info(book_value_cache)")}
    for col, coltype in (("h1_revenue", "REAL"), ("h1_revenue_period", "TEXT"), ("extra_json", "TEXT")):
        if col not in bvc_cols:
            conn.execute(f"ALTER TABLE book_value_cache ADD COLUMN {col} {coltype}")

    # 旧版本 watchlist 主键只有 code：同一只股票第二次出现信号时会直接覆盖第一次的记录，
    # 历史信号会丢失。这里检测到还是老的单列主键时，迁移成 (code, trigger_date) 复合主键，
    # 把已有数据原样搬过去（老数据本身没有重复 code，搬迁不会有主键冲突）。
    pk_cols = [row[1] for row in conn.execute("PRAGMA table_info(watchlist)") if row[5] > 0]
    if pk_cols == ["code"]:
        conn.execute("ALTER TABLE watchlist RENAME TO watchlist_old")
        conn.execute(WATCHLIST_CREATE_SQL)
        conn.execute("""
            INSERT INTO watchlist (code, name, source, trigger_date, trigger_price, post_high,
                                    status, note, board, board_pct_chg, macd_confirmed, macd_note,
                                    added_at, updated_at)
            SELECT code, name, source, trigger_date, trigger_price, post_high,
                   status, note, board, board_pct_chg, macd_confirmed, macd_note,
                   added_at, updated_at
            FROM watchlist_old
        """)
        conn.execute("DROP TABLE watchlist_old")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# watchlist（底部首板信号池——每一条 (code, trigger_date) 都是独立信号，永久保留）
# ---------------------------------------------------------------------------

def upsert_watchlist(code, name, source, trigger_date, trigger_price, note="",
                      status="watching", post_high=None):
    """新增一条信号，或更新同一只股票、同一个 trigger_date 那条信号的内容（比如板块热度
    补标注）。不同 trigger_date 永远是不同的信号，不会互相覆盖。added_at 只在首次插入时
    写入，后续更新不变。
    """
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT code FROM watchlist WHERE code=? AND trigger_date=?", (code, trigger_date)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE watchlist SET name=?, source=?, trigger_price=?, "
                "post_high=COALESCE(?, post_high), status=?, note=?, updated_at=? "
                "WHERE code=? AND trigger_date=?",
                (name, source, trigger_price, post_high, status, note,
                 now_str(), code, trigger_date),
            )
        else:
            conn.execute(
                "INSERT INTO watchlist (code, name, source, trigger_date, trigger_price, "
                "post_high, status, note, added_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (code, name, source, trigger_date, trigger_price,
                 post_high if post_high is not None else trigger_price,
                 status, note, now_str(), now_str()),
            )


def update_watchlist_status(code, trigger_date, status, post_high=None, note=None):
    with get_conn() as conn:
        if post_high is not None and note is not None:
            conn.execute(
                "UPDATE watchlist SET status=?, post_high=?, note=?, updated_at=? "
                "WHERE code=? AND trigger_date=?",
                (status, post_high, note, now_str(), code, trigger_date),
            )
        elif post_high is not None:
            conn.execute(
                "UPDATE watchlist SET status=?, post_high=?, updated_at=? WHERE code=? AND trigger_date=?",
                (status, post_high, now_str(), code, trigger_date),
            )
        else:
            conn.execute(
                "UPDATE watchlist SET status=?, updated_at=? WHERE code=? AND trigger_date=?",
                (status, now_str(), code, trigger_date),
            )


def update_watchlist_board(code, trigger_date, board, board_pct_chg):
    with get_conn() as conn:
        conn.execute(
            "UPDATE watchlist SET board=?, board_pct_chg=? WHERE code=? AND trigger_date=?",
            (board, board_pct_chg, code, trigger_date),
        )


def update_watchlist_macd(code, trigger_date, confirmed, note):
    """confirmed: True/False（存成 1/0），note: check_macd_confirmation() 里的 detail 文字。"""
    with get_conn() as conn:
        conn.execute(
            "UPDATE watchlist SET macd_confirmed=?, macd_note=? WHERE code=? AND trigger_date=?",
            (1 if confirmed else 0, note, code, trigger_date),
        )


def list_watchlist(status=None):
    """返回全部信号（按 trigger_date 倒序），每条 (code, trigger_date) 都是独立信号，
    同一只股票如果历史上多次触发过首板，会出现多行——这就是完整的信号记录。
    """
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM watchlist WHERE status=? ORDER BY trigger_date DESC, code",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM watchlist ORDER BY trigger_date DESC, code").fetchall()
        return [dict(r) for r in rows]


def list_watchlist_added_on(date_str: str):
    """返回 added_at 日期等于 date_str（'YYYY-MM-DD'）的信号，即"这一天的扫描新增的信号"。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM watchlist WHERE substr(added_at, 1, 10) = ? ORDER BY trigger_date DESC, code",
            (date_str,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# volume_surge_pool（第二个股票池："地量后放量突破"，跟 watchlist 完全独立）
# ---------------------------------------------------------------------------

def upsert_volume_surge(code, name, trigger_date, trigger_price, avg_turnover_30d,
                         today_turnover, avg_price_30d, note=""):
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT code FROM volume_surge_pool WHERE code=? AND trigger_date=?", (code, trigger_date)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE volume_surge_pool SET name=?, trigger_price=?, avg_turnover_30d=?, "
                "today_turnover=?, avg_price_30d=?, note=? WHERE code=? AND trigger_date=?",
                (name, trigger_price, avg_turnover_30d, today_turnover, avg_price_30d, note,
                 code, trigger_date),
            )
        else:
            conn.execute(
                "INSERT INTO volume_surge_pool (code, name, trigger_date, trigger_price, "
                "avg_turnover_30d, today_turnover, avg_price_30d, note, added_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (code, name, trigger_date, trigger_price, avg_turnover_30d, today_turnover,
                 avg_price_30d, note, now_str()),
            )


def list_volume_surge():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM volume_surge_pool ORDER BY trigger_date DESC, code"
        ).fetchall()
        return [dict(r) for r in rows]


def list_volume_surge_added_on(date_str: str):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM volume_surge_pool WHERE substr(added_at, 1, 10) = ? "
            "ORDER BY trigger_date DESC, code",
            (date_str,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# book_value_cache（每股净资产 + 半年报营业总收入——按财报查的真实值，不是股价/
# 市净率反推的近似值。财报按季度披露，不会天天变，查一次缓存起来长期有效，见
# check_book_value.py。半年营收只在有新的0630报告期时才会更新）
# ---------------------------------------------------------------------------

def get_book_value_cached(code):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM book_value_cache WHERE code=?", (code,)
        ).fetchone()
        return dict(row) if row else None


def get_all_book_value_cache():
    """返回 {code: {book_value_per_share, report_period, h1_revenue, h1_revenue_period,
    extra_json, fetched_at}}。extra_json 是净利润/毛利率/净利率/ROE/负债率/净利润趋势
    打包的JSON字符串，调用方自己 json.loads 解析。"""
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM book_value_cache").fetchall()
        return {r["code"]: dict(r) for r in rows}


def upsert_book_value(code, book_value_per_share, report_period, h1_revenue=None,
                       h1_revenue_period=None, extra_json=None):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO book_value_cache (code, book_value_per_share, report_period, "
            "h1_revenue, h1_revenue_period, extra_json, fetched_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET "
            "book_value_per_share=excluded.book_value_per_share, "
            "report_period=excluded.report_period, "
            "h1_revenue=COALESCE(excluded.h1_revenue, book_value_cache.h1_revenue), "
            "h1_revenue_period=COALESCE(excluded.h1_revenue_period, book_value_cache.h1_revenue_period), "
            "extra_json=COALESCE(excluded.extra_json, book_value_cache.extra_json), "
            "fetched_at=excluded.fetched_at",
            (code, book_value_per_share, report_period, h1_revenue, h1_revenue_period,
             extra_json, now_str()),
        )


# ---------------------------------------------------------------------------
# price_cache
# ---------------------------------------------------------------------------

def get_cached_history(code):
    """返回某只股票已缓存的历史行情（按日期升序），DataFrame 由调用方自行构造。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM price_cache WHERE code=? ORDER BY date ASC", (code,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_last_cached_date(code):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT MAX(date) as d FROM price_cache WHERE code=?", (code,)
        ).fetchone()
        return row["d"] if row and row["d"] else None


def _insert_history_rows(conn, code, rows):
    conn.executemany(
        "INSERT OR REPLACE INTO price_cache "
        "(code, date, open, high, low, close, volume, turnover_rate, pct_chg) "
        "VALUES (:code, :date, :open, :high, :low, :close, :volume, :turnover_rate, :pct_chg)",
        [{**r, "code": code} for r in rows],
    )


def save_history_rows(code, rows):
    """rows: list[dict] with keys date,open,high,low,close,volume,turnover_rate,pct_chg"""
    if not rows:
        return
    with get_conn() as conn:
        _insert_history_rows(conn, code, rows)


def replace_history_rows(code, rows):
    """整只覆盖（同一个事务里先删后插）：除权后前复权价整体变化，旧行不能留着。"""
    if not rows:
        return
    with get_conn() as conn:
        conn.execute("DELETE FROM price_cache WHERE code=?", (code,))
        _insert_history_rows(conn, code, rows)


# ---------------------------------------------------------------------------
# settings（扫描运行时状态：最后扫描时间、板块热度快照等）
# ---------------------------------------------------------------------------

def get_setting(key, default=None):
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key, value):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


# ---------------------------------------------------------------------------
# 第三个股票池"题材短线"：涨停池/炸板池/情绪的按日累积（原始数据，派生指标网页生成时现算）
# ---------------------------------------------------------------------------
_ZT_COLS = ("date", "code", "name", "industry", "board_count", "first_seal", "last_seal",
            "break_count", "seal_amount", "turnover_rate", "float_cap", "total_cap",
            "amount", "pct_chg", "price", "vol_ratio", "reason")
_ZB_COLS = ("date", "code", "name", "industry", "break_count", "first_seal",
            "turnover_rate", "amount", "pct_chg")
_SENT_COLS = ("date", "zt_count", "zb_count", "dt_count", "prev_count", "prev_avg_pct",
              "prev_up_ratio", "prev_lb_count", "prev_lb_avg_pct", "sh_close", "sh_pct",
              "sh_ma20", "cyb_pct", "market_amount_yi", "fetched_at")


def save_theme_day(date, zt_rows, zb_rows, sentiment):
    """整天覆盖写入（先删后插，重跑同一天不会留下旧数据）。date: YYYY-MM-DD。
    zb_rows=None 表示这次炸板池没取到：保留库里原有的炸板数据。sentiment 里值为 None 的字段
    同样沿用原有的——重跑时某个接口超时，不能把之前已经取到的数据冲掉。
    """
    with get_conn() as conn:
        old = conn.execute("SELECT * FROM sentiment_daily WHERE date=?", (date,)).fetchone()
        if old:
            sentiment = {**sentiment, **{k: old[k] for k in old.keys() if sentiment.get(k) is None and k != "fetched_at"}}
        # 东财接口偶尔会少返回几只（实测同一天86只，某两次只给了85、84只，再取又恢复）。采集只在
        # 收盘后跑，当天名单是定了的，所以同一天重取"只增不减"：这次没返回、之前存过的照样保留。
        got = {r["code"] for r in zt_rows}
        kept = [dict(r) for r in conn.execute("SELECT * FROM zt_daily WHERE date=?", (date,)).fetchall()
                if r["code"] not in got]
        zt_rows = list(zt_rows) + kept
        sentiment = {**sentiment, "zt_count": len(zt_rows)}
        old_vr = dict(conn.execute("SELECT code, vol_ratio FROM zt_daily WHERE date=?", (date,)).fetchall())
        old_reason = dict(conn.execute("SELECT code, reason FROM zt_daily WHERE date=?", (date,)).fetchall())
        zt_rows = [{**r, "vol_ratio": r.get("vol_ratio") or old_vr.get(r["code"]),
                    "reason": r.get("reason") or old_reason.get(r["code"])} for r in zt_rows]
        conn.execute("DELETE FROM zt_daily WHERE date=?", (date,))
        if zb_rows is not None:
            conn.execute("DELETE FROM zb_daily WHERE date=?", (date,))
        conn.executemany(
            f"INSERT INTO zt_daily ({','.join(_ZT_COLS)}) VALUES ({','.join(':' + c for c in _ZT_COLS)})",
            [{**{c: None for c in _ZT_COLS}, **r, "date": date} for r in zt_rows])
        conn.executemany(
            f"INSERT INTO zb_daily ({','.join(_ZB_COLS)}) VALUES ({','.join(':' + c for c in _ZB_COLS)})",
            [{**{c: None for c in _ZB_COLS}, **r, "date": date} for r in (zb_rows or [])])
        sent = {**{c: None for c in _SENT_COLS}, **sentiment, "date": date,
                "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        conn.execute(
            f"INSERT OR REPLACE INTO sentiment_daily ({','.join(_SENT_COLS)}) "
            f"VALUES ({','.join(':' + c for c in _SENT_COLS)})", sent)


def get_theme_day_status(date):
    """返回某天 sentiment_daily 的 dt_count 状态：None=这天还没存过；否则返回该行 dict。"""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM sentiment_daily WHERE date=?", (date,)).fetchone()
        return dict(row) if row else None


def list_sentiment(limit=30):
    """最近 limit 个交易日的情绪原始数据，按日期升序。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM sentiment_daily ORDER BY date DESC LIMIT ?) ORDER BY date ASC",
            (limit,)).fetchall()
        return [dict(r) for r in rows]


def list_zt(dates):
    if not dates:
        return []
    with get_conn() as conn:
        q = ",".join("?" * len(dates))
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM zt_daily WHERE date IN ({q}) ORDER BY date, code", list(dates)).fetchall()]


def list_zb(dates):
    if not dates:
        return []
    with get_conn() as conn:
        q = ",".join("?" * len(dates))
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM zb_daily WHERE date IN ({q}) ORDER BY date, code", list(dates)).fetchall()]


# ---------------------------------------------------------------------------
# 龙虎榜（题材短线池用）：榜单本身每次整段刷新（上榜后N日涨幅会随时间补全），席位明细
# 只取一次（seats_fetched=1 之后不再重取）。
# ---------------------------------------------------------------------------
_LHB_BOARD_COLS = ("date", "code", "name", "net_buy", "buy_amt", "sell_amt", "net_ratio",
                   "reasons", "interp", "after1", "after2", "after5", "after10")


def upsert_lhb_board(rows):
    """榜单行 upsert：已有的行只更新榜单字段，不动席位明细那几列。"""
    cols = ",".join(_LHB_BOARD_COLS)
    vals = ",".join(":" + c for c in _LHB_BOARD_COLS)
    upd = ",".join(f"{c}=excluded.{c}" for c in _LHB_BOARD_COLS if c not in ("date", "code"))
    with get_conn() as conn:
        conn.executemany(
            f"INSERT INTO lhb_daily ({cols}) VALUES ({vals}) ON CONFLICT(date, code) DO UPDATE SET {upd}",
            [{**{c: None for c in _LHB_BOARD_COLS}, **r} for r in rows])


def list_lhb_seats_todo(pairs):
    """pairs: [(date, code)]，返回其中在榜单里、但席位明细还没取到的。"""
    if not pairs:
        return []
    with get_conn() as conn:
        done = {(r["date"], r["code"]) for r in conn.execute(
            "SELECT date, code FROM lhb_daily WHERE seats_fetched=1").fetchall()}
        on_board = {(r["date"], r["code"]) for r in conn.execute("SELECT date, code FROM lhb_daily").fetchall()}
    return [p for p in pairs if tuple(p) in on_board and tuple(p) not in done]


def set_lhb_seats(date, code, f):
    with get_conn() as conn:
        conn.execute(
            "UPDATE lhb_daily SET seats_fetched=1, inst_n=?, inst_net=?, hk_net=?, known_n=?, "
            "known_net=?, seats_json=? WHERE date=? AND code=?",
            (f["inst_n"], f["inst_net"], f["hk_net"], f["known_n"], f["known_net"], f["seats_json"], date, code))


def list_lhb(dates):
    if not dates:
        return []
    with get_conn() as conn:
        q = ",".join("?" * len(dates))
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM lhb_daily WHERE date IN ({q}) ORDER BY date, code", list(dates)).fetchall()]


def save_theme_risk(date, code, flags_json):
    with get_conn() as conn:
        conn.execute("INSERT OR REPLACE INTO theme_risk (date, code, flags_json) VALUES (?, ?, ?)",
                     (date, code, flags_json))


def get_theme_risk(date):
    """{code: flags_json}；不在结果里的股票=那天没查到（不等于没风险）。"""
    with get_conn() as conn:
        return {r["code"]: r["flags_json"] for r in conn.execute(
            "SELECT code, flags_json FROM theme_risk WHERE date=?", (date,)).fetchall()}


def set_zt_reasons(date, reasons: dict):
    with get_conn() as conn:
        conn.executemany("UPDATE zt_daily SET reason=? WHERE date=? AND code=?",
                         [(v, date, c) for c, v in reasons.items()])


def list_theme_dates_without_reason():
    """还一条涨停原因都没有的交易日。"""
    with get_conn() as conn:
        return [r["date"] for r in conn.execute(
            "SELECT date FROM zt_daily GROUP BY date HAVING COUNT(reason)=0 ORDER BY date").fetchall()]
