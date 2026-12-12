"""The paper broker's REST surface — a broker-like API for strategies.

Strategies authenticate with the short-lived PAPER token the runner injects
into their runtime config (``config["paper"]["token"]``); it is scoped to one
user + strategy, so a strategy can trade its own paper account and nothing
else. The routes mirror a real broker's: orders, trades, positions, funds,
margin.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api.deps import get_paper_broker_service
from app.core.config import Settings, get_settings
from app.core.security import (Principal, decode_paper_token,
                               get_current_user)
from app.services.paper_broker_service import PaperBrokerError

router = APIRouter(prefix="/paper", tags=["paper"])
_bearer = HTTPBearer(auto_error=False)


def require_paper_token(
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
        settings: Settings = Depends(get_settings)) -> dict:
    """The caller's paper token (user + strategy scoped)."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            "paper token required")
    payload = decode_paper_token(credentials.credentials, settings)
    if payload is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            "invalid or expired paper token")
    return payload


@router.post("/orders")
def place_order(body: dict,
                token: dict = Depends(require_paper_token),
                svc=Depends(get_paper_broker_service)) -> dict:
    try:
        return svc.place_order(token["sub"], body)
    except PaperBrokerError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.put("/orders/{order_id}")
def modify_order(order_id: str, body: dict,
                 token: dict = Depends(require_paper_token),
                 svc=Depends(get_paper_broker_service)) -> dict:
    try:
        return svc.modify_to_market(token["sub"], order_id,
                                    int(body.get("quantity") or 0))
    except PaperBrokerError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.delete("/orders/{order_id}")
def cancel_order(order_id: str,
                 token: dict = Depends(require_paper_token),
                 svc=Depends(get_paper_broker_service)) -> dict:
    return {"cancelled": svc.cancel_order(token["sub"], order_id)}


@router.get("/orders")
def orders(token: dict = Depends(require_paper_token),
           svc=Depends(get_paper_broker_service)) -> dict:
    return {"orders": svc.orders(token["sub"])}


@router.get("/trades")
def trades(token: dict = Depends(require_paper_token),
           svc=Depends(get_paper_broker_service)) -> dict:
    return {"trades": svc.trades(token["sub"])}


@router.get("/positions")
def positions(token: dict = Depends(require_paper_token),
              svc=Depends(get_paper_broker_service)) -> dict:
    return {"positions": svc.positions(token["sub"])}


@router.get("/funds")
def funds(token: dict = Depends(require_paper_token),
          svc=Depends(get_paper_broker_service)) -> dict:
    return svc.funds(token["sub"])


@router.post("/margin")
def margin(body: dict,
           token: dict = Depends(require_paper_token),
           svc=Depends(get_paper_broker_service)) -> dict:
    try:
        return svc.margin_required(token["sub"], body)
    except PaperBrokerError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


# --- the user-facing view (dashboard session, not the strategy token) --------
@router.get("/account")
def paper_account(principal: Principal = Depends(get_current_user),
                  svc=Depends(get_paper_broker_service)) -> dict:
    """The signed-in user's paper account: cash, positions and the tradebook
    (each trade carries its strategy tag)."""
    if principal.is_admin:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "paper accounts belong to a user account")
    account = svc.store.get(principal.user_id)
    return {"user_id": principal.user_id,
            "cash": float(account.get("cash", 0.0)),
            "capital": float(svc.settings.paper_capital),
            "positions": account.get("positions") or {},
            "trades": list(reversed(account.get("trades", [])))[:200]}
