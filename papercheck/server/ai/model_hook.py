"""模型辅助判定的预留接口（走 adapters.py 的 ModelGateway 适配层）。

BE01 核实、AI14 核验之前不接真实模型：
- 未配置（LocalModelGateway 报告 configured=False）时一律降级为
  规则结果，finding 的 modelConsult 记 "skipped-unconfigured"；
- 配置就绪后，低置信候选（如错词复核、重复判定、残句承接判定）
  按下方 payload 约定经 gateway.complete() 送用户配置的推理端，
  返回结构由 BE07 校验。本实现不内置任何端点与密钥（AI01 §2.3），
  也不在模型异常时阻断规则结果。
"""

from __future__ import annotations

from typing import Any

from ..adapters import ModelGateway

# 模型复核请求类型（预留，供 AI14/BE01 联调时登记实际机制）。
CONSULT_KIND_TYPO_CONFIRM = "typo_confirm"  # 错词/漏字复核
CONSULT_KIND_DUP_CONFIRM = "dup_confirm"  # 重复段落判定
CONSULT_KIND_FRAGMENT_CONFIRM = "fragment_confirm"  # 残句承接判定

# 状态值（写入 finding.modelConsult）。
STATUS_RULE_ONLY = "rule-only"  # 该规则不经过模型通道（结构性核对，默认值）
STATUS_NO_GATEWAY = "no-gateway"  # 规则支持模型复核，但调用方未接 gateway
STATUS_SKIPPED_UNCONFIGURED = "skipped-unconfigured"  # 已接 gateway 但模型缺配，降级规则
STATUS_NOT_IMPLEMENTED = "not-implemented"  # 已配置但调用路径未实现（待 AI14 核验后启用）
STATUS_MODEL_ERROR = "model-error-degraded"  # 模型调用异常，降级规则


class ModelConsult:
    """检查器共用的模型复核入口。未接入时全部安全降级。"""

    def __init__(
        self,
        gateway: ModelGateway | None = None,
        model_config_id: str = "",
    ) -> None:
        self.gateway = gateway
        self.model_config_id = model_config_id

    @property
    def enabled(self) -> bool:
        return self.gateway is not None

    def consult(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """向模型请求一次复核。返回 {"used": bool, "status": str, ...}。

        仅当 gateway 已配置（describe_capability 报告 configured）时才
        调用 complete()；配置缺失或调用异常时降级为规则结果，不抛出。
        """
        if self.gateway is None:
            return {"used": False, "status": STATUS_NO_GATEWAY}
        try:
            capability = self.gateway.describe_capability(self.model_config_id)
        except Exception:
            return {"used": False, "status": STATUS_MODEL_ERROR}
        if not capability.get("configured"):
            return {
                "used": False,
                "status": STATUS_SKIPPED_UNCONFIGURED,
                "missing": capability.get("missing", []),
            }
        # 已配置时的真实调用路径（BE01 接入后生效）。当前构建不发起
        # 外部调用：实现留待 AI14 在真实环境核验出站范围后启用。
        return {"used": False, "status": STATUS_NOT_IMPLEMENTED, "kind": kind}

    def status_for(self, kind: str, payload: dict[str, Any] | None = None) -> str:
        """轻量状态查询：检查器为每条候选标注 modelConsult 用。"""
        return self.consult(kind, payload or {}).get("status", STATUS_RULE_ONLY)


def coerce_model(model: "ModelConsult | ModelGateway | None") -> ModelConsult:
    """检查器入参归一：None → 空通道；ModelGateway → 包装；ModelConsult 直用。

    AI04/AI14 接入时可直接传 adapters 的 ModelGateway 实现或 ModelConsult。
    """
    if model is None:
        return ModelConsult()
    if isinstance(model, ModelConsult):
        return model
    return ModelConsult(gateway=model)  # type: ignore[arg-type]