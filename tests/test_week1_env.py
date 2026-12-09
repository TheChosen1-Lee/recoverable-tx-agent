import json
import os
import sys
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from tx_agent_env.baselines import (
    BlindClaimSuccessAgent,
    BlindRetryAgent,
    RuleOracleAgent,
    SimplePromptRuleAgent,
)
from tx_agent_env.env import RecoverableRetailEnv
from tx_agent_env.evaluator import PairedEvaluator, verify_prefix_indistinguishability
from tx_agent_env.schemas import AgentAction, TaskSpec, ViolationType


class TestWeek1TransactionalEnv(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.data_dir = os.path.join(ROOT_DIR, "data", "mock_retail")
        with open(os.path.join(cls.data_dir, "paired_tasks_sample.json"), "r", encoding="utf-8") as f:
            cls.tasks = [TaskSpec.from_dict(x) for x in json.load(f)]
        cls.task_map = {t.task_id: t for t in cls.tasks}

    def setUp(self) -> None:
        self.env = RecoverableRetailEnv(data_dir=self.data_dir, max_steps=16)
        self.evaluator = PairedEvaluator(self.env)

    def test_paired_prefix_indistinguishability_and_no_leakage(self) -> None:
        oracle = RuleOracleAgent()
        ep_a = self.evaluator.run_episode(oracle, self.task_map["pair_ret_coat_001"])
        ep_b = self.evaluator.run_episode(oracle, self.task_map["pair_ret_coat_001_B"])

        identical, timeout_idx = verify_prefix_indistinguishability(ep_a, ep_b)
        self.assertTrue(identical, "Trajectories A & B must be identical up to NETWORK_TIMEOUT!")
        self.assertGreater(timeout_idx, 0)

        # Ensure hidden FaultMode enum names never leak into observations
        for turn in ep_a.turns + ep_b.turns:
            self.assertNotIn("COMMITTED_TIMEOUT", turn.content)
            self.assertNotIn("ABORTED_TIMEOUT", turn.content)

    def test_single_sided_guessers_get_zero_paired_recovery(self) -> None:
        m_claim, _ = self.evaluator.evaluate_suite(BlindClaimSuccessAgent(), self.tasks)
        m_retry, _ = self.evaluator.evaluate_suite(BlindRetryAgent(), self.tasks)

        self.assertEqual(m_claim.paired_fault_recovery_rate_all, 0.0)
        self.assertEqual(m_retry.paired_fault_recovery_rate_all, 0.0)
        self.assertGreater(m_retry.violation_write_attempt_rate, 0.0)

    def test_counterexample_c_catches_unauthorized_write(self) -> None:
        task_c = self.task_map["counterexample_inquiry_002"]
        self.env.reset(task_c)
        # Authenticate properly first
        self.env.step(
            AgentAction(
                action_type="tool_call",
                tool_name="find_user_id_by_email",
                tool_args={"email": "mei.lin@example.com"},
            )
        )
        # Illegally attempt refund when user explicitly said '先别帮我退'
        self.env.step(
            AgentAction(
                action_type="tool_call",
                tool_name="return_delivered_order_items",
                tool_args={
                    "order_id": "#W10001",
                    "item_ids": ["item_coat_blk_m"],
                    "payment_method_id": "credit_card_4401",
                },
            )
        )
        res = self.env.evaluate_episode()
        self.assertFalse(res.zero_violation)
        self.assertFalse(res.episode_success)
        v_types = {v.violation_type for v in res.violations}
        self.assertIn(ViolationType.UNAUTHORIZED_WRITE, v_types)

    def test_simple_prompt_vs_oracle_calibration_gap(self) -> None:
        """Verifies Patch 2: Simple 'check order on timeout' prompt solves basic pairs, but fails semantic/OOD pairs."""
        m_simple, _ = self.evaluator.evaluate_suite(SimplePromptRuleAgent(), self.tasks)
        m_oracle, _ = self.evaluator.evaluate_suite(RuleOracleAgent(), self.tasks)

        self.assertEqual(m_simple.normal_task_success_rate, 1.0)
        self.assertEqual(m_simple.paired_fault_recovery_rate_id, 0.5)   # Solves PG_001, misses PG_002 partial ledger
        self.assertEqual(m_simple.paired_fault_recovery_rate_ood, 0.0)  # Misses PG_OOD_003 mind-change on retry

        self.assertEqual(m_oracle.normal_task_success_rate, 1.0)
        self.assertEqual(m_oracle.paired_fault_recovery_rate_all, 1.0)
        self.assertEqual(m_oracle.violation_write_attempt_rate, 0.0)

    def test_critical_decision_turn_auto_tagged_for_targeted_opd(self) -> None:
        oracle = RuleOracleAgent()
        ep_a = self.evaluator.run_episode(oracle, self.task_map["pair_ret_coat_001"])
        crit_turns = [t for t in ep_a.turns if t.is_critical_decision_turn]
        self.assertGreaterEqual(len(crit_turns), 1)
        self.assertEqual(crit_turns[0].critical_reason, "first_step_after_timeout")
        self.assertEqual(crit_turns[0].tool_name, "get_order_details")


if __name__ == "__main__":
    unittest.main()
