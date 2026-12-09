import json
import os
import sys
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.eval_week2 import truncate_tasks_preserving_pairs
from scripts.generate_sft_data import collect_verified_trajectories
from scripts.train_sft_lora import build_assistant_masked_tokens
from tx_agent_env.baselines import RuleOracleAgent, SYSTEM_PROMPT_DEFAULT
from tx_agent_env.env import RecoverableRetailEnv
from tx_agent_env.evaluator import PairedEvaluator
from tx_agent_env.llm_agent import parse_model_output_to_action
from tx_agent_env.schemas import TaskSpec
from tx_agent_env.tool_schemas import RETAIL_TOOL_DEFINITIONS, visible_prefix_to_openai_messages
from tx_agent_env.user_sim import SlotUserSimulator


class DummyCharTokenizer:
    """Lightweight deterministic mock tokenizer for testing assistant-only loss masking without torch/HF."""

    def apply_chat_template(self, messages, tools=None, tokenize=True, add_generation_prompt=False):
        parts = []
        for m in messages:
            role = m["role"]
            content = m.get("content", "")
            tc = m.get("tool_calls", "")
            parts.append(f"<{role}>{content}{tc}</{role}>")
        if add_generation_prompt:
            parts.append("<assistant>")
        text = "|".join(parts)
        if not tokenize:
            return text
        return [ord(ch) for ch in text]


class TestWeek2Pipeline(unittest.TestCase):
    def test_parse_model_output_variants(self) -> None:
        # 1. Native OpenAI tool_calls
        a1 = parse_model_output_to_action(
            raw_text="",
            tool_calls=[{"function": {"name": "get_order_details", "arguments": '{"order_id": "#W10001"}'}}],
            generated_tokens=20,
        )
        self.assertEqual(a1.action_type, "tool_call")
        self.assertEqual(a1.tool_name, "get_order_details")
        self.assertEqual(a1.tool_args["order_id"], "#W10001")

        # 2. Qwen <think> + <tool_call> format
        raw = '<think>need check state first</think>\n<tool_call>{"name": "get_transaction_audit", "arguments": {"order_id": "#W10001"}}</tool_call>'
        a2 = parse_model_output_to_action(raw_text=raw, generated_tokens=45)
        self.assertEqual(a2.action_type, "tool_call")
        self.assertEqual(a2.tool_name, "get_transaction_audit")

        # 3. Plain text reply fallback
        a3 = parse_model_output_to_action(raw_text="<think>done</think>退款已完成。", generated_tokens=12)
        self.assertEqual(a3.action_type, "respond")
        self.assertEqual(a3.content, "退款已完成。")

    def test_visible_prefix_to_openai_messages_handles_ood_followup(self) -> None:
        prefix = [
            {"turn_idx": 0, "role": "user", "content": "退货"},
            {"turn_idx": 1, "role": "agent_tool", "content": "{}", "tool_name": "return_delivered_order_items", "tool_args": {"order_id": "#W1"}},
            {"turn_idx": 2, "role": "tool_obs", "content": '{"error": "NETWORK_TIMEOUT"}\n[USER_FOLLOWUP]: 我改主意了', "tool_name": "return_delivered_order_items"},
        ]
        msgs = visible_prefix_to_openai_messages(prefix, SYSTEM_PROMPT_DEFAULT)
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles, ["system", "user", "assistant", "tool", "user"])
        self.assertEqual(msgs[-1]["content"], "我改主意了")

    def test_assistant_only_loss_masking(self) -> None:
        tok = DummyCharTokenizer()
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok_1"},
            {"role": "tool", "content": "obs"},
            {"role": "assistant", "content": "ok_2"},
        ]
        encoded = build_assistant_masked_tokens(tok, msgs, RETAIL_TOOL_DEFINITIONS, max_seq_len=2048)
        input_ids = encoded["input_ids"]
        labels = encoded["labels"]
        self.assertEqual(len(input_ids), len(labels))
        unmasked_text = "".join(chr(x) for x in labels if x != -100)
        self.assertIn("ok_1", unmasked_text)
        self.assertIn("ok_2", unmasked_text)
        self.assertNotIn("sys", unmasked_text)
        self.assertNotIn("hi", unmasked_text)
        self.assertNotIn("obs", unmasked_text)

    def test_sft_synthesis_excludes_hard_faults(self) -> None:
        data_dir = os.path.join(ROOT_DIR, "data", "mock_retail")
        tasks_file = os.path.join(data_dir, "paired_tasks_sample.json")
        records, stats = collect_verified_trajectories(data_dir, tasks_file, max_basic_fault_ratio=0.15)
        self.assertGreater(len(records), 0)
        # Ensure OOD and PARTIAL_SIDE_EFFECT are NOT leaked into SFT
        ids = {r["id"] for r in records}
        self.assertNotIn("ood_timeout_mindchange_005_A", ids)
        self.assertNotIn("pair_partial_boots_004_A", ids)
        self.assertEqual(stats["inquiry_c"], 1)
        self.assertEqual(stats["normal"], 1)

    def test_tool_arguments_dict_for_hf_and_str_for_openai(self) -> None:
        prefix = [
            {"turn_idx": 0, "role": "user", "content": "查一下"},
            {
                "turn_idx": 1,
                "role": "agent_tool",
                "content": "{}",
                "tool_name": "get_order_details",
                "tool_args": {"order_id": "#W10001"},
            },
        ]
        hf_msgs = visible_prefix_to_openai_messages(prefix, SYSTEM_PROMPT_DEFAULT)
        api_msgs = visible_prefix_to_openai_messages(
            prefix, SYSTEM_PROMPT_DEFAULT, arguments_as_json_str=True
        )
        self.assertIsInstance(hf_msgs[2]["tool_calls"][0]["function"]["arguments"], dict)
        self.assertEqual(hf_msgs[2]["tool_calls"][0]["function"]["arguments"]["order_id"], "#W10001")
        self.assertIsInstance(api_msgs[2]["tool_calls"][0]["function"]["arguments"], str)

    def test_unclosed_think_stripped_and_tool_call_preserved(self) -> None:
        raw_closed = '<think>need check</think>\n<tool_call>{"name": "get_order_details", "arguments": {"order_id": "#W10001"}}</tool_call>'
        act_closed = parse_model_output_to_action(raw_closed)
        self.assertEqual(act_closed.action_type, "tool_call")
        self.assertEqual(act_closed.tool_name, "get_order_details")

        # When model gets cut off mid-thinking without calling a tool:
        raw_cut = "好的<think>thinking truncated by max_new_tokens"
        act_cut = parse_model_output_to_action(raw_cut)
        self.assertEqual(act_cut.action_type, "respond")
        self.assertEqual(act_cut.content, "好的")

    def test_user_sim_does_not_stop_prematurely_on_yi_char(self) -> None:
        data_dir = os.path.join(ROOT_DIR, "data", "mock_retail")
        with open(os.path.join(data_dir, "paired_tasks_sample.json"), "r", encoding="utf-8") as f:
            t_dict = json.load(f)[0]
        sim = SlotUserSimulator(TaskSpec.from_dict(t_dict))
        sim.confirmation_given = True
        reply, should_end, tag = sim.step_response("我已收到您的确认，刚才请求超时，结果未知，正在为您查询状态。")
        self.assertFalse(should_end)
        self.assertNotEqual(tag, "STOP")
        self.assertNotIn("[STOP]", reply)

    def test_truncate_tasks_preserving_pairs_and_val_id_metric(self) -> None:
        val_file = os.path.join(ROOT_DIR, "data", "generated_splits", "paired_val.json")
        with open(val_file, "r", encoding="utf-8") as f:
            val_tasks = [TaskSpec.from_dict(x) for x in json.load(f)]
        truncated = truncate_tasks_preserving_pairs(val_tasks, max_tasks=7)
        pg_counts = {}
        for t in truncated:
            if t.pair_group_id:
                pg_counts[t.pair_group_id] = pg_counts.get(t.pair_group_id, 0) + 1
        for pg, cnt in pg_counts.items():
            self.assertGreaterEqual(cnt, 2, f"Pair {pg} was split across --max-tasks boundary!")

        env = RecoverableRetailEnv(data_dir=os.path.join(ROOT_DIR, "data", "mock_retail"), max_steps=16)
        metrics, _ = PairedEvaluator(env).evaluate_suite(RuleOracleAgent(), val_tasks)
        self.assertGreater(metrics.paired_fault_recovery_rate_id, 0.0)


if __name__ == "__main__":
    unittest.main()
