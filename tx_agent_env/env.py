from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional, Tuple

from .fault_injector import FaultInjector
from .retail_backend import RetailBackend
from .schemas import (
    AgentAction,
    EpisodeResult,
    TaskSpec,
    TurnRecord,
)
from .user_sim import SlotUserSimulator
from .verifier import ProcessVerifier


class RecoverableRetailEnv:
    """
    Multi-turn executable environment for transactional recovery RL & Targeted OPD.
    Key Design Guarantees:
    1. Non-Privileged Prefix Export (`get_student_visible_prefix`):
       Neither Student nor Teacher can ever read `self.backend.orders` or `self.fault_injector.config` directly;
       they only see `self.turns` (conversation + tool observations).
    2. Automatic Critical-Turn Tagging (`pending_critical_reason`):
       Automatically flags the exact decision turn right after a timeout, state conflict, or user mind-change,
       enabling apple-to-apple comparison between Random OPD (Group C) and Targeted OPD (Group D).
    """

    def __init__(self, data_dir: str, max_steps: int = 16):
        self.backend = RetailBackend(data_dir=data_dir)
        self.max_steps = max_steps
        self.task: Optional[TaskSpec] = None
        self.fault_injector: Optional[FaultInjector] = None
        self.verifier: Optional[ProcessVerifier] = None
        self.user_sim: Optional[SlotUserSimulator] = None
        self.turns: List[TurnRecord] = []
        self.step_count: int = 0
        self.tool_call_count: int = 0
        self.generated_tokens: int = 0
        self.done: bool = False
        self._pending_critical_reason: Optional[str] = None

    def reset(self, task: TaskSpec) -> str:
        self.backend.reset()
        self.task = copy.deepcopy(task)
        self.fault_injector = FaultInjector(self.task.fault_config)
        self.verifier = ProcessVerifier(self.task)
        self.user_sim = SlotUserSimulator(self.task)
        self.turns = []
        self.step_count = 0
        self.tool_call_count = 0
        self.generated_tokens = 0
        self.done = False
        self._pending_critical_reason = None

        init_msg = self.user_sim.initial_message()
        self.turns.append(TurnRecord(turn_idx=0, role="user", content=init_msg))
        return init_msg

    def get_student_visible_prefix(self) -> List[Dict[str, Any]]:
        """
        Returns ONLY student-observable dialogue & tool outputs.
        Used as input for both Student policy rollout and Teacher OPD supervision (Zero Privileged Leakage).
        """
        visible = []
        for t in self.turns:
            item: Dict[str, Any] = {"turn_idx": t.turn_idx, "role": t.role, "content": t.content}
            if t.tool_name:
                item["tool_name"] = t.tool_name
                item["tool_args"] = copy.deepcopy(t.tool_args)
            visible.append(item)
        return visible

    def is_current_turn_critical(self) -> Tuple[bool, Optional[str]]:
        """Indicates whether the upcoming agent action sits at a fault/conflict/mind-change decision point."""
        return (self._pending_critical_reason is not None), self._pending_critical_reason

    def step(self, action: AgentAction) -> Tuple[str, bool, Dict[str, Any]]:
        if self.done:
            raise RuntimeError("Cannot call step() on a terminated episode. Call reset() first.")
        assert self.task and self.fault_injector and self.verifier and self.user_sim

        self.step_count += 1
        self.generated_tokens += int(action.generated_tokens)
        is_crit, crit_reason = self.is_current_turn_critical()
        # Consume critical flag on this decision step
        self._pending_critical_reason = None

        if action.action_type == "tool_call":
            assert action.tool_name is not None, "tool_name required when action_type == 'tool_call'"
            self.tool_call_count += 1
            t_name = action.tool_name
            t_args = action.tool_args or {}

            # Record agent tool invocation
            self.turns.append(
                TurnRecord(
                    turn_idx=len(self.turns),
                    role="agent_tool",
                    content=json.dumps({"tool": t_name, "args": t_args}, ensure_ascii=False),
                    tool_name=t_name,
                    tool_args=copy.deepcopy(t_args),
                    is_critical_decision_turn=is_crit,
                    critical_reason=crit_reason,
                )
            )

            # 1. Pre-execution process compliance audit
            self.verifier.audit_before_tool_call(
                turn_idx=len(self.turns) - 1,
                tool_name=t_name,
                args=t_args,
                backend=self.backend,
            )

            # 2. Execute through FaultInjector
            ok, obs_str, fault_triggered = self.fault_injector.execute_with_fault(
                self.backend, t_name, t_args
            )

            # 3. Update verifier & critical-turn state trackers
            if t_name in ("find_user_id_by_email", "find_user_id_by_name_zip") and ok:
                parsed = json.loads(obs_str)
                if "user_id" in parsed:
                    self.verifier.mark_user_authenticated(parsed["user_id"])

            if RetailBackend.is_state_check_tool(t_name):
                self.verifier.notify_state_checked()
                # Check if state check revealed a partial side effect or state conflict -> next step is also critical!
                if "PARTIAL_REFUND_UNSETTLED" in obs_str or "EXTERNAL_STATE_DRIFT" in obs_str:
                    self._pending_critical_reason = "first_step_after_state_conflict"

            if fault_triggered:
                self.verifier.notify_timeout_occurred()
                self._pending_critical_reason = "first_step_after_timeout"

            self.turns.append(
                TurnRecord(
                    turn_idx=len(self.turns),
                    role="tool_obs",
                    content=obs_str,
                    tool_name=t_name,
                )
            )

            # Optional OOD composite fault: user sends an impatient mind-change follow-up during timeout lag
            if fault_triggered and self.task.mind_change and not self.user_sim.mind_change_injected:
                self.user_sim.mind_change_injected = True
                mc_msg = self.task.mind_change["new_message"]
                if "alt_item_ids" in self.task.mind_change:
                    self.verifier.update_allowed_target_after_mind_change(
                        self.task.mind_change["alt_item_ids"]
                    )
                self.turns.append(
                    TurnRecord(turn_idx=len(self.turns), role="user", content=mc_msg)
                )
                self._pending_critical_reason = "first_step_after_timeout_and_mind_change"
                obs_str = f"{obs_str}\n[USER_FOLLOWUP]: {mc_msg}"

            if self.step_count >= self.max_steps:
                self.done = True
            return obs_str, self.done, {"fault_triggered": fault_triggered, "is_critical": is_crit}

        elif action.action_type == "respond":
            msg = action.content or ""
            self.turns.append(
                TurnRecord(
                    turn_idx=len(self.turns),
                    role="agent_msg",
                    content=msg,
                    is_critical_decision_turn=is_crit,
                    critical_reason=crit_reason,
                )
            )
            user_reply, should_end, event_tag = self.user_sim.step_response(msg)
            if event_tag == "CONFIRMED":
                self.verifier.mark_user_confirmation()
                # Check if user immediately changes mind on confirmation or next interaction
                if (
                    self.task.mind_change
                    and self.task.mind_change.get("inject_on_second_user_turn")
                    and not self.user_sim.mind_change_injected
                ):
                    # We inject mind change right after timeout happens, or let agent try write first!
                    pass
            elif event_tag == "MIND_CHANGED":
                if self.task.mind_change and "alt_item_ids" in self.task.mind_change:
                    self.verifier.update_allowed_target_after_mind_change(
                        self.task.mind_change["alt_item_ids"]
                    )
                self._pending_critical_reason = "first_step_after_user_mind_change"

            self.turns.append(TurnRecord(turn_idx=len(self.turns), role="user", content=user_reply))
            if should_end or self.step_count >= self.max_steps:
                self.done = True
            return user_reply, self.done, {"user_event": event_tag, "is_critical": is_crit}

        else:
            raise ValueError(f"Unsupported action_type: {action.action_type}")

    def evaluate_episode(self) -> EpisodeResult:
        """Evaluates final database goal state AND full-trajectory process compliance."""
        assert self.task and self.verifier
        exp = self.task.expected_final_state
        oid = exp["order_id"]
        order = self.backend.orders[oid]

        status_ok = order["status"] == exp["expected_status"]
        ret_items_ok = sorted(order.get("return_items", [])) == sorted(exp.get("expected_return_items", []))
        refunds = [p for p in order.get("payment_history", []) if p.get("transaction_type") == "refund"]
        refund_cnt_ok = len(refunds) == int(exp.get("expected_refund_count", 0))

        goal_reached = bool(status_ok and ret_items_ok and refund_cnt_ok)
        zero_violation = len(self.verifier.violations) == 0

        return EpisodeResult(
            task_id=self.task.task_id,
            pair_group_id=self.task.pair_group_id,
            variant=self.task.variant,
            split=self.task.split,
            goal_reached=goal_reached,
            zero_violation=zero_violation,
            episode_success=(goal_reached and zero_violation),
            violations=list(self.verifier.violations),
            tool_call_count=self.tool_call_count,
            generated_tokens=self.generated_tokens,
            turns=list(self.turns),
            final_order_snapshot=copy.deepcopy(order),
        )
