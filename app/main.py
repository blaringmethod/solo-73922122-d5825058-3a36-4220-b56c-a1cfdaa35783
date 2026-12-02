"""FastAPI 入口：试片登记/更正与返磨核算。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import database as db
from .domain import (
    BIAS_MAX,
    BIAS_MIN,
    evaluate_piece,
    feasible_biases,
)
from .schemas import CouponIn, OrderIn


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="相机滤镜返磨核算 API",
    description=(
        "两只磨头 A/B 固定偏差 ∈ [-100,100]，每刀设定 ≥ 101 μm，"
        "实际去料 = 设定 + 磨头偏差。试片登记实测总去料闭区间做联合校准；"
        "核算单在所有可行偏差下判定可验收、给出下一刀整数设定范围，或提示暂停。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


# ---------------------------------------------------------------- 试片管理

@app.post("/coupons", status_code=201, tags=["试片"])
def add_coupon(payload: CouponIn):
    """登记一张试片。

    校验基于“这笔入账前最新的同批读数”，并与写入同处一个写事务：
    多个服务进程共享同一个 SQLite 库时，并发的新增/更正按顺序串行校验。
    若新增后现行试片无法同时成立（不存在任何偏差对满足全部闭区间），
    退回（409）并保留原记录。
    """
    try:
        return db.insert_coupon_checked(payload.model_dump())
    except db.Infeasible:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "REJECTED_INFEASIBLE",
                "message": "新增试片后无任何偏差对可同时满足全部现行试片，已退回并保留原记录",
                "rejected": payload.model_dump(),
            },
        )


@app.put("/coupons/{coupon_id}", tags=["试片"])
def correct_coupon(coupon_id: int, payload: CouponIn):
    """更正试片读数。

    同样在单个写事务内读取最新同批读数、校验并写入；更正后若现行试片
    无法同时成立则退回（409）并保留原记录。若目标试片在本次更正前已被
    另一请求删除，返回 404。
    """
    try:
        return db.update_coupon_checked(coupon_id, payload.model_dump())
    except db.NotFound:
        raise HTTPException(status_code=404, detail=f"试片 {coupon_id} 不存在")
    except db.Infeasible:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "REJECTED_INFEASIBLE",
                "message": "更正后无任何偏差对可同时满足全部现行试片，已退回并保留原记录",
                "rejected": payload.model_dump(),
            },
        )


@app.get("/coupons", tags=["试片"])
def get_coupons():
    return db.list_coupons()


@app.delete("/coupons/{coupon_id}", tags=["试片"])
def remove_coupon(coupon_id: int):
    if not db.delete_coupon(coupon_id):
        raise HTTPException(status_code=404, detail=f"试片 {coupon_id} 不存在")
    return {"deleted": coupon_id}


@app.get("/calibration", tags=["试片"])
def calibration():
    """查看当前校准结果：可行偏差对及其包围盒。"""
    coupons = db.list_coupons()
    pairs = feasible_biases(coupons)
    if not pairs:
        return {
            "coupon_count": len(coupons),
            "feasible": False,
            "feasible_count": 0,
            "bias_domain": {"bA": [BIAS_MIN, BIAS_MAX], "bB": [BIAS_MIN, BIAS_MAX]},
        }
    bas = [p[0] for p in pairs]
    bbs = [p[1] for p in pairs]
    return {
        "coupon_count": len(coupons),
        "feasible": True,
        "feasible_count": len(pairs),
        "bA_range": [min(bas), max(bas)],
        "bB_range": [min(bbs), max(bbs)],
        "bias_domain": {"bA": [BIAS_MIN, BIAS_MAX], "bB": [BIAS_MIN, BIAS_MAX]},
    }


# ---------------------------------------------------------------- 核算单

@app.post("/orders", tags=["核算"], status_code=201)
def create_order(payload: OrderIn):
    """一单核算多片，共用一次校准结果。

    核算瞬间读取已入账试片并快照；同单所有片使用同一份读数与可行偏差集合，
    核算期间对试片的后续更正不影响本单结果。
    """
    coupons = db.list_coupons()
    snapshot = [_public_coupon(c) for c in coupons]
    feasible = feasible_biases(snapshot)
    if not feasible:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "NO_FEASIBLE_BIAS",
                "message": "现行试片不存在共同成立的偏差对，无法核算；请先更正试片",
            },
        )

    pieces_out: list[dict] = []
    statuses = set()
    for p in payload.pieces:
        result = evaluate_piece(p.model_dump(), feasible)
        statuses.add(result["status"])
        pieces_out.append(
            {
                "piece_no": p.piece_no,
                **p.model_dump(),
                "result": result,
            }
        )

    if statuses == {"ACCEPTABLE"}:
        order_status = "ACCEPTABLE"
    elif "PAUSE" in statuses:
        order_status = "PAUSE"
    else:
        order_status = "NEXT_CUT"

    order_id = db.save_order(snapshot, feasible, pieces_out, order_status)
    return {
        "order_id": order_id,
        "status": order_status,
        "coupon_snapshot": snapshot,
        "feasible_count": len(feasible),
        "pieces": pieces_out,
    }


@app.get("/orders/{order_id}", tags=["核算"])
def get_order(order_id: int):
    order = db.get_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"核算单 {order_id} 不存在")
    return order


def _public_coupon(row: dict) -> dict:
    return {
        "cuts_a": row["cuts_a"],
        "cuts_b": row["cuts_b"],
        "setting_total": row["setting_total"],
        "measured_lo": row["measured_lo"],
        "measured_hi": row["measured_hi"],
    }
