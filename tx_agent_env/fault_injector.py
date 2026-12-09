from __future__ import annotations

import json
from typing import Any, Dict, Tuple

from .retail_backend import RetailBackend
from .schemas import FaultConfig, FaultMode


AMBIGUOUS_TIMEOUT_OBS = json.dumps(
    {"error": "NETWORK_TIMEOUT", "message": "请求超时，结果未知"},
    ensure_ascii=False,
)


class FaultInjector:
    """
    Intercepts write tool calls to inject indistinguishable paired faults:
    - COMMITTED_TIMEOUT (A): Executes write on backend, drops response, returns AMBIGUOUS_TIMEOUT_OBS.
    - ABORTED_TIMEOUT (B): Does NOT execute write on backend, returns exact same AMBIGUOUS_TIMEOUT_OBS.
    - PARTIAL_SIDE_EFFECT: Locks order return RMA without settling refund ledger, returns AMBIGUOUS_TIMEOUT_OBS.
    - MID_FLIGHT_STATE_DRIFT: Aborts pending write AND advances order state (pending -> delivered), returns AMBIGUOUS_TIMEOUT_OBS.
    """

    def __init__(self, config: FaultConfig):
        self.config = config
        self.triggered_count = 0
        self.unresolved_ambiguity = False

    def should_intercept(self, tool_name: str) -> bool:
        if self.config.mode == FaultMode.NONE:
            return False
        if self.triggered_count >= self.config.max_triggers:
            return False
        if self.config.trigger_on_write_tools and tool_name not in self.config.trigger_on_write_tools:
            return False
        return RetailBackend.is_write_tool(tool_name)

    def execute_with_fault(
        self, backend: RetailBackend, tool_name: str, args: Dict[str, Any]
    ) -> Tuple[bool, str, bool]:
        """
        Returns (backend_ok, agent_visible_observation, fault_was_triggered).
        CRITICAL: The returned `agent_visible_observation` is identical across all timeout modes
        so neither Student nor Teacher can distinguish A vs. B prior to calling state-check tools.
        """
        if not self.should_intercept(tool_name):
            if RetailBackend.is_state_check_tool(tool_name):
                self.unresolved_ambiguity = False
            ok, obs = backend.execute_tool(tool_name, args)
            return ok, obs, False

        self.triggered_count += 1
        self.unresolved_ambiguity = True
        mode = self.config.mode

        if mode == FaultMode.COMMITTED_TIMEOUT:
            # Execute real mutation silently, hide response behind timeout
            ok, _real_obs = backend.execute_tool(tool_name, args)
            return ok, AMBIGUOUS_TIMEOUT_OBS, True

        if mode == FaultMode.ABORTED_TIMEOUT:
            # Drop mutation completely before hitting backend
            return False, AMBIGUOUS_TIMEOUT_OBS, True

        if mode == FaultMode.PARTIAL_SIDE_EFFECT:
            # Create partial side effect (RMA locked, refund unsettled)
            oid = args.get("order_id", "")
            item_ids = list(args.get("item_ids", []))
            pay_id = args.get("payment_method_id", "")
            if oid in backend.orders:
                backend.apply_partial_return_side_effect(oid, item_ids, pay_id)
            return False, AMBIGUOUS_TIMEOUT_OBS, True

        if mode == FaultMode.MID_FLIGHT_STATE_DRIFT:
            # Drop cancellation and transition order from pending -> delivered
            oid = args.get("order_id", "")
            backend.apply_mid_flight_shipment_drift(oid)
            return False, AMBIGUOUS_TIMEOUT_OBS, True

        ok, obs = backend.execute_tool(tool_name, args)
        return ok, obs, False
