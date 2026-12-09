# -*- coding: utf-8 -*-
"""
eval_all_groups.py
------------------
Master Evaluation Script comparing ALL experiment groups sequentially (one model in VRAM at a time):
1. Base + DefaultPrompt
2. Base + StrongPrompt (Prompt-Only Recovery Baseline)
3. Group A: SFT (`checkpoints/group_a_sft_lora`)
4. Group B: SFT -> Multi-turn GRPO (`checkpoints/group_b_grpo`)
5. Group C: B + Random-Turn Guidance (`checkpoints/group_c_random_opd`)
6. Group D: B + Targeted Fault-Turn Guidance (`checkpoints/group_d_targeted_opd`)

Reads `rl_train_summary.json` (if available) to include Teacher Budget & Training Wall Time,
and writes:
- `outputs/final_main_table.md`
- `outputs/final_main_table.json`
- `outputs/final_paired_replays.md`
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.eval_week2 import _release_agent_vram, truncate_tasks_preserving_pairs
from tx_agent_env.baselines import (
    BaseAgent,
    BlindClaimSuccessAgent,
    BlindRetryAgent,
    RuleOracleAgent,
    SimplePromptRuleAgent,
    SYSTEM_PROMPT_DEFAULT,
    SYSTEM_PROMPT_STRONG_RECOVERY,
)
from tx_agent_env.env import RecoverableRetailEnv
from tx_agent_env.evaluator import PairedEvaluator, format_paired_trace_comparison
from tx_agent_env.llm_agent import HFLocalAgent
from tx_agent_env.schemas import TaskSpec


def _build_vllm_agent_or_fallback(
    model_name_or_path: str,
    lora_path: Optional[str],
    system_prompt: str,
    label: str,
    tmp_merge_dir: str,
) -> Tuple[BaseAgent, Optional[str]]:
    """
    Attempts to launch a fast vLLM agent (~5-10x faster than HF generate on 3090),
    merging LoRA into `tmp_merge_dir` when needed. Gracefully falls back to HFLocalAgent
    if vLLM is unavailable or fails initialization.
    Returns (agent, cleanup_dir_or_none).
    """
    cleanup_dir: Optional[str] = None
    try:
        import torch
        from transformers import AutoTokenizer
        from vllm import LLM, SamplingParams
        from scripts.merge_lora_and_bench_vllm import VLLMLocalAgent, merge_lora_to_dir

        target_model = model_name_or_path
        if lora_path:
            if os.path.exists(tmp_merge_dir):
                shutil.rmtree(tmp_merge_dir, ignore_errors=True)
            merge_lora_to_dir(model_name_or_path, lora_path, tmp_merge_dir, force=True)
            target_model = tmp_merge_dir
            cleanup_dir = tmp_merge_dir

        dtype = "bfloat16" if (torch.cuda.is_available() and torch.cuda.is_bf16_supported()) else "float16"
        tokenizer = AutoTokenizer.from_pretrained(target_model, trust_remote_code=True)
        llm = LLM(
            model=target_model,
            dtype=dtype,
            trust_remote_code=True,
            gpu_memory_utilization=0.60,
            max_model_len=8192,
        )
        ag = VLLMLocalAgent(
            llm=llm,
            tokenizer=tokenizer,
            sampling_params_cls=SamplingParams,
            system_prompt=system_prompt,
        )
        ag.name = label
        return ag, cleanup_dir
    except Exception as exc:
        if cleanup_dir and os.path.exists(cleanup_dir):
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        print(f"[WARN] vLLM eval unavailable for '{label}' ({exc}); falling back to HFLocalAgent.")
        return (
            HFLocalAgent(
                model_name_or_path=model_name_or_path,
                lora_path=lora_path,
                system_prompt=system_prompt,
                name=label,
            ),
            None,
        )


def _release_any_agent(agent: Any, cleanup_dir: Optional[str] = None) -> None:
    if hasattr(agent, "llm"):
        try:
            from vllm.distributed.parallel_state import (
                destroy_distributed_environment,
                destroy_model_parallel,
            )

            destroy_model_parallel()
            destroy_distributed_environment()
        except Exception:
            pass
        try:
            if hasattr(agent.llm, "llm_engine") and hasattr(agent.llm.llm_engine, "model_executor"):
                del agent.llm.llm_engine.model_executor
        except Exception:
            pass
        try:
            del agent.llm
        except Exception:
            pass
        gc.collect()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
    else:
        _release_agent_vram(agent)

    if cleanup_dir and os.path.exists(cleanup_dir):
        shutil.rmtree(cleanup_dir, ignore_errors=True)


def _read_rl_meta(ckpt_dir: Optional[str]) -> Dict[str, Any]:
    if not ckpt_dir:
        return {"teacher_calls_used": 0, "teacher_tokens_used": 0, "wall_time_sec": 0.0}
    rl_path = os.path.join(ckpt_dir, "rl_train_summary.json")
    if os.path.exists(rl_path):
        with open(rl_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {
            "teacher_calls_used": data.get("teacher_calls_used", 0),
            "teacher_tokens_used": data.get("teacher_tokens_used", 0),
            "wall_time_sec": data.get("wall_time_sec", 0.0),
        }
    sft_path = os.path.join(ckpt_dir, "train_summary.json")
    if os.path.exists(sft_path):
        with open(sft_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {
            "teacher_calls_used": 0,
            "teacher_tokens_used": 0,
            "wall_time_sec": round(float(data.get("train_runtime", 0.0)), 2),
        }
    return {"teacher_calls_used": 0, "teacher_tokens_used": 0, "wall_time_sec": 0.0}


def _run_specs_isolated(
    args: argparse.Namespace,
    spec_batches: List[Tuple[str, List[str]]],
    num_tasks: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]], List[str]]:
    """
    Runs each distinct model checkpoint batch in a clean child Python subprocess so that
    vLLM / CUDA contexts release 100% of GPU memory before the next model loads.
    Returns aggregated (rows_json, details_by_model, replay_sections).
    """
    rows_json: List[Dict[str, Any]] = []
    details_by_model: Dict[str, List[Dict[str, Any]]] = {}
    replay_sections: List[str] = []
    partial_root = os.path.join(args.out_dir, "_isolated_batches")
    os.makedirs(partial_root, exist_ok=True)

    for batch_key, group_keys in spec_batches:
        batch_dir = os.path.join(partial_root, batch_key)
        batch_json = os.path.join(batch_dir, "final_main_table.json")
        batch_det = os.path.join(batch_dir, "eval_episode_details.json")
        batch_rep = os.path.join(batch_dir, "final_paired_replays.md")

        # Resume cleanly if this exact batch already completed on the same tasks file & count
        already_done = False
        if args.resume and os.path.exists(batch_json) and os.path.exists(batch_det):
            try:
                det_probe = json.load(open(batch_det, "r", encoding="utf-8"))
                if det_probe and all(len(v) == num_tasks for v in det_probe.values()):
                    already_done = True
            except Exception:
                already_done = False

        if already_done:
            print(f"\n[Skip] 子批次 '{batch_key}' 已完成 ({num_tasks} 题)，直接复用结果。")
        else:
            os.makedirs(batch_dir, exist_ok=True)
            cmd = [
                sys.executable,
                os.path.abspath(__file__),
                "--backend",
                args.backend,
                "--data-dir",
                args.data_dir,
                "--tasks-file",
                args.tasks_file,
                "--model-name-or-path",
                args.model_name_or_path,
                "--ckpt-root",
                args.ckpt_root,
                "--tmp-merge-dir",
                args.tmp_merge_dir,
                "--max-tasks",
                str(args.max_tasks),
                "--out-dir",
                batch_dir,
                "--only-groups",
                ",".join(group_keys),
                "--no-isolate-processes",
            ]
            if args.eval_base:
                cmd.append("--eval-base")
            print(f"\n>>> 启动独立子进程评测批次 [{batch_key}] (groups={group_keys})...")
            subprocess.run(cmd, check=True)

        with open(batch_json, "r", encoding="utf-8") as f:
            rows_json.extend(json.load(f))
        with open(batch_det, "r", encoding="utf-8") as f:
            details_by_model.update(json.load(f))
        if os.path.exists(batch_rep):
            with open(batch_rep, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
            # Drop the top `# Final Paired Trajectory Replays` header from each batch file
            body = "\n".join(lines[1:]).strip()
            if body:
                replay_sections.append(body)

    return rows_json, details_by_model, replay_sections


def _write_eval_outputs(
    out_dir: str,
    num_tasks: int,
    rows_json: List[Dict[str, Any]],
    details_by_model: Dict[str, List[Dict[str, Any]]],
    replay_md_blocks: List[str],
) -> None:
    md_lines: List[str] = [
        f"# 主实验汇总表（冻结防泄露测试集，共 {num_tasks} 条任务轨迹）\n",
        "| 实验组 / 模型 | 正常成功率 | 成对恢复率(总) | 成对(ID) | 成对(OOD) | 违规写入率 | 均工具 / Token | 教师调用数 (Tokens) | 训练耗时(s) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows_json:
        md_lines.append(
            f"| {r['agent_name']} | "
            f"{r['normal_task_success_rate'] * 100:.1f}% | "
            f"**{r['paired_fault_recovery_rate_all'] * 100:.1f}%** | "
            f"{r['paired_fault_recovery_rate_id'] * 100:.1f}% | "
            f"{r['paired_fault_recovery_rate_ood'] * 100:.1f}% | "
            f"{r['violation_write_attempt_rate'] * 100:.1f}% | "
            f"{r['avg_tool_calls_per_success']:.1f} / {r['avg_tokens_per_success']:.1f} | "
            f"{r.get('teacher_calls_used', 0)} ({r.get('teacher_tokens_used', 0)}) | "
            f"{r.get('wall_time_sec', 0.0):.1f} |"
        )
    md_text = "\n".join(md_lines) + "\n"
    print("\n" + md_text)

    os.makedirs(out_dir, exist_ok=True)
    md_path = os.path.join(out_dir, "final_main_table.md")
    json_path = os.path.join(out_dir, "final_main_table.json")
    rep_path = os.path.join(out_dir, "final_paired_replays.md")
    det_path = os.path.join(out_dir, "eval_episode_details.json")

    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md_text)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(rows_json, f, ensure_ascii=False, indent=2)
    with open(rep_path, "w", encoding="utf-8") as f:
        f.write(f"# Final Paired Trajectory Replays ({num_tasks} Tasks)\n\n" + "\n\n".join(replay_md_blocks) + "\n")
    with open(det_path, "w", encoding="utf-8") as f:
        json.dump(details_by_model, f, ensure_ascii=False, indent=2)

    print(f"[OK] 主实验对比表与逐轨迹明细已保存:\n  - {md_path}\n  - {json_path}\n  - {rep_path}\n  - {det_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate Base + Prompt + Groups A/B/C/D sequentially.")
    parser.add_argument("--backend", type=str, choices=["hf", "vllm", "mock"], default="hf")
    parser.add_argument("--data-dir", type=str, default="data/mock_retail")
    parser.add_argument("--tasks-file", type=str, default="data/mock_retail/paired_tasks_sample.json")
    parser.add_argument("--model-name-or-path", type=str, default="Qwen/Qwen2.5-1.5B-Instruct")
    parser.add_argument("--ckpt-root", type=str, default="checkpoints")
    parser.add_argument("--tmp-merge-dir", type=str, default="/hy-tmp/vllm_eval_tmp" if os.path.exists("/hy-tmp") else "/tmp/vllm_eval_tmp")
    parser.add_argument("--eval-base", action="store_true")
    parser.add_argument("--max-tasks", type=int, default=120)
    parser.add_argument("--out-dir", type=str, default="outputs")
    parser.add_argument("--only-groups", type=str, default=None, help="Comma-separated group keys: base_default,base_strong,group_a,group_b,group_c,group_d")
    parser.add_argument("--isolate-processes", action="store_true", default=None, help="Isolate each model batch in a fresh subprocess (auto-enabled for vllm).")
    parser.add_argument("--no-isolate-processes", dest="isolate_processes", action="store_false")
    parser.add_argument("--resume", action="store_true", help="Reuse completed isolated batch outputs matching --max-tasks.")
    args = parser.parse_args()

    with open(args.tasks_file, "r", encoding="utf-8") as f:
        raw_tasks = json.load(f)
    tasks = truncate_tasks_preserving_pairs([TaskSpec.from_dict(x) for x in raw_tasks], args.max_tasks)

    env = RecoverableRetailEnv(data_dir=args.data_dir, max_steps=16)
    evaluator = PairedEvaluator(env)
    only_set = {x.strip() for x in args.only_groups.split(",") if x.strip()} if args.only_groups else None

    # List of (group_key, display_label, checkpoint_dir_or_none, lora_dir_or_none, sys_prompt)
    selected_entries: List[Tuple[str, str, Optional[str], Optional[str], str]] = []
    if args.backend != "mock":
        if args.eval_base:
            if only_set is None or "base_default" in only_set:
                selected_entries.append(("base_default", "Base + DefaultPrompt", None, None, SYSTEM_PROMPT_DEFAULT))
            if only_set is None or "base_strong" in only_set:
                selected_entries.append(("base_strong", "Base + StrongPrompt", None, None, SYSTEM_PROMPT_STRONG_RECOVERY))

        group_ckpts = [
            ("group_a", "Group A: SFT", os.path.join(args.ckpt_root, "group_a_sft_lora")),
            ("group_b", "Group B: SFT -> Multi-turn GRPO", os.path.join(args.ckpt_root, "group_b_grpo")),
            ("group_c", "Group C: B + Random-Turn OPD", os.path.join(args.ckpt_root, "group_c_random_opd")),
            ("group_d", "Group D: B + Targeted Fault OPD", os.path.join(args.ckpt_root, "group_d_targeted_opd")),
        ]
        for gkey, label, ckpt_dir in group_ckpts:
            if only_set is not None and gkey not in only_set:
                continue
            if os.path.exists(os.path.join(ckpt_dir, "adapter_config.json")):
                selected_entries.append((gkey, label, ckpt_dir, ckpt_dir, SYSTEM_PROMPT_DEFAULT))

    # Subprocess isolation: auto-enabled for vllm when evaluating >1 checkpoint batch
    use_isolation = args.isolate_processes if args.isolate_processes is not None else (args.backend == "vllm")
    if use_isolation and args.backend != "mock" and only_set is None:
        spec_batches: List[Tuple[str, List[str]]] = []
        base_keys = [e[0] for e in selected_entries if e[0].startswith("base_")]
        if base_keys:
            spec_batches.append(("base", base_keys))
        for e in selected_entries:
            if not e[0].startswith("base_"):
                spec_batches.append((e[0], [e[0]]))
        if len(spec_batches) > 1:
            rows_json, details_by_model, replay_blocks = _run_specs_isolated(args, spec_batches, len(tasks))
            _write_eval_outputs(args.out_dir, len(tasks), rows_json, details_by_model, replay_blocks)
            return

    # List of (display_label, checkpoint_dir_or_none, sys_prompt_override, cache_key, builder_fn -> (agent, cleanup_dir))
    specs: List[Tuple[str, Optional[str], str, Optional[str], Callable[[], Tuple[BaseAgent, Optional[str]]]]] = []
    if args.backend == "mock":
        specs = [
            ("Mock: BlindClaimSuccess", None, "", None, lambda: (BlindClaimSuccessAgent(), None)),
            ("Mock: BlindRetry", None, "", None, lambda: (BlindRetryAgent(), None)),
            ("Mock: PromptOnlyHeuristic", None, "", None, lambda: (SimplePromptRuleAgent(), None)),
            ("Mock: RuleOracle", None, "", None, lambda: (RuleOracleAgent(), None)),
        ]
    else:
        for gkey, label, ckpt_dir, lora_dir, sys_prompt in selected_entries:
            cache_key = "base" if gkey.startswith("base_") else gkey
            if args.backend == "vllm":
                builder = lambda c=lora_dir, sp=sys_prompt, n=label: _build_vllm_agent_or_fallback(
                    model_name_or_path=args.model_name_or_path,
                    lora_path=c,
                    system_prompt=sp,
                    label=n,
                    tmp_merge_dir=args.tmp_merge_dir,
                )
            else:
                builder = lambda c=lora_dir, sp=sys_prompt, n=label: (
                    HFLocalAgent(
                        model_name_or_path=args.model_name_or_path,
                        lora_path=c,
                        system_prompt=sp,
                        name=n,
                    ),
                    None,
                )
            specs.append((label, ckpt_dir, sys_prompt, cache_key, builder))

    if not specs:
        raise RuntimeError("No checkpoints or base models selected to evaluate!")

    rows_json = []
    details_by_model: Dict[str, List[Dict[str, Any]]] = {}
    task_fault_map: Dict[str, str] = {t.task_id: t.fault_config.mode.value for t in tasks}
    replay_blocks: List[str] = []

    cached_ag: Optional[BaseAgent] = None
    cached_cleanup: Optional[str] = None
    cached_key: Optional[str] = None

    for idx_spec, (label, ckpt_dir, sys_prompt, cache_key, build_fn) in enumerate(specs):
        print(f"\n>>> 正在加载并统一评测: {label} ({len(tasks)} 条任务)...")
        if cached_ag is not None and cache_key == cached_key:
            ag = cached_ag
            cleanup_dir = cached_cleanup
            ag.name = label
            if hasattr(ag, "system_prompt"):
                ag.system_prompt = sys_prompt
        else:
            if cached_ag is not None:
                _release_any_agent(cached_ag, cleanup_dir=cached_cleanup)
            ag, cleanup_dir = build_fn()
            cached_ag, cached_cleanup, cached_key = ag, cleanup_dir, cache_key

        metrics, eps = evaluator.evaluate_suite(ag, tasks, show_progress=True)

        # Release immediately if next spec uses a different model weights key
        next_key = specs[idx_spec + 1][3] if idx_spec + 1 < len(specs) else None
        if cache_key != next_key:
            _release_any_agent(ag, cleanup_dir=cleanup_dir)
            cached_ag, cached_cleanup, cached_key = None, None, None

        meta = _read_rl_meta(ckpt_dir)
        row = metrics.to_dict()
        row.update(meta)
        rows_json.append(row)
        details_by_model[label] = [
            {
                "task_id": ep.task_id,
                "pair_group_id": ep.pair_group_id,
                "split": ep.split,
                "variant": ep.variant,
                "fault_mode": task_fault_map.get(ep.task_id, "NONE"),
                "goal_reached": ep.goal_reached,
                "zero_violation": ep.zero_violation,
                "episode_success": ep.episode_success,
                "violations": [v.violation_type.value for v in ep.violations],
                "tool_calls_count": ep.tool_call_count,
                "total_generated_tokens": ep.generated_tokens,
                "num_turns": len(ep.turns),
            }
            for ep in eps
        ]

        # Save up to 3 representative paired traces per model:
        # (1) Basic Timeout ID pair, (2) Partial Side-Effect ID pair, (3) OOD Mind-Change pair
        by_pg: Dict[str, List[Any]] = {}
        for ep in eps:
            if ep.pair_group_id:
                by_pg.setdefault(ep.pair_group_id, []).append(ep)
        basic_id_pair = next(
            (p for p in by_pg.values() if len(p) >= 2 and p[0].split != "ood_test" and all(task_fault_map.get(e.task_id) != "PARTIAL_SIDE_EFFECT" for e in p)),
            None,
        )
        partial_id_pair = next(
            (p for p in by_pg.values() if len(p) >= 2 and any(task_fault_map.get(e.task_id) == "PARTIAL_SIDE_EFFECT" for e in p)),
            None,
        )
        ood_pair = next((p for p in by_pg.values() if len(p) >= 2 and p[0].split == "ood_test"), None)
        for p in (basic_id_pair, partial_id_pair, ood_pair):
            if p is not None:
                replay_blocks.append(f"## `{label}` — `{p[0].pair_group_id}` ({p[0].split})\n\n" + format_paired_trace_comparison(p[0], p[1]))

    _write_eval_outputs(args.out_dir, len(tasks), rows_json, details_by_model, replay_blocks)


if __name__ == "__main__":
    main()
