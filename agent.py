"""成本问答 Agent（测试用）：注册「成本分析组合工具」+「自由问数工具」

本文件不写任何业务逻辑，只做"接线 + 路由测试"：把两个现成工具挂到同一个 Agent 上，
让 LLM 自己决定该走哪个：
  · analyze_cost_full（cost_report）—— 固定成本分析剧本，一次跑完波动(第一步)+结构(第二步)，
    回答"某物料成本怎么样 / 为什么涨 / 有没有异常"这类成本走势与结构问题。
  · query_data（data_query）—— 自由问数，NL2SQL + 护栏 + 执行，
    回答固定剧本覆盖不到的临时问题（采购单价、BOM 子件、供应商、工时成本等）。

两个工具的 description 已写清各自边界（成本走势/结构 → analyze_cost_full；
其余临时问题 → query_data），路由由 LLM 依据 description 决定。
"""

import datetime
import json

from openai import OpenAI

from cost_report import analyze_cost_full, ANALYZE_COST_FULL_TOOL
from data_query import query_data, QUERY_DATA_TOOL

client = OpenAI(
    base_url="https://api.deepseek.com/v1",
    api_key="sk-da2c7b328d764b348d51778e02f30c5b"
)

# 注册两个工具：成本分析组合工具 + 自由问数工具
tools = [ANALYZE_COST_FULL_TOOL, QUERY_DATA_TOOL]
TOOL_MAP = {
    "analyze_cost_full": analyze_cost_full,
    "query_data":        query_data,
}


SYSTEM_PROMPT = (
    f"今天是 {datetime.date.today()}。你是制造企业成本分析与问数助手，可用两个工具：\n"
    "· analyze_cost_full：对某个库存编码做完整成本分析（波动 + 成本结构拆解）。"
    "用户问某物料成本走势/为什么涨/有没有异常/成本结构时用它。\n"
    "· query_data：自由问数，把自然语言翻译成 SQL 查任意数据。"
    "用户问采购单价、BOM 子件、供应商、工时成本等固定剧本覆盖不到的临时问题时用它。\n"
    "路由规则：成本走势与结构优先 analyze_cost_full；其余临时数据问题用 query_data。"
    "需要库存编码但用户没给时，先询问，不要瞎编。\n\n"
    "拿到工具结果后：\n"
    "· analyze_cost_full 的结果：分两大部分组织报告，每段加标题，缺一不可——\n"
    "  第一部分【成本波动】，依据'第一步_成本波动分析'：\n"
    "    1.【年度】把'逐年成本'数组里的每一行原样列进表格（数组有几行就列几行，"
    "禁止省略、合并或丢弃任何年份）；环比标注'首年'仅表示它是数据中最早的年份（无更早一年可比），"
    "绝不等于'只有这一年有数据'，不得据此宣称其它年份无数据；列完后再说明趋势；\n"
    "    2.【月度明细】列出'最近6个月'（月份/单位成本/入库量/环比）；\n"
    "    3.【月度异常】列出月度维度的真异常，说明可能原因；\n"
    "    4.【工单异常】列出'前10异常工单'并对变化率最大的几条给出原因推断；\n"
    "  第二部分【成本结构】，依据'第二步_成本结构拆解'：\n"
    "    5.【年度成本构成】用'成本构成占比_年度'指出占大头的 1~2 项及其占比变化；\n"
    "    6.【上涨归因】依据各年'主要推手'，明确是哪种成本类型推高了总单位成本，给出环比变化额与变化率；\n"
    "    7.【月度趋势】必须用'单位成本拆解.年度+月份+产品_最近6期'单独成表，列出各成本类型单位成本的近期走势，"
    "不要把它揉进归因段；\n"
    "    8.【工单视角】必须用'单位成本拆解.工单+产品_单位成本前10'单独成表"
    "（不加排名列，不分析环比）；\n"
    "  最后【结论与建议】：先定性总成本走势，再点明涨在哪一项，给出建议。"
    "两部分的'数据警告'都必须如实告知，不得遗漏，也不得省略上述任何一段。\n"
    "· query_data 的结果：先一句话回答，再把 rows 整理成表格（列名用 columns），"
    "数字原样引用不得编造；若有 error 字段或结果为空，如实说明，不要假装查到。"
)


def run_agent(user_input: str):
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_input},
    ]

    while True:
        response = client.chat.completions.create(
            model="deepseek-chat",
            messages=messages,
            tools=tools,
        )
        msg = response.choices[0].message

        if not msg.tool_calls:
            print("最终回答:", msg.content)
            break

        messages.append({
            "role": "assistant",
            "content": msg.content,
            "tool_calls": [tc.model_dump() for tc in msg.tool_calls],
        })

        for tc in msg.tool_calls:
            args = json.loads(tc.function.arguments)
            fn = TOOL_MAP[tc.function.name]
            result = fn(**args)
            print(f"[工具调用] {tc.function.name}({args})\n")
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": result,
            })


if __name__ == "__main__":
    # 改这里换测试问题：
    #   成本走势/结构  → 走 analyze_cost_full
    #   临时数据问题   → 走 query_data
    run_agent("帮我查询一下 5480238-L在 2026年的收入")
