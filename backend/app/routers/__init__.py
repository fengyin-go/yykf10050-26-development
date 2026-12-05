"""业务路由汇总：专用恢复链路优先注册，统一资源路由兜底。"""
from app.routers import recovery, resource

# recovery 的固定前缀 /api/recovery/... 必须先于 resource 的动态
# /api/{module}/{entry_id} 注册，避免 "recovery" 被当作模块名、路径段被当作 id。
ROUTERS = [recovery, resource]
