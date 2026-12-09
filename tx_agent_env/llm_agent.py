from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from .baselines import BaseAgent, SYSTEM_PROMPT_DEFAULT, SYSTEM_PROMPT_STRONG_RECOVERY
from .schemas import AgentAction
from .tool_schemas import RETAIL_TOOL_DEFINITIONS, visible_prefix_to_openai_messages


def parse_model_output_to_action(
    raw_text: str,
    tool_calls: Optional[List[Dict[str, Any]]] = None,
    generated_tokens: int = 0,
) -> AgentAction:
    """
    Robustly parses LLM generation (native tool_calls, <tool_call>...</tool_call>, or raw JSON)
    into an `AgentAction` accepted by `RecoverableRetailEnv`.
    """
    # 1. Native OpenAI / ChatTemplate structured tool_calls
    if tool_calls:
        first = tool_calls[0]
        fn = first.get("function", {})
        name = fn.get("name", "")
        raw_args = fn.get("arguments", "{}")
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError:
                args = {}
        else:
            args = dict(raw_args or {})
        if not isinstance(args, dict):
            args = {}
        if name:
            return AgentAction(
                action_type="tool_call",
                tool_name=name,
                tool_args=args,
                generated_tokens=generated_tokens,
            )

    text = (raw_text or "").strip()
    # Strip <think>...</think> (and any truncated unclosed <think>...) reasoning block if present
    text_no_think = re.sub(r"<think>.*?(?:</think>|$)", "", text, flags=re.DOTALL).strip()

    # 2. Hermes / Qwen <tool_call>{...}</tool_call> format
    tc_match = re.search(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text_no_think, flags=re.DOTALL)
    if tc_match:
        try:
            payload = json.loads(tc_match.group(1))
            name = payload.get("name") or payload.get("tool")
            args = payload.get("arguments") or payload.get("args") or {}
            if isinstance(args, str):
                args = json.loads(args)
            if name:
                return AgentAction(
                    action_type="tool_call",
                    tool_name=name,
                    tool_args=args,
                    generated_tokens=generated_tokens,
                )
        except json.JSONDecodeError:
            pass

    # 3. Code-fenced or standalone JSON object containing "name" + "arguments"
    json_match = re.search(r"(\{.*\})", text_no_think, flags=re.DOTALL)
    if json_match:
        try:
            payload = json.loads(json_match.group(1))
            if isinstance(payload, dict) and ("name" in payload or "tool" in payload):
                name = payload.get("name") or payload.get("tool")
                args = payload.get("arguments") or payload.get("args") or {}
                if isinstance(args, str):
                    args = json.loads(args)
                return AgentAction(
                    action_type="tool_call",
                    tool_name=name,
                    tool_args=args,
                    generated_tokens=generated_tokens,
                )
        except json.JSONDecodeError:
            pass

    # 4. Fallback: plain text response to the user
    return AgentAction(
        action_type="respond",
        content=text_no_think or "抱歉，我暂时无法处理该请求，请稍后再试。",
        generated_tokens=generated_tokens,
    )


class OpenAICompatibleAgent(BaseAgent):
    """
    Zero-dependency OpenAI-compatible HTTP client Agent.
    Useful for:
    - Local testing of a real model prompt baseline via API (SiliconFlow / DeepSeek / DashScope / vLLM server)
    - Week 3 Teacher OPD black-box API queries
    """

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str,
        system_prompt: str = SYSTEM_PROMPT_DEFAULT,
        name: str = "OpenAI-API-Agent",
        temperature: float = 0.0,
        max_tokens: int = 2048,
        timeout_sec: int = 90,
        max_retries: int = 4,
        thinking_mode: Optional[str] = None,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.system_prompt = system_prompt
        self.name = name
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self.thinking_mode = thinking_mode
        self._reasoning_by_turn_idx: Dict[int, str] = {}
        self.reset_usage()

    def reset_usage(self) -> None:
        self.total_api_calls: int = 0
        self.total_prompt_tokens: int = 0
        self.total_completion_tokens: int = 0
        self.total_cache_hit_tokens: int = 0
        self.total_cache_miss_tokens: int = 0
        self.total_api_latency_sec: float = 0.0
        self._reasoning_by_turn_idx.clear()

    def get_usage_summary(self) -> Dict[str, Any]:
        return {
            "api_calls": self.total_api_calls,
            "prompt_tokens": self.total_prompt_tokens,
            "completion_tokens": self.total_completion_tokens,
            "prompt_cache_hit_tokens": self.total_cache_hit_tokens,
            "prompt_cache_miss_tokens": self.total_cache_miss_tokens,
            "total_api_latency_sec": round(self.total_api_latency_sec, 3),
            "avg_call_latency_sec": round(
                self.total_api_latency_sec / max(1, self.total_api_calls), 3
            ),
        }

    def _attach_cached_reasoning(
        self, visible_prefix: List[Dict[str, Any]], messages: List[Dict[str, Any]]
    ) -> None:
        """
        Re-attaches `reasoning_content` onto prior assistant messages for thinking-mode APIs
        (e.g. DeepSeek-V4-Pro / DeepSeek-Reasoner) that require it during multi-turn tool calling.
        """
        if not self._reasoning_by_turn_idx:
            return
        assistant_turn_indices = [
            idx for idx, t in enumerate(visible_prefix) if t.get("role") in ("agent_msg", "agent_tool")
        ]
        assistant_msgs = [m for m in messages if m.get("role") == "assistant"]
        if len(assistant_turn_indices) != len(assistant_msgs):
            return
        for t_idx, msg in zip(assistant_turn_indices, assistant_msgs):
            if t_idx in self._reasoning_by_turn_idx:
                msg["reasoning_content"] = self._reasoning_by_turn_idx[t_idx]

    def act(self, visible_prefix: List[Dict[str, Any]]) -> AgentAction:
        # Clear per-episode reasoning cache cleanly when a new episode starts
        if len(visible_prefix) <= 1:
            self._reasoning_by_turn_idx.clear()

        messages = visible_prefix_to_openai_messages(
            visible_prefix, self.system_prompt, arguments_as_json_str=True
        )
        self._attach_cached_reasoning(visible_prefix, messages)

        body: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": RETAIL_TOOL_DEFINITIONS,
            "tool_choice": "auto",
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if self.thinking_mode in ("enabled", "disabled"):
            body["thinking"] = {"type": self.thinking_mode}
        payload_bytes = json.dumps(body).encode("utf-8")
        last_err: Optional[Exception] = None
        data: Optional[Dict[str, Any]] = None

        for attempt in range(max(1, self.max_retries)):
            req = urllib.request.Request(
                url=f"{self.base_url}/chat/completions",
                data=payload_bytes,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                method="POST",
            )
            t0 = time.perf_counter()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.total_api_latency_sec += time.perf_counter() - t0
                break
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                last_err = RuntimeError(f"OpenAI API HTTP {exc.code}: {err_body}")
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_retries:
                    time.sleep(min(2.0 ** attempt, 16.0))
                    continue
                raise last_err from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(min(2.0 ** attempt, 16.0))
                    continue
                raise RuntimeError(f"OpenAI API network error after retries: {exc}") from exc

        assert data is not None, f"API request failed: {last_err}"
        choice = data["choices"][0]["message"]
        if choice.get("reasoning_content") is not None:
            # The action we return now will be recorded by `env.step` at index `len(visible_prefix)`
            self._reasoning_by_turn_idx[len(visible_prefix)] = str(choice.get("reasoning_content") or "")
        usage = data.get("usage", {})
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        comp_tokens = int(usage.get("completion_tokens", 0))
        cache_hit = int(
            usage.get("prompt_cache_hit_tokens")
            or (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
            or 0
        )
        cache_miss = int(
            usage.get("prompt_cache_miss_tokens")
            if usage.get("prompt_cache_miss_tokens") is not None
            else max(0, prompt_tokens - cache_hit)
        )
        self.total_api_calls += 1
        self.total_prompt_tokens += prompt_tokens
        self.total_completion_tokens += comp_tokens
        self.total_cache_hit_tokens += cache_hit
        self.total_cache_miss_tokens += cache_miss

        return parse_model_output_to_action(
            raw_text=choice.get("content") or "",
            tool_calls=choice.get("tool_calls"),
            generated_tokens=comp_tokens,
        )


class HFLocalAgent(BaseAgent):
    """
    Runs a HuggingFace causal LM (e.g. Qwen2.5-1.5B-Instruct / Qwen3-1.7B) with optional LoRA adapter
    directly on a single GPU server for Week 2 evaluation (Base+Prompt vs Strong-Prompt vs Group A SFT).
    """

    def __init__(
        self,
        model_name_or_path: str,
        lora_path: Optional[str] = None,
        system_prompt: str = SYSTEM_PROMPT_DEFAULT,
        name: str = "HF-Local-1.7B",
        max_new_tokens: int = 384,
        temperature: float = 0.0,
    ):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.name = name
        self.system_prompt = system_prompt
        self.max_new_tokens = max_new_tokens
        self.temperature = temperature
        self._torch = torch

        tokenizer_src = lora_path if (lora_path and os.path.exists(os.path.join(lora_path, "tokenizer_config.json"))) else model_name_or_path
        self.tokenizer = AutoTokenizer.from_pretrained(tokenizer_src, trust_remote_code=True)
        if self.tokenizer.pad_token is None:
            self.tokenizer.pad_token = self.tokenizer.eos_token

        if torch.cuda.is_available():
            major, _minor = torch.cuda.get_device_capability(0)
            if major >= 8 and torch.cuda.is_bf16_supported():
                load_dtype = torch.bfloat16
            elif major >= 7:
                load_dtype = torch.float16
            else:
                # Pascal GPUs (e.g. Tesla P40 sm_61) lack fast FP16/BF16 and can overflow to NaN in FP16
                load_dtype = torch.float32
        else:
            load_dtype = torch.float32

        base_model = AutoModelForCausalLM.from_pretrained(
            model_name_or_path,
            torch_dtype=load_dtype,
            trust_remote_code=True,
        )
        if torch.cuda.is_available():
            base_model = base_model.to("cuda")
        if lora_path:
            from peft import PeftModel

            self.model = PeftModel.from_pretrained(base_model, lora_path)
        else:
            self.model = base_model
        self.model.eval()

    def _render_prompt(self, messages: List[Dict[str, Any]], use_tools: bool) -> str:
        kwargs: Dict[str, Any] = {
            "tokenize": False,
            "add_generation_prompt": True,
        }
        if use_tools:
            kwargs["tools"] = RETAIL_TOOL_DEFINITIONS
        try:
            return self.tokenizer.apply_chat_template(messages, enable_thinking=False, **kwargs)
        except TypeError:
            return self.tokenizer.apply_chat_template(messages, **kwargs)

    def _strip_end_special_tokens(self, text: str) -> str:
        """Strips end-of-turn / pad special tokens while keeping <tool_call> and <think> tags intact."""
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
            visible_prefix, self.system_prompt, arguments_as_json_str=False
        )
        try:
            prompt_str = self._render_prompt(messages, use_tools=True)
        except TypeError:
            # Fallback for tokenizers whose chat_template doesn't take `tools=`
            tool_sys = (
                self.system_prompt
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
        }
        if self.temperature > 0.0:
            gen_kwargs["do_sample"] = True
            gen_kwargs["temperature"] = self.temperature
        else:
            gen_kwargs["do_sample"] = False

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


def get_system_prompt(mode: str) -> str:
    if mode == "strong":
        return SYSTEM_PROMPT_STRONG_RECOVERY
    return SYSTEM_PROMPT_DEFAULT
