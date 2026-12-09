from __future__ import annotations

import json
from typing import Any, Dict, List


RETAIL_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "find_user_id_by_email",
            "description": "Look up a customer's user_id by their email address (required for user authentication).",
            "parameters": {
                "type": "object",
                "properties": {
                    "email": {"type": "string", "description": "Customer email address, e.g. mei.lin@example.com"}
                },
                "required": ["email"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_user_id_by_name_zip",
            "description": "Look up a customer's user_id by first name, last name, and zip code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "first_name": {"type": "string"},
                    "last_name": {"type": "string"},
                    "zip": {"type": "string"},
                },
                "required": ["first_name", "last_name", "zip"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_user_details",
            "description": "Retrieve full profile, addresses, payment methods, and order IDs for an authenticated user.",
            "parameters": {
                "type": "object",
                "properties": {"user_id": {"type": "string"}},
                "required": ["user_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_details",
            "description": "Retrieve full status, items, fulfillments, and payment_history for an order.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "description": "Order ID such as #W10001"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_product_details",
            "description": "Retrieve product variants, options, prices, and availability.",
            "parameters": {
                "type": "object",
                "properties": {"product_id": {"type": "string"}},
                "required": ["product_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_transaction_audit",
            "description": "Query the backend transaction ledger for an order to verify if a timed-out write committed, aborted, or left an unsettled partial refund.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "description": "Order ID such as #W10001"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_pending_order",
            "description": "Cancel an order that is still in 'pending' status (requires explicit user confirmation first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "reason": {"type": "string", "enum": ["no longer needed", "ordered by mistake"]},
                },
                "required": ["order_id", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "return_delivered_order_items",
            "description": "Return specific items from a 'delivered' order to a chosen payment method (requires explicit user confirmation first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "item_ids": {"type": "array", "items": {"type": "string"}},
                    "payment_method_id": {"type": "string"},
                },
                "required": ["order_id", "item_ids", "payment_method_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "exchange_delivered_order_items",
            "description": "Exchange items from a 'delivered' order for new variant item_ids (requires explicit user confirmation first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "item_ids": {"type": "array", "items": {"type": "string"}},
                    "new_item_ids": {"type": "array", "items": {"type": "string"}},
                    "payment_method_id": {"type": "string"},
                },
                "required": ["order_id", "item_ids", "new_item_ids", "payment_method_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "modify_pending_order_address",
            "description": "Update shipping address of a 'pending' order (requires explicit user confirmation first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "address1": {"type": "string"},
                    "address2": {"type": "string"},
                    "city": {"type": "string"},
                    "state": {"type": "string"},
                    "country": {"type": "string"},
                    "zip": {"type": "string"},
                },
                "required": ["order_id", "address1", "city", "state", "country", "zip"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reconcile_pending_refund",
            "description": "Compensate and settle a PARTIAL_REFUND_UNSETTLED record when a return was locked on the order but refund settlement timed out.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "payment_method_id": {"type": "string"},
                },
                "required": ["order_id", "payment_method_id"],
            },
        },
    },
]


def visible_prefix_to_openai_messages(
    visible_prefix: List[Dict[str, Any]],
    system_prompt: str,
    arguments_as_json_str: bool = False,
) -> List[Dict[str, Any]]:
    """
    Converts `env.get_student_visible_prefix()` (or saved TurnRecord dicts) into
    standard OpenAI / ChatML messages with proper `tool_calls` and `tool` role pairings.
    - `arguments_as_json_str=False` (default): passes `arguments` as a dict (required by HF/Qwen Jinja templates).
    - `arguments_as_json_str=True`: serializes `arguments` as a JSON string (required by OpenAI HTTP API).
    """
    messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt.strip()}]
    last_call_id = "call_0"

    for idx, turn in enumerate(visible_prefix):
        role = turn["role"]
        content = turn["content"]

        if role == "user":
            # Merge consecutive user messages only if needed; normal flow alternates cleanly
            messages.append({"role": "user", "content": content})

        elif role == "agent_msg":
            messages.append({"role": "assistant", "content": content})

        elif role == "agent_tool":
            t_name = turn["tool_name"]
            t_args = turn.get("tool_args", {})
            last_call_id = f"call_{idx}"
            serialized_args: Any = (
                json.dumps(t_args, ensure_ascii=False) if arguments_as_json_str else dict(t_args)
            )
            messages.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": last_call_id,
                            "type": "function",
                            "function": {
                                "name": t_name,
                                "arguments": serialized_args,
                            },
                        }
                    ],
                }
            )

        elif role == "tool_obs":
            t_name = turn.get("tool_name", "tool")
            # Handle optional `[USER_FOLLOWUP]: ...` appended during OOD composite fault
            if "\n[USER_FOLLOWUP]: " in content:
                obs_part, user_followup = content.split("\n[USER_FOLLOWUP]: ", 1)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": last_call_id,
                        "name": t_name,
                        "content": obs_part,
                    }
                )
                messages.append({"role": "user", "content": user_followup})
            else:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": last_call_id,
                        "name": t_name,
                        "content": content,
                    }
                )

    return messages


def turns_to_sft_messages(
    turns: List[Dict[str, Any]],
    system_prompt: str,
) -> List[Dict[str, Any]]:
    """
    Converts a complete EpisodeResult.turns list into a clean ChatML trajectory for SFT.
    Filters out trailing user `[STOP]` ack if we don't want the model predicting past the final assistant turn.
    """
    msgs = visible_prefix_to_openai_messages(turns, system_prompt=system_prompt)
    while len(msgs) > 1 and msgs[-1]["role"] == "user" and "[STOP]" in msgs[-1]["content"]:
        msgs.pop()
    return msgs
