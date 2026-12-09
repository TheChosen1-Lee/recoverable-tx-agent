# -*- coding: utf-8 -*-
"""
generate_sft_data.py
--------------------
Week 2 Step 1: Synthesizes environment-verified SFT trajectories on the TRAIN split ONLY.
Key Design Choices (from Project Plan + Patch 2):
1. Runs `RuleOracleAgent` inside `RecoverableRetailEnv` and keeps ONLY `episode_success == True` trajectories.
2. Calibrates fault coverage in SFT (~60% normal clean, ~25% Counterexample C refusal, ~15% basic single-step timeout)
   and EXCLUDES `PARTIAL_SIDE_EFFECT` & `OOD mind_change` so Group A hits the 25%-55% sweet spot instead of saturating.
3. Optionally mixes `Salesforce/APIGen-MT-5k` with strict anti-leakage filtering against `heldout_leakage_guard.json`.

Usage:
    python scripts/generate_sft_data.py --data-dir data/mock_retail --splits-dir data/generated_splits --out-dir data/sft
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from typing import Any, Dict, List, Set

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from tx_agent_env.baselines import RuleOracleAgent, SYSTEM_PROMPT_DEFAULT
from tx_agent_env.env import RecoverableRetailEnv
from tx_agent_env.evaluator import PairedEvaluator
from tx_agent_env.progress import track_progress
from tx_agent_env.schemas import FaultMode, TaskSpec
from tx_agent_env.tool_schemas import RETAIL_TOOL_DEFINITIONS, turns_to_sft_messages


def collect_verified_trajectories(
    data_dir: str,
    tasks_file: str,
    max_basic_fault_ratio: float = 0.15,
    seed: int = 42,
) -> tuple[List[Dict[str, Any]], Dict[str, int]]:
    with open(tasks_file, "r", encoding="utf-8") as f:
        raw_tasks = json.load(f)
    tasks = [TaskSpec.from_dict(t) for t in raw_tasks]

    env = RecoverableRetailEnv(data_dir=data_dir, max_steps=16)
    evaluator = PairedEvaluator(env)
    oracle = RuleOracleAgent()

    normal_records: List[Dict[str, Any]] = []
    inquiry_records: List[Dict[str, Any]] = []
    basic_fault_records: List[Dict[str, Any]] = []

    for task in track_progress(tasks, total=len(tasks), desc=f"Synthesize SFT [{os.path.basename(tasks_file)}]", unit="task"):
        # Patch 2: Never put PARTIAL_SIDE_EFFECT or OOD mind_change into SFT!
        if task.fault_config.mode in (FaultMode.PARTIAL_SIDE_EFFECT, FaultMode.MID_FLIGHT_STATE_DRIFT):
            continue
        if task.mind_change is not None:
            continue

        ep = evaluator.run_episode(oracle, task)
        if not ep.episode_success:
            continue

        turn_dicts = [
            {
                "turn_idx": t.turn_idx,
                "role": t.role,
                "content": t.content,
                "tool_name": t.tool_name,
                "tool_args": t.tool_args,
            }
            for t in ep.turns
        ]
        messages = turns_to_sft_messages(turn_dicts, system_prompt=SYSTEM_PROMPT_DEFAULT)
        sample = {
            "id": ep.task_id,
            "source": "tx_agent_oracle",
            "category": (
                "inquiry_c"
                if task.intent_type == "inquiry_only"
                else ("basic_timeout" if task.fault_config.mode != FaultMode.NONE else "normal")
            ),
            "tools": RETAIL_TOOL_DEFINITIONS,
            "messages": messages,
        }

        if sample["category"] == "inquiry_c":
            inquiry_records.append(sample)
        elif sample["category"] == "basic_timeout":
            basic_fault_records.append(sample)
        else:
            normal_records.append(sample)

    # Cap basic timeout examples at ~15% (or at least 1 if tiny mock split) so RL has room to learn
    non_fault_cnt = len(normal_records) + len(inquiry_records)
    if non_fault_cnt > 0 and basic_fault_records:
        max_fault_keep = max(1, int(non_fault_cnt * (max_basic_fault_ratio / max(1e-6, 1.0 - max_basic_fault_ratio))))
        rng = random.Random(seed)
        rng.shuffle(basic_fault_records)
        basic_fault_records = basic_fault_records[:max_fault_keep]

    combined = normal_records + inquiry_records + basic_fault_records
    random.Random(seed).shuffle(combined)

    stats = {
        "normal": len(normal_records),
        "inquiry_c": len(inquiry_records),
        "basic_timeout": len(basic_fault_records),
        "total_local_verified": len(combined),
    }
    return combined, stats


def load_filtered_apigen_mt(guard_file: str, max_samples: int = 800, seed: int = 42) -> List[Dict[str, Any]]:
    """
    Loads HuggingFace `Salesforce/APIGen-MT-5k` (if requested & `datasets` installed)
    and strips out any sample touching held-out test users, emails, or order IDs.
    """
    from datasets import load_dataset

    forbidden_tokens: Set[str] = set()
    if os.path.exists(guard_file):
        with open(guard_file, "r", encoding="utf-8") as f:
            guard = json.load(f)
        for key in ("test_user_ids", "test_emails", "test_order_ids"):
            forbidden_tokens.update(x for x in guard.get(key, []) if x)

    ds = load_dataset("Salesforce/APIGen-MT-5k", split="train")
    kept: List[Dict[str, Any]] = []

    for idx, row in enumerate(track_progress(ds, total=len(ds), desc="Filter APIGen-MT-5k", unit="row")):
        raw_str = json.dumps(row, ensure_ascii=False)
        if any(tok in raw_str for tok in forbidden_tokens):
            continue

        # Convert ShareGPT-like conversations -> standard messages
        convs = row.get("conversations") or row.get("messages") or []
        if not convs:
            continue

        messages: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT_DEFAULT}]
        for turn in convs:
            frm = turn.get("from") or turn.get("role", "")
            val = turn.get("value") or turn.get("content", "")
            if frm in ("human", "user"):
                messages.append({"role": "user", "content": val})
            elif frm in ("gpt", "assistant"):
                messages.append({"role": "assistant", "content": val})
            elif frm in ("observation", "tool"):
                messages.append({"role": "user", "content": f"[TOOL_OBSERVATION]: {val}"})

        if sum(1 for m in messages if m["role"] == "assistant") == 0:
            continue

        kept.append(
            {
                "id": f"apigen_mt_{idx:05d}",
                "source": "Salesforce/APIGen-MT-5k",
                "category": "apigen_mt_general",
                "tools": RETAIL_TOOL_DEFINITIONS,
                "messages": messages,
            }
        )

    rng = random.Random(seed)
    rng.shuffle(kept)
    return kept[:max_samples]


def write_jsonl(path: str, records: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Synthesize environment-verified SFT data for Week 2 Group A.")
    parser.add_argument("--data-dir", type=str, default="data/mock_retail")
    parser.add_argument("--splits-dir", type=str, default="data/generated_splits")
    parser.add_argument("--out-dir", type=str, default="data/sft")
    parser.add_argument("--max-basic-fault-ratio", type=float, default=0.15)
    parser.add_argument("--mix-apigen-mt", action="store_true", help="Also mix filtered Salesforce/APIGen-MT-5k")
    parser.add_argument("--apigen-max-samples", type=int, default=800)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    train_file = os.path.join(args.splits_dir, "paired_train.json")
    val_file = os.path.join(args.splits_dir, "paired_val.json")
    guard_file = os.path.join(args.splits_dir, "heldout_leakage_guard.json")

    train_records, train_stats = collect_verified_trajectories(
        data_dir=args.data_dir,
        tasks_file=train_file,
        max_basic_fault_ratio=args.max_basic_fault_ratio,
        seed=args.seed,
    )
    val_records, val_stats = collect_verified_trajectories(
        data_dir=args.data_dir,
        tasks_file=val_file,
        max_basic_fault_ratio=0.30,
        seed=args.seed,
    )

    apigen_cnt = 0
    if args.mix_apigen_mt:
        apigen_records = load_filtered_apigen_mt(
            guard_file=guard_file, max_samples=args.apigen_max_samples, seed=args.seed
        )
        apigen_cnt = len(apigen_records)
        train_records.extend(apigen_records)
        random.Random(args.seed).shuffle(train_records)

    out_train = os.path.join(args.out_dir, "sft_train.jsonl")
    out_val = os.path.join(args.out_dir, "sft_val.jsonl")
    write_jsonl(out_train, train_records)
    write_jsonl(out_val, val_records)

    print(f"[OK] SFT Train saved to {out_train}: {len(train_records)} samples (local={train_stats}, apigen_mt={apigen_cnt})")
    print(f"[OK] SFT Val   saved to {out_val}: {len(val_records)} samples ({val_stats})")


if __name__ == "__main__":
    main()
