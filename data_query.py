"""自由问数引擎（从 lesson6 抽出的 NL2SQL 工具）

自由问数 = 语义层 + SQL生成 + 护栏 + 执行 + 自我修正，本模块只保留这套引擎：
  · 语义层三件套：DDL(表结构) + 口径(业务定义) + 示例(few-shot)
  · _generate_sql：调 LLM 把自然语言翻译成 SQL（执行权握在代码手里）
  · guard_sql：把 LLM 生成的 SQL 一律当不可信输入校验（只读/单条/限表/限行）
  · query_data：串起 生成 → 护栏 → 执行 → 自我修正，返回 JSON 字符串
  · QUERY_DATA_TOOL：对应的工具 schema，供 Agent 注册使用

与成本分析引擎不同：那几个是纯 SQL 计算，本模块内部要调 LLM 做翻译，所以自带 client。
边界：固定分析走剧本（cost_analysis / cost_composition / cost_report，稳、可复现），
      临时问题走自由问数（灵活、有护栏兜底）。

接成 Agent 工具：`from data_query import query_data, QUERY_DATA_TOOL`（见 lesson6.py / agent.py）。
"""

import json
import re

import psycopg2
from openai import OpenAI

DB_CONFIG = dict(
    host="localhost", port=5432,
    dbname="llm_learning", user="llmuser", password="llmpass123"
)

client = OpenAI(
    base_url="https://api.deepseek.com/v1",
    api_key="sk-da2c7b328d764b348d51778e02f30c5b"
)


# ============================================================
# 语义层 ①:DDL —— 让 LLM 知道有哪些表、哪些列、列是什么意思
# ============================================================
#
# 不需要把建表 SQL 原样贴进来,关键是"列名 + 中文含义",
# 注释里的中文含义就是 LLM 理解字段语义的依据。
#
SCHEMA_DDL = """
-- 1. inventory_detail_account_inbound_cost 入库成本汇总(成本分析主表)
CREATE TABLE inventory_detail_account_inbound_cost (
    company                  TEXT,     -- 公司名称
    year                     INTEGER,  -- 年度
    month                    INTEGER,  -- 月份
    production_order_number  TEXT,     -- 生产工单号
    inventory_code           TEXT,     -- 产品编码
    inventory_name           TEXT,     -- 产品名称
    inventory_category       TEXT,     -- 产品类别
    income_quantity          NUMERIC,  -- 入库数量
    income_amount            NUMERIC   -- 入库金额
);

-- 2. stock_product_costs 产品成本明细(按成本类型拆分)
CREATE TABLE stock_product_costs (
    company_name             TEXT,     -- 公司名称
    finished_year            INTEGER,  -- 完工年度
    finished_month           INTEGER,  -- 完工月份
    production_order_number  TEXT,     -- 生产工单号
    inventory_code           TEXT,     -- 产品编码
    inventory_name           TEXT,     -- 产品名称
    inventory_category       TEXT,     -- 产品类别
    cost_type                TEXT,     -- 成本类型:材料费用/人工费用/变动制造费用/固定制造费用/委外加工费用
    quantity                 NUMERIC,  -- 入库数量
    unit_cost                NUMERIC,  -- 单位成本
    total_cost               NUMERIC   -- 总成本金额
);

-- 3. purchase_order 采购订单(查物料历史采购单价)
CREATE TABLE purchase_order (
    company                     TEXT,    -- 公司名称
    purchase_order_number       TEXT,    -- 采购订单号
    document_date               DATE,    -- 单据日期
    inventory_code              TEXT,    -- 物料编码
    inventory_name              TEXT,    -- 物料名称
    inventory_category          TEXT,    -- 物料类别
    supplier_code               TEXT,    -- 供应商编码
    supplier_name               TEXT,    -- 供应商名称
    quantity                    NUMERIC, -- 采购数量
    local_currency_unit_price   NUMERIC, -- 本币单价
    local_currency_net_amount   NUMERIC, -- 本币净额
    tax_amount                  NUMERIC, -- 税额
    local_currency_total_amount NUMERIC  -- 本币含税总额
);

-- 4. routing 工艺路线(算工序工时成本)
CREATE TABLE routing (
    company              TEXT,    -- 公司名称
    material_code        TEXT,    -- 物料编码(产品编码)
    material_name        TEXT,    -- 物料名称
    work_center          TEXT,    -- 工作中心代码
    work_center_name     TEXT,    -- 工作中心名称
    is_last_operation    TEXT,    -- 是否末道工序(是/否)
    operation_description TEXT,   -- 工序说明
    operation_code       TEXT,    -- 工序代号
    work_hours_minutes   NUMERIC, -- 工序作业时间(字段名含"分钟",实际单位为小时)
    department_name      TEXT,    -- 部门名称
    resource_name        TEXT     -- 资源名称(设备/工种)
);

-- 5. bom_explosion 物料穿透/BOM展开(展开成品的原材料清单)
CREATE TABLE bom_explosion (
    company               TEXT,    -- 公司名称
    parent_material_code  TEXT,    -- 母件编码(成品/半成品编码)
    parent_material_name  TEXT,    -- 母件名称
    child_material_code   TEXT,    -- 最终子件编码(原材料编码)
    child_material_name   TEXT,    -- 最终子件名称
    child_material_quantity NUMERIC, -- 最终子件使用数量(生产单位母件所需)
    is_self_manufactured  TEXT     -- 是否自制(是/否)
);
"""


# ============================================================
# 语义层 ②:口径 —— 业务规则与计算定义(DDL 里看不出来的"潜规则")
# ============================================================
#
# 这些是公司内部的"行话",不写进来 LLM 永远算不对,例如:
#   - "单位成本"到底是 金额/数量 还是各期再平均?
#   - work_hours_minutes 字段名骗人,单位其实是小时
#
BUSINESS_RULES = """
【表粒度 grain —— 决定要不要聚合,NL2SQL 最高频的语义坑】
每张表"一行代表什么"不同,按"物料/产品/供应商"维度提问前必须先想清粒度:
- inventory_detail_account_inbound_cost:一行 = 某产品在某年某月某工单的一条入库汇总。
- stock_product_costs:一行 = 某工单产品的某个成本类型(cost_type)明细,同一产品有多行。
- purchase_order:一行 = 一张采购单里的一个物料行;同一物料通常下过多张单 → 多行。
- routing:一行 = 某产品的一道工序;同一产品多道工序多行。
- bom_explosion:一行 = 某母件展开后的一个最终子件。
凡是问"N 个物料 / 每个供应商 / 各产品"这类按实体维度的问题,
必须 GROUP BY 到该实体(如 GROUP BY inventory_code),
绝不能直接对明细行 ORDER BY ... LIMIT,否则会把"10 行订单"错当成"10 个物料"。

计算口径(必须严格遵守):
1. 入库单位成本 = SUM(income_amount) / SUM(income_quantity),
   分母必须用 NULLIF(..., 0) 防止除以零,结果 ROUND(..., 4)。
2. 凡是算成本/单价的查询,WHERE 里必须加 income_quantity > 0,
   剔除退货、赠品等脏数据(income_quantity <= 0 视为无效记录)。
3. routing.work_hours_minutes 字段名含"分钟",但实际单位是【小时】;
   工时成本 = work_hours_minutes * 150(元/小时)。
4. 物料采购单价看 purchase_order.local_currency_unit_price(本币单价)。
   注意同一物料有多条采购记录,"物料的采购单价"不是单一值:
   - 问"最高/最低"→ 用 MAX/MIN;问"平均"→ 用 AVG;
   - 未指明口径时,默认取【最近一次】采购单价(按 document_date 最新一条),
     并让结果列名体现口径(如 latest_unit_price),不要随意拿 MAX 冒充"采购价"。
5. 产品成本构成按 stock_product_costs.cost_type 拆分,取值固定为:
   材料费用 / 人工费用 / 变动制造费用 / 固定制造费用 / 委外加工费用 / 废品分摊。
6. inventory_category(产品/物料类别)是固定枚举,取值为中文行业术语
   (如 网格 / 薄片 / 厚片 / 钨成品 / Polymetal / 3D打印 等),不要凭空猜中文类别名。
   用户用模糊词筛选类别时,先用
   SELECT DISTINCT inventory_category FROM ... WHERE inventory_category LIKE '%关键词%'
   查证真实取值,再用精确值做筛选。
7. 常用表关联:
   - 采购单价对 BOM 子件:purchase_order.inventory_code = bom_explosion.child_material_code
   - 同一产品的 BOM 与工艺:bom_explosion.parent_material_code = routing.material_code
   - 成本明细对入库汇总:stock_product_costs.production_order_number
                         = inventory_detail_account_inbound_cost.production_order_number
"""


# ============================================================
# 语义层 ③:示例 —— few-shot,把"我们公司的标准写法"钉死
# ============================================================
#
# 口径告诉 LLM 规则,示例告诉 LLM 这些规则拼在一起长什么样。
# 每个示例都要把"过滤脏数据 + NULLIF + ROUND"这些口径体现出来。
#
FEW_SHOT_EXAMPLES = [
    {
        "question": "5480238-L 在 2025 年每个月的入库单位成本",
        "sql": (
            "SELECT year, month,\n"
            "       ROUND(SUM(income_amount) / NULLIF(SUM(income_quantity), 0), 4) AS unit_cost\n"
            "FROM inventory_detail_account_inbound_cost\n"
            "WHERE inventory_code = '5480238-L' AND year = 2025 AND income_quantity > 0\n"
            "GROUP BY year, month\n"
            "ORDER BY year, month"
        ),
    },
    {
        "question": "本币采购单价最高的 10 个物料",
        "sql": (
            "SELECT inventory_code, inventory_name,\n"
            "       MAX(local_currency_unit_price) AS max_unit_price\n"
            "FROM purchase_order\n"
            "GROUP BY inventory_code, inventory_name\n"
            "ORDER BY max_unit_price DESC\n"
            "LIMIT 10"
        ),
    },
    {
        "question": "产品 5480238-L 的工序总工时成本是多少",
        "sql": (
            "SELECT material_code,\n"
            "       ROUND(SUM(work_hours_minutes) * 150, 2) AS labor_cost\n"
            "FROM routing\n"
            "WHERE material_code = '5480238-L'\n"
            "GROUP BY material_code"
        ),
    },
]


# ============================================================
# SQL 生成:把语义层三件套拼成 prompt,让 LLM 做 NL2SQL
# ============================================================

def _build_nl2sql_prompt() -> str:
    """把 DDL + 口径 + 示例拼成系统提示词。"""
    examples = "\n\n".join(
        f"-- 问题:{ex['question']}\n{ex['sql']}" for ex in FEW_SHOT_EXAMPLES
    )
    return (
        "你是 PostgreSQL 专家,负责把用户的自然语言问题翻译成一条 SQL 查询。\n\n"
        "【可用的表结构】\n" + SCHEMA_DDL + "\n"
        "【" + BUSINESS_RULES.strip() + "】\n\n"
        "【标准示例】\n" + examples + "\n\n"
        "【输出要求】\n"
        "- 只输出一条 SELECT 查询,不要解释、不要注释、不要 markdown 代码块;\n"
        "- 只允许查询,禁止任何写操作(INSERT/UPDATE/DELETE/DROP 等);\n"
        "- 严格遵守上面的计算口径(脏数据过滤、NULLIF、工时×150 等);\n"
        "- 涉及成本/单价时务必加 income_quantity > 0;\n"
        "- 按物料/供应商/产品等实体维度提问时,务必 GROUP BY 聚合到该维度,"
        "不要把明细行直接当成实体行(详见'表粒度');\n"
        "- 默认最多返回 200 行。"
    )


def _generate_sql(question: str, error_feedback: str = None) -> str:
    """调用 LLM 生成 SQL;若带 error_feedback,则要求 LLM 修正上一版。"""
    user_content = f"问题:{question}"
    if error_feedback:
        # 自我修正:把上一次的失败原因喂回去,LLM 才知道哪里要改
        user_content += (
            f"\n\n上一次生成的 SQL 失败了,原因:\n{error_feedback}\n"
            "请修正后重新输出一条可执行的 SQL。"
        )

    response = client.chat.completions.create(
        model="deepseek-chat",
        messages=[
            {"role": "system", "content": _build_nl2sql_prompt()},
            {"role": "user", "content": user_content},
        ],
        temperature=0,  # 翻译任务要稳定,温度拉到 0
    )
    return response.choices[0].message.content


# ============================================================
# SQL 护栏:LLM 输出一律不可信,执行前逐项校验
# ============================================================
#
# 护栏是"自由问数"能上线的前提:LLM 再聪明也可能被诱导生成危险 SQL,
# 真正的安全边界是这里的代码校验 + 数据库只读账号(lesson7 接真实库时启用)。
#
MAX_ROWS = 200

# 写操作 / DDL 关键字黑名单(只读账号是第二道防线,这里是第一道)
WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|"
    r"copy|call|merge|replace|vacuum|reindex|into|commit|rollback)\b",
    re.IGNORECASE,
)

# 允许访问的表白名单(防止越权查询系统表 / 其它库表)
ALLOWED_TABLES = {
    "inventory_detail_account_inbound_cost",
    "stock_product_costs",
    "purchase_order",
    "routing",
    "bom_explosion",
}


def guard_sql(raw_sql: str) -> str:
    """
    校验并清洗 LLM 生成的 SQL,通过则返回可执行 SQL,否则抛 ValueError。
    校验顺序:去围栏 → 只读 → 单语句 → 黑名单 → 表白名单 → 强制限行。
    """
    # ① 去掉 markdown 代码块围栏(LLM 经常无视"不要 markdown"的要求)
    sql = raw_sql.strip()
    sql = re.sub(r"^```(?:sql)?", "", sql, flags=re.IGNORECASE).strip()
    sql = re.sub(r"```$", "", sql).strip()
    sql = sql.rstrip(";").strip()  # 去掉末尾分号,方便后面判断多语句

    # ② 只读:必须以 SELECT 或 WITH 开头
    if not re.match(r"^(select|with)\b", sql, re.IGNORECASE):
        raise ValueError("只允许 SELECT / WITH 查询语句")

    # ③ 单语句:去掉合法的末尾分号后,内部不应再有分号
    if ";" in sql:
        raise ValueError("不允许一次执行多条语句(检测到分号)")

    # ④ 关键字黑名单
    hit = WRITE_KEYWORDS.search(sql)
    if hit:
        raise ValueError(f"检测到禁止的关键字:{hit.group()}")

    # ⑤ 表白名单:FROM / JOIN 后引用的表必须在白名单内。
    #    注意 CTE(WITH x AS ...)定义的临时名也会出现在 FROM 后,
    #    需要先把 CTE 名收集进允许集合,否则带 CTE 的合法查询会被误杀。
    cte_names = set(re.findall(r"(?:with|,)\s+([a-zA-Z_]\w*)\s+as\s*\(", sql, re.IGNORECASE))
    allowed = ALLOWED_TABLES | {n.lower() for n in cte_names}
    referenced = re.findall(r"\b(?:from|join)\s+([a-zA-Z_]\w*)", sql, re.IGNORECASE)
    for table in referenced:
        if table.lower() not in allowed:
            raise ValueError(f"未授权访问的表:{table}")

    # ⑥ 强制限行:没写 LIMIT 就补一个,防止误查全表撑爆内存
    if not re.search(r"\blimit\b", sql, re.IGNORECASE):
        sql += f"\nLIMIT {MAX_ROWS}"

    return sql


# ============================================================
# 执行:跑 SQL,带列名取回结果
# ============================================================

def _run_sql(sql: str) -> tuple:
    """执行查询,返回 (列名列表, 数据行列表)。每次新建连接,用完即关。"""
    conn = psycopg2.connect(**DB_CONFIG)
    try:
        cursor = conn.cursor()
        cursor.execute(sql)
        columns = [desc[0] for desc in cursor.description]
        rows = cursor.fetchall()
        return columns, rows
    finally:
        conn.close()


# ============================================================
# 工具函数:query_data —— 串起 生成 → 护栏 → 执行 → 自我修正
# ============================================================

MAX_RETRY = 2  # SQL 报错后最多让 LLM 重写几次


def query_data(question: str) -> str:
    """
    自由问数:把自然语言问题翻译成 SQL 并执行,返回 JSON 字符串。
    两类失败都会把原因回传 LLM 自动修正重试,最多 MAX_RETRY 次:
      - 硬失败:护栏拦截 / 数据库报错(SQL 跑不通)→ 必须重试;
      - 软失败:SQL 跑通但返回 0 行 → 多半是类别/编码等枚举值猜错,补救一次。
    """
    error_feedback = None      # 硬失败原因,喂回 LLM
    empty_retry_used = False   # 软失败(空结果)只补救一次,避免本就无数据时空转
    raw_sql = ""

    for _ in range(MAX_RETRY + 1):
        raw_sql = _generate_sql(question, error_feedback)

        # 护栏校验:不通过就把原因喂回 LLM 重写
        try:
            sql = guard_sql(raw_sql)
        except ValueError as e:
            error_feedback = f"SQL 未通过安全校验:{e}"
            continue

        # 执行:数据库报错(列名拼错、语法等)也喂回 LLM 重写
        try:
            columns, rows = _run_sql(sql)
        except Exception as e:
            error_feedback = f"数据库执行报错:{e}"
            continue

        # 软失败:语法正确但 0 行,最可能是中文类别/编码等枚举值写错。
        # 给一次带提示的重试;若确实无数据,第二次仍空就如实返回空结果。
        if not rows and not empty_retry_used:
            empty_retry_used = True
            error_feedback = (
                "上一条 SQL 语法正确但返回 0 行,最可能是筛选用的类别名/编码等枚举值写错了"
                "(库里类别存的是中文行业术语)。请先用 "
                "SELECT DISTINCT inventory_category FROM ... WHERE inventory_category LIKE '%关键词%' "
                "查证真实取值再精确筛选;若确认本就无数据,可保持原查询。"
            )
            continue

        # 成功:把 SQL 和结果一起返回,SQL 透明化方便用户/审计核对。
        # distinct_first_column:首列去重计数,作为"粒度自检"信号——
        # 用户问"N 个物料"时,若它 < row_count,说明把订单明细行当成了物料(粒度错)。
        # default=str 负责序列化 Decimal、date 等非原生 JSON 类型。
        distinct_first_column = len({r[0] for r in rows}) if rows else 0
        return json.dumps(
            {
                "question":              question,
                "sql":                   sql,
                "row_count":             len(rows),
                "distinct_first_column": distinct_first_column,
                "columns":               columns,
                "rows":                  [list(r) for r in rows[:MAX_ROWS]],
            },
            ensure_ascii=False, default=str, indent=2,
        )

    # 重试用尽仍失败:如实返回错误,不要假装查到了数据
    return json.dumps(
        {
            "question":   question,
            "error":      f"尝试 {MAX_RETRY + 1} 次仍失败:{error_feedback}",
            "last_sql":   raw_sql,
        },
        ensure_ascii=False, default=str, indent=2,
    )


# ============================================================
# 工具 Schema
# ============================================================
#
# 与固定剧本工具(analyze_cost / analyze_cost_full)形成互补:
#   - analyze_cost*:固定的成本分析剧本,稳、可复现
#   - query_data:  任意临时问题,灵活但靠护栏兜底
# description 要写清"什么时候用我、什么时候用别人",避免两个工具抢路由。
#
QUERY_DATA_TOOL = {
    "type": "function",
    "function": {
        "name": "query_data",
        "description": (
            "自由问数工具:把用户的自然语言问题翻译成只读 SQL 并在成本数据库中执行,"
            "返回查询用的 SQL 和结果数据。"
            "适合回答固定剧本覆盖不到的临时问题,例如:"
            "某供应商一共供了多少种物料、某物料的采购单价区间、某产品的 BOM 子件清单、工时成本等。"
            "如果用户问的是某物料的成本走势/环比异常/成本结构,优先用 analyze_cost_full(固定剧本更稳)。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "用户的完整自然语言问题,原样传入即可,不要自己改写成 SQL。",
                },
            },
            "required": ["question"],
        },
    },
}
