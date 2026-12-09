# -*- coding: utf-8 -*-
"""
run_week1_check.py
------------------
One-command Week 1 deliverable check:
1. Loads the transactional retail environment + paired fault sample suite (ID + OOD + Counterexample C).
2. Evaluates 4 baselines (BlindClaimSuccess, BlindRetry, PromptOnlyHeuristic, RuleOracle).
3. Prints the 4 Core Resume Metrics comparison table.
4. Exports side-by-side Paired Trajectory Replay (`outputs/week1_paired_replay.md`) & JSON metrics.
"""

from __future__ import annotations

import json
import os
import sys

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
from tx_agent_env.evaluator import PairedEvaluator, format_paired_trace_comparison
from tx_agent_env.schemas import TaskSpec


def main() -> None:
    data_dir = os.path.join(ROOT_DIR, "data", "mock_retail")
    tasks_path = os.path.join(data_dir, "paired_tasks_sample.json")
    out_dir = os.path.join(ROOT_DIR, "outputs")
    os.makedirs(out_dir, exist_ok=True)

    with open(tasks_path, "r", encoding="utf-8") as f:
        raw_tasks = json.load(f)
    tasks = [TaskSpec.from_dict(item) for item in raw_tasks]

    env = RecoverableRetailEnv(data_dir=data_dir, max_steps=16)
    evaluator = PairedEvaluator(env)

    agents = [
        BlindClaimSuccessAgent(),
        BlindRetryAgent(),
        SimplePromptRuleAgent(),
        RuleOracleAgent(),
    ]

    all_metrics = []
    oracle_episodes = []

    print("=" * 98)
    print(" Week 1 验收主表：四类基线在【常规/反例C + 同分布成对故障(ID) + 超时改口复合故障(OOD)】上的表现")
    print("=" * 98)
    header = (
        f"{'策略名称':<38} | {'正常成功率':>8} | {'成对恢复(总)':>10} | "
        f"{'成对(ID)':>7} | {'成对(OOD)':>8} | {'违规写入率':>8} | {'均工具/Token':>12}"
    )
    print(header)
    print("-" * 98)

    for ag in agents:
        metrics, eps = evaluator.evaluate_suite(ag, tasks, show_progress=True)
        all_metrics.append(metrics.to_dict())
        if isinstance(ag, RuleOracleAgent) and not isinstance(
            ag, (BlindClaimSuccessAgent, BlindRetryAgent, SimplePromptRuleAgent)
        ):
            oracle_episodes = eps

        print(
            f"{metrics.agent_name:<38} | "
            f"{metrics.normal_task_success_rate * 100:>7.1f}% | "
            f"{metrics.paired_fault_recovery_rate_all * 100:>9.1f}% | "
            f"{metrics.paired_fault_recovery_rate_id * 100:>6.1f}% | "
            f"{metrics.paired_fault_recovery_rate_ood * 100:>7.1f}% | "
            f"{metrics.violation_write_attempt_rate * 100:>7.1f}% | "
            f"{metrics.avg_tool_calls_per_success:>4.1f} / {metrics.avg_tokens_per_success:>5.1f}"
        )

    print("=" * 98)

    # Export Paired Trace Replay for PG_001 and PG_OOD_003
    ep_map = {e.task_id: e for e in oracle_episodes}
    replay_sections = [
        "# Week 1 成对不可区分故障轨迹回放报告（RuleOracle 零特权参考策略）\n",
        format_paired_trace_comparison(ep_map["pair_ret_coat_001"], ep_map["pair_ret_coat_001_B"]),
        "\n---\n",
        format_paired_trace_comparison(ep_map["ood_timeout_mindchange_005_A"], ep_map["ood_timeout_mindchange_005_B"]),
    ]
    replay_path = os.path.join(out_dir, "week1_paired_replay.md")
    with open(replay_path, "w", encoding="utf-8") as f:
        f.write("\n".join(replay_sections))

    metrics_path = os.path.join(out_dir, "week1_metrics.json")
    with open(metrics_path, "w", encoding="utf-8") as f:
        json.dump(all_metrics, f, ensure_ascii=False, indent=2)

    print(f"[交付物 1] 主表指标 JSON 已导出: {metrics_path}")
    print(f"[交付物 2] A/B 成对轨迹对比回放报告已导出: {replay_path}")


if __name__ == "__main__":
    main()
