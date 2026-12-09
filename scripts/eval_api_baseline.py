# -*- coding: utf-8 -*-
"""
eval_api_baseline.py
--------------------
Week 4 Step 2 & Step 6: Large-Model API Zero-Shot Baseline Evaluator (default: `deepseek-v4-pro`).
Runs on the EXACT same frozen held-out test slice as `eval_all_groups.py` (`truncate_tasks_preserving_pairs`),
with safe multi-threaded concurrency (`--concurrency 6`, isolated env per worker) and tracks:
  - Four Core Verifiable Metrics (Normal Success, Paired Recovery Total/ID/OOD, Violation Rate, Tool/Tokens)
  - Exact Prompt / Completion / Cache-Hit / Cache-Miss Token Usage & True Per-Episode Wall Latency
  - Real Provider Balance Delta (when available) + Transparent Cost per 1,000 Tasks (CNY)
  - Per-Episode Error Details (`outputs/deepseek_api_episode_details.json`) & Paired Replays

Security:
  NEVER hardcode API keys in code. Pass via environment variable `DEEPSEEK_API_KEY` (or `OPENAI_API_KEY`).

Usage:
  # PowerShell:
  $env:DEEPSEEK_API_KEY="sk-..."
  python scripts/eval_api_baseline.py --model deepseek-v4-pro --max-tasks 60 --concurrency 6
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import sys
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.eval_week2 import truncate_tasks_preserving_pairs
from tx_agent_env.baselines import SYSTEM_PROMPT_DEFAULT, SYSTEM_PROMPT_STRONG_RECOVERY
from tx_agent_env.env import RecoverableRetailEnv
from tx_agent_env.evaluator import FourCoreMetrics, PairedEvaluator, format_paired_trace_comparison
from tx_agent_env.llm_agent import OpenAICompatibleAgent
from tx_agent_env.progress import ProgressBar
from tx_agent_env.schemas import EpisodeResult, TaskSpec


def _query_deepseek_balance(base_url: str, api_key: str) -> Optional[Tuple[str, float]]:
    """Optional non-fatal balance check on DeepSeek API; returns (currency, total_balance)."""
    try:
        root = base_url.rstrip("/")
        if root.endswith("/v1"):
            root = root[:-3]
        req = urllib.request.Request(
            url=f"{root}/user/balance",
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        infos = data.get("balance_infos") or []
        for info in infos:
            if info.get("currency") == "CNY":
                return ("CNY", float(info.get("total_balance", 0.0)))
        if infos:
            return (str(infos[0].get("currency", "USD")), float(infos[0].get("total_balance", 0.0)))
    except Exception:
        return None
    return None


def _display_model_name(model: str) -> str:
    low = model.lower()
    if low == "deepseek-v4-pro":
        return "DeepSeek-V4-Pro"
    if low == "deepseek-chat":
        return "DeepSeek-Chat"
    if low == "deepseek-flash":
        return "DeepSeek-Flash"
    return model


def _episode_to_detail(ep: EpisodeResult, task_fault_map: Dict[str, str]) -> Dict[str, Any]:
    return {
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


def _select_representative_pairs(eps: List[EpisodeResult], task_fault_map: Dict[str, str]) -> List[List[EpisodeResult]]:
    by_pg: Dict[str, List[EpisodeResult]] = {}
    for ep in eps:
        if ep.pair_group_id:
            by_pg.setdefault(ep.pair_group_id, []).append(ep)
    picked: List[List[EpisodeResult]] = []
    basic_id = next(
        (
            p
            for p in by_pg.values()
            if len(p) >= 2
            and p[0].split != "ood_test"
            and all(task_fault_map.get(e.task_id) != "PARTIAL_SIDE_EFFECT" for e in p)
        ),
        None,
    )
    partial_id = next(
        (p for p in by_pg.values() if len(p) >= 2 and any(task_fault_map.get(e.task_id) == "PARTIAL_SIDE_EFFECT" for e in p)),
        None,
    )
    ood_pair = next((p for p in by_pg.values() if len(p) >= 2 and p[0].split == "ood_test"), None)
    for p in (basic_id, partial_id, ood_pair):
        if p is not None:
            picked.append(p)
    return picked


def evaluate_api_concurrent(
    tasks: List[TaskSpec],
    data_dir: str,
    model: str,
    base_url: str,
    api_key: str,
    sys_prompt: str,
    label: str,
    temperature: float,
    max_tokens: int,
    concurrency: int,
    thinking_mode: Optional[str] = None,
) -> Tuple[FourCoreMetrics, List[EpisodeResult], Dict[str, Any], List[float]]:
    """
    Runs all tasks cleanly with isolated `RecoverableRetailEnv` & `OpenAICompatibleAgent` per worker,
    preserving original task ordering and aggregating exact token usage + per-episode wall times.
    """
    results_ordered: List[Optional[EpisodeResult]] = [None] * len(tasks)
    ep_latencies: List[float] = [0.0] * len(tasks)
    agg_usage = {
        "api_calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "prompt_cache_hit_tokens": 0,
        "prompt_cache_miss_tokens": 0,
        "total_api_latency_sec": 0.0,
    }

    def _run_one(idx_task: Tuple[int, TaskSpec]) -> Tuple[int, EpisodeResult, Dict[str, Any], float]:
        idx, task = idx_task
        env = RecoverableRetailEnv(data_dir=data_dir, max_steps=16)
        ev = PairedEvaluator(env)
        agent = OpenAICompatibleAgent(
            model=model,
            base_url=base_url,
            api_key=api_key,
            system_prompt=sys_prompt,
            name=label,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout_sec=120,
            thinking_mode=thinking_mode,
        )
        t0 = time.perf_counter()
        ep = ev.run_episode(agent, task)
        dt = time.perf_counter() - t0
        return idx, ep, agent.get_usage_summary(), dt

    ok_cnt = 0
    viol_cnt = 0
    done_cnt = 0
    workers = max(1, min(concurrency, len(tasks)))

    with ProgressBar(total=len(tasks), desc=f"API Eval [{label}]", unit="ep") as pbar:
        if workers == 1:
            for idx, task in enumerate(tasks):
                i, ep, u, dt = _run_one((idx, task))
                results_ordered[i] = ep
                ep_latencies[i] = dt
                for k in agg_usage:
                    agg_usage[k] += u[k]
                done_cnt += 1
                if ep.goal_reached and ep.zero_violation:
                    ok_cnt += 1
                if not ep.zero_violation:
                    viol_cnt += 1
                pbar.set_postfix(ok=f"{ok_cnt}/{done_cnt}", viol=viol_cnt, ep_s=f"{dt:.1f}")
                pbar.update(1)
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_run_one, (idx, task)) for idx, task in enumerate(tasks)]
                for fut in as_completed(futs):
                    i, ep, u, dt = fut.result()
                    results_ordered[i] = ep
                    ep_latencies[i] = dt
                    for k in agg_usage:
                        agg_usage[k] += u[k]
                    done_cnt += 1
                    if ep.goal_reached and ep.zero_violation:
                        ok_cnt += 1
                    if not ep.zero_violation:
                        viol_cnt += 1
                    pbar.set_postfix(ok=f"{ok_cnt}/{done_cnt}", viol=viol_cnt, ep_s=f"{dt:.1f}")
                    pbar.update(1)

    eps = [ep for ep in results_ordered if ep is not None]
    agg_usage["total_api_latency_sec"] = round(agg_usage["total_api_latency_sec"], 3)
    agg_usage["avg_call_latency_sec"] = round(
        agg_usage["total_api_latency_sec"] / max(1, agg_usage["api_calls"]), 3
    )

    dummy_env = RecoverableRetailEnv(data_dir=data_dir, max_steps=16)
    evaluator = PairedEvaluator(dummy_env)
    metrics = evaluator.compute_metrics(label, eps)
    return metrics, eps, agg_usage, ep_latencies


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate DeepSeek / OpenAI-compatible API baseline on frozen held-out tasks."
    )
    parser.add_argument("--data-dir", type=str, default="external/tau-bench/tau_bench/envs/retail/data")
    parser.add_argument("--tasks-file", type=str, default="data/tau_splits/paired_test.json")
    parser.add_argument("--base-url", type=str, default="https://api.deepseek.com/v1")
    parser.add_argument("--model", type=str, default="deepseek-v4-pro")
    parser.add_argument("--api-key", type=str, default=None, help="Defaults to $DEEPSEEK_API_KEY or $OPENAI_API_KEY")
    parser.add_argument("--prompts", type=str, default="default,strong", help="Comma-separated: default,strong")
    parser.add_argument("--max-tasks", type=int, default=60)
    parser.add_argument("--concurrency", type=int, default=6, help="Concurrent episode workers (isolated envs)")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--thinking-mode", type=str, default=None, choices=["enabled", "disabled"])
    # Default rate card for deepseek-v4-pro (CNY approx from official peak/off-peak avg; actual balance delta takes priority)
    parser.add_argument("--price-cache-hit-cny-per-m", type=float, default=0.32, help="CNY per 1M cache-hit input tokens")
    parser.add_argument("--price-cache-miss-cny-per-m", type=float, default=4.80, help="CNY per 1M cache-miss input tokens")
    parser.add_argument("--price-output-cny-per-m", type=float, default=14.40, help="CNY per 1M output tokens")
    parser.add_argument("--usd-to-cny", type=float, default=7.25)
    parser.add_argument("--out-dir", type=str, default="outputs")
    args = parser.parse_args()

    api_key = args.api_key or os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise SystemExit(
            "[ERROR] Missing API key. Set environment variable DEEPSEEK_API_KEY (or OPENAI_API_KEY) before running."
        )

    with open(args.tasks_file, "r", encoding="utf-8") as f:
        raw_tasks = json.load(f)
    tasks = truncate_tasks_preserving_pairs([TaskSpec.from_dict(x) for x in raw_tasks], args.max_tasks)

    prompt_modes = [p.strip().lower() for p in args.prompts.split(",") if p.strip()]
    os.makedirs(args.out_dir, exist_ok=True)
    disp_model = _display_model_name(args.model)

    rows: List[Dict[str, Any]] = []
    details_by_model: Dict[str, List[Dict[str, Any]]] = {}
    task_fault_map: Dict[str, str] = {t.task_id: t.fault_config.mode.value for t in tasks}
    replays_md: List[str] = [f"# {disp_model} API Baseline Paired Replays ({len(tasks)} Tasks)\n"]

    md_lines: List[str] = [
        f"# 大模型 API 零样本基线评测表（`{args.model}`, 共 {len(tasks)} 条冻结测试轨迹）\n",
        "| 模型 / 提示词 | 正常成功率 | 成对恢复率(总) | 成对(ID) | 成对(OOD) | 违规写入率 | 均工具 / Token | 总输入 / 输出 Token | 单任务均耗时 | 实测/估算成本 (CNY / 1K任务) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for mode in prompt_modes:
        if mode == "strong":
            sys_prompt = SYSTEM_PROMPT_STRONG_RECOVERY
            label = f"{disp_model} + StrongPrompt"
        else:
            sys_prompt = SYSTEM_PROMPT_DEFAULT
            label = f"{disp_model} + DefaultPrompt"

        print(f"\n>>> 正在评测 API 基线: {label} ({len(tasks)} 条任务, model={args.model}, concurrency={args.concurrency})...")
        bal_before = _query_deepseek_balance(args.base_url, api_key)
        t0 = time.perf_counter()
        metrics, eps, usage, ep_latencies = evaluate_api_concurrent(
            tasks=tasks,
            data_dir=args.data_dir,
            model=args.model,
            base_url=args.base_url,
            api_key=api_key,
            sys_prompt=sys_prompt,
            label=label,
            temperature=args.temperature,
            max_tokens=args.max_tokens,
            concurrency=args.concurrency,
            thinking_mode=args.thinking_mode,
        )
        suite_wall_sec = round(time.perf_counter() - t0, 2)
        bal_after = _query_deepseek_balance(args.base_url, api_key)

        avg_ep_latency = sum(ep_latencies) / max(1, len(ep_latencies))
        tok_per_sec = usage["completion_tokens"] / max(0.01, usage["total_api_latency_sec"])

        est_cny = (
            usage["prompt_cache_hit_tokens"] / 1_000_000.0 * args.price_cache_hit_cny_per_m
            + usage["prompt_cache_miss_tokens"] / 1_000_000.0 * args.price_cache_miss_cny_per_m
            + usage["completion_tokens"] / 1_000_000.0 * args.price_output_cny_per_m
        )
        actual_delta_cny: Optional[float] = None
        balance_currency: Optional[str] = None
        if bal_before is not None and bal_after is not None and bal_before[0] == bal_after[0]:
            balance_currency = bal_before[0]
            raw_delta = bal_before[1] - bal_after[1]
            if raw_delta > 0:
                actual_delta_cny = round(
                    raw_delta if balance_currency == "CNY" else raw_delta * args.usd_to_cny, 6
                )

        cny_for_pricing = actual_delta_cny if (actual_delta_cny is not None and actual_delta_cny > 0) else est_cny
        cny_per_1k_tasks = cny_for_pricing / max(1, len(tasks)) * 1000.0

        row = metrics.to_dict()
        row.update(
            {
                "model": args.model,
                "num_tasks": len(tasks),
                "teacher_calls_used": 0,
                "teacher_tokens_used": 0,
                "wall_time_sec": suite_wall_sec,
                "sec_per_episode": round(avg_ep_latency, 2),
                "output_tokens_per_sec": round(tok_per_sec, 2),
                "api_usage": usage,
                "estimated_cost_cny": round(est_cny, 6),
                "actual_balance_delta_cny": actual_delta_cny,
                "balance_currency": balance_currency,
                "cost_cny_per_1k_tasks": round(cny_per_1k_tasks, 3),
                "pricing_basis_cny_per_1m": {
                    "cache_hit": args.price_cache_hit_cny_per_m,
                    "cache_miss": args.price_cache_miss_cny_per_m,
                    "output": args.price_output_cny_per_m,
                },
            }
        )
        rows.append(row)
        details_by_model[label] = [_episode_to_detail(e, task_fault_map) for e in eps]

        cost_tag = "实测" if actual_delta_cny else "估算"
        md_lines.append(
            f"| {label} | "
            f"{metrics.normal_task_success_rate * 100:.1f}% | "
            f"**{metrics.paired_fault_recovery_rate_all * 100:.1f}%** | "
            f"{metrics.paired_fault_recovery_rate_id * 100:.1f}% | "
            f"{metrics.paired_fault_recovery_rate_ood * 100:.1f}% | "
            f"{metrics.violation_write_attempt_rate * 100:.1f}% | "
            f"{metrics.avg_tool_calls_per_success:.1f} / {metrics.avg_tokens_per_success:.1f} | "
            f"{usage['prompt_tokens']:,} / {usage['completion_tokens']:,} | "
            f"{avg_ep_latency:.2f}s/ep | "
            f"¥{cny_for_pricing:.4f} ({cost_tag}, ¥{cny_per_1k_tasks:.2f}/1K) |"
        )

        for p in _select_representative_pairs(eps, task_fault_map):
            replays_md.append(f"## `{label}` — `{p[0].pair_group_id}` ({p[0].split})\n")
            replays_md.append(format_paired_trace_comparison(p[0], p[1]))

        with open(os.path.join(args.out_dir, "deepseek_api_metrics.json"), "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)
        with open(os.path.join(args.out_dir, "deepseek_api_episode_details.json"), "w", encoding="utf-8") as f:
            json.dump(details_by_model, f, ensure_ascii=False, indent=2)

    md_text = "\n".join(md_lines) + "\n"
    print("\n" + md_text)
    with open(os.path.join(args.out_dir, "deepseek_api_table.md"), "w", encoding="utf-8") as f:
        f.write(md_text)
    with open(os.path.join(args.out_dir, "deepseek_api_replays.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(replays_md))

    print("[OK] DeepSeek API baseline artifacts saved to:", args.out_dir)


if __name__ == "__main__":
    main()
