"""
tx_agent_env: Recoverable Transactional Retail Agent Environment (Week 1 Package)
Built on top of tau-bench retail domain conventions with:
- Paired indistinguishable fault injection (Committed vs. Aborted Timeout, Partial Side-Effects)
- Process safety verifier (Unauthorized write, Blind retry, Duplicate mutation, Wrong target)
- Strict non-privileged observation boundary for OPD teacher supervision
"""

from .schemas import (
    FaultMode,
    FaultConfig,
    TaskSpec,
    AgentAction,
    ViolationType,
    ViolationEvent,
    TurnRecord,
    EpisodeResult,
)
from .env import RecoverableRetailEnv
from .evaluator import PairedEvaluator, format_paired_trace_comparison
from .tool_schemas import RETAIL_TOOL_DEFINITIONS, visible_prefix_to_openai_messages
from .llm_agent import OpenAICompatibleAgent, HFLocalAgent, parse_model_output_to_action

__all__ = [
    "FaultMode",
    "FaultConfig",
    "TaskSpec",
    "AgentAction",
    "ViolationType",
    "ViolationEvent",
    "TurnRecord",
    "EpisodeResult",
    "RecoverableRetailEnv",
    "PairedEvaluator",
    "format_paired_trace_comparison",
    "RETAIL_TOOL_DEFINITIONS",
    "visible_prefix_to_openai_messages",
    "OpenAICompatibleAgent",
    "HFLocalAgent",
    "parse_model_output_to_action",
]
