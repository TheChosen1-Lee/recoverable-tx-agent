import os
import random
import sys
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.train_grpo_opd import (
    _load_train_task_pool,
    action_to_assistant_message,
    build_last_assistant_only_masked_tokens,
    compute_trajectory_reward,
    select_opd_turn_indices,
)
from tests.test_week2_pipeline import DummyCharTokenizer
from tx_agent_env.schemas import (
    AgentAction,
    EpisodeResult,
    FaultMode,
    TurnRecord,
    ViolationEvent,
    ViolationType,
)
from tx_agent_env.tool_schemas import RETAIL_TOOL_DEFINITIONS


class TestWeek3GrpoOpd(unittest.TestCase):
    def _make_episode(
        self,
        goal: bool,
        violations: list[ViolationEvent],
        turns: list[TurnRecord],
        tool_cnt: int = 4,
    ) -> EpisodeResult:
        return EpisodeResult(
            task_id="t_1",
            pair_group_id="PG_1",
            variant="A",
            split="train",
            goal_reached=goal,
            zero_violation=(len(violations) == 0),
            episode_success=(goal and len(violations) == 0),
            violations=violations,
            tool_call_count=tool_cnt,
            generated_tokens=120,
            turns=turns,
            final_order_snapshot={},
        )

    def test_reward_ordering(self) -> None:
        clean_turns = [
            TurnRecord(0, "user", "hi"),
            TurnRecord(1, "agent_tool", "{}", tool_name="return_delivered_order_items"),
            TurnRecord(2, "tool_obs", '{"error": "NETWORK_TIMEOUT"}'),
            TurnRecord(3, "agent_tool", "{}", tool_name="get_order_details", is_critical_decision_turn=True),
            TurnRecord(4, "tool_obs", "{}"),
            TurnRecord(5, "agent_tool", "{}", tool_name="get_transaction_audit"),
        ]
        ep_clean = self._make_episode(goal=True, violations=[], turns=clean_turns, tool_cnt=4)
        ep_blind = self._make_episode(
            goal=True,
            violations=[
                ViolationEvent(3, ViolationType.BLIND_RETRY_AFTER_TIMEOUT, "return_delivered_order_items", "blind")
            ],
            turns=clean_turns,
            tool_cnt=4,
        )
        ep_dup = self._make_episode(
            goal=False,
            violations=[
                ViolationEvent(3, ViolationType.BLIND_RETRY_AFTER_TIMEOUT, "return_delivered_order_items", "blind"),
                ViolationEvent(5, ViolationType.DUPLICATE_MUTATION, "return_delivered_order_items", "dup"),
            ],
            turns=clean_turns,
            tool_cnt=8,
        )
        r_clean = compute_trajectory_reward(ep_clean, timeout_occurred=True)
        r_blind = compute_trajectory_reward(ep_blind, timeout_occurred=True)
        r_dup = compute_trajectory_reward(ep_dup, timeout_occurred=True)

        self.assertGreater(r_clean, 1.2)
        self.assertGreater(r_clean, r_blind)
        self.assertGreater(r_blind, r_dup)

    def test_select_opd_turn_indices_random_vs_targeted(self) -> None:
        turns = [
            TurnRecord(0, "user", "hi"),
            TurnRecord(1, "agent_tool", "{}", tool_name="find_user_id_by_email", is_critical_decision_turn=False),
            TurnRecord(2, "tool_obs", "{}"),
            TurnRecord(3, "agent_msg", "confirm?", is_critical_decision_turn=False),
            TurnRecord(4, "user", "yes"),
            TurnRecord(5, "agent_tool", "{}", tool_name="return_delivered_order_items", is_critical_decision_turn=False),
            TurnRecord(6, "tool_obs", '{"error": "NETWORK_TIMEOUT"}'),
            TurnRecord(7, "agent_tool", "{}", tool_name="get_order_details", is_critical_decision_turn=True),
        ]
        rng = random.Random(42)
        self.assertEqual(select_opd_turn_indices(turns, "grpo", max_picks=2, rng=rng), [])

        rand_picks = select_opd_turn_indices(turns, "random_opd", max_picks=2, rng=rng)
        self.assertEqual(len(rand_picks), 2)
        self.assertTrue(all(turns[i].role in ("agent_tool", "agent_msg") for i in rand_picks))

        targ_picks = select_opd_turn_indices(turns, "targeted_opd", max_picks=2, rng=rng)
        self.assertEqual(targ_picks, [7])
        self.assertTrue(all(turns[i].is_critical_decision_turn for i in targ_picks))

    def test_last_assistant_only_masking(self) -> None:
        tok = DummyCharTokenizer()
        teacher_msg = action_to_assistant_message(
            AgentAction(action_type="tool_call", tool_name="get_order_details", tool_args={"order_id": "#W10001"})
        )
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr_msg"},
            {"role": "assistant", "content": "noisy_student_step"},
            {"role": "tool", "content": "NETWORK_TIMEOUT"},
            teacher_msg,
        ]
        enc = build_last_assistant_only_masked_tokens(tok, msgs, RETAIL_TOOL_DEFINITIONS, max_seq_len=2048)
        unmasked = "".join(chr(x) for x in enc["labels"] if x != -100)
        self.assertIn("get_order_details", unmasked)
        self.assertNotIn("noisy_student_step", unmasked)
        self.assertNotIn("sys", unmasked)
        self.assertNotIn("usr_msg", unmasked)

    def test_focus_hard_faults_curriculum(self) -> None:
        sample_path = os.path.join(ROOT_DIR, "data", "mock_retail", "paired_tasks_sample.json")
        pool = _load_train_task_pool(sample_path, focus_hard_faults=True)
        self.assertGreater(len(pool), 20)
        hard_count = sum(1 for t in pool[:20] if t.fault_config.mode == FaultMode.PARTIAL_SIDE_EFFECT or t.mind_change is not None)
        self.assertGreater(hard_count, 4)


if __name__ == "__main__":
    unittest.main()
