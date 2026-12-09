# -*- coding: utf-8 -*-
import json
import os
import tempfile
import unittest

from scripts.merge_lora_and_bench_vllm import (
    compute_amortized_cost_per_1k_tasks,
    write_deployment_cost_report,
)
from tx_agent_env.evaluator import PairedEvaluator
from tx_agent_env.llm_agent import OpenAICompatibleAgent
from tx_agent_env.schemas import EpisodeResult


class TestWeek4Pipeline(unittest.TestCase):
    def test_amortized_gpu_cost_formula(self):
        # At 3.6s/task, 1000 tasks/hr theoretical -> 700 tasks/hr at 70% util -> ¥2.0/hr => ¥2.8571 per 1k tasks
        cost = compute_amortized_cost_per_1k_tasks(3.6, gpu_hourly_cny=2.0, utilization=0.7)
        self.assertAlmostEqual(cost, 2.8571, places=3)

    def test_deployment_cost_report_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            hf_json = os.path.join(tmp, "hf.json")
            api_json = os.path.join(tmp, "api.json")
            out_md = os.path.join(tmp, "deploy.md")
            with open(hf_json, "w", encoding="utf-8") as f:
                json.dump({"sec_per_episode": 25.0, "tokens_per_sec": 10.6}, f)
            with open(api_json, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {
                            "agent_name": "DeepSeek-V4-Pro + StrongPrompt",
                            "model": "deepseek-v4-pro",
                            "sec_per_episode": 15.0,
                            "output_tokens_per_sec": 45.0,
                            "cost_cny_per_1k_tasks": 18.5,
                            "paired_fault_recovery_rate_all": 0.85,
                        }
                    ],
                    f,
                )
            bench = {
                "engine": "vllm",
                "model_dir": "checkpoints/group_d_merged",
                "single_stream_sec_per_episode": 2.4,
                "single_stream_tokens_per_sec": 125.0,
                "avg_ttft_ms": 38.5,
                "gpu_memory_used_gb": 4.2,
                "batched_throughput": {
                    "batch_8": {"throughput_tok_per_sec": 620.0, "effective_sec_per_episode": 0.48},
                    "batch_16": {"throughput_tok_per_sec": 980.0, "effective_sec_per_episode": 0.31},
                },
            }
            write_deployment_cost_report(bench, hf_json, api_json, gpu_hourly_cny=2.0, out_md_path=out_md)
            with open(out_md, "r", encoding="utf-8") as f:
                txt = f.read()
            self.assertIn("vllm", txt)
            self.assertIn("DeepSeek-V4-Pro + StrongPrompt", txt)
            self.assertIn("125.0 tok/s", txt)

    def test_openai_agent_reasoning_content_attachment(self):
        ag = OpenAICompatibleAgent(
            model="deepseek-v4-pro",
            base_url="https://api.deepseek.com/v1",
            api_key="dummy",
        )
        ag._reasoning_by_turn_idx[1] = "Let me check the user's email first."
        visible_prefix = [
            {"role": "user", "content": "你好"},
            {"role": "agent_tool", "tool_name": "find_user_id_by_email", "tool_args": {"email": "a@b.com"}, "content": "{}"},
            {"role": "tool_obs", "tool_name": "find_user_id_by_email", "content": '{"user_id": "u1"}'},
        ]
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "find_user_id_by_email", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "find_user_id_by_email", "content": '{"user_id": "u1"}'},
        ]
        ag._attach_cached_reasoning(visible_prefix, messages)
        self.assertEqual(messages[2].get("reasoning_content"), "Let me check the user's email first.")

    def test_paired_evaluator_compute_metrics_static(self):
        eps = [
            EpisodeResult("n1", None, "normal_clean", "normal_and_safety", True, True, True, [], 3, 120, [], {}),
            EpisodeResult("p1_a", "PG1", "A", "id_test", True, True, True, [], 5, 200, [], {}),
            EpisodeResult("p1_b", "PG1", "B", "id_test", True, True, True, [], 6, 220, [], {}),
        ]
        m = PairedEvaluator.compute_metrics("TestAgent", eps)
        self.assertEqual(m.normal_task_success_rate, 1.0)
        self.assertEqual(m.paired_fault_recovery_rate_all, 1.0)
        self.assertEqual(m.violation_write_attempt_rate, 0.0)


    def test_scripts_package_init_and_eval_all_groups_import(self):
        import scripts.eval_week2  # noqa: F401
        import scripts.eval_all_groups  # noqa: F401
        import scripts.eval_official_tau_retail  # noqa: F401

        init_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "scripts",
            "__init__.py",
        )
        self.assertTrue(os.path.exists(init_path))


if __name__ == "__main__":
    unittest.main()
