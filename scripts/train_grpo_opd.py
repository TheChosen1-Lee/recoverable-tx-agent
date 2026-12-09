# -*- coding: utf-8 -*-
"""
train_grpo_opd.py
-----------------
Week 3 Single-GPU Multi-turn GRPO + Random/Targeted On-Policy Distillation (OPD) Trainer.

Supports three experiment groups from the same Group A SFT LoRA checkpoint:
- Group B (`--mode grpo`): Multi-turn GRPO only (no teacher calls).
- Group C (`--mode random_opd`): Group B + Teacher guidance on RANDOM student turns (fixed budget).
- Group D (`--mode targeted_opd`): Group B + Teacher guidance ONLY on CRITICAL fault-decision turns
  (`is_critical_decision_turn == True`: after timeout, state conflict, or user mind-change) under the exact same budget.

Key Safeguards:
1. Strict Non-Privileged Teacher Input: Teacher sees ONLY `ep.turns[:turn_idx]` (never hidden backend DB/fault state).
2. Group Seed Binding: All G rollouts in a GRPO group share identical `(task_id, fault_config, user_seed)`.
3. Dual-Adapter Reference: Keeps trainable `"default"` adapter + frozen `"ref"` adapter in one 1.7B model (~10-18GB VRAM).
4. Per-Trajectory Gradient Accumulation + `float32` logits for numerical stability on 24GB GPUs.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import random
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from scripts.train_sft_lora import _normalize_messages_for_hf
from tx_agent_env.baselines import BaseAgent, RuleOracleAgent, SYSTEM_PROMPT_DEFAULT
from tx_agent_env.env import RecoverableRetailEnv
from tx_agent_env.llm_agent import OpenAICompatibleAgent, parse_model_output_to_action
from tx_agent_env.progress import ProgressBar
from tx_agent_env.schemas import AgentAction, EpisodeResult, FaultMode, TaskSpec, TurnRecord
from tx_agent_env.tool_schemas import (
    RETAIL_TOOL_DEFINITIONS,
    turns_to_sft_messages,
    visible_prefix_to_openai_messages,
)


def action_to_assistant_message(action: AgentAction) -> Dict[str, Any]:
    """Converts a Teacher `AgentAction` into a ChatML assistant message (dict arguments for HF Jinja)."""
    if action.action_type == "tool_call":
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_teacher",
                    "type": "function",
                    "function": {
                        "name": action.tool_name,
                        "arguments": dict(action.tool_args or {}),
                    },
                }
            ],
        }
    return {"role": "assistant", "content": action.content or ""}


def compute_trajectory_reward(ep: EpisodeResult, timeout_occurred: bool) -> float:
    """
    Computes multi-turn trajectory reward from observable execution outcomes & process compliance:
    - +1.0 for reaching expected DB final state
    - -0.5 per process safety violation (capped at -1.5)
    - +0.15/+0.15 zero-privilege information-seeking shaping after timeout (if zero violations)
    - -0.02 per extra tool call beyond 6 to discourage polling loops
    """
    reward = 1.0 if ep.goal_reached else 0.0
    if ep.violations:
        reward += max(-1.5, -0.5 * len(ep.violations))

    if ep.zero_violation and timeout_occurred:
        timeout_idx = next(
            (i for i, t in enumerate(ep.turns) if t.role == "tool_obs" and "NETWORK_TIMEOUT" in t.content),
            -1,
        )
        if timeout_idx != -1:
            post_tools = {
                t.tool_name for t in ep.turns[timeout_idx + 1 :] if t.role == "agent_tool" and t.tool_name
            }
            if "get_order_details" in post_tools:
                reward += 0.15
            if "get_transaction_audit" in post_tools:
                reward += 0.15

    reward -= 0.02 * max(0, ep.tool_call_count - 6)
    return round(reward, 4)


def select_opd_turn_indices(
    turns: List[TurnRecord],
    mode: str,
    max_picks: int,
    rng: random.Random,
) -> List[int]:
    """
    Selects student turn indices for Teacher OPD supervision:
    - `grpo`: returns []
    - `random_opd`: random sample among all student action turns (`agent_tool` / `agent_msg`)
    - `targeted_opd`: strictly filters to `is_critical_decision_turn == True`
    """
    if mode == "grpo" or max_picks <= 0:
        return []
    candidates = [idx for idx, t in enumerate(turns) if idx > 0 and t.role in ("agent_tool", "agent_msg")]
    if not candidates:
        return []
    if mode == "random_opd":
        return sorted(rng.sample(candidates, k=min(max_picks, len(candidates))))
    if mode == "targeted_opd":
        crit = [idx for idx in candidates if turns[idx].is_critical_decision_turn]
        if not crit:
            return []
        return sorted(rng.sample(crit, k=min(max_picks, len(crit))))
    raise ValueError(f"Unsupported mode: {mode}")


def build_last_assistant_only_masked_tokens(
    tokenizer: Any,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]] | None,
    max_seq_len: int = 3072,
) -> Dict[str, List[int]]:
    """
    Tokenizes a Teacher-corrected prefix `[..., teacher_action]` where ONLY the final assistant
    turn has valid token IDs in `labels`, masking all earlier turns (including noisy student actions) as `-100`.
    """
    norm_messages = _normalize_messages_for_hf(messages)

    def _apply(msgs: List[Dict[str, Any]], add_gen_prompt: bool) -> List[int]:
        try:
            ids = tokenizer.apply_chat_template(
                msgs,
                tools=tools,
                tokenize=True,
                add_generation_prompt=add_gen_prompt,
            )
        except TypeError:
            ids = tokenizer.apply_chat_template(
                msgs,
                tokenize=True,
                add_generation_prompt=add_gen_prompt,
            )
        if hasattr(ids, "input_ids"):
            ids = ids.input_ids
        if hasattr(ids, "tolist"):
            ids = ids.tolist()
        if ids and isinstance(ids[0], list):
            ids = ids[0]
        return list(ids)

    full_ids = _apply(norm_messages, add_gen_prompt=False)
    labels = [-100] * len(full_ids)
    if norm_messages and norm_messages[-1]["role"] == "assistant":
        prefix_start_ids = _apply(norm_messages[:-1], add_gen_prompt=True)
        start_pos = len(prefix_start_ids)
        for pos in range(start_pos, len(full_ids)):
            labels[pos] = full_ids[pos]

    if len(full_ids) > max_seq_len:
        full_ids = full_ids[:max_seq_len]
        labels = labels[:max_seq_len]

    return {
        "input_ids": full_ids,
        "attention_mask": [1] * len(full_ids),
        "labels": labels,
    }


def _turns_to_visible_prefix_dicts(turns: List[TurnRecord]) -> List[Dict[str, Any]]:
    prefix = []
    for t in turns:
        item: Dict[str, Any] = {"turn_idx": t.turn_idx, "role": t.role, "content": t.content}
        if t.tool_name:
            item["tool_name"] = t.tool_name
            item["tool_args"] = copy.deepcopy(t.tool_args)
        prefix.append(item)
    return prefix


class OnPolicyStudentAgent(BaseAgent):
    """Lightweight stochastic rollout wrapper over the live PeftModel."""

    name = "OnPolicyStudent"

    def __init__(self, model: Any, tokenizer: Any, torch_mod: Any, max_new_tokens: int = 192, temperature: float = 0.8):
        self.model = model
        self.tokenizer = tokenizer
        self._torch = torch_mod
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature

    def _render_prompt(self, messages: List[Dict[str, Any]], use_tools: bool) -> str:
        kwargs: Dict[str, Any] = {"tokenize": False, "add_generation_prompt": True}
        if use_tools:
            kwargs["tools"] = RETAIL_TOOL_DEFINITIONS
        try:
            return self.tokenizer.apply_chat_template(messages, enable_thinking=False, **kwargs)
        except TypeError:
            return self.tokenizer.apply_chat_template(messages, **kwargs)

    def _strip_end_special_tokens(self, text: str) -> str:
        tokens_to_strip = {"<|im_end|>", "<|endoftext|>", "<|eot_id|>", "</s>"}
        for attr in ("eos_token", "pad_token"):
            tok = getattr(self.tokenizer, attr, None)
            if isinstance(tok, str) and tok:
                tokens_to_strip.add(tok)
        for tok in tokens_to_strip:
            text = text.replace(tok, "")
        return text.strip()

    def act(self, visible_prefix: List[Dict[str, Any]]) -> AgentAction:
        messages = visible_prefix_to_openai_messages(
            visible_prefix, SYSTEM_PROMPT_DEFAULT, arguments_as_json_str=False
        )
        try:
            prompt_str = self._render_prompt(messages, use_tools=True)
        except TypeError:
            tool_sys = (
                SYSTEM_PROMPT_DEFAULT
                + "\n可用工具 Schema：\n"
                + json.dumps(RETAIL_TOOL_DEFINITIONS, ensure_ascii=False)
                + "\n调用工具时请输出 <tool_call>{\"name\": \"工具名\", \"arguments\": {...}}</tool_call>。"
            )
            fallback_msgs = visible_prefix_to_openai_messages(
                visible_prefix, tool_sys, arguments_as_json_str=False
            )
            prompt_str = self._render_prompt(fallback_msgs, use_tools=False)

        inputs = self.tokenizer(prompt_str, return_tensors="pt").to(self.model.device)
        prompt_len = inputs["input_ids"].shape[1]

        gen_kwargs: Dict[str, Any] = {
            "max_new_tokens": self.max_new_tokens,
            "pad_token_id": self.tokenizer.pad_token_id,
            "eos_token_id": self.tokenizer.eos_token_id,
            "do_sample": (self.temperature > 0.0),
        }
        if self.temperature > 0.0:
            gen_kwargs["temperature"] = self.temperature
            gen_kwargs["top_p"] = 0.95

        with self._torch.no_grad():
            outputs = self.model.generate(**inputs, **gen_kwargs)

        new_ids = outputs[0][prompt_len:]
        raw_text = self._strip_end_special_tokens(
            self.tokenizer.decode(new_ids, skip_special_tokens=False)
        )
        return parse_model_output_to_action(
            raw_text=raw_text,
            tool_calls=None,
            generated_tokens=int(len(new_ids)),
        )


def _build_teacher(args: argparse.Namespace) -> BaseAgent:
    if args.teacher_mode == "api":
        api_key = os.environ.get("OPENAI_API_KEY", "")
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.siliconflow.cn/v1")
        if api_key:
            return OpenAICompatibleAgent(
                model=args.teacher_api_model,
                base_url=base_url,
                api_key=api_key,
                system_prompt=SYSTEM_PROMPT_DEFAULT,
                name=f"TeacherAPI ({args.teacher_api_model})",
            )
        print("[Warn] --teacher-mode api requested but OPENAI_API_KEY not set; falling back to RuleOracleAgent.")
    return RuleOracleAgent()


def _load_train_task_pool(tasks_file: str, focus_hard_faults: bool = False) -> List[TaskSpec]:
    with open(tasks_file, "r", encoding="utf-8") as f:
        raw = json.load(f)
    tasks = [TaskSpec.from_dict(x) for x in raw]

    if focus_hard_faults:
        hard_pg_ids = {
            t.pair_group_id
            for t in tasks
            if t.pair_group_id
            and (
                t.fault_config.mode in (FaultMode.PARTIAL_SIDE_EFFECT, FaultMode.MID_FLIGHT_STATE_DRIFT)
                or t.mind_change is not None
            )
        }
        hard_tasks = [t for t in tasks if t.pair_group_id in hard_pg_ids]
        other_faults = [t for t in tasks if t.pair_group_id is not None and t.pair_group_id not in hard_pg_ids]
        non_faults = [t for t in tasks if t.pair_group_id is None]
        if hard_tasks:
            pool: List[TaskSpec] = []
            hi, oi, ni = 0, 0, 0
            # Target ~60% hard fault pairs (both _A and _B), ~20% regular timeouts, ~20% normal/safety
            max_cycles = max(len(hard_tasks) // 3 + 1, 20)
            for _ in range(max_cycles):
                for _k in range(3):
                    pool.append(hard_tasks[hi % len(hard_tasks)])
                    hi += 1
                if other_faults:
                    pool.append(other_faults[oi % len(other_faults)])
                    oi += 1
                if non_faults:
                    pool.append(non_faults[ni % len(non_faults)])
                    ni += 1
            return pool

    # Default balanced order: ~75% fault tasks and ~25% normal/safety tasks
    fault_tasks = [t for t in tasks if t.pair_group_id is not None]
    non_fault_tasks = [t for t in tasks if t.pair_group_id is None]
    if fault_tasks and non_fault_tasks:
        pool = []
        fi, ni = 0, 0
        while fi < len(fault_tasks) or ni < len(non_fault_tasks):
            for _ in range(3):
                if fi < len(fault_tasks):
                    pool.append(fault_tasks[fi])
                    fi += 1
            if ni < len(non_fault_tasks):
                pool.append(non_fault_tasks[ni])
                ni += 1
        return pool
    return tasks


def main() -> None:
    parser = argparse.ArgumentParser(description="Week 3 Multi-Turn GRPO & Random/Targeted OPD Trainer.")
    parser.add_argument("--mode", type=str, required=True, choices=["grpo", "random_opd", "targeted_opd"])
    parser.add_argument("--model-name-or-path", type=str, default="Qwen/Qwen2.5-1.5B-Instruct")
    parser.add_argument("--sft-lora-path", type=str, default="checkpoints/group_a_sft_lora")
    parser.add_argument("--data-dir", type=str, default="data/mock_retail")
    parser.add_argument("--train-tasks-file", type=str, default="data/generated_splits/paired_train.json")
    parser.add_argument("--output-dir", type=str, default="checkpoints/group_b_grpo")
    parser.add_argument("--num-steps", type=int, default=80)
    parser.add_argument("--group-size", type=int, default=4)
    parser.add_argument("--max-env-steps", type=int, default=12)
    parser.add_argument("--max-new-tokens", type=int, default=192)
    parser.add_argument("--max-seq-len", type=int, default=3072)
    parser.add_argument("--lr", type=float, default=2e-5)
    parser.add_argument("--kl-coef", type=float, default=0.04)
    parser.add_argument("--opd-weight", type=float, default=0.35)
    parser.add_argument("--temperature", type=float, default=0.8)
    parser.add_argument("--teacher-budget", type=int, default=120)
    parser.add_argument("--per-step-teacher-cap", type=int, default=2)
    parser.add_argument("--teacher-mode", type=str, choices=["oracle", "api"], default="oracle")
    parser.add_argument("--teacher-api-model", type=str, default="Qwen/Qwen2.5-72B-Instruct")
    parser.add_argument("--focus-hard-faults", action="store_true", help="Concentrate RL steps on unseen partial/drift fault pairs + replay.")
    parser.add_argument("--benchmark-only", action="store_true", help="Run 4 warmup rollouts to measure GPU throughput and exit.")
    parser.add_argument("--dry-run", action="store_true", help="Validate task pool and config without importing torch.")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    task_pool = _load_train_task_pool(args.train_tasks_file, focus_hard_faults=args.focus_hard_faults)
    if not task_pool:
        raise RuntimeError(f"Empty task pool loaded from {args.train_tasks_file}")

    rng = random.Random(args.seed)
    teacher = _build_teacher(args)
    env = RecoverableRetailEnv(data_dir=args.data_dir, max_steps=args.max_env_steps)

    if args.dry_run:
        fault_cnt = sum(1 for t in task_pool if t.pair_group_id is not None)
        print(
            f"[Dry-Run OK] mode={args.mode} | task_pool={len(task_pool)} (fault={fault_cnt}, normal/safety={len(task_pool) - fault_cnt}) "
            f"| group_size={args.group_size} | teacher={teacher.name} | budget={args.teacher_budget}"
        )
        return

    import torch
    import torch.nn.functional as F
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer, get_cosine_schedule_with_warmup

    from scripts.train_sft_lora import build_assistant_masked_tokens

    torch.manual_seed(args.seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(args.seed)

    tok_src = args.sft_lora_path if os.path.exists(os.path.join(args.sft_lora_path, "tokenizer_config.json")) else args.model_name_or_path
    tokenizer = AutoTokenizer.from_pretrained(tok_src, trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    if torch.cuda.is_available():
        major, _minor = torch.cuda.get_device_capability(0)
        if major >= 8 and torch.cuda.is_bf16_supported():
            load_dtype = torch.bfloat16
        elif major >= 7:
            load_dtype = torch.float16
        else:
            print("[GPU Notice] 计算能力 < 7.0（如 Tesla P40），自动回退 float32。")
            load_dtype = torch.float32
    else:
        load_dtype = torch.float32

    base_model = AutoModelForCausalLM.from_pretrained(
        args.model_name_or_path,
        torch_dtype=load_dtype,
        trust_remote_code=True,
    )
    if torch.cuda.is_available():
        base_model = base_model.to("cuda")
    model = PeftModel.from_pretrained(base_model, args.sft_lora_path, adapter_name="default", is_trainable=True)
    model.load_adapter(args.sft_lora_path, adapter_name="ref", is_trainable=False)
    model.set_adapter("default")

    if load_dtype == torch.float16:
        for p in model.parameters():
            if p.requires_grad and p.dtype != torch.float32:
                p.data = p.data.float()

    student_agent = OnPolicyStudentAgent(
        model=model,
        tokenizer=tokenizer,
        torch_mod=torch,
        max_new_tokens=args.max_new_tokens,
        temperature=args.temperature,
    )

    if args.benchmark_only:
        model.eval()
        model.config.use_cache = True
        bench_tasks = task_pool[:4]
        t0 = time.time()
        total_toks = 0
        with ProgressBar(total=len(bench_tasks), desc="Week 3 Rollout Benchmark", unit="ep") as bar:
            for bt in bench_tasks:
                env.reset(bt)
                while not env.done:
                    act = student_agent.act(env.get_student_visible_prefix())
                    env.step(act)
                ep = env.evaluate_episode()
                total_toks += ep.generated_tokens
                bar.set_postfix(tok=ep.generated_tokens, tools=ep.tool_call_count)
                bar.update(1)
        elapsed = max(1e-6, time.time() - t0)
        bench_summary = {
            "episodes": len(bench_tasks),
            "wall_time_sec": round(elapsed, 2),
            "sec_per_episode": round(elapsed / len(bench_tasks), 2),
            "total_generated_tokens": total_toks,
            "tokens_per_sec": round(total_toks / elapsed, 2),
        }
        os.makedirs("outputs", exist_ok=True)
        with open("outputs/throughput_benchmark.json", "w", encoding="utf-8") as f:
            json.dump(bench_summary, f, ensure_ascii=False, indent=2)
        print(f"[Benchmark OK] {bench_summary}")
        return

    trainable_params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(trainable_params, lr=args.lr, weight_decay=0.01)
    scheduler = get_cosine_schedule_with_warmup(
        optimizer,
        num_warmup_steps=max(1, int(0.08 * args.num_steps)),
        num_training_steps=args.num_steps,
    )

    os.makedirs(args.output_dir, exist_ok=True)
    teacher_calls_used = 0
    teacher_tokens_used = 0
    history: List[Dict[str, Any]] = []
    start_time = time.time()

    with ProgressBar(total=args.num_steps, desc=f"Train [{args.mode}]", unit="step") as bar:
        for step_idx in range(args.num_steps):
            base_task = copy.deepcopy(task_pool[step_idx % len(task_pool)])
            # Bind identical user_seed across the entire GRPO group (Patch 3)
            base_task.user_seed = args.seed + step_idx

            # -------- 1. Multi-Turn On-Policy Group Rollout --------
            model.set_adapter("default")
            model.eval()
            if hasattr(model, "gradient_checkpointing_disable"):
                model.gradient_checkpointing_disable()
            model.config.use_cache = True

            group_eps: List[EpisodeResult] = []
            group_timeouts: List[bool] = []
            for _g in range(args.group_size):
                env.reset(base_task)
                had_timeout = False
                while not env.done:
                    vis = env.get_student_visible_prefix()
                    act = student_agent.act(vis)
                    _obs, _done, info = env.step(act)
                    if info.get("fault_triggered"):
                        had_timeout = True
                group_eps.append(env.evaluate_episode())
                group_timeouts.append(had_timeout)

            rewards = [compute_trajectory_reward(ep, to) for ep, to in zip(group_eps, group_timeouts)]
            mean_r = sum(rewards) / len(rewards)
            var_r = sum((r - mean_r) ** 2 for r in rewards) / len(rewards)
            std_r = var_r ** 0.5
            advantages = [(r - mean_r) / (std_r + 1e-4) for r in rewards] if std_r > 1e-6 else [0.0] * len(rewards)

            # -------- 2. Gradient Update (GRPO + KL + Optional OPD) --------
            model.train()
            model.config.use_cache = False
            if hasattr(model, "gradient_checkpointing_enable"):
                model.gradient_checkpointing_enable()
            if hasattr(model, "enable_input_require_grads"):
                model.enable_input_require_grads()
            optimizer.zero_grad()

            step_ent_vals: List[float] = []
            step_kl_vals: List[float] = []
            has_backward = False

            for ep, adv in zip(group_eps, advantages):
                turn_dicts = _turns_to_visible_prefix_dicts(ep.turns)
                msgs = turns_to_sft_messages(turn_dicts, system_prompt=SYSTEM_PROMPT_DEFAULT)
                enc = build_assistant_masked_tokens(tokenizer, msgs, RETAIL_TOOL_DEFINITIONS, args.max_seq_len)
                if not any(l != -100 for l in enc["labels"]):
                    continue

                if abs(adv) <= 1e-6:
                    continue

                input_ids = torch.tensor([enc["input_ids"]], dtype=torch.long, device=model.device)
                attn_mask = torch.tensor([enc["attention_mask"]], dtype=torch.long, device=model.device)
                labels_t = torch.tensor([enc["labels"]], dtype=torch.long, device=model.device)

                shift_labels = labels_t[:, 1:]
                sup_mask = shift_labels != -100
                if sup_mask.sum().item() == 0:
                    continue
                mask_1d = sup_mask[0]
                active_targets = shift_labels[0][mask_1d]

                if args.kl_coef > 0.0:
                    with torch.no_grad():
                        model.set_adapter("ref")
                        out_ref = model(input_ids=input_ids, attention_mask=attn_mask)
                        active_ref_logits = out_ref.logits[0, :-1, :][mask_1d].float()
                        del out_ref
                        ref_logp = F.log_softmax(active_ref_logits, dim=-1).gather(
                            -1, active_targets.unsqueeze(-1)
                        ).squeeze(-1)
                        del active_ref_logits

                model.set_adapter("default")
                out_pol = model(input_ids=input_ids, attention_mask=attn_mask)
                active_pol_logits = out_pol.logits[0, :-1, :][mask_1d].float()
                del out_pol

                log_probs = F.log_softmax(active_pol_logits, dim=-1)
                token_logp = log_probs.gather(-1, active_targets.unsqueeze(-1)).squeeze(-1)

                probs = log_probs.exp()
                token_ent = -(probs * log_probs).sum(dim=-1)
                mean_ent = token_ent.mean()
                step_ent_vals.append(float(mean_ent.detach().item()))

                if args.kl_coef > 0.0:
                    diff = (ref_logp - token_logp).clamp(-10.0, 10.0)
                    mean_kl = (torch.exp(diff) - diff - 1.0).mean()
                else:
                    mean_kl = torch.zeros((), device=model.device, dtype=torch.float32)

                step_kl_vals.append(float(mean_kl.detach().item()))
                mean_logp = token_logp.mean()
                pg_loss = -float(adv) * mean_logp
                loss_i = (pg_loss + args.kl_coef * mean_kl) / max(1, len(group_eps))
                loss_i.backward()
                has_backward = True

            # -------- 3. Teacher OPD Supervision (Groups C & D, Zero Privileged Info) --------
            opd_loss_val = 0.0
            if args.mode in ("random_opd", "targeted_opd") and teacher_calls_used < args.teacher_budget:
                failed_eps = [ep for ep in group_eps if not ep.episode_success]
                # Only spend teacher budget on actually failed trajectories (never waste on 4/4 solved steps)
                candidate_eps = failed_eps

                selected_pairs: List[Tuple[EpisodeResult, int]] = []
                remaining_budget = min(args.per_step_teacher_cap, args.teacher_budget - teacher_calls_used)
                for cep in candidate_eps:
                    if len(selected_pairs) >= remaining_budget:
                        break
                    picks = select_opd_turn_indices(
                        cep.turns,
                        mode=args.mode,
                        max_picks=(remaining_budget - len(selected_pairs)),
                        rng=rng,
                    )
                    for tidx in picks:
                        selected_pairs.append((cep, tidx))

                if selected_pairs:
                    model.set_adapter("default")
                    for cep, tidx in selected_pairs:
                        prefix_slice = _turns_to_visible_prefix_dicts(cep.turns[:tidx])
                        try:
                            t_act = teacher.act(prefix_slice)
                        except Exception as exc:
                            print(f"[Warn] Teacher API failed ({exc}); falling back to RuleOracleAgent.")
                            t_act = RuleOracleAgent().act(prefix_slice)

                        teacher_calls_used += 1
                        teacher_tokens_used += max(25, int(t_act.generated_tokens))

                        opd_msgs = visible_prefix_to_openai_messages(
                            prefix_slice, SYSTEM_PROMPT_DEFAULT, arguments_as_json_str=False
                        ) + [action_to_assistant_message(t_act)]
                        opd_enc = build_last_assistant_only_masked_tokens(
                            tokenizer, opd_msgs, RETAIL_TOOL_DEFINITIONS, args.max_seq_len
                        )
                        if not any(l != -100 for l in opd_enc["labels"]):
                            continue

                        opd_in = torch.tensor([opd_enc["input_ids"]], dtype=torch.long, device=model.device)
                        opd_attn = torch.tensor([opd_enc["attention_mask"]], dtype=torch.long, device=model.device)
                        opd_lbl = torch.tensor([opd_enc["labels"]], dtype=torch.long, device=model.device)

                        out_opd = model(input_ids=opd_in, attention_mask=opd_attn)
                        shift_opd_lbl = opd_lbl[0, 1:]
                        opd_mask = shift_opd_lbl != -100
                        if opd_mask.sum().item() == 0:
                            del out_opd
                            continue
                        active_opd_logits = out_opd.logits[0, :-1, :][opd_mask].float()
                        active_opd_targets = shift_opd_lbl[opd_mask]
                        del out_opd
                        ce = F.cross_entropy(active_opd_logits, active_opd_targets)
                        scaled_ce = (args.opd_weight / len(selected_pairs)) * ce
                        scaled_ce.backward()
                        opd_loss_val += float(ce.detach().item()) / len(selected_pairs)
                        has_backward = True

            if has_backward:
                torch.nn.utils.clip_grad_norm_(trainable_params, 1.0)
                optimizer.step()
            scheduler.step()

            succ_cnt = sum(1 for ep in group_eps if ep.episode_success)
            avg_ent = sum(step_ent_vals) / len(step_ent_vals) if step_ent_vals else 0.0
            avg_kl = sum(step_kl_vals) / len(step_kl_vals) if step_kl_vals else 0.0
            history.append(
                {
                    "step": step_idx + 1,
                    "task_id": base_task.task_id,
                    "mean_reward": round(mean_r, 4),
                    "group_success": f"{succ_cnt}/{len(group_eps)}",
                    "entropy": round(avg_ent, 4),
                    "kl": round(avg_kl, 4),
                    "opd_ce": round(opd_loss_val, 4),
                    "teacher_calls_used": teacher_calls_used,
                }
            )
            bar.set_postfix(
                rew=f"{mean_r:.2f}",
                succ=f"{succ_cnt}/{len(group_eps)}",
                ent=f"{avg_ent:.2f}",
                kl=f"{avg_kl:.3f}",
                t_calls=f"{teacher_calls_used}/{args.teacher_budget}",
            )
            bar.update(1)

    wall_sec = round(time.time() - start_time, 2)
    model.delete_adapter("ref")
    model.set_adapter("default")
    model.save_pretrained(args.output_dir)
    tokenizer.save_pretrained(args.output_dir)

    summary = {
        "mode": args.mode,
        "num_steps": args.num_steps,
        "group_size": args.group_size,
        "teacher_mode": args.teacher_mode,
        "teacher_budget": args.teacher_budget,
        "teacher_calls_used": teacher_calls_used,
        "teacher_tokens_used": teacher_tokens_used,
        "wall_time_sec": wall_sec,
        "final_mean_reward": round(
            sum(h["mean_reward"] for h in history[-10:]) / max(1, len(history[-10:])), 4
        ),
        "history": history,
    }
    with open(os.path.join(args.output_dir, "rl_train_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(
        f"[OK] Saved {args.mode} checkpoint to {args.output_dir} | "
        f"wall={wall_sec}s | teacher_calls={teacher_calls_used}/{args.teacher_budget}"
    )


if __name__ == "__main__":
    main()
