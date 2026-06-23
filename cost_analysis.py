"""成本波动分析引擎（从 lesson5 抽出的"分析第一步"）

lesson5 把三件事揉在一个文件里：分析引擎、工具 schema、Agent 循环。
本模块只保留"分析引擎"这一层——纯计算，不依赖 LLM：
  · 剧本：年度 / 月度 / 工单三维度的入库单位成本波动 SQL 与脏数据校验
  · analyze_cost：查库 + 把结果压缩成 LLM 友好的 JSON 字符串
  · ANALYZE_COST_TOOL：对应的工具 schema，供 Agent 注册使用

边界（与 lesson5 注释一致）：
  · LLM 决定"分析谁"和"怎么解读"，本模块决定"怎么算"。
  · 想接成 Agent 工具：`from cost_analysis import analyze_cost, ANALYZE_COST_TOOL`
    （见 lesson5.py）。lesson6 的 query_data、lesson5_v2 的成本拆解都可与它并列注册。
"""

import datetime
import json

import psycopg2

DB_CONFIG = dict(
    host="localhost", port=5432,
    dbname="llm_learning", user="llmuser", password="llmpass123"
)


# ============================================================
# 数据库查询剧本
# ============================================================

ANOMALY_PCT_THRESHOLD = 20
SMALL_BATCH_THRESHOLD = 100

WINDOW_ORDER = {
    "year":                     "ORDER BY year",
    "year,month":               "ORDER BY year, month",
    "production_order_number":  "ORDER BY production_order_number",
}

VOLATILITY_SQL = """
WITH base AS (
    SELECT
        {dimension},
        SUM(income_quantity)                                                        AS total_quantity,
        ROUND(SUM(income_amount) / NULLIF(SUM(income_quantity), 0), 4)             AS unit_cost
    FROM
        inventory_detail_account_inbound_cost
    WHERE
        income_quantity > 0 AND inventory_code = %s {year_clause}
    GROUP BY
        {dimension}
)
SELECT
    {dimension},
    total_quantity,
    unit_cost,
    LAG(unit_cost) OVER ({window_order})                                          AS prev_cost,
    ROUND(unit_cost - LAG(unit_cost) OVER ({window_order}), 4)                    AS abs_change,
    ROUND(
        (unit_cost - LAG(unit_cost) OVER ({window_order}))
        / NULLIF(LAG(unit_cost) OVER ({window_order}), 0) * 100,
        2
    )                                                                              AS pct_change
FROM base
ORDER BY {dimension}
"""

SUMMARY_SQL = """
SELECT
    ROUND(SUM(dim_amount) / NULLIF(SUM(dim_quantity), 0), 4)                      AS avg_cost,
    ROUND(STDDEV(period_cost), 4)                                                  AS std_cost,
    ROUND(MIN(period_cost), 4)                                                     AS min_cost,
    ROUND(MAX(period_cost), 4)                                                     AS max_cost,
    ROUND(
        STDDEV(period_cost)
        / NULLIF(SUM(dim_amount) / NULLIF(SUM(dim_quantity), 0), 0) * 100,
        2
    )                                                                              AS cv_pct
FROM (
    SELECT
        {dimension},
        SUM(income_amount)                                                          AS dim_amount,
        SUM(income_quantity)                                                        AS dim_quantity,
        ROUND(SUM(income_amount) / NULLIF(SUM(income_quantity), 0), 4)             AS period_cost
    FROM inventory_detail_account_inbound_cost
    WHERE income_quantity > 0 AND inventory_code = %s {year_clause}
    GROUP BY {dimension}
) t
"""

DIRTY_DATA_SQL = """
SELECT
    {dimension},
    COUNT(*) AS invalid_count
FROM inventory_detail_account_inbound_cost
WHERE inventory_code = %s AND income_quantity <= 0 {year_clause}
GROUP BY {dimension}
ORDER BY {dimension}
"""


def _analyze_volatility(conn, inventory_code: str, years: list) -> dict:
    year_clause = "AND year = ANY(%s)"
    year_params = (years,)
    result = {}
    cursor = conn.cursor()

    for dimension_field, window_order in WINDOW_ORDER.items():
        sql = VOLATILITY_SQL.format(
            dimension=dimension_field,
            window_order=window_order,
            year_clause=year_clause,
        )
        cursor.execute(sql, (inventory_code, *year_params))
        rows = [_build_row(r) for r in cursor.fetchall()]
        _check_adjacency(dimension_field, rows)

        summary_sql = SUMMARY_SQL.format(dimension=dimension_field, year_clause=year_clause)
        cursor.execute(summary_sql, (inventory_code, *year_params))
        summary = cursor.fetchone()

        valid_periods = {_period_key(r["period"]) for r in rows}
        dirty_sql = DIRTY_DATA_SQL.format(dimension=dimension_field, year_clause=year_clause)
        cursor.execute(dirty_sql, (inventory_code, *year_params))
        warnings = []
        for dirty_row in cursor.fetchall():
            *period_vals, invalid_count = dirty_row
            key = tuple(period_vals)
            label = _fmt_period(key)
            if key in valid_periods:
                warnings.append(f"{label} 含 {invalid_count} 条无效记录（income_quantity≤0），已排除，结果为部分数据")
            else:
                warnings.append(f"{label} 全部记录无效（income_quantity≤0），整期已跳过，未参与计算")

        dim_name = _field_to_name(dimension_field)
        result[dim_name] = {
            "rows": rows,
            "summary": {
                "avg":    summary[0],
                "std":    summary[1],
                "min":    summary[2],
                "max":    summary[3],
                "cv_pct": summary[4],
            },
            "anomalies":   [],
            "small_batch": [],
            "warnings":    warnings,
        }

        for row in rows:
            if row["is_gap"] or row["pct_change"] is None:
                continue
            if abs(row["pct_change"]) < ANOMALY_PCT_THRESHOLD:
                continue
            if row["quantity"] < SMALL_BATCH_THRESHOLD:
                result[dim_name]["small_batch"].append(row)
            else:
                result[dim_name]["anomalies"].append(row)

    cursor.close()
    conn.close()
    return result


def _build_row(raw: tuple) -> dict:
    *period, total_quantity, unit_cost, prev_cost, abs_change, pct_change = raw
    return {
        "period":     period if len(period) > 1 else period[0],
        "quantity":   int(total_quantity) if total_quantity is not None else 0,
        "unit_cost":  float(unit_cost) if unit_cost is not None else None,
        "prev_cost":  float(prev_cost) if prev_cost is not None else None,
        "abs_change": float(abs_change) if abs_change is not None else None,
        "pct_change": float(pct_change) if pct_change is not None else None,
        "is_gap":     False,
    }


def _check_adjacency(dimension_field: str, rows: list) -> None:
    if dimension_field == "year":
        for i in range(1, len(rows)):
            if rows[i]["period"] - rows[i - 1]["period"] != 1:
                _mark_gap(rows[i])
    elif dimension_field == "year,month":
        for i in range(1, len(rows)):
            curr = rows[i]["period"]
            prev = rows[i - 1]["period"]
            if (curr[0] * 12 + curr[1]) - (prev[0] * 12 + prev[1]) != 1:
                _mark_gap(rows[i])


def _mark_gap(row: dict) -> None:
    row["is_gap"] = True
    row["abs_change"] = None
    row["pct_change"] = None


def _period_key(period) -> tuple:
    return tuple(period) if isinstance(period, list) else (period,)


def _fmt_period(key: tuple) -> str:
    if len(key) == 2 and all(isinstance(v, int) for v in key):
        return f"{key[0]}-{key[1]:02d}"
    return str(key[0]) if len(key) == 1 else str(list(key))


def _field_to_name(field: str) -> str:
    return {
        "year":                    "年度+产品",
        "year,month":              "年度+月份+产品",
        "production_order_number": "工单+产品",
    }[field]


# ============================================================
# 工具函数
# ============================================================

def analyze_cost(inventory_code: str, year: int = None) -> str:
    """
    查询数据库并把三维度成本分析结果压缩成 LLM 友好的 JSON 字符串。
    year 不填时：年度维度取当年+上一年（用于同比），月度和工单维度只取当年。
    """
    current = datetime.date.today().year
    if year is None:
        raw_annual  = _analyze_volatility(psycopg2.connect(**DB_CONFIG), inventory_code, [current - 1, current])
        raw_current = _analyze_volatility(psycopg2.connect(**DB_CONFIG), inventory_code, [current])
        raw = {**raw_current, "年度+产品": raw_annual["年度+产品"]}
    else:
        raw = _analyze_volatility(psycopg2.connect(**DB_CONFIG), inventory_code, [year])
    return json.dumps(_compress_for_llm(inventory_code, raw, year), ensure_ascii=False, indent=2)


def _compress_for_llm(inventory_code: str, raw: dict, year: int = None) -> dict:
    """把三维度分析结果压缩成 LLM 摘要：均值 / 波动 / 异常 / 警告。"""
    dimensions = {}
    for dim_name, dim_data in raw.items():
        s = dim_data["summary"]
        entry = {
            "加权均值":      str(s["avg"]),
            "标准差":        str(s["std"]),
            "变异系数":      f"{s['cv_pct']}%",
            "最低":          str(s["min"]),
            "最高":          str(s["max"]),
            "真异常":        [
                {
                    "期次":     str(a["period"]),
                    "入库量":   a["quantity"],
                    "前期成本": a["prev_cost"],
                    "当期成本": a["unit_cost"],
                    "变化率":   f"{a['pct_change']:+.1f}%",
                }
                for a in dim_data["anomalies"]
            ],
            "小批量波动条数": len(dim_data["small_batch"]),
            "数据警告":      dim_data["warnings"],
        }

        if dim_name == "年度+产品":
            entry["逐年成本"] = [
                {
                    "年份":     r["period"],
                    "单位成本": r["unit_cost"],
                    "环比":     f"{r['pct_change']:+.1f}%" if r["pct_change"] is not None else "首年",
                }
                for r in dim_data["rows"]
            ]

        # 月度维度保留最近 6 个月明细，供 LLM 做近期趋势分析
        if dim_name == "年度+月份+产品":
            entry["最近6个月"] = [
                {
                    "月份":     r["period"],
                    "单位成本": r["unit_cost"],
                    "入库量":   r["quantity"],
                    "环比":     f"{r['pct_change']:+.1f}%" if r["pct_change"] is not None else "首月",
                }
                for r in dim_data["rows"][-6:]
            ]

        # 工单维度按变化率绝对值降序取前10，Python 侧排好序避免 LLM 重排错误
        if dim_name == "工单+产品":
            sorted_rows = sorted(
                [r for r in dim_data["rows"] if r["pct_change"] is not None],
                key=lambda r: abs(r["pct_change"]),
                reverse=True,
            )
            entry["前10异常工单"] = [
                {
                    "工单":     r["period"],
                    "单位成本": r["unit_cost"],
                    "入库量":   r["quantity"],
                    "前期成本": r["prev_cost"],
                    "变化率":   f"{r['pct_change']:+.1f}%",
                }
                for r in sorted_rows[:10]
            ]

        dimensions[dim_name] = entry
    return {
        "库存编码": inventory_code,
        "年份筛选": year if year is not None else "当年和上一年（默认）",
        "分析结果": dimensions,
    }


# ============================================================
# 工具 Schema
# ============================================================
#
# description 是 LLM 的路由依据，好的 description 包含三要素：
#   ① 做什么（what）
#   ② 适合哪类问题（when to use）
#   ③ 参数从哪来（how to get）
#
# 反例（太模糊，LLM 大概率不触发）：
#   "description": "分析成本"
#
# 反例（太宽，什么问题都触发，和 lesson6 的 query_data 撞车）：
#   "description": "查询成本相关的所有数据"
#
ANALYZE_COST_TOOL = {
    "type": "function",
    "function": {
        "name": "analyze_cost",
        "description": (
            "分析指定库存编码的历史入库单位成本，"
            "输出年度、月度、工单三个维度的加权均值、环比波动、异常期次和数据质量警告。"
            "适合回答：某物料成本走势如何、今年成本为什么涨了、哪个月或哪个工单成本异常。"
            "不适合用于临时自由查询（用 query_data 工具代替）。"
            "库存编码由用户提供，如果用户没说明请先询问。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "inventory_code": {
                    "type": "string",
                    "description": "库存编码，例如 '5480238-L'",
                },
                "year": {
                    "type": "integer",
                    "description": (
                        "可选。指定分析年份，例如 2026。"
                        "不填时：年度维度取当年+上一年以支持同比，月度和工单维度只取当年。"
                    ),
                },
            },
            "required": ["inventory_code"],
        },
    },
}


if __name__ == "__main__":
    # 直接跑本模块可单测分析引擎（不经过 LLM）
    print(analyze_cost("5480238-L"))
