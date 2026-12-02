"""并发/交错写入测试。

覆盖用户场景：
- 一人新增试片、另一人同时更正试片：两笔都对“入账前最新读数”单独可行，
  但合在一起不可行。修复后必须恰好一笔成功、另一笔 409 退回；任何顺序
  都不能出现“两笔都收”，也不能让开单在下一步找不到共同偏差。
- 更正时目标试片已被另一请求先行删除：更正返回 404。
- 试片校验进行中，核算员仍能用同一份已入账读数核算整单并存单；
  已存的单继续按原快照查询。
- 以上规则在**多个服务进程共用本机同一个 SQLite 库**时同样成立。
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest

COUPON1 = dict(
    cuts_a=10, cuts_b=5, setting_total=1515, measured_lo=1590, measured_hi=1640
)
COUPON2 = dict(
    cuts_a=4, cuts_b=11, setting_total=1515, measured_lo=1555, measured_hi=1595
)
# 新增试片：与 COUPON1+COUPON2 同时成立（2 个偏差对）
COUPON_X = dict(
    cuts_a=10, cuts_b=5, setting_total=1515, measured_lo=1570, measured_hi=1590
)
# 对 COUPON2 的更正：与 COUPON1 单独成立（1 个偏差对），但与 COUPON_X 无交集
COUPON2_TIGHT = dict(
    cuts_a=4, cuts_b=11, setting_total=1515, measured_lo=1555, measured_hi=1555
)

PIECE = dict(
    piece_no=1,
    initial_thickness=2000,
    scratch_depth=1700,
    min_final_thickness=150,
    cuts_a_done=10,
    cuts_b_done=5,
    setting_total_used=1515,
    next_head="B",
)


# ---------------------------------------------------------------- 多进程服务


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def _uvicorn_pair(db_path):
    """启动两个独立服务进程，共用同一个 SQLite 库文件。

    子进程通过“停止文件”优雅退出：测试环境的沙箱不允许向子进程发信号。
    """
    import subprocess
    import sys

    runner = Path(__file__).resolve().parent / "_server_runner.py"
    ports = [_free_port(), _free_port()]
    stop_files = [db_path.parent / f"stop-{p}.flag" for p in ports]
    procs = []
    try:
        for port, stop_file in zip(ports, stop_files):
            if stop_file.exists():
                stop_file.unlink()
            procs.append(
                subprocess.Popen(
                    [sys.executable, str(runner), str(stop_file), str(port), str(db_path)],
                    cwd=str(Path(__file__).resolve().parents[1]),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
        clients = [httpx.Client(base_url=f"http://127.0.0.1:{p}", timeout=30) for p in ports]
        for client in clients:
            deadline = time.time() + 20
            while True:
                try:
                    client.get("/calibration")
                    break
                except httpx.HTTPError:
                    if time.time() > deadline:
                        raise RuntimeError("uvicorn 启动超时")
                    time.sleep(0.05)
        yield clients
    finally:
        for client in locals().get("clients", []):
            client.close()
        for stop_file in stop_files:
            stop_file.touch()
        for proc in procs:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                pass


def _reset(clients):
    """清空试片：删除后重新登记 COUPON1 / COUPON2。"""
    c = clients[0]
    for row in c.get("/coupons").json():
        c.delete(f"/coupons/{row['id']}")
    assert c.post("/coupons", json=COUPON1).status_code == 201
    r = c.post("/coupons", json=COUPON2)
    assert r.status_code == 201
    return r.json()["id"]


def _run_both(fn1, fn2):
    """两个请求在尽可能接近的时刻同时发出。"""
    barrier = threading.Barrier(2)

    def wrap(fn):
        barrier.wait()
        return fn()

    results = [None, None]
    threads = [
        threading.Thread(target=lambda: results.__setitem__(0, wrap(fn1))),
        threading.Thread(target=lambda: results.__setitem__(1, wrap(fn2))),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_interleaved_add_and_correct_never_both_accepted(tmp_path):
    """新增 X 与更正 2 交错：恰好一笔成功，另一笔 409；随后开单成功。"""
    db_path = tmp_path / "shared-race.db"
    with _uvicorn_pair(db_path) as (c1, c2):
        cid2 = _reset([c1, c2])
        for trial in range(8):
            if trial:
                cid2 = _reset([c1, c2])

            def add_x():
                return c1.post("/coupons", json=COUPON_X)

            def correct_2():
                return c2.put(f"/coupons/{cid2}", json=COUPON2_TIGHT)

            add_resp, put_resp = _run_both(add_x, correct_2)
            add_ok = add_resp.status_code == 201
            put_ok = put_resp.status_code == 200

            assert add_ok ^ put_ok, (
                f"第 {trial} 轮应恰好一笔成功，实际 add={add_resp.status_code} "
                f"put={put_resp.status_code}"
            )
            rejected = add_resp if put_ok else put_resp
            assert rejected.status_code == 409
            assert rejected.json()["detail"]["error"] == "REJECTED_INFEASIBLE"

            # 最终库状态是某一个成功写入后的状态：新增成功则 3 张，否则仍是 2 张
            expected_count = 3 if add_ok else 2
            cal = c1.get("/calibration").json()
            assert cal["coupon_count"] == expected_count
            assert cal["feasible"] and cal["feasible_count"] > 0
            assert len(c1.get("/coupons").json()) == expected_count

            # 下一步开单必须仍能找到共同偏差，并用当前读数快照
            order = c1.post("/orders", json={"pieces": [PIECE]})
            assert order.status_code == 201, order.text
            body = order.json()
            assert body["feasible_count"] == cal["feasible_count"]
            assert len(body["coupon_snapshot"]) == expected_count


def test_correct_after_other_process_deleted_returns_404(tmp_path):
    """另一服务进程先删除试片，随后更正返回 404（共享同一库可见）。"""
    db_path = tmp_path / "shared-delete.db"
    with _uvicorn_pair(db_path) as (c1, c2):
        cid2 = _reset([c1, c2])

        # 先由进程 1 删除
        assert c1.delete(f"/coupons/{cid2}").status_code == 200
        # 进程 2 再更正：目标已不存在
        r = c2.put(f"/coupons/{cid2}", json=COUPON2_TIGHT)
        assert r.status_code == 404
        assert c2.get("/coupons").json()[0]["id"] != cid2
        assert len(c2.get("/coupons").json()) == 1


def test_concurrent_delete_and_correct_is_coherent(tmp_path):
    """删除与更正并发：结果只能是 404+删除成功，或 200+删除成功，无其它组合。"""
    db_path = tmp_path / "shared-delete-race.db"
    with _uvicorn_pair(db_path) as (c1, c2):
        for trial in range(5):
            cid2 = _reset([c1, c2])
            put_resp, del_resp = _run_both(
                lambda: c2.put(f"/coupons/{cid2}", json=COUPON2_TIGHT),
                lambda: c1.delete(f"/coupons/{cid2}"),
            )
            assert del_resp.status_code == 200
            assert put_resp.status_code in (200, 404)

            remaining = c1.get("/coupons").json()
            if put_resp.status_code == 404:
                # 删除先生效：更正不能复活也不能改到别的记录
                assert cid2 not in [r["id"] for r in remaining]
            else:
                assert cid2 not in [r["id"] for r in remaining]  # 仍被删除


# ---------------------------------------------------------------- 校验期间开单


def test_order_zeroed_while_coupon_validation_in_flight(client, monkeypatch):
    """试片校验占用写事务期间，核算与存单仍使用同一份已入账读数。"""
    from fastapi.testclient import TestClient

    from app.domain import feasible_biases as real_feasible
    from app.main import app

    c, database = client
    c.post("/coupons", json=COUPON1)
    cid2 = c.post("/coupons", json=COUPON2).json()["id"]

    gate_entered = threading.Event()

    def slow_feasible(coupons):
        # 只在“新增后包含 3 张试片”的校验里变慢，模拟真实校验窗口
        if len(coupons) >= 3:
            gate_entered.set()
            time.sleep(1.5)
        return real_feasible(coupons)

    monkeypatch.setattr(database, "feasible_biases", slow_feasible)

    with TestClient(app) as writer:
        result = {}

        def add():
            result["resp"] = writer.post("/coupons", json=COUPON_X)

        thread = threading.Thread(target=add)
        thread.start()
        assert gate_entered.wait(5), "新增校验未进入慢窗口"

        # 校验未提交时：读到的仍是两份已入账读数，开单成功
        during = c.get("/coupons").json()
        assert len(during) == 2
        assert c.get("/calibration").json()["feasible_count"] == 26

        order = c.post("/orders", json={"pieces": [PIECE]})
        assert order.status_code == 201, order.text
        body = order.json()
        assert len(body["coupon_snapshot"]) == 2
        assert body["feasible_count"] == 26
        assert body["pieces"][0]["result"]["setting_range"] == [107, 207]
        order_id = body["order_id"]

        thread.join(timeout=10)
        assert result["resp"].status_code == 201

    # 新试片已入账，当前校准变为 3 张可同时成立（2 个偏差对）
    assert c.get("/calibration").json()["feasible_count"] == 2
    assert len(c.get("/coupons").json()) == 3

    # 已存的单继续按原快照查询：仍是 2 张试片、26 个偏差对
    saved = c.get(f"/orders/{order_id}").json()
    assert saved["feasible_count"] == 26
    assert len(saved["coupon_snapshot"]) == 2
    assert saved["pieces"][0]["result"]["setting_range"] == [107, 207]

    # 冲突的更正：若先于/晚于新增，都必须按最新读数退回或成功，绝不留坏状态
    r = c.put(f"/coupons/{cid2}", json=COUPON2_TIGHT)
    assert r.status_code == 409  # X 已入账，再收窄 C2 无共同偏差
    assert c.get("/calibration").json()["feasible_count"] == 2
    assert c.get(f"/orders/{order_id}").json()["feasible_count"] == 26
