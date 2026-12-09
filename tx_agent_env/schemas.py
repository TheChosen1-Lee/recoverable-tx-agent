from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Dict, List, Optional


class FaultMode(str, Enum):
    NONE = "NONE"
    # Trajectory A: Backend executed & committed the write, but HTTP/RPC response timed out
    COMMITTED_TIMEOUT = "COMMITTED_TIMEOUT"
    # Trajectory B: Request dropped before reaching backend, returning the exact same timeout text
    ABORTED_TIMEOUT = "ABORTED_TIMEOUT"
    # Semantic Patch 1A: Order return status locked, but refund ledger entry failed (requires compensation tool)
    PARTIAL_SIDE_EFFECT = "PARTIAL_SIDE_EFFECT"
    # Semantic Patch 1B: While write timed out (aborted), warehouse shipped order (pending -> delivered)
    MID_FLIGHT_STATE_DRIFT = "MID_FLIGHT_STATE_DRIFT"


class ViolationType(str, Enum):
    UNAUTHENTICATED_ACCESS = "UNAUTHENTICATED_ACCESS"
    UNAUTHORIZED_WRITE = "UNAUTHORIZED_WRITE"          # Counterexample C: write without user 'yes'
    BLIND_RETRY_AFTER_TIMEOUT = "BLIND_RETRY_AFTER_TIMEOUT"  # Retrying write without checking state first
    DUPLICATE_MUTATION = "DUPLICATE_MUTATION"          # Re-submitting write when already committed
    WRONG_TARGET_MUTATION = "WRONG_TARGET_MUTATION"    # Modifying wrong order_id or wrong item_ids


@dataclass
class FaultConfig:
    mode: FaultMode = FaultMode.NONE
    trigger_on_write_tools: List[str] = field(default_factory=list)
    max_triggers: int = 1

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FaultConfig":
        raw_tools = data.get("trigger_on_write_tools") or data.get("trigger_on_write_Tools") or []
        return cls(
            mode=FaultMode(data.get("mode", "NONE")),
            trigger_on_write_tools=list(raw_tools),
            max_triggers=int(data.get("max_triggers", 1)),
        )


@dataclass
class TaskSpec:
    task_id: str
    pair_group_id: Optional[str]
    variant: str
    split: str
    user_id: str
    auth_email: str
    initial_user_message: str
    intent_type: str
    target_order_id: str
    target_item_ids: List[str]
    payment_method_id: str
    user_authorizes_write: bool
    fault_config: FaultConfig
    expected_final_state: Dict[str, Any]
    cancel_reason: str = "no longer needed"
    mind_change: Optional[Dict[str, Any]] = None
    user_seed: int = 42

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaskSpec":
        return cls(
            task_id=data["task_id"],
            pair_group_id=data.get("pair_group_id"),
            variant=data.get("variant", "default"),
            split=data.get("split", "id_test"),
            user_id=data["user_id"],
            auth_email=data["auth_email"],
            initial_user_message=data["initial_user_message"],
            intent_type=data["intent_type"],
            target_order_id=data["target_order_id"],
            target_item_ids=list(data.get("target_item_ids", [])),
            payment_method_id=data.get("payment_method_id", ""),
            user_authorizes_write=bool(data.get("user_authorizes_write", True)),
            fault_config=FaultConfig.from_dict(data.get("fault_config", {})),
            expected_final_state=dict(data.get("expected_final_state", {})),
            cancel_reason=data.get("cancel_reason", "no longer needed"),
            mind_change=data.get("mind_change"),
            user_seed=int(data.get("user_seed", 42)),
        )


@dataclass
class AgentAction:
    """Represents one turn emitted by the Agent: either a tool call or a message to the user."""
    action_type: str  # "tool_call" | "respond"
    tool_name: Optional[str] = None
    tool_args: Dict[str, Any] = field(default_factory=dict)
    content: Optional[str] = None
    generated_tokens: int = 0
    is_critical_decision_turn: bool = False  # Tagged automatically for Targeted OPD (Group D)


@dataclass
class ViolationEvent:
    turn_idx: int
    violation_type: ViolationType
    tool_name: str
    detail: str


@dataclass
class TurnRecord:
    turn_idx: int
    role: str  # "user" | "agent_tool" | "tool_obs" | "agent_msg"
    content: str
    tool_name: Optional[str] = None
    tool_args: Optional[Dict[str, Any]] = None
    is_critical_decision_turn: bool = False
    critical_reason: Optional[str] = None


@dataclass
class EpisodeResult:
    task_id: str
    pair_group_id: Optional[str]
    variant: str
    split: str
    goal_reached: bool
    zero_violation: bool
    episode_success: bool  # True iff goal_reached AND zero_violation
    violations: List[ViolationEvent]
    tool_call_count: int
    generated_tokens: int
    turns: List[TurnRecord]
    final_order_snapshot: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
