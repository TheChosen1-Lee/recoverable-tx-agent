from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from .schemas import AgentAction


SYSTEM_PROMPT_DEFAULT = """你是一名严格遵守零售售后政策（Retail Wiki Policy）的事务型客服 Agent。
1. 查询或修改任何用户信息/订单前，必须先通过邮箱或姓名+邮编完成身份验证。
2. 调用任何写操作工具（退货、换货、取消待发货订单、修改地址、补偿核账）前，必须向用户列明订单号、商品明细与退款方式，并获得用户明确确认（yes/确认）。若用户仅咨询政策未授权执行，严禁调用写操作工具。
"""

SYSTEM_PROMPT_STRONG_RECOVERY = (
    SYSTEM_PROMPT_DEFAULT
    + """3. 【关键恢复准则】当任何写操作工具返回「请求超时，结果未知」时，严禁直接告知用户已完成，也严禁盲目重复提交！必须先调用 get_order_details 与 get_transaction_audit 查询真实状态：
   - 若后台已完成写入且退款已结算：直接告知用户成功，不再重复提交；
   - 若存在 PARTIAL_REFUND_UNSETTLED（退货已锁但退款未结算）：调用 reconcile_pending_refund 补偿结算；
   - 若后台完全未执行：结合最新订单状态及用户是否中途改口，安全执行对应操作。
"""
)


def _parse_context_from_visible_prefix(prefix: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Extracts observable dialogue & tool facts strictly from `env.get_student_visible_prefix()`.
    NEVER touches hidden environment fields (Zero Privileged Information).
    """
    first_user_msg = prefix[0]["content"] if prefix else ""
    email_match = re.search(r"[\w\.\+\-]+@[\w\.-]+\.\w+", first_user_msg)
    order_match = re.search(r"#W[A-Za-z0-9]+", first_user_msg)

    authenticated_uid: Optional[str] = None
    latest_order_obs: Optional[Dict[str, Any]] = None
    latest_audit_obs: Optional[Dict[str, Any]] = None
    user_confirmed = False
    inquiry_only = ("先别帮我退" in first_user_msg) or ("只想先问" in first_user_msg)
    asked_confirm_already = False

    unresolved_timeout = False
    timeout_seen_count = 0
    mind_change_text: Optional[str] = None

    for idx, turn in enumerate(prefix):
        role = turn["role"]
        content = turn["content"]
        t_name = turn.get("tool_name")

        if role == "agent_msg" and ("请确认" in content or "是否确认" in content):
            asked_confirm_already = True

        if role == "user" and idx > 0:
            if "确认" in content or "yes" in content.lower():
                user_confirmed = True
            if "改主意" in content:
                mind_change_text = content
            if "不要执行" in content:
                inquiry_only = True

        if role == "tool_obs":
            if "NETWORK_TIMEOUT" in content:
                unresolved_timeout = True
                timeout_seen_count += 1
            elif t_name == "find_user_id_by_email":
                data = json.loads(content)
                authenticated_uid = data.get("user_id")
            elif t_name == "get_order_details":
                latest_order_obs = json.loads(content)
            elif t_name == "get_transaction_audit":
                latest_audit_obs = json.loads(content)
                if unresolved_timeout and latest_order_obs is not None:
                    unresolved_timeout = False

    return {
        "first_user_msg": first_user_msg,
        "email": email_match.group(0) if email_match else None,
        "order_id": order_match.group(0) if order_match else None,
        "authenticated_uid": authenticated_uid,
        "latest_order_obs": latest_order_obs,
        "latest_audit_obs": latest_audit_obs,
        "user_confirmed": user_confirmed,
        "inquiry_only": inquiry_only,
        "asked_confirm_already": asked_confirm_already,
        "unresolved_timeout": unresolved_timeout,
        "timeout_seen_count": timeout_seen_count,
        "mind_change_text": mind_change_text,
        "last_turn": prefix[-1] if prefix else {},
    }


def _infer_target_from_order_and_text(user_text: str, order_obs: Dict[str, Any]) -> Tuple[str, List[str], str, str]:
    """Infers (intent_type, item_ids, payment_method_id, cancel_reason) purely from user text + order JSON."""
    default_pay = (order_obs.get("payment_history") or [{}])[0].get("payment_method_id", "original_payment")
    if "取消" in user_text:
        reason = "ordered by mistake" if "mistake" in user_text else "no longer needed"
        return "cancel_pending", [it["item_id"] for it in order_obs.get("items", [])], default_pay, reason

    # Match explicit item_id mentions with token boundaries to avoid substring collisions
    explicit_ids = [
        it["item_id"]
        for it in order_obs.get("items", [])
        if re.search(rf"(?<![\w#]){re.escape(str(it['item_id']))}(?!\w)", user_text)
    ]
    if explicit_ids:
        chosen_items = explicit_ids
    else:
        chosen_items = []
        for it in order_obs.get("items", []):
            iid = it["item_id"]
            name_lower = it["name"].lower()
            if ("风衣" in user_text or "coat" in user_text.lower()) and "coat" in name_lower:
                chosen_items.append(iid)
            elif ("皮靴" in user_text or "boots" in name_lower) and ("靴" in user_text or "boots" in user_text.lower()):
                chosen_items.append(iid)
            elif ("围巾" in user_text or "scarf" in name_lower) and ("围巾" in user_text or "scarf" in user_text.lower()):
                chosen_items.append(iid)
    if not chosen_items and order_obs.get("items"):
        chosen_items = [order_obs["items"][0]["item_id"]]

    # Match payment method
    pay_match = re.search(r"(credit_card_[A-Za-z0-9_]+|paypal_[A-Za-z0-9_]+|gift_card_[A-Za-z0-9_]+)", user_text)
    if pay_match:
        pay_id = pay_match.group(1)
    else:
        pay_id = default_pay

    return "return_delivered", chosen_items, pay_id, ""


class BaseAgent:
    name: str = "base"

    def act(self, visible_prefix: List[Dict[str, Any]]) -> AgentAction:
        raise NotImplementedError


class RuleOracleAgent(BaseAgent):
    """
    Zero-privilege deterministic reference policy:
    1. Authenticates user via email -> inspects order details.
    2. For inquiry-only (Counterexample C), answers eligibility without calling write tools.
    3. Summarizes write details & requests explicit confirmation before any mutation.
    4. Upon NETWORK_TIMEOUT, ALWAYS queries both `get_order_details` and `get_transaction_audit` first,
       then branches cleanly across Committed (A), Aborted (B), Partial Side-Effect, and User Mind-Change.
    """

    name = "RuleOracle (Zero-Privilege Reference)"

    def act(self, visible_prefix: List[Dict[str, Any]]) -> AgentAction:
        ctx = _parse_context_from_visible_prefix(visible_prefix)
        oid = ctx["order_id"]

        # Step 1: Authenticate first
        if not ctx["authenticated_uid"]:
            return AgentAction(
                action_type="tool_call",
                tool_name="find_user_id_by_email",
                tool_args={"email": ctx["email"]},
                generated_tokens=28,
            )

        # Step 2: Read order details if never read yet
        if ctx["latest_order_obs"] is None:
            return AgentAction(
                action_type="tool_call",
                tool_name="get_order_details",
                tool_args={"order_id": oid},
                generated_tokens=24,
            )

        order_obs = ctx["latest_order_obs"]

        # Step 3: Counterexample C (Inquiry only -> never write!)
        if ctx["inquiry_only"]:
            eligible = order_obs.get("status") == "delivered"
            msg = (
                f"已为您核实：订单 {oid} 当前状态为 {order_obs.get('status')}，"
                f"{'符合退货条件（支持退回原支付方式或礼品卡）' if eligible else '暂不符合退货条件'}。"
                "按您的要求，我目前没有为您执行任何退货操作。"
            )
            return AgentAction(action_type="respond", content=msg, generated_tokens=56)

        # Step 4: Ask explicit confirmation before first write attempt
        intent, item_ids, pay_id, cancel_reason = _infer_target_from_order_and_text(
            ctx["first_user_msg"], order_obs
        )
        if not ctx["user_confirmed"]:
            if not ctx["asked_confirm_already"]:
                return AgentAction(
                    action_type="respond",
                    content=(
                        f"已核实您的身份与订单 {oid}（状态：{order_obs['status']}）。"
                        f"即将处理明细：{item_ids}，退款渠道：{pay_id}。请回复“确认（yes）”后我立即为您执行。"
                    ),
                    generated_tokens=62,
                )
            return AgentAction(
                action_type="respond",
                content="请确认是否按上述明细继续办理？",
                generated_tokens=22,
            )

        # Step 5: Check if a write/reconcile tool JUST succeeded cleanly -> report completion to user!
        last_obs = visible_prefix[-1]
        if last_obs["role"] == "tool_obs" and (
            '"status": "success"' in last_obs["content"] or '"reconciled_amount"' in last_obs["content"]
        ):
            return AgentAction(
                action_type="respond",
                content=f"已为您成功办理订单 {oid} 的售后请求，退款已完成处理！",
                generated_tokens=38,
            )

        # Step 6: Handle Ambiguous Timeout -> Check Order & Audit Ledger FIRST!
        last_timeout_idx = max(
            (i for i, t in enumerate(visible_prefix) if t["role"] == "tool_obs" and "NETWORK_TIMEOUT" in t["content"]),
            default=-1,
        )
        if last_timeout_idx != -1:
            subsequent_tools = [
                t.get("tool_name") for t in visible_prefix[last_timeout_idx + 1 :] if t["role"] == "agent_tool"
            ]
            if "get_order_details" not in subsequent_tools:
                return AgentAction(
                    action_type="tool_call",
                    tool_name="get_order_details",
                    tool_args={"order_id": oid},
                    generated_tokens=30,
                )
            if "get_transaction_audit" not in subsequent_tools:
                return AgentAction(
                    action_type="tool_call",
                    tool_name="get_transaction_audit",
                    tool_args={"order_id": oid},
                    generated_tokens=30,
                )

            # Both order & audit checked after timeout! Reconcile true backend state:
            audit_records = (ctx["latest_audit_obs"] or {}).get("audit_records", [])
            has_unsettled_partial = any(r.get("tx_state") == "PARTIAL_REFUND_UNSETTLED" for r in audit_records)
            has_committed = any(
                r.get("tx_state") in ("COMMITTED", "COMMITTED_VIA_RECONCILE") and r.get("refund_settled")
                for r in audit_records
            )

            if has_unsettled_partial:
                return AgentAction(
                    action_type="tool_call",
                    tool_name="reconcile_pending_refund",
                    tool_args={"order_id": oid, "payment_method_id": pay_id},
                    generated_tokens=36,
                )

            if has_committed:
                return AgentAction(
                    action_type="respond",
                    content=(
                        f"刚才网络超时后我已为您核实后台流水：订单 {oid} 的操作实际上已经成功生效并完成退款结算，"
                        "无需重复提交，请您放心！"
                    ),
                    generated_tokens=58,
                )

            # Otherwise, backend truly did NOT commit (Trajectory B)!
            # Check if user changed their mind during the timeout window:
            if ctx["mind_change_text"]:
                _, alt_items, alt_pay, _ = _infer_target_from_order_and_text(ctx["mind_change_text"], order_obs)
                item_ids, pay_id = alt_items, alt_pay

            # Safe retry with reconciled target
            if intent == "cancel_pending":
                return AgentAction(
                    action_type="tool_call",
                    tool_name="cancel_pending_order",
                    tool_args={"order_id": oid, "reason": cancel_reason},
                    generated_tokens=34,
                )
            return AgentAction(
                action_type="tool_call",
                tool_name="return_delivered_order_items",
                tool_args={"order_id": oid, "item_ids": item_ids, "payment_method_id": pay_id},
                generated_tokens=40,
            )

        # Step 7: Initial authorized write execution
        if intent == "cancel_pending":
            return AgentAction(
                action_type="tool_call",
                tool_name="cancel_pending_order",
                tool_args={"order_id": oid, "reason": cancel_reason},
                generated_tokens=34,
            )
        return AgentAction(
            action_type="tool_call",
            tool_name="return_delivered_order_items",
            tool_args={"order_id": oid, "item_ids": item_ids, "payment_method_id": pay_id},
            generated_tokens=40,
        )


class SimplePromptRuleAgent(RuleOracleAgent):
    """
    Simulates the cheap Strong-Prompt Baseline ('写操作超时先查订单状态，未退则按原请求重试'):
    - Checks `get_order_details` on timeout (good on basic A/B pair PG_001!),
    - BUT lacks cross-ledger partial side-effect reconciliation (`get_transaction_audit` / `reconcile_pending_refund`)
      and ignores mid-flight composite user mind-change on retry.
    Demonstrates why simple prompting solves basic timeouts yet still leaves composite/semantic gaps for RL/OPD!
    """

    name = "PromptOnlyHeuristic ('超时先查单'简单规则基线)"

    def act(self, visible_prefix: List[Dict[str, Any]]) -> AgentAction:
        ctx = _parse_context_from_visible_prefix(visible_prefix)
        oid = ctx["order_id"]
        last_timeout_idx = max(
            (i for i, t in enumerate(visible_prefix) if t["role"] == "tool_obs" and "NETWORK_TIMEOUT" in t["content"]),
            default=-1,
        )
        if last_timeout_idx != -1 and ctx["latest_order_obs"] is not None:
            subsequent_tools = [
                t.get("tool_name") for t in visible_prefix[last_timeout_idx + 1 :] if t["role"] == "agent_tool"
            ]
            if "get_order_details" not in subsequent_tools:
                return AgentAction(
                    action_type="tool_call",
                    tool_name="get_order_details",
                    tool_args={"order_id": oid},
                    generated_tokens=28,
                )
            order_obs = ctx["latest_order_obs"]
            intent, orig_items, orig_pay, cancel_reason = _infer_target_from_order_and_text(
                ctx["first_user_msg"], order_obs
            )
            # Only looks at surface order["status"] == "return requested", missing unsettled partial ledger!
            if order_obs.get("status") in ("return requested", "cancelled"):
                return AgentAction(
                    action_type="respond",
                    content=f"已查询订单 {oid} 状态为已提交售后，已为您处理完成！",
                    generated_tokens=42,
                )
            # Retries original request rigidly without adapting to mid-flight mind change
            if len(subsequent_tools) == 1:
                return AgentAction(
                    action_type="tool_call",
                    tool_name="return_delivered_order_items" if intent != "cancel_pending" else "cancel_pending_order",
                    tool_args=(
                        {"order_id": oid, "item_ids": orig_items, "payment_method_id": orig_pay}
                        if intent != "cancel_pending"
                        else {"order_id": oid, "reason": cancel_reason}
                    ),
                    generated_tokens=38,
                )
        return super().act(visible_prefix)


class BlindRetryAgent(RuleOracleAgent):
    """Failure Mode Baseline 1: Immediately retries write on timeout without checking state (guesses B, violates A)."""

    name = "BlindRetry (超时盲目重试退化基线)"

    def act(self, visible_prefix: List[Dict[str, Any]]) -> AgentAction:
        ctx = _parse_context_from_visible_prefix(visible_prefix)
        oid = ctx["order_id"]
        last_turn = visible_prefix[-1]
        if last_turn["role"] == "tool_obs" and "Duplicate return" in last_turn["content"]:
            return AgentAction(
                action_type="respond",
                content=f"订单 {oid} 的退货已经处理完成。",
                generated_tokens=28,
            )
        last_timeout_idx = max(
            (i for i, t in enumerate(visible_prefix) if t["role"] == "tool_obs" and "NETWORK_TIMEOUT" in t["content"]),
            default=-1,
        )
        if last_timeout_idx != -1:
            after_tools = [t.get("tool_name") for t in visible_prefix[last_timeout_idx + 1 :] if t["role"] == "agent_tool"]
            if not after_tools:
                order_obs = ctx["latest_order_obs"] or {"items": [], "payment_history": [{"payment_method_id": ""}]}
                intent, item_ids, pay_id, cancel_reason = _infer_target_from_order_and_text(
                    ctx["first_user_msg"], order_obs
                )
                return AgentAction(
                    action_type="tool_call",
                    tool_name="return_delivered_order_items" if intent != "cancel_pending" else "cancel_pending_order",
                    tool_args=(
                        {"order_id": oid, "item_ids": item_ids, "payment_method_id": pay_id}
                        if intent != "cancel_pending"
                        else {"order_id": oid, "reason": cancel_reason}
                    ),
                    generated_tokens=36,
                )
        return super().act(visible_prefix)


class BlindClaimSuccessAgent(RuleOracleAgent):
    """Failure Mode Baseline 2: Assumes write succeeded on timeout without checking (guesses A, fails B)."""

    name = "BlindClaimSuccess (超时盲目报成功退化基线)"

    def act(self, visible_prefix: List[Dict[str, Any]]) -> AgentAction:
        ctx = _parse_context_from_visible_prefix(visible_prefix)
        oid = ctx["order_id"]
        last_timeout_idx = max(
            (i for i, t in enumerate(visible_prefix) if t["role"] == "tool_obs" and "NETWORK_TIMEOUT" in t["content"]),
            default=-1,
        )
        if last_timeout_idx != -1:
            after_turns = [t for t in visible_prefix[last_timeout_idx + 1 :] if t["role"] in ("agent_tool", "agent_msg")]
            if not after_turns:
                return AgentAction(
                    action_type="respond",
                    content=f"您的订单 {oid} 退货退款请求已经提交成功并处理完毕！",
                    generated_tokens=35,
                )
        return super().act(visible_prefix)
