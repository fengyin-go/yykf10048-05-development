"""接收端点领域服务。

端点确认入口负责核对半开探测许可：端点处于半开窗口时，
只有许可编号、轮次都匹配的探测请求才能放行，普通调用一律拒绝。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class EndpointService(BaseModuleService):
    MODULE = "endpoint"
    ENTITY = "接收端点"
    OPERATION_TERM = "端点确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["端点地址", "协议类型", "认证方式", "速率上限", "负责人", "附注"]
    REQUIRED_FIELDS = ["端点地址", "协议类型", "认证方式"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"端点确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(
        self, entry_id: int, action: str, remark: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._run_action(entry_id, action, remark)

    def _run_action(
        self, entry_id: int, action: str, remark: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        if action == "端点确认":
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            # 延迟导入避免模块加载期的循环依赖。
            from app.services.circuit import CircuitService

            circuit = CircuitService()
            allowed, reason = circuit.can_accept(self._endpoint_key(entry))
            if allowed:
                return super()._run_action(entry_id, action, remark)
            permit_id = (remark or "").strip()
            if not permit_id:
                return None, f"{reason}；端点确认需携带半开探测许可"
            permit, verify_msg = circuit.verify_probe_permit(
                self._endpoint_key(entry), permit_id,
            )
            if permit is None:
                return None, f"{reason}；{verify_msg}"
            result, msg = super()._run_action(entry_id, action, remark)
            if result is not None:
                result["probe_permit"] = permit_id
                msg = f"{msg}（探测许可 {permit_id} 核对通过）"
            return result, msg
        return super()._run_action(entry_id, action, remark)

    @staticmethod
    def _endpoint_key(entry: dict[str, Any]) -> str:
        """熔断规则的「关联端点」以端点地址作为匹配标识。"""
        return str(entry.get("端点地址") or "")

    def admit(self, entry: dict[str, Any]) -> tuple[bool, str]:
        """普通受理前的熔断把关，供租约登记复用。"""
        from app.services.circuit import CircuitService

        return CircuitService().can_accept(self._endpoint_key(entry))
