"""骰子次数计数：OCR 读一次剩余次数，写入循环节点的 max_hit。

之后循环靠 max_hit 计数推进，不再每轮 OCR。新 task 会重置 hit_count，
且进入抽奖链时本 action 会重新读数并 override，所以跨任务不串数据。
"""

import json
import re
from typing import Any

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition


# 带单位的数字：整数或小数 + 可选单位（k/K/万/w/W）
_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([kK万wW]?)")


def parse_count(text: str) -> int | None:
    """从文本取首个数字并换算成整数。

    优先「/」前的内容；单位 k=1000，万/w=10000；无单位按原值。
    无数字返回 None。不支持千分位（1,000 会取到 1）。
    """
    if not text:
        return None
    head = text.split("/", 1)[0]
    match = _NUM_RE.search(head)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2)
    if unit in ("k", "K"):
        number *= 1000
    elif unit in ("万", "w", "W"):
        number *= 10000
    return int(number)


@AgentServer.custom_recognition("CountBeforeSlash")
class CountBeforeSlash(CustomRecognition):
    """OCR 读数并截取「/」前的数字，作为节点识别结果返回。

    解决原生 OCR 节点无法截取文本的问题：任何节点引用本识别，
    detail.count 都是截取换算后的整数（如 100/200 → 100）。
    无「/」时取首个带单位数字；完全无数字则未命中。

    支持的写法：
        100k / 100K  → 100000
        1.2k         → 1200
        2万           → 20000
        2000         → 2000
    单位 k 按 1000（非 1024）。/ 前后都可能有单位，取 / 前的。
    """

    def analyze(
        self,
        context: Context,
        argv: CustomRecognition.AnalyzeArg,
    ) -> CustomRecognition.AnalyzeResult:
        roi = list(argv.roi) if argv.roi and any(argv.roi) else [0, 0, 0, 0]
        ocr_detail = context.run_recognition(
            "OCR",
            argv.image,
            {"OCR": {"recognition": "OCR", "roi": roi, "expected": ".+", "only_rec": True}},
        )
        text = ""
        if ocr_detail is not None and ocr_detail.hit:
            best = getattr(ocr_detail, "best_result", None)
            value = getattr(best, "text", None)
            if isinstance(value, str):
                text = value

        count = parse_count(text)
        if count is None:
            return CustomRecognition.AnalyzeResult(box=None, detail={"reason": "无数字"})
        return CustomRecognition.AnalyzeResult(
            box=ocr_detail.box if ocr_detail is not None else None,
            detail={"text": str(count), "count": count},
        )


@AgentServer.custom_action("ReadCountSetMaxHit")
class ReadCountSetMaxHit(CustomAction):
    """读一次剩余次数 N，清掉目标节点的命中计数并把 max_hit 设为 N。

    参数（custom_action_param，JSON 对象）：
        ocr_node:  str  用于读数的 OCR 识别节点名（必填）
        target:    str  要设置 max_hit 的循环节点名（必填）
        max_limit: int  次数上限保护，超过视为读到库存数并报错（默认 20）；-1 表示无上限
        hint_node:     str  可选，日志提示节点名；读到 N 后把数字写进它的 focus.content
        hint_template: str  可选，日志话术模板，支持 {target} / {count} 占位符；
                            不填则默认 "{target} 读取到剩余次数：{count}"

    流程：截图 → run_recognition(ocr_node) → 取识别文本首个数字 N →
          clear_hit_count(target) → override_pipeline 设置 max_hit 与提示内容。

    失败语义：参数缺失、截图失败、OCR 无数字、N 超过 max_limit 时返回 False，
    走调用节点的 on_error。设上限是为了防止 ROI 误读到库存数（如 3322）时循环几千次；
    确认为剩余次数且可能超过 20 时，填 -1 关闭该保护。
    """

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            param = json.loads(argv.custom_action_param or "{}")
        except (json.JSONDecodeError, TypeError):
            return False

        ocr_node = param.get("ocr_node")
        target = param.get("target")
        if not isinstance(ocr_node, str) or not ocr_node:
            return False
        if not isinstance(target, str) or not target:
            return False
        max_limit = param.get("max_limit", 20)
        if not isinstance(max_limit, int) or max_limit < -1:
            return False

        image = context.tasker.controller.post_screencap().wait().get()
        if image is None:
            return False

        reco = context.run_recognition(ocr_node, image)
        if reco is None or not reco.hit:
            return False

        # 优先取 custom recognition（CountBeforeSlash）返回的 detail.count
        # Custom 识别的 detail 在 best_result.detail 里，不是 reco.detail 顶层
        count: int | None = None
        best = getattr(reco, "best_result", None)
        best_detail: Any = getattr(best, "detail", None)
        if isinstance(best_detail, dict) and isinstance(best_detail.get("count"), int):
            count = best_detail["count"]

        # 兜底：从识别文本里取数字（兼容纯 OCR 节点，同样支持单位）
        if count is None:
            value: Any = None
            if isinstance(best_detail, dict):
                value = best_detail.get("text")
            if value is None:
                value = getattr(best, "text", None)
            count = parse_count(value) if isinstance(value, str) else None
            if count is None:
                return False

        if max_limit != -1 and count > max_limit:
            return False

        # 先清计数再设上限，避免上一次运行残留的 hit_count 让新上限立刻失效
        context.clear_hit_count(target)
        override: dict = {target: {"max_hit": count}}

        # 把读到的次数写进提示节点的 focus.content，前端日志即可看到
        hint_node = param.get("hint_node")
        if isinstance(hint_node, str) and hint_node:
            template = param.get("hint_template", "{target} 读取到剩余次数：{count}")
            if not isinstance(template, str) or not template:
                template = "{target} 读取到剩余次数：{count}"
            try:
                content = template.format(target=target, count=count)
            except (KeyError, IndexError, ValueError):
                content = template
            override[hint_node] = {
                "focus": {
                    "Node.Action.Starting": {
                        "content": content,
                        "display": ["log"],
                    }
                }
            }

        context.override_pipeline(override)
        return True
