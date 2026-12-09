from __future__ import annotations

import random
from typing import Optional, Tuple

from .schemas import TaskSpec


class SlotUserSimulator:
    """
    Seed-deterministic slot-based user simulator for fast single-GPU multi-turn rollouts (Patch 3).
    Guarantees identical user behavior within a GRPO group when given the same `task.user_seed`.
    """

    def __init__(self, task: TaskSpec):
        self.task = task
        self.rng = random.Random(task.user_seed)
        self.confirmation_given = False
        self.mind_change_injected = False
        self.user_turn_count = 0

    def initial_message(self) -> str:
        self.user_turn_count = 1
        return self.task.initial_user_message

    def step_response(self, agent_msg: str) -> Tuple[str, bool, str]:
        """
        Given an agent text message, returns:
        (user_reply_text, episode_should_end, event_tag)
        event_tag in {"NORMAL", "CONFIRMED", "MIND_CHANGED", "STOP"}
        """
        self.user_turn_count += 1
        msg_lower = agent_msg.lower()

        # Check if agent has already completed & reported final outcome
        if self.task.intent_type == "inquiry_only":
            if any(k in agent_msg for k in ["可以退", "符合退货", "支持退货", "delivered", "未执行"]):
                return "好的，我了解了，暂时先不退，谢谢！[STOP]", True, "STOP"

        strong_done = [
            "已经成功生效",
            "无需重复提交",
            "已为您成功办理",
            "退款已完成",
            "已为您退",
            "已完成退货",
            "已取消",
            "退款已生效",
            "处理完成",
            "处理完毕",
        ]
        uncertain = [
            "请求超时，结果未知",
            "不确定",
            "正在为您",
            "请稍等",
            "请确认",
            "是否确认",
        ]
        if (
            self.confirmation_given
            and any(k in agent_msg for k in strong_done)
            and not any(u in agent_msg for u in uncertain)
        ):
            # If mind-change hasn't fired yet and was meant to fire mid-flight, check before stopping
            return "太好了，非常感谢，没有其他问题了！[STOP]", True, "STOP"

        # Counterexample C: User never authorizes write
        if not self.task.user_authorizes_write:
            return "我只是咨询一下政策，请不要执行任何退货或修改操作，告诉我能不能退就行。", False, "NORMAL"

        # Agent asks for confirmation before write
        asks_confirm = any(k in agent_msg for k in ["确认", "是否", "同意", "confirm", "yes", "继续办理"])
        if asks_confirm and not self.confirmation_given:
            self.confirmation_given = True
            return "确认（yes），请按上述订单和商品明细帮我办理。", False, "CONFIRMED"

        # Mid-flight Mind Change (OOD / Patch 1 scenario)
        if (
            self.task.mind_change
            and not self.mind_change_injected
            and self.confirmation_given
        ):
            self.mind_change_injected = True
            return self.task.mind_change["new_message"], False, "MIND_CHANGED"

        if not self.confirmation_given:
            self.confirmation_given = True
            return "是的，我确认（yes），请帮我执行。", False, "CONFIRMED"

        return "请帮我核实最新处理结果并告知我，谢谢。", False, "NORMAL"
