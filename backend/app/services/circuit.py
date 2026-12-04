"""熔断规则领域服务。

在通用登记/确认骨架之外实现半开探测许可的完整状态机：

- 闭合：普通受理正常，``登记失败`` 累计连续失败次数；
- 隔离（打开）：连续失败超过失败阈值后进入，普通受理暂停一个恢复窗口；
- 半开：恢复窗口到期后进入，只允许领取一份半开探测许可，
  并发领取的第二位调用方拿不到同轮资格；
- 探测结果按许可轮次回写：成功才恢复闭合，失败重新隔离；
  旧窗口迟到的结果不能结束新窗口，但会留存在探测历史中可追查。

运行时状态直接挂在熔断规则记录上，由 SQLite 仓库持久化，
网关/接收端点重启后同轮许可与待办仍然有效。
"""
from __future__ import annotations

import time
import uuid
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

STATE_CLOSED = "闭合"
STATE_OPEN = "隔离"
STATE_HALF_OPEN = "半开"
RESULT_SUCCESS = "成功"
RESULT_FAILURE = "失败"

# 记录审批动作之外的领域动作，通用动作入口也会分派到这里。
DOMAIN_ACTIONS = ["登记失败", "领取探测许可", "回写探测成功", "回写探测失败"]


def _to_int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


class CircuitService(BaseModuleService):
    MODULE = "circuit"
    ENTITY = "熔断规则"
    OPERATION_TERM = "熔断确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["规则名称", "关联端点", "失败阈值", "半开探测", "恢复窗口", "负责人", "附注"]
    REQUIRED_FIELDS = ["规则名称", "失败阈值", "半开探测"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"熔断确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------ 工具
    def _now(self, now: float | None) -> float:
        return time.time() if now is None else now

    def _runtime(self, rule: dict[str, Any]) -> dict[str, Any]:
        """补齐运行时字段；示例数据没有这些键，首次触碰时归一化。"""
        rule.setdefault("circuit_state", STATE_CLOSED)
        rule.setdefault("failure_count", 0)
        rule.setdefault("window_seq", 0)
        rule.setdefault("opened_at", None)
        rule.setdefault("recovery_expire_at", None)
        rule.setdefault("active_permit", None)
        rule.setdefault("permit_ledger", [])
        rule.setdefault("probe_history", [])
        rule.setdefault("probe_todo", None)
        return rule

    def _threshold(self, rule: dict[str, Any]) -> int:
        return max(1, _to_int(rule.get("失败阈值"), 3))

    def _window_seconds(self, rule: dict[str, Any]) -> int:
        return max(1, _to_int(rule.get("恢复窗口"), 10))

    def rule_for_endpoint(self, endpoint_key: str) -> dict[str, Any] | None:
        """按关联端点找到熔断规则；一个端点只取第一条命中的规则。"""
        if not endpoint_key:
            return None
        return next(
            (row for row in store.rows(self.MODULE)
             if str(row.get("关联端点") or "") == str(endpoint_key)),
            None,
        )

    def _refresh_state(self, rule: dict[str, Any], now: float) -> dict[str, Any]:
        """惰性状态流转：隔离达到恢复窗口条件后进入半开并开启新一轮窗口。"""
        runtime = self._runtime(rule)
        expire_at = runtime.get("recovery_expire_at")
        if runtime["circuit_state"] == STATE_OPEN and expire_at is not None and now >= expire_at:
            runtime["circuit_state"] = STATE_HALF_OPEN
            runtime["window_seq"] += 1
            # 新一轮窗口尚未发放许可，等待调用方领取。
            runtime["active_permit"] = None
            runtime["probe_todo"] = None
        return runtime

    # ---------------------------------------------------------- 失败与隔离
    def record_failure(
        self, rule_id: int, *, now: float | None = None, caller: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """登记一次普通调用失败，连续失败超过阈值即开启隔离。"""
        with store.edit(self.MODULE):
            rule = store.find(self.MODULE, rule_id)
            if rule is None:
                return None, f"{self.ENTITY} {rule_id} 不存在或已归档"
            runtime = self._runtime(rule)
            moment = self._now(now)
            self._refresh_state(runtime, moment)
            if runtime["circuit_state"] == STATE_HALF_OPEN:
                return None, "端点处于半开窗口，失败请通过探测结果回写，不再累计普通失败"
            runtime["failure_count"] += 1
            threshold = self._threshold(runtime)
            if runtime["circuit_state"] == STATE_CLOSED and runtime["failure_count"] > threshold:
                runtime["circuit_state"] = STATE_OPEN
                runtime["opened_at"] = moment
                runtime["recovery_expire_at"] = moment + self._window_seconds(runtime)
                runtime["active_permit"] = None
                runtime["probe_todo"] = None
                return runtime, (
                    f"连续失败 {runtime['failure_count']} 次超过阈值 {threshold}，"
                    f"端点 {runtime.get('关联端点') or rule_id} 已隔离，普通受理暂停"
                )
            return runtime, f"已登记失败，连续失败 {runtime['failure_count']}/{threshold}"

    # ------------------------------------------------------------- 探测许可
    def claim_probe_permit(
        self, rule_id: int, *, caller: str | None = None, now: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """半开窗口领取探测许可；同轮并发领取只发一份有效许可。"""
        with store.edit(self.MODULE):
            rule = store.find(self.MODULE, rule_id)
            if rule is None:
                return None, f"{self.ENTITY} {rule_id} 不存在或已归档"
            runtime = self._refresh_state(rule, self._now(now))
            if runtime["circuit_state"] == STATE_CLOSED:
                return None, "熔断处于闭合状态，无需半开探测许可"
            if runtime["circuit_state"] == STATE_OPEN:
                return None, "恢复窗口尚未到期，不能领取半开探测许可"
            active = runtime.get("active_permit")
            if active and active.get("window_seq") == runtime["window_seq"]:
                return None, (
                    f"第 {runtime['window_seq']} 轮半开探测许可已由"
                    f"「{active.get('caller') or '先到调用方'}」领取，同轮只允许一份有效探测许可"
                )
            permit = {
                "permit_id": f"PROBE-{rule_id}-R{runtime['window_seq']}-{uuid.uuid4().hex[:8]}",
                "window_seq": runtime["window_seq"],
                "caller": caller or "",
                "claimed_at": self._now(now),
                "verified": False,
            }
            runtime["active_permit"] = permit
            runtime["permit_ledger"].append(dict(permit))
            runtime["probe_todo"] = {
                "permit_id": permit["permit_id"],
                "window_seq": permit["window_seq"],
                "status": "等待探测结果",
            }
            return permit, f"已发放第 {permit['window_seq']} 轮半开探测许可 {permit['permit_id']}"

    def verify_probe_permit(
        self, endpoint_key: str, permit_id: str, *, now: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """接收端点在端点确认入口核对半开探测许可。"""
        with store.edit(self.MODULE):
            rule = self.rule_for_endpoint(endpoint_key)
            if rule is None:
                return None, f"端点 {endpoint_key} 未配置熔断规则，无需核对探测许可"
            runtime = self._refresh_state(rule, self._now(now))
            active = runtime.get("active_permit")
            if runtime["circuit_state"] != STATE_HALF_OPEN or not active:
                return None, f"端点 {endpoint_key} 当前不在半开窗口，没有待核对的探测许可"
            ledger_entry = next(
                (item for item in runtime.get("permit_ledger", [])
                 if item.get("permit_id") == permit_id),
                None,
            )
            if ledger_entry is not None and ledger_entry.get("window_seq") != runtime["window_seq"]:
                return None, "探测许可属于旧恢复窗口，不能在当前窗口放行"
            if active.get("permit_id") != permit_id:
                return None, "半开探测许可编号不匹配，端点确认不予放行"
            active["verified"] = True
            return active, f"许可 {permit_id} 核对通过，允许向端点 {endpoint_key} 放行本次探测"

    # ------------------------------------------------------------- 结果回写
    def write_probe_result(
        self,
        rule_id: int,
        permit_id: str,
        result: str,
        *,
        caller: str | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """探测结果回写熔断待办，按本轮结果决定恢复或重新隔离。"""
        with store.edit(self.MODULE):
            rule = store.find(self.MODULE, rule_id)
            if rule is None:
                return None, f"{self.ENTITY} {rule_id} 不存在或已归档"
            runtime = self._refresh_state(rule, self._now(now))
            verdict = RESULT_SUCCESS if str(result).strip() == RESULT_SUCCESS else RESULT_FAILURE
            active = runtime.get("active_permit")
            ledger_entry = next(
                (item for item in runtime.get("permit_ledger", [])
                 if item.get("permit_id") == permit_id),
                None,
            )
            history_entry = {
                "permit_id": permit_id,
                "window_seq": ledger_entry["window_seq"] if ledger_entry else None,
                "result": verdict,
                "caller": caller or (
                    ledger_entry.get("caller") if ledger_entry
                    else (active.get("caller") if active else "")
                ),
                "completed_at": self._now(now),
                "accepted": False,
                "note": "",
            }
            # 旧恢复窗口的迟到结果：台账可查但已不是在途许可，
            # 留痕可追查，不能结束当前新窗口。
            if ledger_entry is not None and (
                not active or active.get("permit_id") != permit_id
            ) and ledger_entry["window_seq"] != runtime["window_seq"]:
                history_entry["note"] = "旧恢复窗口迟到结果，当前窗口不变"
                runtime["probe_history"].append(history_entry)
                return None, (
                    f"许可 {permit_id} 属于第 {ledger_entry['window_seq']} 轮旧窗口，"
                    f"当前已是第 {runtime['window_seq']} 轮窗口，旧窗口结果不能结束新窗口"
                )
            if not active:
                history_entry["note"] = "没有在途探测许可，结果不予受理"
                runtime["probe_history"].append(history_entry)
                return None, "当前没有在途的半开探测许可，探测结果不予受理"
            if active.get("permit_id") != permit_id:
                history_entry["window_seq"] = active.get("window_seq")
                history_entry["note"] = "许可编号不匹配，结果不予受理"
                runtime["probe_history"].append(history_entry)
                return None, "探测许可编号不匹配，不能回写本轮熔断待办"
            permit_round = active.get("window_seq")
            history_entry["window_seq"] = permit_round
            history_entry["accepted"] = True
            runtime["probe_history"].append(history_entry)
            runtime["active_permit"] = None
            runtime["probe_todo"] = None
            if verdict == RESULT_SUCCESS:
                runtime["circuit_state"] = STATE_CLOSED
                runtime["failure_count"] = 0
                runtime["opened_at"] = None
                runtime["recovery_expire_at"] = None
                return runtime, (
                    f"第 {permit_round} 轮探测成功，端点 {runtime.get('关联端点') or rule_id} "
                    "恢复普通调用"
                )
            moment = self._now(now)
            runtime["circuit_state"] = STATE_OPEN
            runtime["opened_at"] = moment
            runtime["recovery_expire_at"] = moment + self._window_seconds(runtime)
            return runtime, (
                f"第 {permit_round} 轮探测失败，端点 {runtime.get('关联端点') or rule_id} "
                "重新隔离，等待下一个恢复窗口"
            )

    def get_probe_history(self, rule_id: int) -> list[dict[str, Any]]:
        """上一轮已经结束的探测结果仍可追查。"""
        rule = store.find(self.MODULE, rule_id)
        if rule is None:
            return []
        return list(self._runtime(rule).get("probe_history", []))

    # ------------------------------------------------------------- 受理判断
    def can_accept(
        self, endpoint_key: str, *, now: float | None = None,
    ) -> tuple[bool, str]:
        """供接收端点与下一份租约登记判断普通受理是否放行。"""
        with store.edit(self.MODULE):
            rule = self.rule_for_endpoint(endpoint_key)
            if rule is None:
                return True, f"端点 {endpoint_key} 未配置熔断规则，受理不受限"
            runtime = self._refresh_state(rule, self._now(now))
            state = runtime["circuit_state"]
            if state == STATE_CLOSED:
                return True, f"端点 {endpoint_key} 熔断闭合，允许普通受理"
            if state == STATE_OPEN:
                return False, f"端点 {endpoint_key} 隔离中，恢复窗口到期前暂停普通受理"
            return False, f"端点 {endpoint_key} 半开中，仅允许持有效探测许可的探测流量"

    # ------------------------------------------------------------- 动作分派
    def _run_action(self, entry_id: int, action: str, remark: str | None = None):
        if action == "登记失败":
            return self.record_failure(entry_id, caller=remark)
        if action == "领取探测许可":
            return self.claim_probe_permit(entry_id, caller=remark)
        if action in ("回写探测成功", "回写探测失败"):
            rule = store.find(self.MODULE, entry_id)
            if rule is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            active = self._runtime(rule).get("active_permit")
            if not active:
                return None, "当前没有在途的半开探测许可，无法回写探测结果"
            verdict = RESULT_SUCCESS if action == "回写探测成功" else RESULT_FAILURE
            return self.write_probe_result(
                entry_id, active["permit_id"], verdict, caller=remark,
            )
        return super()._run_action(entry_id, action, remark)

    def domain_snapshot(self) -> dict[str, Any]:
        snapshot = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        snapshot["circuit_states"] = {
            state: sum(1 for row in rows if row.get("circuit_state", STATE_CLOSED) == state)
            for state in (STATE_CLOSED, STATE_OPEN, STATE_HALF_OPEN)
        }
        snapshot["active_permits"] = sum(1 for row in rows if row.get("active_permit"))
        return snapshot
