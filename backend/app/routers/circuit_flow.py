"""熔断半开探测专用流程接口。

通用资源路由负责登记与审批动作；本路由承载熔断状态机的领域动作：
失败登记、探测许可领取/核对、探测结果回写、受理资格查询。
路径固定在 /api/circuit/...，注册时先于动态资源路由，避免被抢匹配。
"""
from __future__ import annotations

from fastapi import APIRouter

from app.schemas import (
    ActionResult,
    FailurePayload,
    LeaseCheckPayload,
    PermitPayload,
    PermitVerifyPayload,
    ProbeResultPayload,
)
from app.services.circuit import CircuitService
from app.services.endpoint import EndpointService

router = APIRouter(prefix="/api/circuit", tags=["熔断探测"])
service = CircuitService()


def _reply(result, message: str) -> ActionResult:
    return ActionResult(ok=result is not None, message=message, entry=result)


@router.post("/rules/{rule_id}/failures", response_model=ActionResult)
def record_failure(rule_id: int, payload: FailurePayload) -> ActionResult:
    result, message = service.record_failure(
        rule_id, now=payload.now, caller=payload.caller,
    )
    return _reply(result, message)


@router.post("/rules/{rule_id}/permits", response_model=ActionResult)
def claim_permit(rule_id: int, payload: PermitPayload) -> ActionResult:
    result, message = service.claim_probe_permit(
        rule_id, caller=payload.caller, now=payload.now,
    )
    return _reply(result, message)


@router.post("/permits/verify", response_model=ActionResult)
def verify_permit(payload: PermitVerifyPayload) -> ActionResult:
    result, message = service.verify_probe_permit(
        payload.endpoint, payload.permit_id, now=payload.now,
    )
    return _reply(result, message)


@router.post("/rules/{rule_id}/probe-results", response_model=ActionResult)
def write_probe_result(rule_id: int, payload: ProbeResultPayload) -> ActionResult:
    result, message = service.write_probe_result(
        rule_id,
        payload.permit_id,
        payload.result,
        caller=payload.caller,
        now=payload.now,
    )
    return _reply(result, message)


@router.get("/rules/{rule_id}/probe-history")
def probe_history(rule_id: int) -> dict:
    return {"items": service.get_probe_history(rule_id)}


@router.post("/admission")
def admission(payload: LeaseCheckPayload) -> dict:
    """供租约登记与值班员手工核对端点当前受理资格。"""
    allowed, reason = service.can_accept(payload.endpoint, now=payload.now)
    return {"ok": allowed, "message": reason}


@router.post("/endpoints/{entry_id}/verify", response_model=ActionResult)
def verify_at_endpoint(entry_id: int, payload: PermitVerifyPayload) -> ActionResult:
    """接收端点确认入口：端点确认前先核对半开探测许可。"""
    from app.store import store

    entry = store.find("endpoint", entry_id)
    if entry is None:
        return ActionResult(ok=False, message=f"接收端点 {entry_id} 不存在或已归档")
    key = EndpointService._endpoint_key(entry)
    if payload.endpoint and payload.endpoint != key:
        return ActionResult(
            ok=False,
            message=f"载荷端点 {payload.endpoint} 与接收端点 {entry_id} 的地址 {key} 不一致",
        )
    return _reply(
        *service.verify_probe_permit(key, payload.permit_id, now=payload.now)
    )
