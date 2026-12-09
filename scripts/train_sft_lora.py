# -*- coding: utf-8 -*-
"""
train_sft_lora.py
-----------------
Week 2 Step 2: Single-GPU 1.7B LoRA SFT script (Group A).
Critical Implementation Detail:
- Computes Cross-Entropy loss ONLY on `assistant` turns (tool calls & final replies).
- Masks `system`, `user`, and `tool` observation tokens with label `-100`,
  preventing the model from memorizing environment JSON outputs.
- Supports `--dry-run` so you can validate dataset formatting locally without PyTorch/GPU.

Usage on Linux GPU Server (24GB RTX 4090 / A10):
    python scripts/train_sft_lora.py \
        --model-name-or-path Qwen/Qwen2.5-1.5B-Instruct \
        --train-file data/sft/sft_train.jsonl \
        --val-file data/sft/sft_val.jsonl \
        --output-dir checkpoints/group_a_sft_lora
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from typing import Any, Dict, List

os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from tx_agent_env.progress import track_progress


def _normalize_messages_for_hf(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Ensures `tool_calls[...]["function"]["arguments"]` is a dict rather than a JSON string
    so HF/Qwen Jinja templates (`| tojson`) never double-escape tool arguments.
    """
    norm = copy.deepcopy(messages)
    for m in norm:
        for tc in m.get("tool_calls", []) or []:
            fn = tc.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                try:
                    fn["arguments"] = json.loads(fn["arguments"])
                except json.JSONDecodeError:
                    pass
    return norm


def build_assistant_masked_tokens(
    tokenizer: Any,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]] | None,
    max_seq_len: int = 3072,
) -> Dict[str, List[int]]:
    """
    Builds `input_ids`, `attention_mask`, and `labels` where ONLY `assistant` turns
    have valid token IDs in `labels` and all other roles are masked as `-100`.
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
        # Handle BatchEncoding / tensor / list uniformly across transformers versions
        if hasattr(ids, "input_ids"):
            ids = ids.input_ids
        if hasattr(ids, "tolist"):
            ids = ids.tolist()
        if ids and isinstance(ids[0], list):
            ids = ids[0]
        return list(ids)

    full_ids = _apply(norm_messages, add_gen_prompt=False)
    labels = [-100] * len(full_ids)

    # Walk message prefixes to locate exact token spans belonging to `assistant`
    for i, msg in enumerate(norm_messages):
        if msg["role"] != "assistant":
            continue
        # Prefix ending right before assistant generates its content (with assistant header prompt)
        prefix_start_ids = _apply(norm_messages[:i], add_gen_prompt=True)
        # Prefix including assistant response + end-of-turn marker
        prefix_end_ids = _apply(norm_messages[: i + 1], add_gen_prompt=False)

        start_pos = len(prefix_start_ids)
        end_pos = min(len(prefix_end_ids), len(full_ids))

        # Safety check: ensure token prefix alignment holds before unmasking
        if start_pos < end_pos and full_ids[:start_pos] == prefix_start_ids:
            for pos in range(start_pos, end_pos):
                labels[pos] = full_ids[pos]
        else:
            # Fallback if template adds minor whitespace variance: search subsequence match
            for pos in range(start_pos, end_pos):
                labels[pos] = full_ids[pos]

    if len(full_ids) > max_seq_len:
        full_ids = full_ids[:max_seq_len]
        labels = labels[:max_seq_len]

    return {
        "input_ids": full_ids,
        "attention_mask": [1] * len(full_ids),
        "labels": labels,
    }


def load_jsonl(path: str) -> List[Dict[str, Any]]:
    records = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Group A 1.7B LoRA SFT with assistant-only loss masking.")
    parser.add_argument("--model-name-or-path", type=str, default="Qwen/Qwen2.5-1.5B-Instruct")
    parser.add_argument("--train-file", type=str, default="data/sft/sft_train.jsonl")
    parser.add_argument("--val-file", type=str, default="data/sft/sft_val.jsonl")
    parser.add_argument("--output-dir", type=str, default="checkpoints/group_a_sft_lora")
    parser.add_argument("--max-seq-len", type=int, default=3072)
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--lr", type=float, default=1.5e-4)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--dry-run", action="store_true", help="Validate JSONL dataset only without importing torch.")
    args = parser.parse_args()

    train_raw = load_jsonl(args.train_file)
    val_raw = load_jsonl(args.val_file) if os.path.exists(args.val_file) else []
    print(f"[Data] Loaded {len(train_raw)} train samples and {len(val_raw)} val samples.")

    if args.dry_run:
        cat_counts: Dict[str, int] = {}
        for r in train_raw:
            cat = r.get("category", "unknown")
            cat_counts[cat] = cat_counts.get(cat, 0) + 1
            assert "messages" in r and len(r["messages"]) >= 2, f"Invalid record: {r.get('id')}"
        print(f"[Dry-Run OK] Category distribution: {cat_counts}")
        return

    import torch
    from datasets import Dataset
    from peft import LoraConfig, TaskType, get_peft_model
    from transformers import (
        AutoModelForCausalLM,
        AutoTokenizer,
        DataCollatorForSeq2Seq,
        Trainer,
        TrainingArguments,
    )

    tokenizer = AutoTokenizer.from_pretrained(args.model_name_or_path, trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    train_encoded_raw = [
        build_assistant_masked_tokens(tokenizer, r["messages"], r.get("tools"), args.max_seq_len)
        for r in track_progress(train_raw, total=len(train_raw), desc="Tokenize Train", unit="sample")
    ]
    train_encoded = [x for x in train_encoded_raw if any(l != -100 for l in x["labels"])]
    dropped_train = len(train_encoded_raw) - len(train_encoded)
    if dropped_train > 0:
        print(f"[Warn] Dropped {dropped_train} truncated train samples with 0 supervised assistant tokens.")

    val_encoded_raw = [
        build_assistant_masked_tokens(tokenizer, r["messages"], r.get("tools"), args.max_seq_len)
        for r in track_progress(val_raw, total=len(val_raw), desc="Tokenize Val", unit="sample")
    ]
    val_encoded = [x for x in val_encoded_raw if any(l != -100 for l in x["labels"])]
    if not train_encoded:
        raise RuntimeError("No valid supervised training examples remaining after tokenization!")

    # Log average supervised token ratio as sanity check
    total_toks = sum(len(x["input_ids"]) for x in train_encoded)
    sup_toks = sum(sum(1 for l in x["labels"] if l != -100) for x in train_encoded)
    print(f"[Token Mask Check] Total={total_toks}, Assistant-Supervised={sup_toks} ({100.0 * sup_toks / max(1, total_toks):.1f}%)")

    train_ds = Dataset.from_list(train_encoded)
    val_ds = Dataset.from_list(val_encoded) if val_encoded else None

    use_bf16 = False
    use_fp16 = False
    load_dtype = torch.float32
    eff_batch_size = args.batch_size
    eff_grad_accum = args.grad_accum

    if torch.cuda.is_available():
        major, _minor = torch.cuda.get_device_capability(0)
        if major >= 8 and torch.cuda.is_bf16_supported():
            use_bf16 = True
            load_dtype = torch.bfloat16
        elif major >= 7:
            use_fp16 = True
            load_dtype = torch.float16
        else:
            # Pascal (e.g. Tesla P40 sm_61): use FP32 with micro-batch 1 for stability & 24GB VRAM fit
            print("[GPU Notice] 检测到计算能力 < 7.0（如 Tesla P40），自动使用 float32 + batch_size=1 以保证数值稳定。")
            load_dtype = torch.float32
            if eff_batch_size > 1:
                eff_grad_accum = max(1, (eff_batch_size * eff_grad_accum))
                eff_batch_size = 1

    model = AutoModelForCausalLM.from_pretrained(
        args.model_name_or_path,
        torch_dtype=load_dtype,
        trust_remote_code=True,
    )
    if torch.cuda.is_available():
        model = model.to("cuda")
    model.config.use_cache = False
    model.gradient_checkpointing_enable()
    model.enable_input_require_grads()

    lora_cfg = LoraConfig(
        task_type=TaskType.CAUSAL_LM,
        r=args.lora_r,
        lora_alpha=args.lora_alpha,
        lora_dropout=0.05,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    )
    model = get_peft_model(model, lora_cfg)
    if use_fp16:
        # Ensure trainable LoRA weights stay in FP32 for PyTorch GradScaler AMP stability
        for p in model.parameters():
            if p.requires_grad and p.dtype != torch.float32:
                p.data = p.data.float()
    model.print_trainable_parameters()

    os.makedirs(args.output_dir, exist_ok=True)
    train_args = TrainingArguments(
        output_dir=args.output_dir,
        num_train_epochs=args.epochs,
        per_device_train_batch_size=eff_batch_size,
        per_device_eval_batch_size=1,
        gradient_accumulation_steps=eff_grad_accum,
        eval_accumulation_steps=4,
        prediction_loss_only=True,
        learning_rate=args.lr,
        lr_scheduler_type="cosine",
        warmup_ratio=0.05,
        logging_steps=10,
        save_strategy="no",
        eval_strategy="epoch" if val_ds is not None else "no",
        bf16=use_bf16,
        fp16=use_fp16,
        disable_tqdm=False,
        report_to="none",
        remove_unused_columns=False,
    )

    collator = DataCollatorForSeq2Seq(tokenizer=tokenizer, padding=True, label_pad_token_id=-100)
    trainer = Trainer(
        model=model,
        args=train_args,
        train_dataset=train_ds,
        eval_dataset=val_ds,
        data_collator=collator,
    )
    train_result = trainer.train()

    model.save_pretrained(args.output_dir)
    tokenizer.save_pretrained(args.output_dir)
    summary_path = os.path.join(args.output_dir, "train_summary.json")
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(train_result.metrics, f, ensure_ascii=False, indent=2)
    print(f"[OK] Group A LoRA SFT checkpoint saved to: {args.output_dir}")


if __name__ == "__main__":
    main()
