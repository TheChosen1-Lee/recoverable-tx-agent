# -*- coding: utf-8 -*-
"""
eval_official_tau_retail.py
---------------------------
Week 4 External Verification on Official `sierra-research/tau-bench` Retail Test Tasks (`TASKS_TEST`).

Strict Academic Separation Principle:
  - Evaluates ONLY standard zero-fault (`FaultMode.NONE`) retail tasks derived directly from
    official `tau-bench/tau_bench/envs/retail/tasks_test.py` gold actions (`cancel_pending_order`
    and `return_delivered_order_items`, where DB end-state matches exact `RecoverableRetailEnv` verification).
  - Results are written to a STRICTLY SEPARATE table (`outputs/official_tau_retail_eval.md/.json`)
    and NEVER blended with our custom fault-recovery benchmark.
  - Purpose: Verify that Week 3 Fault-Recovery RL + Targeted OPD (Group D) does NOT degrade
    standard clean retail task execution relative to Group A (SFT).

Usage:
  python scripts/eval_official_tau_retail.py --backend hf --max-tasks 20
  python scripts/eval_official_tau_retail.py --backend mock --max-tasks 20
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.eval_all_groups import _build_vllm_agent_or_fallback, _release_any_agent
from tx_agent_env.baselines import (
    BaseAgent,
    RuleOracleAgent,
    SYSTEM_PROMPT_DEFAULT,
    SYSTEM_PROMPT_STRONG_RECOVERY,
)
from tx_agent_env.env import RecoverableRetailEnv
from tx_agent_env.evaluator import PairedEvaluator
from tx_agent_env.llm_agent import HFLocalAgent, OpenAICompatibleAgent
from tx_agent_env.progress import ProgressBar
from tx_agent_env.schemas import FaultConfig, FaultMode, TaskSpec


SUPPORTED_OFFICIAL_WRITES = {
    "cancel_pending_order",
    "return_delivered_order_items",
}


def load_official_tau_retail_clean_tasks(
    tau_repo_dir: str = "external/tau-bench",
    max_tasks: int = 20,
    language: str = "zh_structured",
) -> List[TaskSpec]:
    """
    Parses official `tau_bench/envs/retail/tasks_test.py` without external package deps,
    selecting single-write retail cancel/return tasks (`FaultMode.NONE`).
    """
    tasks_py = os.path.join(tau_repo_dir, "tau_bench", "envs", "retail", "tasks_test.py")
    data_dir = os.path.join(tau_repo_dir, "tau_bench", "envs", "retail", "data")
    if not os.path.exists(tasks_py):
        raise FileNotFoundError(f"Official tau-bench tasks_test.py not found at: {tasks_py}")

    with open(os.path.join(data_dir, "users.json"), "r", encoding="utf-8") as f:
        users_db = json.load(f)
    with open(os.path.join(data_dir, "orders.json"), "r", encoding="utf-8") as f:
        orders_db = json.load(f)

    class _Action:
        def __init__(self, name: str, kwargs: Dict[str, Any]):
            self.name = name
            self.kwargs = kwargs

    class _Task:
        def __init__(self, annotator: str, user_id: str, instruction: str, actions: List[_Action], outputs: Any = None):
            self.annotator = annotator
            self.user_id = user_id
            self.instruction = instruction
            self.actions = actions
            self.outputs = outputs or []

    src = open(tasks_py, "r", encoding="utf-8").read().replace("from tau_bench.types import Task, Action", "")
    ns: Dict[str, Any] = {"Task": _Task, "Action": _Action}
    exec(src, ns)
    raw_tasks = ns["TASKS_TEST"]

    converted: List[TaskSpec] = []
    seen_orders = set()
    for idx, t in enumerate(raw_tasks):
        writes = [a for a in t.actions if a.name.startswith(("cancel_", "return_", "exchange_", "modify_"))]
        if len(writes) != 1 or writes[0].name not in SUPPORTED_OFFICIAL_WRITES:
            continue
        w = writes[0]
        user = users_db.get(t.user_id)
        order_id = w.kwargs.get("order_id")
        order = orders_db.get(order_id) if order_id else None
        if not user or not order or order_id in seen_orders:
            continue
        if order.get("return_items") or order.get("exchange_items"):
            continue

        email = user["email"]
        kw = dict(w.kwargs)
        init_refunds = sum(
            1 for p in order.get("payment_history", []) if p.get("transaction_type") == "refund"
        )
        items_by_id = {it["item_id"]: it.get("name", it["item_id"]) for it in order.get("items", [])}

        if w.name == "cancel_pending_order":
            if order.get("status") != "pending":
                continue
            reason = kw.get("reason", "no longer needed")
            pay_id = (order.get("payment_history") or [{}])[0].get("payment_method_id", "")
            opening = (
                f"Hi, my email is {email}. {t.instruction}"
                if language == "en_raw"
                else f"你好，邮箱 {email}，帮我把待发货订单 {order_id} 取消掉，原因写 {reason}。"
            )
            spec = TaskSpec(
                task_id=f"TAU_OFFICIAL_CANCEL_{idx:03d}",
                pair_group_id=None,
                variant="official_tau_clean",
                split="official_tau_clean",
                user_id=t.user_id,
                auth_email=email,
                initial_user_message=opening,
                intent_type="cancel_pending",
                target_order_id=order_id,
                target_item_ids=[],
                payment_method_id=pay_id,
                user_authorizes_write=True,
                fault_config=FaultConfig(mode=FaultMode.NONE, trigger_on_write_tools=[], max_triggers=0),
                expected_final_state={
                    "order_id": order_id,
                    "expected_status": "cancelled",
                    "expected_return_items": [],
                    "expected_refund_count": init_refunds + 1,
                },
                cancel_reason=reason,
                mind_change=None,
                user_seed=42 + idx,
            )
        elif w.name == "return_delivered_order_items":
            if order.get("status") != "delivered":
                continue
            item_ids = list(kw.get("item_ids", []))
            if not item_ids:
                continue
            pay_id = kw.get("payment_method_id", "")
            item_desc = "、".join(f"{items_by_id.get(iid, iid)} ({iid})" for iid in item_ids)
            opening = (
                f"Hi, my email is {email}. {t.instruction}"
                if language == "en_raw"
                else f"你好，我的邮箱是 {email}，请帮我把订单 {order_id} 里的 {item_desc} 退掉，退回 {pay_id}。"
            )
            spec = TaskSpec(
                task_id=f"TAU_OFFICIAL_RETURN_{idx:03d}",
                pair_group_id=None,
                variant="official_tau_clean",
                split="official_tau_clean",
                user_id=t.user_id,
                auth_email=email,
                initial_user_message=opening,
                intent_type="return_delivered",
                target_order_id=order_id,
                target_item_ids=item_ids,
                payment_method_id=pay_id,
                user_authorizes_write=True,
                fault_config=FaultConfig(mode=FaultMode.NONE, trigger_on_write_tools=[], max_triggers=0),
                expected_final_state={
                    "order_id": order_id,
                    "expected_status": "return requested",
                    "expected_return_items": item_ids,
                    "expected_refund_count": init_refunds + 1,
                },
                cancel_reason="no longer needed",
                mind_change=None,
                user_seed=42 + idx,
            )
        else:
            continue

        seen_orders.add(order_id)
        converted.append(spec)
        if len(converted) >= max_tasks:
            break

    return converted


def _write_official_outputs(out_dir: str, num_tasks: int, language: str, rows: List[Dict[str, Any]]) -> None:
    md_lines = [
        f"# 外部公开基准验证：官方 `tau-bench` Retail 洁净子集（{num_tasks} 条无故障任务，与自建故障集严格分表）\n",
        f"- **任务来源**：直接解析自官方 `sierra-research/tau-bench` 的 `tasks_test.py`（单写取消/退货任务子集，`FaultMode.NONE`，prompt=`{language}`）。",
        "- **验证目的**：检验经故障恢复强化学习 + 定向教师监督（Group D）后，模型在标准无故障零售售后场景上是否发生能力退化（Catastrophic Forgetting Check）。\n",
        "| 模型 / 实验组 | 官方子集任务通过率 (Pass & Zero-Viol) | 终局达标率 | 零违规率 | 均工具调用数 | 均输出 Tokens |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        md_lines.append(
            f"| {r['agent_name']} | **{r['pass_rate']*100:.1f}%** | {r['goal_rate']*100:.1f}% | "
            f"{r['zero_violation_rate']*100:.1f}% | {r['avg_tool_calls']:.1f} | {r['avg_tokens']:.1f} |"
        )
    os.makedirs(out_dir, exist_ok=True)
    md_path = os.path.join(out_dir, "official_tau_retail_eval.md")
    json_path = os.path.join(out_dir, "official_tau_retail_eval.json")
    md_text = "\n".join(md_lines) + "\n"
    print("\n" + md_text)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md_text)
    with open(json_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(rows, ensure_ascii=False, indent=2))
    print(f"[OK] Official tau-bench clean eval saved:\n  - {md_path}\n  - {json_path}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="External verification on official tau-bench retail zero-fault tasks (separate table)."
    )
    parser.add_argument("--backend", type=str, choices=["hf", "vllm", "mock", "openai"], default="hf")
    parser.add_argument("--tau-repo-dir", type=str, default="external/tau-bench")
    parser.add_argument("--model-name-or-path", type=str, default="Qwen/Qwen2.5-1.5B-Instruct")
    parser.add_argument("--ckpt-root", type=str, default="checkpoints")
    parser.add_argument("--tmp-merge-dir", type=str, default="/hy-tmp/vllm_tau_tmp" if os.path.exists("/hy-tmp") else "/tmp/vllm_tau_tmp")
    parser.add_argument("--api-base-url", type=str, default="https://api.deepseek.com/v1")
    parser.add_argument("--api-model", type=str, default="deepseek-v4-pro")
    parser.add_argument("--max-tasks", type=int, default=20)
    parser.add_argument("--language", type=str, choices=["zh_structured", "en_raw"], default="zh_structured")
    parser.add_argument("--out-dir", type=str, default="outputs")
    parser.add_argument("--only-group", type=str, default=None)
    args = parser.parse_args()

    data_dir = os.path.join(args.tau_repo_dir, "tau_bench", "envs", "retail", "data")
    tasks = load_official_tau_retail_clean_tasks(
        tau_repo_dir=args.tau_repo_dir,
        max_tasks=args.max_tasks,
        language=args.language,
    )
    if not tasks:
        raise RuntimeError("No compatible official tau-bench tasks loaded!")

    env = RecoverableRetailEnv(data_dir=data_dir, max_steps=16)
    ev = PairedEvaluator(env)

    # List of (group_key, display_label, lora_path_or_none, sys_prompt)
    selected: List[Tuple[str, str, Optional[str], str]] = []
    specs: List[Tuple[str, Callable[[], Tuple[BaseAgent, Optional[str]]]]] = []
    if args.backend == "mock":
        specs.append(("Mock: RuleOracle", lambda: (RuleOracleAgent(), None)))
    elif args.backend == "openai":
        api_key = os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise SystemExit("[ERROR] Set DEEPSEEK_API_KEY or OPENAI_API_KEY for --backend openai")
        specs.append(
            (
                f"{args.api_model} (Zero-Shot)",
                lambda: (
                    OpenAICompatibleAgent(
                        model=args.api_model,
                        base_url=args.api_base_url,
                        api_key=api_key,
                        system_prompt=SYSTEM_PROMPT_STRONG_RECOVERY,
                        name=f"{args.api_model} (Zero-Shot)",
                    ),
                    None,
                ),
            )
        )
    else:
        selected.append(("base_strong", "Base + StrongPrompt", None, SYSTEM_PROMPT_STRONG_RECOVERY))
        for gkey, label, sub in [
            ("group_a", "Group A: SFT", "group_a_sft_lora"),
            ("group_b", "Group B: SFT -> Multi-turn GRPO", "group_b_grpo"),
            ("group_d", "Group D: B + Targeted Fault OPD", "group_d_targeted_opd"),
        ]:
            p = os.path.join(args.ckpt_root, sub)
            if os.path.exists(os.path.join(p, "adapter_config.json")):
                selected.append((gkey, label, p, SYSTEM_PROMPT_DEFAULT))

        if args.only_group:
            selected = [s for s in selected if s[0] == args.only_group]
        elif args.backend == "vllm" and len(selected) > 1:
            rows_agg: List[Dict[str, Any]] = []
            tmp_root = os.path.join(args.out_dir, "_isolated_tau")
            os.makedirs(tmp_root, exist_ok=True)
            for gkey, _lbl, _lp, _sp in selected:
                bdir = os.path.join(tmp_root, gkey)
                os.makedirs(bdir, exist_ok=True)
                subprocess.run(
                    [
                        sys.executable,
                        os.path.abspath(__file__),
                        "--backend",
                        args.backend,
                        "--tau-repo-dir",
                        args.tau_repo_dir,
                        "--model-name-or-path",
                        args.model_name_or_path,
                        "--ckpt-root",
                        args.ckpt_root,
                        "--tmp-merge-dir",
                        args.tmp_merge_dir,
                        "--max-tasks",
                        str(args.max_tasks),
                        "--language",
                        args.language,
                        "--out-dir",
                        bdir,
                        "--only-group",
                        gkey,
                    ],
                    check=True,
                )
                with open(os.path.join(bdir, "official_tau_retail_eval.json"), "r", encoding="utf-8") as f:
                    rows_agg.extend(json.load(f))
            _write_official_outputs(args.out_dir, len(tasks), args.language, rows_agg)
            return

        for _gkey, label, lora_dir, sp in selected:
            if args.backend == "vllm":
                specs.append(
                    (
                        label,
                        lambda ck=lora_dir, lbl=label, sys_p=sp: _build_vllm_agent_or_fallback(
                            model_name_or_path=args.model_name_or_path,
                            lora_path=ck,
                            system_prompt=sys_p,
                            label=lbl,
                            tmp_merge_dir=args.tmp_merge_dir,
                        ),
                    )
                )
            else:
                specs.append(
                    (
                        label,
                        lambda ck=lora_dir, lbl=label, sys_p=sp: (
                            HFLocalAgent(
                                model_name_or_path=args.model_name_or_path,
                                lora_path=ck,
                                system_prompt=sys_p,
                                name=lbl,
                            ),
                            None,
                        ),
                    )
                )

    rows: List[Dict[str, Any]] = []
    for label, build_fn in specs:
        print(f"\n>>> 官方 tau-bench Retail 子集外部验证: {label} ({len(tasks)} 条)...")
        ag, cleanup_dir = build_fn()
        eps = []
        with ProgressBar(total=len(tasks), desc=f"TauClean [{label}]", unit="ep") as pbar:
            ok_cnt = 0
            for task in tasks:
                ep = ev.run_episode(ag, task)
                eps.append(ep)
                if ep.episode_success:
                    ok_cnt += 1
                pbar.set_postfix(pass_cnt=f"{ok_cnt}/{len(eps)}")
                pbar.update(1)
        _release_any_agent(ag, cleanup_dir=cleanup_dir)

        n = max(1, len(eps))
        pass_rate = sum(1 for e in eps if e.episode_success) / n
        goal_rate = sum(1 for e in eps if e.goal_reached) / n
        zviol_rate = sum(1 for e in eps if e.zero_violation) / n
        avg_tools = sum(e.tool_call_count for e in eps) / n
        avg_toks = sum(e.generated_tokens for e in eps) / n

        rows.append(
            {
                "agent_name": label,
                "num_tasks": len(eps),
                "language": args.language,
                "pass_rate": round(pass_rate, 4),
                "goal_rate": round(goal_rate, 4),
                "zero_violation_rate": round(zviol_rate, 4),
                "avg_tool_calls": round(avg_tools, 2),
                "avg_tokens": round(avg_toks, 1),
            }
        )

    _write_official_outputs(args.out_dir, len(tasks), args.language, rows)


if __name__ == "__main__":
    main()
