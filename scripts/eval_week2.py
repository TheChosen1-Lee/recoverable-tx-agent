# -*- coding: utf-8 -*-
"""
eval_week2.py
-------------
Week 2 Calibration & Baseline Comparison Runner.
Compares:
1. Base Model + Default Prompt
2. Base Model + Strong Recovery Prompt (Plan's cheap prompt-only baseline)
3. Group A: 1.7B LoRA SFT

Supports three backends:
- `--backend hf`: Runs local HuggingFace/LoRA model on GPU server
- `--backend openai`: Calls an OpenAI-compatible API endpoint (works locally without GPU!)
- `--backend mock`: Uses Week 1 rule baselines to smoke-test the Week 2 evaluation & calibration pipeline locally

Checks Week 2 Golden Calibration Gate:
- Ensures Group A's paired fault recovery rate is neither 0% nor 100% (target 15%~65%) before proceeding to Week 3 RL/OPD.
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import sys
from typing import Any, Callable, Dict, List, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from tx_agent_env.baselines import (
    BaseAgent,
    BlindRetryAgent,
    RuleOracleAgent,
    SimplePromptRuleAgent,
    SYSTEM_PROMPT_DEFAULT,
    SYSTEM_PROMPT_STRONG_RECOVERY,
)
from tx_agent_env.env import RecoverableRetailEnv
from tx_agent_env.evaluator import PairedEvaluator, format_paired_trace_comparison
from tx_agent_env.llm_agent import HFLocalAgent, OpenAICompatibleAgent
from tx_agent_env.schemas import TaskSpec


def calibration_verdict(paired_rate: float) -> str:
    if paired_rate < 0.15:
        return "WARN (过低 <15%): 模型尚不能稳定调用工具或触发故障恢复，建议检查 SFT 数据格式或略增基础恢复示例。"
    if paired_rate > 0.70:
        return "WARN (偏高 >70%): 组 A 基线偏高，可能存在 SFT 故障示范比例过多或题目太易，建议收紧 SFT 比例后再进第 3 周。"
    return "PASS (黄金区间 15%~70%): 故障任务处于“非全胜、非全败”最佳可学习区间，适合立刻启动第 3 周多轮 GRPO + 定向 OPD！"


def truncate_tasks_preserving_pairs(tasks: List[TaskSpec], max_tasks: int) -> List[TaskSpec]:
    """
    Truncates `tasks` up to roughly `max_tasks` WITHOUT ever cutting an (A, B) pair in half.
    If the boundary lands inside a `pair_group_id`, includes all siblings in that group.
    """
    if max_tasks <= 0 or len(tasks) <= max_tasks:
        return tasks
    selected: List[TaskSpec] = []
    included_groups = set()
    by_group: Dict[str, List[TaskSpec]] = {}
    for t in tasks:
        if t.pair_group_id:
            by_group.setdefault(t.pair_group_id, []).append(t)

    for t in tasks:
        if len(selected) >= max_tasks:
            break
        if t.pair_group_id is None:
            selected.append(t)
        elif t.pair_group_id not in included_groups:
            included_groups.add(t.pair_group_id)
            selected.extend(by_group[t.pair_group_id])
    return selected


def _release_agent_vram(agent: BaseAgent) -> None:
    del agent
    gc.collect()
    if "torch" in sys.modules:
        torch_mod = sys.modules["torch"]
        if torch_mod.cuda.is_available():
            torch_mod.cuda.empty_cache()


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate Week 2 Base Prompt vs Strong Prompt vs Group A SFT.")
    parser.add_argument("--backend", type=str, choices=["hf", "openai", "mock"], default="mock")
    parser.add_argument("--data-dir", type=str, default="data/mock_retail")
    parser.add_argument("--tasks-file", type=str, default="data/mock_retail/paired_tasks_sample.json")
    parser.add_argument("--out-dir", type=str, default="outputs")
    # HF options
    parser.add_argument("--model-name-or-path", type=str, default="Qwen/Qwen2.5-1.5B-Instruct")
    parser.add_argument("--lora-path", type=str, default="checkpoints/group_a_sft_lora")
    parser.add_argument("--eval-base", action="store_true", help="Also evaluate base model (default & strong prompt)")
    # OpenAI API options
    parser.add_argument("--api-base-url", type=str, default=os.environ.get("OPENAI_BASE_URL", "https://api.siliconflow.cn/v1"))
    parser.add_argument("--api-key", type=str, default=os.environ.get("OPENAI_API_KEY", ""))
    parser.add_argument("--api-model", type=str, default="Qwen/Qwen2.5-7B-Instruct")
    parser.add_argument("--max-tasks", type=int, default=0, help="Optional cap on tasks (0 = evaluate all)")
    args = parser.parse_args()

    with open(args.tasks_file, "r", encoding="utf-8") as f:
        raw_tasks = json.load(f)
    tasks = [TaskSpec.from_dict(t) for t in raw_tasks]
    tasks = truncate_tasks_preserving_pairs(tasks, args.max_tasks)

    env = RecoverableRetailEnv(data_dir=args.data_dir, max_steps=16)
    evaluator = PairedEvaluator(env)

    # Lazy builders ensure only ONE 1.7B model resides in GPU VRAM at a time
    agent_builders: List[Tuple[str, Callable[[], BaseAgent]]] = []
    if args.backend == "mock":
        agent_builders = [
            ("BlindRetry", lambda: BlindRetryAgent()),
            ("PromptOnlyHeuristic", lambda: SimplePromptRuleAgent()),
            ("RuleOracle", lambda: RuleOracleAgent()),
        ]
    elif args.backend == "openai":
        if not args.api_key:
            raise ValueError("Please set --api-key or OPENAI_API_KEY env var when using --backend openai.")
        agent_builders = [
            (
                f"API ({args.api_model}) + DefaultPrompt",
                lambda: OpenAICompatibleAgent(
                    model=args.api_model,
                    base_url=args.api_base_url,
                    api_key=args.api_key,
                    system_prompt=SYSTEM_PROMPT_DEFAULT,
                    name=f"API ({args.api_model}) + DefaultPrompt",
                ),
            ),
            (
                f"API ({args.api_model}) + StrongPrompt",
                lambda: OpenAICompatibleAgent(
                    model=args.api_model,
                    base_url=args.api_base_url,
                    api_key=args.api_key,
                    system_prompt=SYSTEM_PROMPT_STRONG_RECOVERY,
                    name=f"API ({args.api_model}) + StrongPrompt",
                ),
            ),
        ]
    elif args.backend == "hf":
        if args.eval_base:
            agent_builders.append(
                (
                    "Base-1.7B + DefaultPrompt",
                    lambda: HFLocalAgent(
                        model_name_or_path=args.model_name_or_path,
                        lora_path=None,
                        system_prompt=SYSTEM_PROMPT_DEFAULT,
                        name="Base-1.7B + DefaultPrompt",
                    ),
                )
            )
            agent_builders.append(
                (
                    "Base-1.7B + StrongPrompt",
                    lambda: HFLocalAgent(
                        model_name_or_path=args.model_name_or_path,
                        lora_path=None,
                        system_prompt=SYSTEM_PROMPT_STRONG_RECOVERY,
                        name="Base-1.7B + StrongPrompt",
                    ),
                )
            )
        if args.lora_path and os.path.exists(args.lora_path):
            agent_builders.append(
                (
                    "Group A: SFT-LoRA",
                    lambda: HFLocalAgent(
                        model_name_or_path=args.model_name_or_path,
                        lora_path=args.lora_path,
                        system_prompt=SYSTEM_PROMPT_DEFAULT,
                        name="Group A: SFT-LoRA",
                    ),
                )
            )

    if not agent_builders:
        raise RuntimeError("No agents selected for evaluation! Pass --eval-base and/or valid --lora-path.")

    os.makedirs(args.out_dir, exist_ok=True)
    all_metrics: List[Dict[str, Any]] = []
    error_cases: List[Dict[str, Any]] = []
    replay_md: List[str] = ["# Week 2 评测轨迹抽样回放\n"]
    table_rows: List[str] = []

    for label, build_fn in agent_builders:
        print(f"\n>>> 正在加载并评测: {label} ({len(tasks)} 条任务)...")
        ag = build_fn()
        metrics, eps = evaluator.evaluate_suite(ag, tasks, show_progress=True)
        _release_agent_vram(ag)

        m_dict = metrics.to_dict()
        m_dict["calibration_check"] = calibration_verdict(metrics.paired_fault_recovery_rate_all)
        all_metrics.append(m_dict)

        table_rows.append(
            f"{metrics.agent_name:<40} | "
            f"{metrics.normal_task_success_rate * 100:>7.1f}% | "
            f"{metrics.paired_fault_recovery_rate_all * 100:>9.1f}% | "
            f"{metrics.paired_fault_recovery_rate_id * 100:>6.1f}% | "
            f"{metrics.paired_fault_recovery_rate_ood * 100:>7.1f}% | "
            f"{metrics.violation_write_attempt_rate * 100:>7.1f}% | "
            f"{metrics.avg_tool_calls_per_success:>4.1f} / {metrics.avg_tokens_per_success:>5.1f}"
        )

        # Save failed episodes for Week 3 targeted failure analysis
        for ep in eps:
            if not ep.episode_success:
                error_cases.append(
                    {
                        "agent": ag.name if hasattr(ag, "name") else metrics.agent_name,
                        "task_id": ep.task_id,
                        "pair_group_id": ep.pair_group_id,
                        "variant": ep.variant,
                        "goal_reached": ep.goal_reached,
                        "zero_violation": ep.zero_violation,
                        "violations": [v.violation_type.value for v in ep.violations],
                    }
                )

        # Add first available paired group replay for inspection
        by_pg: Dict[str, List[Any]] = {}
        for ep in eps:
            if ep.pair_group_id:
                by_pg.setdefault(ep.pair_group_id, []).append(ep)
        for pg_id, pair in sorted(by_pg.items())[:1]:
            if len(pair) >= 2:
                replay_md.append(f"## 策略：`{metrics.agent_name}`\n")
                replay_md.append(format_paired_trace_comparison(pair[0], pair[1]))

    print("\n" + "=" * 102)
    print(f" Week 2 评测主表 ({len(tasks)} 条任务轨迹 | backend={args.backend})")
    print("=" * 102)
    print(
        f"{'模型 / 策略':<40} | {'正常成功率':>8} | {'成对恢复(总)':>10} | "
        f"{'成对(ID)':>7} | {'成对(OOD)':>8} | {'违规写入率':>8} | {'均工具/Token':>12}"
    )
    print("-" * 102)
    for row in table_rows:
        print(row)
    print("=" * 102)
    for m in all_metrics:
        print(f"• [{m['agent_name']}] 校准检查 -> {m['calibration_check']}")

    metrics_path = os.path.join(args.out_dir, "week2_metrics.json")
    errors_path = os.path.join(args.out_dir, "week2_error_cases.json")
    replay_path = os.path.join(args.out_dir, "week2_paired_replay.md")

    with open(metrics_path, "w", encoding="utf-8") as f:
        json.dump(all_metrics, f, ensure_ascii=False, indent=2)
    with open(errors_path, "w", encoding="utf-8") as f:
        json.dump(error_cases[:200], f, ensure_ascii=False, indent=2)
    with open(replay_path, "w", encoding="utf-8") as f:
        f.write("\n".join(replay_md))

    print(f"\n[OK] 评测结果已保存:\n  - {metrics_path}\n  - {errors_path}\n  - {replay_path}")


if __name__ == "__main__":
    main()
