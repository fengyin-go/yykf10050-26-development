"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    # 允许验收脚本把 credential / signer / request_id 等参数平铺在请求体里，
    # 路由层会把额外字段与 params 合并后交给领域服务。
    model_config = ConfigDict(extra="allow")

    action: str
    remark: str | None = None
    # 流程类动作的参数：异常批次凭据、恢复范围、请求幂等号、签字人等。
    # 通用 CRUD 动作不使用该字段；各领域服务自行解释。
    params: dict[str, Any] = Field(default_factory=dict)
