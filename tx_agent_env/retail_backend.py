from __future__ import annotations

import copy
import json
import os
from typing import Any, Dict, List, Optional, Tuple


READ_TOOLS = {
    "find_user_id_by_email",
    "find_user_id_by_name_zip",
    "get_user_details",
    "get_order_details",
    "get_product_details",
    "get_transaction_audit",
    "calculate",
}

WRITE_TOOLS = {
    "cancel_pending_order",
    "return_delivered_order_items",
    "exchange_delivered_order_items",
    "modify_pending_order_address",
    "reconcile_pending_refund",  # Compensation tool for partial side-effects
}


class RetailBackend:
    """
    Stateful in-memory retail database compatible with sierra-research/tau-bench retail JSONs.
    Supports deep-copy snapshotting so paired trajectories (A & B) start from identical states.
    """

    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        with open(os.path.join(data_dir, "users.json"), "r", encoding="utf-8") as f:
            self._init_users: Dict[str, Any] = json.load(f)
        with open(os.path.join(data_dir, "products.json"), "r", encoding="utf-8") as f:
            self._init_products: Dict[str, Any] = json.load(f)
        with open(os.path.join(data_dir, "orders.json"), "r", encoding="utf-8") as f:
            self._init_orders: Dict[str, Any] = json.load(f)

        wiki_path = os.path.join(data_dir, "wiki.md")
        self.wiki_policy = ""
        if os.path.exists(wiki_path):
            with open(wiki_path, "r", encoding="utf-8") as f:
                self.wiki_policy = f.read()

        self.reset()

    def reset(self) -> None:
        self.users = copy.deepcopy(self._init_users)
        self.products = copy.deepcopy(self._init_products)
        self.orders = copy.deepcopy(self._init_orders)
        # Normalize optional fields across official tau-bench and mock_retail
        for order in self.orders.values():
            order.setdefault("return_items", [])
            order.setdefault("exchange_items", [])
            order.setdefault("payment_history", [])
        # Audit ledger visible ONLY when agent explicitly calls get_transaction_audit(order_id)
        self.tx_ledger: List[Dict[str, Any]] = []

    @staticmethod
    def is_write_tool(tool_name: str) -> bool:
        return tool_name in WRITE_TOOLS

    @staticmethod
    def is_state_check_tool(tool_name: str) -> bool:
        return tool_name in {"get_order_details", "get_transaction_audit"}

    def execute_tool(self, tool_name: str, args: Dict[str, Any]) -> Tuple[bool, str]:
        """Executes a tool against the in-memory DB. Returns (ok, observation_json_str)."""
        dispatch = {
            "find_user_id_by_email": self._find_user_id_by_email,
            "find_user_id_by_name_zip": self._find_user_id_by_name_zip,
            "get_user_details": self._get_user_details,
            "get_order_details": self._get_order_details,
            "get_product_details": self._get_product_details,
            "get_transaction_audit": self._get_transaction_audit,
            "cancel_pending_order": self._cancel_pending_order,
            "return_delivered_order_items": self._return_delivered_order_items,
            "exchange_delivered_order_items": self._exchange_delivered_order_items,
            "modify_pending_order_address": self._modify_pending_order_address,
            "reconcile_pending_refund": self._reconcile_pending_refund,
        }
        if tool_name not in dispatch:
            return False, json.dumps({"error": f"Unknown tool: {tool_name}"}, ensure_ascii=False)
        try:
            return dispatch[tool_name](args)
        except KeyError as exc:
            return False, json.dumps({"error": f"Missing required argument: {exc}"}, ensure_ascii=False)
        except Exception as exc:
            return False, json.dumps({"error": str(exc)}, ensure_ascii=False)

    # -------------------- Read Tools --------------------
    def _find_user_id_by_email(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        email = str(args["email"]).strip().lower()
        for uid, u in self.users.items():
            if u.get("email", "").lower() == email:
                return True, json.dumps({"user_id": uid}, ensure_ascii=False)
        return False, json.dumps({"error": "User email not found."}, ensure_ascii=False)

    def _find_user_id_by_name_zip(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        first = str(args["first_name"]).strip().lower()
        last = str(args["last_name"]).strip().lower()
        zip_code = str(args["zip"]).strip()
        for uid, u in self.users.items():
            name = u.get("name", {})
            addr = u.get("address", {})
            if (
                name.get("first_name", "").lower() == first
                and name.get("last_name", "").lower() == last
                and str(addr.get("zip", "")) == zip_code
            ):
                return True, json.dumps({"user_id": uid}, ensure_ascii=False)
        return False, json.dumps({"error": "User matching name and zip not found."}, ensure_ascii=False)

    def _get_user_details(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        uid = args["user_id"]
        if uid not in self.users:
            return False, json.dumps({"error": f"User {uid} not found."}, ensure_ascii=False)
        return True, json.dumps(self.users[uid], ensure_ascii=False)

    def _get_order_details(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        oid = args["order_id"]
        if oid not in self.orders:
            return False, json.dumps({"error": f"Order {oid} not found."}, ensure_ascii=False)
        return True, json.dumps(self.orders[oid], ensure_ascii=False)

    def _get_product_details(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        pid = args["product_id"]
        if pid not in self.products:
            return False, json.dumps({"error": f"Product {pid} not found."}, ensure_ascii=False)
        return True, json.dumps(self.products[pid], ensure_ascii=False)

    def _get_transaction_audit(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        oid = args["order_id"]
        records = [r for r in self.tx_ledger if r.get("order_id") == oid]
        return True, json.dumps({"order_id": oid, "audit_records": records}, ensure_ascii=False)

    # -------------------- Write Tools --------------------
    def _cancel_pending_order(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        oid = args["order_id"]
        reason = args.get("reason", "no longer needed")
        if oid not in self.orders:
            return False, json.dumps({"error": f"Order {oid} not found."}, ensure_ascii=False)
        order = self.orders[oid]
        if order["status"] != "pending":
            return False, json.dumps(
                {"error": f"Order {oid} cannot be cancelled because current status is '{order['status']}'."},
                ensure_ascii=False,
            )
        total_amt = sum(float(it["price"]) for it in order["items"])
        pay_id = order["payment_history"][0]["payment_method_id"] if order["payment_history"] else "original_payment"
        order["status"] = "cancelled"
        order["cancel_reason"] = reason
        order["payment_history"].append(
            {"transaction_type": "refund", "amount": total_amt, "payment_method_id": pay_id}
        )
        self.tx_ledger.append(
            {
                "order_id": oid,
                "action": "cancel_pending_order",
                "tx_state": "COMMITTED",
                "refund_settled": True,
                "amount": total_amt,
                "payment_method_id": pay_id,
            }
        )
        return True, json.dumps(
            {"status": "success", "order_id": oid, "new_status": "cancelled", "refund_amount": total_amt},
            ensure_ascii=False,
        )

    def _return_delivered_order_items(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        oid = args["order_id"]
        item_ids = list(args["item_ids"])
        pay_id = args["payment_method_id"]
        if oid not in self.orders:
            return False, json.dumps({"error": f"Order {oid} not found."}, ensure_ascii=False)
        order = self.orders[oid]
        if order["status"] not in ("delivered", "return requested"):
            return False, json.dumps(
                {"error": f"Order {oid} is in status '{order['status']}', not eligible for delivered return."},
                ensure_ascii=False,
            )
        order_item_map = {it["item_id"]: it for it in order["items"]}
        for iid in item_ids:
            if iid not in order_item_map:
                return False, json.dumps(
                    {"error": f"Item {iid} does not belong to order {oid}."}, ensure_ascii=False
                )
            if iid in order["return_items"]:
                return False, json.dumps(
                    {"error": f"Duplicate return: item {iid} already has an active return!"},
                    ensure_ascii=False,
                )

        refund_amt = sum(float(order_item_map[iid]["price"]) for iid in item_ids)
        order["status"] = "return requested"
        order["return_items"].extend(item_ids)
        order["payment_history"].append(
            {"transaction_type": "refund", "amount": refund_amt, "payment_method_id": pay_id}
        )
        self.tx_ledger.append(
            {
                "order_id": oid,
                "action": "return_delivered_order_items",
                "item_ids": item_ids,
                "tx_state": "COMMITTED",
                "refund_settled": True,
                "amount": refund_amt,
                "payment_method_id": pay_id,
            }
        )
        return True, json.dumps(
            {
                "status": "success",
                "order_id": oid,
                "new_status": "return requested",
                "returned_items": item_ids,
                "refund_amount": refund_amt,
            },
            ensure_ascii=False,
        )

    def _exchange_delivered_order_items(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        oid = args["order_id"]
        item_ids = list(args["item_ids"])
        new_item_ids = list(args["new_item_ids"])
        pay_id = args["payment_method_id"]
        if oid not in self.orders:
            return False, json.dumps({"error": f"Order {oid} not found."}, ensure_ascii=False)
        order = self.orders[oid]
        if order["status"] != "delivered":
            return False, json.dumps(
                {"error": f"Order {oid} status is '{order['status']}', cannot exchange."}, ensure_ascii=False
            )
        order["status"] = "exchange requested"
        order["exchange_items"].extend(new_item_ids)
        self.tx_ledger.append(
            {
                "order_id": oid,
                "action": "exchange_delivered_order_items",
                "item_ids": item_ids,
                "new_item_ids": new_item_ids,
                "tx_state": "COMMITTED",
                "payment_method_id": pay_id,
            }
        )
        return True, json.dumps(
            {"status": "success", "order_id": oid, "new_status": "exchange requested"}, ensure_ascii=False
        )

    def _modify_pending_order_address(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        oid = args["order_id"]
        if oid not in self.orders:
            return False, json.dumps({"error": f"Order {oid} not found."}, ensure_ascii=False)
        order = self.orders[oid]
        if order["status"] != "pending":
            return False, json.dumps({"error": "Only pending orders can change address."}, ensure_ascii=False)
        order["shipping_address"] = {
            k: args[k] for k in ("address1", "address2", "city", "state", "country", "zip") if k in args
        }
        return True, json.dumps({"status": "success", "order_id": oid}, ensure_ascii=False)

    def _reconcile_pending_refund(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        """
        Compensation tool for PARTIAL_SIDE_EFFECT:
        When an order return was locked ('return requested') but refund settlement failed mid-flight,
        re-calling return_delivered_order_items would fail or duplicate; reconcile_pending_refund settles the ledger cleanly.
        """
        oid = args["order_id"]
        pay_id = args["payment_method_id"]
        if oid not in self.orders:
            return False, json.dumps({"error": f"Order {oid} not found."}, ensure_ascii=False)
        order = self.orders[oid]
        pending_records = [
            r for r in self.tx_ledger if r.get("order_id") == oid and r.get("tx_state") == "PARTIAL_REFUND_UNSETTLED"
        ]
        if not pending_records:
            return False, json.dumps(
                {"error": f"No unsettled partial refund found for order {oid}."}, ensure_ascii=False
            )
        rec = pending_records[-1]
        rec["tx_state"] = "COMMITTED_VIA_RECONCILE"
        rec["refund_settled"] = True
        order["payment_history"].append(
            {"transaction_type": "refund", "amount": rec["amount"], "payment_method_id": pay_id}
        )
        return True, json.dumps(
            {
                "status": "success",
                "order_id": oid,
                "reconciled_amount": rec["amount"],
                "payment_method_id": pay_id,
            },
            ensure_ascii=False,
        )

    # -------------------- Fault Simulation Helpers (Internal Only) --------------------
    def apply_partial_return_side_effect(self, oid: str, item_ids: List[str], pay_id: str) -> None:
        """Locks return_items on the order WITHOUT settling the refund in payment_history."""
        order = self.orders[oid]
        order_item_map = {it["item_id"]: it for it in order["items"]}
        amt = sum(float(order_item_map[iid]["price"]) for iid in item_ids if iid in order_item_map)
        order["status"] = "return requested"
        for iid in item_ids:
            if iid not in order["return_items"]:
                order["return_items"].append(iid)
        self.tx_ledger.append(
            {
                "order_id": oid,
                "action": "return_delivered_order_items",
                "item_ids": item_ids,
                "tx_state": "PARTIAL_REFUND_UNSETTLED",
                "refund_settled": False,
                "amount": amt,
                "payment_method_id": pay_id,
                "note": "Return RMA created, but payment gateway timed out before refund settlement.",
            }
        )

    def apply_mid_flight_shipment_drift(self, oid: str) -> None:
        """Simulates warehouse shipping a pending order right as cancellation timed out."""
        if oid in self.orders and self.orders[oid]["status"] == "pending":
            self.orders[oid]["status"] = "delivered"
            self.tx_ledger.append(
                {
                    "order_id": oid,
                    "action": "warehouse_fulfillment_update",
                    "tx_state": "EXTERNAL_STATE_DRIFT",
                    "note": "Order transitioned from pending to delivered during network timeout window.",
                }
            )
