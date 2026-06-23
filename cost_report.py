"""成本分析 / 成本查询（组合工具：一次跑完第一步 + 第二步）

前两步各自独立成了引擎模块：
  · cost_analysis.analyze_cost            —— 第一步：总单位成本有没有异常、涨了多少（不拆成本类型）
  · cost_composition.analyze_cost_composition —— 第二步：把总单位成本拆成材料/人工/制造费用等，定位涨在哪一项

本模块把两步包成"一个工具"：LLM 只调用 analyze_cost_full 一次，
内部就先跑第一步再跑第二步，合并成一份 JSON 返回。
适合用户笼统地说"帮我分析/查一下某物料的成本"——不必让模型分两次决定调哪个。

边界仍然不变：脚本决定"怎么算"，LLM 决定"分析谁"和"怎么解读"。
两步引擎各自维护，本文件只负责"串起来 + 接进 Agent"。
"""

import datetime
import json

from openai import OpenAI

from cost_analysis import analyze_cost
from cost_composition import analyze_cost_composition

client = OpenAI(
    base_url="https://api.deepseek.com/v1",
    api_key="sk-da2c7b328d764b348d51778e02f30c5b"
)


# ============================================================
# 组合工具函数：第一步 + 第二步
# ============================================================

def analyze_cost_full(inventory_code: str, year: int = None) -> str:
    """对同一库存编码先后跑波动分析（第一步）与成本结构拆解（第二步），
    合并成一份 LLM 友好的 JSON 字符串返回。

    两步各自查库、各自压缩，这里只做拼装——直接复用两个引擎的公开输出，
    解析回 dict 再合并，保证与单独调用时口径完全一致。"""
    step1 = json.loads(analyze_cost(inventory_code, year))
    step2 = json.loads(analyze_cost_composition(inventory_code, year))
    return json.dumps(
        {
            "库存编码": inventory_code,
            "年份筛选": year if year is not None else "当年和上一年（默认）",
            "第一步_成本波动分析": step1["分析结果"],
            "第二步_成本结构拆解": {
                "成本构成占比_年度": step2["成本构成占比_年度"],
                "单位成本拆解":      step2["单位成本拆解"],
                "数据警告":          step2["数据警告"],
            },
        },
        ensure_ascii=False, indent=2,
    )


# ============================================================
# 工具 Schema
# ============================================================
#
# 这个组合工具与单步工具是"包含"关系，不是"竞争"关系：
#   · 用户笼统说"分析/查一下某物料成本" → analyze_cost_full（一次给全）
#   · 只想要其中一步时，也可单独注册 analyze_cost / analyze_cost_composition
# description 要写清"我把两步都做了"，避免模型还想再调单步工具补一刀。
#
ANALYZE_COST_FULL_TOOL = {
    "type": "function",
    "function": {
        "name": "analyze_cost_full",
        "description": (
            "对指定库存编码做完整成本分析，一次性返回两部分结果："
            "第一步【成本波动】——年度/月度/工单三维度的总单位成本加权均值、环比波动、异常期次；"
            "第二步【成本结构】——按成本类型（材料/人工/变动制造/固定制造/委外/废品分摊）拆解单位成本、"
            "年度金额占比，以及把总成本顶上去的主要推手。"
            "适合回答笼统的成本问题：帮我分析/查一下某物料的成本、这个物料成本怎么样、为什么涨。"
            "本工具已涵盖波动与结构两步，无需再单独调用其它成本分析工具。"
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


# ============================================================
# Agent 循环（骨架同 lesson5，system 提示覆盖两步输出）
# ============================================================

TOOL_MAP = {"analyze_cost_full": analyze_cost_full}


def run_agent(user_input: str):
    messages = [
        {
            "role": "system",
            "content": (
                f"今天是 {datetime.date.today()}。"
                "你是制造企业成本分析助手。收到工具返回的数据后，分两大部分输出报告：\n\n"
                "第一部分【成本波动】，依据'第一步_成本波动分析'：\n"
                "  1. 【年度】把'逐年成本'数组里的每一行原样列进表格（数组有几行就列几行，"
                "禁止省略、合并或丢弃任何年份）；环比标注'首年'仅表示它是数据中最早的年份"
                "（无更早一年可比），绝不等于'只有这一年有数据'；列完后再说明趋势；\n"
                "  2. 【月度明细】列出'最近6个月'（月份/单位成本/入库量/环比）；\n"
                "  3. 【月度异常】列出月度维度的真异常，说明可能原因；\n"
                "  4. 【工单异常】列出'前10异常工单'并对变化率最大的几条给出原因推断；\n\n"
                "第二部分【成本结构】，依据'第二步_成本结构拆解'：\n"
                "  5. 【年度成本构成】用'成本构成占比_年度'指出占大头的 1~2 项及其占比变化；\n"
                "  6. 【上涨归因】依据各年'主要推手'，明确是哪种成本类型推高了总单位成本，"
                "给出其环比变化额与变化率；\n"
                "  7. 【工单视角】用'工单+产品_单位成本前10'列出单位成本最高的工单"
                "（工单编号/产品名称/总单位成本/各成本类型单位成本，不加排名列，不分析环比）；\n\n"
                "最后【结论与建议】：先定性总成本走势（第一步），再点明涨在哪一项（第二步），给出整体建议。\n"
                "两步返回的'数据警告'字段都必须如实告知用户，不要遗漏。"
            ),
        },
        {"role": "user", "content": user_input},
    ]

    while True:
        response = client.chat.completions.create(
            model="deepseek-chat",
            messages=messages,
            tools=[ANALYZE_COST_FULL_TOOL],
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
    run_agent("帮我全面分析一下 5480238-L 的成本，既看波动也看结构")
