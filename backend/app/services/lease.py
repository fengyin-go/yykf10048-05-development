"""租约分配领域服务。

下一份租约登记前要过熔断受理关：目标端点处于隔离或半开（且没有本轮
成功探测结论）时不予受理；不同端点的熔断规则互相独立，E8 被隔离不
影响执行端 E9 单独恢复后的受理资格。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, BusinessRejected
from app.store import store


class LeaseService(BaseModuleService):
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "目标端点", "分配时间", "过期时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing
        target = str(entry.get("目标端点") or "").strip()
        if target:
            from app.services.endpoint import EndpointService

            endpoint = EndpointService()
            matched = next(
                (row for row in store.rows("endpoint")
                 if endpoint._endpoint_key(row) == target),
                None,
            )
            if matched is not None:
                allowed, reason = endpoint.admit(matched)
                if not allowed:
                    # 抛错让 store.edit 回滚，配额扣减等副作用一并撤销。
                    raise BusinessRejected(f"租约登记被熔断规则拒绝：{reason}")
            else:
                # 没有对应端点记录时，仍按熔断规则表兜底核对，保持规则为唯一事实源。
                from app.services.circuit import CircuitService

                allowed, reason = CircuitService().can_accept(target)
                if not allowed:
                    raise BusinessRejected(f"租约登记被熔断规则拒绝：{reason}")
        return entry, []

    def after_create(self, entry):
        ttype = entry.get("任务类型", "")
        for row in store.rows("quota"):
            if row.get("配额名称", "") == ttype:
                rem = int(row.get("剩余额度", 0))
                if rem <= 0:
                    entry["abnormal"] = True
                    entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break

    def after_action(self, entry, action):
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.rows("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({"id": did, "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""), "失败原因": "租约超时未确认",
                "重投次数": 0, "负责人": entry.get("负责人", ""), "附注": "",
                "status": "草稿", "pending": True, "abnormal": True})
