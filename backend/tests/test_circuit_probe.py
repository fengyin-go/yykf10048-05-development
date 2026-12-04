# 熔断半开探测许可测试：E8 单许可探测、迟到回执、E9 独立恢复
import os
import shutil
import tempfile

import pytest

# 每个测试进程使用独立的 SQLite 文件，避免示例数据互相污染。
_TMP_DB = os.path.join(tempfile.mkdtemp(prefix="workbench-circuit-"), "circuit.sqlite3")
os.environ.setdefault("WORKBENCH_DB", _TMP_DB)

from app.services import circuit as circuit_module
from app.services.base import BusinessRejected
from app.services.circuit import (
    STATE_CLOSED,
    STATE_HALF_OPEN,
    STATE_OPEN,
    RESULT_FAILURE,
    RESULT_SUCCESS,
    CircuitService,
)
from app.services.endpoint import EndpointService
from app.services.lease import LeaseService
from app.store import Store, store


@pytest.fixture(autouse=True)
def reset_circuit_runtime():
    """每个用例前把 E8/E9 规则的熔断运行时复位为闭合，杜绝用例间串扰。"""
    with store.edit("circuit"):
        for row in store.rows("circuit"):
            row.update({
                "circuit_state": STATE_CLOSED,
                "failure_count": 0,
                "window_seq": 0,
                "opened_at": None,
                "recovery_expire_at": None,
                "active_permit": None,
                "permit_ledger": [],
                "probe_history": [],
                "probe_todo": None,
            })
    yield


@pytest.fixture()
def circuit():
    return CircuitService()


@pytest.fixture()
def endpoint():
    return EndpointService()


@pytest.fixture()
def lease():
    return LeaseService()


def _rule_id(endpoint_key: str) -> int:
    rule = CircuitService().rule_for_endpoint(endpoint_key)
    assert rule is not None, f"缺少 {endpoint_key} 的熔断规则"
    return int(rule["id"])


def _isolate(circuit: CircuitService, endpoint_key: str, base: float):
    """登记 4 次失败（阈值 3），让端点在 base+3 进入隔离。"""
    rule_id = _rule_id(endpoint_key)
    for index in range(4):
        rule, msg = circuit.record_failure(rule_id, now=base + index)
        assert rule is not None, msg
    assert circuit.get_entry(rule_id)["circuit_state"] == STATE_OPEN
    return rule_id


def _claim_first_permit(circuit: CircuitService, rule_id: int, base: float):
    """隔离窗口 10 秒到期后领取第一轮半开许可。"""
    ready_at = base + 4 + 10
    permit, msg = circuit.claim_probe_permit(
        rule_id, caller="调用方甲", now=ready_at,
    )
    assert permit is not None, msg
    assert permit["window_seq"] == 1
    return permit, ready_at


class TestFailureAndIsolation:
    def test_threshold_three_opens_isolation(self, circuit):
        rule_id = _rule_id("E8")
        t = 1000.0
        # 前三次失败仍在闭合内（阈值为 3，超过阈值才隔离）。
        rule = None
        for index in range(3):
            rule, msg = circuit.record_failure(rule_id, now=t + index)
            assert rule is not None
            assert rule["circuit_state"] == STATE_CLOSED
        assert rule["failure_count"] == 3

        rule, msg = circuit.record_failure(rule_id, now=t + 3)
        assert rule["circuit_state"] == STATE_OPEN
        assert "隔离" in msg
        assert rule["recovery_expire_at"] == pytest.approx(t + 3 + 10)

    def test_normal_acceptance_paused_during_window(self, circuit):
        rule_id = _isolate(circuit, "E8", 2000.0)
        allowed, _ = circuit.can_accept("E8", now=2005.0)
        assert allowed is False
        # 恢复窗口未到期不能领取许可。
        permit, msg = circuit.claim_probe_permit(rule_id, caller="调用方甲", now=2005.0)
        assert permit is None
        assert "恢复窗口" in msg

    def test_window_expiry_moves_to_half_open(self, circuit):
        rule_id = _isolate(circuit, "E8", 3000.0)
        # 到期瞬间惰性进入半开，并开启第 1 轮探测窗口。
        permit, _ = circuit.claim_probe_permit(rule_id, caller="调用方甲", now=3014.0)
        assert permit is not None and permit["window_seq"] == 1
        assert circuit.get_entry(rule_id)["circuit_state"] == STATE_HALF_OPEN


class TestSinglePermit:
    def test_concurrent_claim_issues_only_one_permit(self, circuit):
        rule_id = _isolate(circuit, "E8", 4000.0)
        first, msg1 = circuit.claim_probe_permit(rule_id, caller="调用方甲", now=4014.0)
        second, msg2 = circuit.claim_probe_permit(rule_id, caller="调用方乙", now=4015.0)
        assert first is not None and second is None
        assert "只允许一份" in msg2

        rule = circuit.get_entry(rule_id)
        assert rule["active_permit"]["permit_id"] == first["permit_id"]
        # 熔断待办已登记，等待本轮探测结果。
        assert rule["probe_todo"]["permit_id"] == first["permit_id"]

    def test_endpoint_verifies_permit_before_admission(self, circuit, endpoint):
        rule_id = _isolate(circuit, "E8", 5000.0)
        permit, _ = circuit.claim_probe_permit(rule_id, caller="调用方甲", now=5014.0)

        # 无许可的端点确认被拒。
        result, msg = endpoint.run_action(1, "端点确认")
        assert result is None
        assert "探测许可" in msg

        # 伪造许可编号不放行。
        bad, bad_msg = circuit.verify_probe_permit("E8", "PROBE-FAKE", now=5014.0)
        assert bad is None and "不匹配" in bad_msg

        # 真实许可在端点确认入口核对通过。
        ok, ok_msg = circuit.verify_probe_permit("E8", permit["permit_id"], now=5014.0)
        assert ok is not None and ok["verified"] is True
        result, msg = endpoint.run_action(1, "端点确认", permit["permit_id"])
        assert result is not None and result["probe_permit"] == permit["permit_id"]

    def test_second_caller_cannot_trigger_same_round_probe(self, circuit):
        rule_id = _isolate(circuit, "E8", 6000.0)
        first, _ = circuit.claim_probe_permit(rule_id, caller="调用方甲", now=6014.0)
        # 第二位调用方即便在窗口到期之后来领，也拿不到同轮许可。
        second, msg = circuit.claim_probe_permit(rule_id, caller="调用方乙", now=6020.0)
        assert second is None
        assert first["window_seq"] == 1
        assert "同轮" in msg


class TestProbeWriteback:
    def test_success_restores_normal_calls(self, circuit):
        rule_id = _isolate(circuit, "E8", 7000.0)
        permit, ready_at = _claim_first_permit(circuit, rule_id, 7000.0)
        rule, msg = circuit.write_probe_result(
            rule_id, permit["permit_id"], RESULT_SUCCESS,
            caller="调用方甲", now=ready_at + 1,
        )
        assert rule["circuit_state"] == STATE_CLOSED
        assert rule["failure_count"] == 0
        assert "恢复普通调用" in msg
        allowed, _ = circuit.can_accept("E8", now=ready_at + 1)
        assert allowed is True

    def test_failure_reopens_isolation_with_new_window(self, circuit):
        rule_id = _isolate(circuit, "E8", 8000.0)
        permit, ready_at = _claim_first_permit(circuit, rule_id, 8000.0)
        rule, msg = circuit.write_probe_result(
            rule_id, permit["permit_id"], RESULT_FAILURE, now=ready_at + 1,
        )
        assert rule["circuit_state"] == STATE_OPEN
        assert "重新隔离" in msg
        # 新恢复窗口仍是 10 秒。
        assert rule["recovery_expire_at"] == pytest.approx(ready_at + 1 + 10)

    def test_stale_window_result_cannot_end_new_window(self, circuit):
        rule_id = _isolate(circuit, "E8", 9000.0)
        first_permit, ready_at = _claim_first_permit(circuit, rule_id, 9000.0)
        # 第一轮探测失败 -> 重新隔离；窗口再次到期 -> 第二轮半开。
        circuit.write_probe_result(
            rule_id, first_permit["permit_id"], RESULT_FAILURE, now=ready_at + 1,
        )
        second_window_at = ready_at + 1 + 10
        second_permit, claim_msg = circuit.claim_probe_permit(
            rule_id, caller="调用方乙", now=second_window_at,
        )
        assert second_permit is not None and second_permit["window_seq"] == 2
        assert circuit.get_entry(rule_id)["circuit_state"] == STATE_HALF_OPEN

        # 第一轮窗口的迟到结果到达：不能结束第二轮窗口。
        stale, msg = circuit.write_probe_result(
            rule_id, first_permit["permit_id"], RESULT_SUCCESS, now=second_window_at + 5,
        )
        assert stale is None and "旧窗口结果不能结束新窗口" in msg
        rule = circuit.get_entry(rule_id)
        assert rule["circuit_state"] == STATE_HALF_OPEN
        assert rule["active_permit"]["permit_id"] == second_permit["permit_id"]

        # 旧结果仍可追查，且迟到的一条标注为未受理。
        history = circuit.get_probe_history(rule_id)
        stale_entries = [h for h in history if h["permit_id"] == first_permit["permit_id"]]
        assert len(stale_entries) == 2  # 第一次失败已受理 + 迟到成功未受理
        late = next(h for h in stale_entries if not h["accepted"])
        assert "旧恢复窗口" in late["note"]

        # 本轮结果到达后才能恢复普通调用。
        rule, msg = circuit.write_probe_result(
            rule_id, second_permit["permit_id"], RESULT_SUCCESS, now=second_window_at + 6,
        )
        assert rule["circuit_state"] == STATE_CLOSED

    def test_unknown_permit_result_is_refused_but_recorded(self, circuit):
        rule_id = _isolate(circuit, "E8", 10000.0)
        _, ready_at = _claim_first_permit(circuit, rule_id, 10000.0)
        result, msg = circuit.write_probe_result(
            rule_id, "PROBE-NOT-EXIST", RESULT_SUCCESS, now=ready_at + 1,
        )
        assert result is None and "不匹配" in msg
        history = circuit.get_probe_history(rule_id)
        assert any(
            h["permit_id"] == "PROBE-NOT-EXIST" and not h["accepted"] for h in history
        )


class TestLeaseAdmission:
    def test_lease_rejected_while_e8_isolated(self, circuit, lease):
        _isolate(circuit, "E8", 11000.0)
        before = lease.list_entries(page=1, size=200)[1]
        with pytest.raises(BusinessRejected) as exc:
            lease.create_entry({
                "租约编号": "LEAS-E8-BLOCK",
                "任务类型": "普通任务",
                "目标端点": "E8",
                "分配时间": "2026-12-04",
            })
        assert "熔断" in exc.value.message
        # 被拒租约没有落库，事务整体回滚。
        assert lease.list_entries(page=1, size=200)[1] == before

    def test_lease_accepted_after_round_result_success(self, circuit, lease):
        rule_id = _isolate(circuit, "E8", 12000.0)
        permit, ready_at = _claim_first_permit(circuit, rule_id, 12000.0)
        circuit.write_probe_result(
            rule_id, permit["permit_id"], RESULT_SUCCESS, now=ready_at + 1,
        )
        entry, missing = lease.create_entry({
            "租约编号": "LEAS-E8-OK",
            "任务类型": "普通任务",
            "目标端点": "E8",
            "分配时间": "2026-12-04",
        })
        assert entry is not None and missing == []
        assert entry["目标端点"] == "E8"

    def test_e9_eligibility_unaffected_by_e8(self, circuit, lease):
        _isolate(circuit, "E8", 13000.0)
        # E8 隔离中，E9 仍闭合可受理。
        assert circuit.can_accept("E9", now=13010.0)[0] is True
        entry, _ = lease.create_entry({
            "租约编号": "LEAS-E9-INDEP",
            "任务类型": "普通任务",
            "目标端点": "E9",
            "分配时间": "2026-12-04",
        })
        assert entry is not None

        # E9 自己走完半开恢复，全程不影响 E8 的隔离状态。
        e9 = _rule_id("E9")
        base = 14000.0
        for index in range(4):
            circuit.record_failure(e9, now=base + index)
        assert circuit.can_accept("E9", now=base + 5)[0] is False
        permit, _ = circuit.claim_probe_permit(e9, caller="调用方丙", now=base + 14)
        circuit.write_probe_result(e9, permit["permit_id"], RESULT_SUCCESS, now=base + 15)
        assert circuit.can_accept("E9")[0] is True
        # E8 依旧隔离，资格核对互不串扰。
        assert circuit.get_entry(_rule_id("E8"))["circuit_state"] == STATE_OPEN


class TestConcurrentClaim:
    def test_parallel_claims_get_single_permit(self):
        import threading

        circuit = CircuitService()
        rule_id = _isolate(circuit, "E8", 17000.0)
        ready_at = 17014.0
        results: list[tuple[str, object]] = []
        lock = threading.Lock()

        def worker(caller: str):
            svc = CircuitService()
            permit, msg = svc.claim_probe_permit(
                rule_id, caller=caller, now=ready_at,
            )
            with lock:
                results.append((caller, permit if permit is not None else msg))

        threads = [
            threading.Thread(target=worker, args=(f"调用方{i}",))
            for i in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        granted = [item for item in results if isinstance(item[1], dict)]
        rejected = [item for item in results if not isinstance(item[1], dict)]
        assert len(granted) == 1
        assert len(rejected) == 7
        permit_ids = {item[1]["permit_id"] for item in granted}
        assert len(permit_ids) == 1


class TestActionDispatchAndPersistence:
    def test_generic_action_endpoint_dispatches_domain_actions(self, circuit):
        rule_id = _rule_id("E8")
        base = 15000.0
        for index in range(4):
            rule, _ = circuit.run_action(rule_id, "登记失败", f"t{index}")
            assert rule is not None
        # 上面的动作没带时钟，补一次窗口到期的显式流转。
        with store.edit("circuit"):
            store.find("circuit", rule_id)["recovery_expire_at"] = base
        permit, msg = circuit.run_action(rule_id, "领取探测许可", "调用方甲")
        assert permit is not None and "许可" in msg
        again, _ = circuit.run_action(rule_id, "领取探测许可", "调用方乙")
        assert again is None
        rule, _ = circuit.run_action(rule_id, "回写探测成功", "调用方甲")
        assert rule["circuit_state"] == STATE_CLOSED

    def test_runtime_state_survives_gateway_restart(self, circuit, monkeypatch, tmp_path):
        rule_id = _isolate(circuit, "E8", 16000.0)
        permit, _ = circuit.claim_probe_permit(rule_id, caller="调用方甲", now=16014.0)
        permit_id = permit["permit_id"]

        # 模拟网关重启：把已落盘的 SQLite 文件复制到新路径，新进程用新连接
        # 重新打开；服务实例重新装配，内存里没有任何遗留状态。
        restart_db = tmp_path / "restart.sqlite3"
        shutil.copyfile(store.path, restart_db)
        monkeypatch.setenv("WORKBENCH_DB", str(restart_db))
        fresh_store = Store()
        fresh_circuit = CircuitService()
        monkeypatch.setattr(circuit_module, "store", fresh_store)

        # 半开状态与在途许可均已持久化，第二位调用方在重启后仍领不到同轮许可。
        second, msg = fresh_circuit.claim_probe_permit(
            rule_id, caller="调用方乙", now=16015.0,
        )
        assert second is None and "同轮" in msg
        row = fresh_circuit.get_entry(rule_id)
        assert row["circuit_state"] == STATE_HALF_OPEN
        assert row["active_permit"]["permit_id"] == permit_id


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
