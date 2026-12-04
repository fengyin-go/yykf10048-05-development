"""业务路由汇总：熔断流程路由先注册，避免被 /api/{module} 动态路径抢匹配。"""
from __future__ import annotations

from app.routers import circuit_flow, resource

ROUTERS = [circuit_flow, resource]
