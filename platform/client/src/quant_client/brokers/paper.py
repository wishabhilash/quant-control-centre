"""The paper broker client: a thin HTTP client to the platform's paper broker.

The platform keeps the books (cash, positions, order book, tradebook) in S3;
this client just speaks its REST API — exactly like ``DhanClient`` speaks
``api.dhan.co``. Fills are priced by the platform from its own tick snapshot,
charges are computed there, and every order is attributed by the tag the
session stamps.

The runner injects the connection as ``config["paper"] = {"url", "token"}``;
the token is scoped to this strategy's paper account.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .base import (BrokerClient, BrokerError, OrderRequest, OrderResult,
                   ORDER_TYPE_LIMIT)

__all__ = ["PaperClient"]


class PaperClient(BrokerClient):
    name = "paper"

    def __init__(self, url: str, token: str, transport=None):
        if not url or not token:
            raise BrokerError(
                "paper broker connection missing — the runner injects "
                "config['paper'] = {url, token}; is the paper broker "
                "connected for this account?")
        self.base_url = url.rstrip("/")
        self.token = token
        self._transport = transport or self._requests

    @classmethod
    def from_config(cls, section: Dict[str, Any],
                    config: Optional[Dict[str, Any]] = None) -> "PaperClient":
        """The connection comes from ``config["paper"]`` (the runner injects
        url + token there); the brokers section only marks the connection."""
        section = section or {}
        paper = (config or {}).get("paper") or {}
        return cls(str(paper.get("url") or section.get("url", "")),
                   str(paper.get("token") or section.get("token", "")))

    # --- transport -----------------------------------------------------------
    def _requests(self, method: str, url: str, headers: Dict[str, str],
                  body: Optional[dict]) -> Any:
        import requests
        return requests.request(method, url, headers=headers, json=body,
                                timeout=20)

    def _req(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}",
                   "Content-Type": "application/json"}
        try:
            resp = self._transport(method.upper(), f"{self.base_url}{path}",
                                   headers, body)
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 — surfaced, never swallowed
            raise BrokerError(
                f"paper broker unreachable ({type(exc).__name__}: {exc})") from exc
        if not (200 <= getattr(resp, "status_code", 0) <= 299):
            detail = payload.get("detail") if isinstance(payload, dict) else payload
            raise BrokerError(f"paper broker refused ({resp.status_code}): {detail}")
        return payload if isinstance(payload, dict) else {}

    # --- the trade surface ---------------------------------------------------
    def place_order(self, req: OrderRequest) -> OrderResult:
        order = self._req("POST", "/orders", {
            "symbol": req.symbol, "side": req.side,
            "quantity": int(req.quantity), "order_type": req.order_type,
            "price": float(req.price), "product": req.product,
            "tag": req.tag,
        })
        return self._result(order)

    def modify_order_to_market(self, order_id: str, quantity: int) -> OrderResult:
        order = self._req("PUT", f"/orders/{order_id}",
                          {"quantity": int(quantity)})
        return self._result(order)

    def cancel_order(self, order_id: str) -> bool:
        return bool(self._req("DELETE", f"/orders/{order_id}").get("cancelled"))

    def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        for order in self.list_orders():
            if str(order.get("orderId")) == str(order_id):
                return order
        return None

    def list_orders(self) -> List[Dict[str, Any]]:
        return list(self._req("GET", "/orders").get("orders") or [])

    def available_balance(self) -> float:
        return float(self._req("GET", "/funds").get("cash", 0.0))

    def get_positions(self) -> List[Dict[str, Any]]:
        return list(self._req("GET", "/positions").get("positions") or [])

    def margin_required(self, req: OrderRequest) -> Dict[str, Any]:
        return self._req("POST", "/margin", {
            "symbol": req.symbol, "quantity": int(req.quantity),
            "product": req.product, "price": float(req.price),
        })

    # --- helpers -------------------------------------------------------------
    @staticmethod
    def _result(order: Dict[str, Any]) -> OrderResult:
        return OrderResult(
            order_id=str(order.get("orderId", "")),
            status=str(order.get("orderStatus", "PENDING")),
            traded_price=float(order.get("averageTradedPrice") or 0.0),
            filled_qty=int(order.get("filledQty") or 0),
            raw=order)
