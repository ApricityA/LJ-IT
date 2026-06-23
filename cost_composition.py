"""成本结构拆解引擎（从 lesson5_v2 抽出的"分析第二步"）

lesson5 / cost_analysis（第一步）只回答"成本有没有异常、涨了多少"，数据来自入库成本汇总表，
看的是一条总的单位成本曲线，回答不了"为什么涨"。

本模块（第二步）换数据源到"产品成本明细 stock_product_costs"（含 cost_type），
把一条总成本曲线拆成材料费用 / 人工费用 / 制造费用 / 委外 / 废品分摊等多条曲线，
从而定位是哪一项成本把总单位成本顶了上去。只保留"分析引擎"这一层（纯计算，不依赖 LLM）：
  · 剧本：占比 / 单位成本拆解 / 归因的 SQL 与脏数据校验
  · analyze_cost_composition：查库 + 把结果压缩成 LLM 友好的 JSON 字符串
  · ANALYZE_COST_COMPOSITION_TOOL：对应的工具 schema，供 Agent 注册使用

四步操作（与需求一一对应）：
  0. 先剔除成本类型为空的脏数据；
  1. 【占比】年度+产品维度，各成本类型总金额 SUM(total_cost) 的占比；
  2. 【单位成本】年度+产品 / 年度+月份+产品 / 工单+产品 三个维度，
     每种成本类型的单位成本 = SUM(total_cost) / SUM(quantity)；
  3. 【归因】对比相邻期次每种成本类型单位成本的环比变化，
     找出把总单位成本顶上去的"主要推手"。

边界：要先判断整体波动，请用 cost_analysis 的 analyze_cost（第一步）。
（工序维度分析待 routing 工艺路线数据核实后再补，暂不在本文件内。）

接成 Agent 工具：`from cost_composition import analyze_cost_composition, ANALYZE_COST_COMPOSITION_TOOL`
（见 lesson5_v2.py）。
"""

import datetime
import json
from collections import OrderedDict

import psycopg2

DB_CONFIG = dict(
    host="localhost", port=5432,
    dbname="llm_learning", user="llmuser", password="llmpass123"
)


# ============================================================
# 维度配置：三个分析维度共用同一套 SQL 模板，只换 GROUP BY / 排序列
# ncols = 该维度的"期次"占几列（年度1列、年月2列、工单1列），用于解析返回行
# ============================================================

DIMENSIONS = [
    {"field": "finished_year",                  "name": "年度+产品",       "window": "ORDER BY finished_year",                  "ncols": 1},
    {"field": "finished_year, finished_month",  "name": "年度+月份+产品",  "window": "ORDER BY finished_year, finished_month",  "ncols": 2},
    {"field": "production_order_number",        "name": "工单+产品",       "window": "ORDER BY production_order_number",        "ncols": 1},
]

# 剔除成本类型为空的脏数据：所有计算都带上这个过滤条件
CLEAN_FILTER = "cost_type IS NOT NULL AND TRIM(cost_type) <> ''"


# ============================================================
# SQL 剧本
# ============================================================

# 【需求2】各维度、各成本类型的单位成本 + 环比（按 cost_type 分区做 LAG）
#   base 先按 {维度, 成本类型} 汇总出每种成本类型的单位成本，
#   外层 LAG(... ) OVER (PARTITION BY cost_type ...) 算的是"同一种成本类型"在相邻期次的环比，
#   这样材料费用只和材料费用比、人工只和人工比，不会串味。
UNIT_COST_BY_TYPE_SQL = """
WITH base AS (
    SELECT
        {dimension},
        cost_type,
        SUM(quantity)                                                  AS total_quantity,
        SUM(total_cost)                                                AS type_amount,
        ROUND(SUM(total_cost) / NULLIF(SUM(quantity), 0), 4)           AS unit_cost
    FROM stock_product_costs
    WHERE inventory_code = %s AND quantity > 0 AND {clean} {year_clause}
    GROUP BY {dimension}, cost_type
)
SELECT
    {dimension},
    cost_type,
    total_quantity,
    unit_cost,
    type_amount,
    LAG(unit_cost) OVER (PARTITION BY cost_type {window_order})                       AS prev_cost,
    ROUND(unit_cost - LAG(unit_cost) OVER (PARTITION BY cost_type {window_order}), 4) AS abs_change,
    ROUND(
        (unit_cost - LAG(unit_cost) OVER (PARTITION BY cost_type {window_order}))
        / NULLIF(LAG(unit_cost) OVER (PARTITION BY cost_type {window_order}), 0) * 100,
        2
    )                                                                                  AS pct_change
FROM base
ORDER BY {dimension}, cost_type
"""

# 【需求1】年度+产品维度：各成本类型总金额占比
#   SUM(SUM(total_cost)) OVER (PARTITION BY finished_year) 是该年所有成本类型金额之和（分母），
#   嵌套聚合 + 窗口在 GROUP BY 之上做，一条 SQL 直接出占比。
COMPOSITION_PCT_SQL = """
SELECT
    finished_year,
    cost_type,
    SUM(total_cost)                                                                   AS type_amount,
    ROUND(
        SUM(total_cost) / NULLIF(SUM(SUM(total_cost)) OVER (PARTITION BY finished_year), 0) * 100,
        2
    )                                                                                  AS pct
FROM stock_product_costs
WHERE inventory_code = %s AND quantity > 0 AND {clean} {year_clause}
GROUP BY finished_year, cost_type
ORDER BY finished_year, type_amount DESC
"""

# 【需求0】脏数据计数：成本类型为空的记录条数（用于如实告知用户已剔除多少）
NULL_TYPE_SQL = """
SELECT COUNT(*)
FROM stock_product_costs
WHERE inventory_code = %s AND quantity > 0 AND (cost_type IS NULL OR TRIM(cost_type) = '') {year_clause}
"""

# 工单 → 产品名称映射：工单视角输出里每条工单带上产品名称，便于直观查看。
# 同一编码同一工单名称基本一致，用 MAX 取一个即可。
ORDER_NAME_SQL = """
SELECT production_order_number, MAX(inventory_name) AS inventory_name
FROM stock_product_costs
WHERE inventory_code = %s AND {clean} {year_clause}
GROUP BY production_order_number
"""


# ============================================================
# 取数 + 计算
# ============================================================

def _analyze_composition(conn, inventory_code: str, years: list) -> dict:
    """对给定年份列表，跑三维度单位成本拆解 + 年度占比 + 脏数据统计。"""
    cursor = conn.cursor()
    year_clause = "AND finished_year = ANY(%s)"
    params = (inventory_code, years)

    dimensions = {}
    for dim in DIMENSIONS:
        sql = UNIT_COST_BY_TYPE_SQL.format(
            dimension=dim["field"],
            window_order=dim["window"],
            clean=CLEAN_FILTER,
            year_clause=year_clause,
        )
        cursor.execute(sql, params)
        rows = [_parse_unit_row(r, dim["ncols"]) for r in cursor.fetchall()]
        dimensions[dim["name"]] = _summarize_dimension(rows)

    cursor.execute(
        COMPOSITION_PCT_SQL.format(clean=CLEAN_FILTER, year_clause=year_clause), params
    )
    composition = _summarize_composition(cursor.fetchall())

    cursor.execute(NULL_TYPE_SQL.format(year_clause=year_clause), params)
    null_count = cursor.fetchone()[0]
    warnings = []
    if null_count:
        warnings.append(f"有 {null_count} 条记录成本类型为空，已从占比与单位成本计算中全部剔除")

    cursor.execute(ORDER_NAME_SQL.format(clean=CLEAN_FILTER, year_clause=year_clause), params)
    order_names = {r[0]: r[1] for r in cursor.fetchall()}

    cursor.close()
    conn.close()
    return {"dimensions": dimensions, "composition": composition, "order_names": order_names, "warnings": warnings}


def _parse_unit_row(raw: tuple, ncols: int) -> dict:
    """解析一行：前 ncols 列是期次，后面是 cost_type 及各项指标。"""
    period = raw[:ncols]
    cost_type, total_quantity, unit_cost, type_amount, prev_cost, abs_change, pct_change = raw[ncols:]
    return {
        "period":     period[0] if ncols == 1 else tuple(period),
        "cost_type":  cost_type,
        "quantity":   int(total_quantity) if total_quantity is not None else 0,
        "unit_cost":  float(unit_cost) if unit_cost is not None else None,
        "amount":     float(type_amount) if type_amount is not None else 0.0,
        "prev_cost":  float(prev_cost) if prev_cost is not None else None,
        "abs_change": float(abs_change) if abs_change is not None else None,
        "pct_change": float(pct_change) if pct_change is not None else None,
    }


def _summarize_dimension(rows: list) -> list:
    """把"期次×成本类型"的扁平行，按期次聚成一组，并算出每期的：
       · 总单位成本 = 各成本类型单位成本之和；
       · 总环比变化 = 各成本类型环比变化额之和；
       · 主要推手   = 环比涨得最多的那种成本类型（归因核心）。
    SQL 已按 {维度, cost_type} 排序，所以期次按出现顺序天然有序。
    """
    periods = OrderedDict()
    for r in rows:
        periods.setdefault(_pkey(r["period"]), []).append(r)

    summary = []
    for _, types in periods.items():
        unit_vals = [t["unit_cost"] for t in types if t["unit_cost"] is not None]
        changes = [t for t in types if t["abs_change"] is not None]
        summary.append({
            "period":       types[0]["period"],
            "total_unit":   round(sum(unit_vals), 4) if unit_vals else None,
            "total_change": round(sum(t["abs_change"] for t in changes), 4) if changes else None,
            "driver":       max(changes, key=lambda t: t["abs_change"]) if changes else None,
            "types":        sorted(types, key=lambda t: -(t["unit_cost"] or 0)),
        })
    return summary


def _summarize_composition(rows: list) -> "OrderedDict":
    """年度占比结果按年份聚组。"""
    years = OrderedDict()
    for year, cost_type, amount, pct in rows:
        years.setdefault(year, []).append({
            "cost_type": cost_type,
            "amount":    float(amount) if amount is not None else 0.0,
            "pct":       float(pct) if pct is not None else 0.0,
        })
    return years


def _pkey(period):
    return tuple(period) if isinstance(period, (list, tuple)) else period


def _fmt_period(period) -> str:
    if isinstance(period, tuple):
        return f"{period[0]}-{period[1]:02d}"
    return str(period)


# ============================================================
# 工具函数：把分析结果压缩成 LLM 友好的 JSON 字符串
# ============================================================

def _composition_payload(inventory_code: str, year: int = None) -> dict:
    """成本类型维度的分析结果（dict）。供组合工具与独立工具共用。
    year 不填时：年度维度取当年+上一年（用于同比构成与归因），月度和工单维度只取当年。"""
    current = datetime.date.today().year
    if year is None:
        annual = _analyze_composition(psycopg2.connect(**DB_CONFIG), inventory_code, [current - 1, current])
        recent = _analyze_composition(psycopg2.connect(**DB_CONFIG), inventory_code, [current])
        raw = {
            "dimensions": {
                "年度+产品":      annual["dimensions"]["年度+产品"],
                "年度+月份+产品": recent["dimensions"]["年度+月份+产品"],
                "工单+产品":      recent["dimensions"]["工单+产品"],
            },
            "composition": annual["composition"],
            "order_names": recent["order_names"],
            "warnings":    sorted(set(annual["warnings"]) | set(recent["warnings"])),
        }
    else:
        raw = _analyze_composition(psycopg2.connect(**DB_CONFIG), inventory_code, [year])
    return _compress_for_llm(inventory_code, raw, year)


def _compress_for_llm(inventory_code: str, raw: dict, year: int = None) -> dict:
    """三维度拆解 + 年度占比 → LLM 摘要。月度只留最近6期，工单按总单位成本取前10。"""
    dims = raw["dimensions"]

    order_names = raw.get("order_names", {})
    annual_out  = [_period_entry(p) for p in dims["年度+产品"]]
    monthly_out = [_period_entry(p) for p in dims["年度+月份+产品"][-6:]]
    top_orders  = sorted(dims["工单+产品"], key=lambda p: (p["total_unit"] or 0), reverse=True)[:10]
    orders_out  = [
        _period_entry(p, with_trend=False, product_name=order_names.get(p["period"]))
        for p in top_orders
    ]

    composition_out = [
        {
            "年份": year_val,
            "构成": [
                {"成本类型": c["cost_type"], "金额": round(c["amount"], 2), "占比": f"{c['pct']}%"}
                for c in items
            ],
        }
        for year_val, items in raw["composition"].items()
    ]

    return {
        "库存编码":  inventory_code,
        "年份筛选":  year if year is not None else "当年和上一年（默认）",
        "成本构成占比_年度": composition_out,
        "单位成本拆解": {
            "年度+产品":              annual_out,
            "年度+月份+产品_最近6期": monthly_out,
            "工单+产品_单位成本前10": orders_out,
        },
        "数据警告": raw["warnings"],
    }


def _period_entry(p: dict, with_trend: bool = True, product_name: str = None) -> dict:
    """单个期次的拆解条目。with_trend=False 时（工单维度）不输出环比与归因，
    因为工单之间没有时间先后，环比无业务含义。
    product_name 仅工单维度传入：每条工单带上产品名称，便于直观查看。"""
    entry = {"期次": _fmt_period(p["period"])}
    if product_name is not None:
        entry["产品名称"] = product_name
    entry.update({
        "总单位成本": p["total_unit"],
        "构成": [
            {
                "成本类型": t["cost_type"],
                "单位成本": t["unit_cost"],
                "入库量":   t["quantity"],
                "环比":     (f"{t['pct_change']:+.1f}%" if t["pct_change"] is not None else "首期")
                            if with_trend else "—",
            }
            for t in p["types"]
        ],
    })
    if with_trend:
        entry["总单位成本环比变化"] = p["total_change"]
        entry["主要推手"] = (
            {
                "成本类型": p["driver"]["cost_type"],
                "环比变化额": p["driver"]["abs_change"],
                "环比变化率": f"{p['driver']['pct_change']:+.1f}%" if p["driver"]["pct_change"] is not None else None,
            }
            if p["driver"] is not None else None
        )
    return entry


def analyze_cost_composition(inventory_code: str, year: int = None) -> str:
    """成本类型维度分析入口：返回压缩后的 LLM 摘要 JSON 字符串。"""
    return json.dumps(_composition_payload(inventory_code, year), ensure_ascii=False, indent=2)


# ============================================================
# 工具 Schema
# ============================================================
#
# 与 cost_analysis 的 analyze_cost 划清边界：
#   · analyze_cost            —— 第一步，判断总单位成本有没有异常、涨了多少（不拆成本类型）
#   · analyze_cost_composition —— 第二步，把总单位成本拆成材料/人工/制造费用等，定位涨在哪一项
#
# 注：工序维度分析待 routing 数据核实后再加。
#
ANALYZE_COST_COMPOSITION_TOOL = {
    "type": "function",
    "function": {
        "name": "analyze_cost_composition",
        "description": (
            "按成本类型（材料费用/人工费用/变动制造费用/固定制造费用/委外加工费用/废品分摊）"
            "拆解指定库存编码的单位成本，输出年度各成本类型的金额占比，"
            "以及年度、月度、工单三个维度下每种成本类型的单位成本与环比，"
            "据此定位是哪种成本类型把总单位成本顶了上去。"
            "适合回答：成本到底涨在哪一项、是材料还是人工推高了成本、各成本类型占比多少、成本结构如何变化。"
            "若只需判断总成本有没有异常、涨跌多少，请用 analyze_cost。"
            "库存编码由用户提供，如果用户没说明请先询问。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "inventory_code": {
                    "type": "string",
                    "description": "库存编码，例如 '5480238'",
                },
                "year": {
                    "type": "integer",
                    "description": (
                        "可选。指定分析年份，例如 2026。"
                        "不填时：年度维度取当年+上一年以支持构成对比与归因，月度和工单维度只取当年。"
                    ),
                },
            },
            "required": ["inventory_code"],
        },
    },
}


if __name__ == "__main__":
    # 直接跑本模块可单测分析引擎（不经过 LLM）
    print(analyze_cost_composition("5480238-L"))
