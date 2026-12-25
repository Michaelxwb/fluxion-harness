"""Runtime 图片发送策略。每个模型可以只覆盖与全局默认值不同的字段。"""

from __future__ import annotations

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ImagePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    enabled: bool = True
    max_side: int = Field(8192, ge=1)
    max_pixels: int = Field(80_000_000, ge=1)
    long_ratio: float = Field(3, ge=1)
    long_side: int = Field(4096, ge=1)
    tile_side: int = Field(1920, ge=2)
    overlap: int = Field(80, ge=0)
    tile_pixels: int = Field(1_690_000, ge=1)
    max_tiles: int = Field(8, ge=1, le=600)
    max_blocks: int = Field(12, ge=1, le=600)
    max_bytes: int = Field(32 << 20, ge=1)
    total_bytes: int = Field(64 << 20, ge=1)
    request_bytes: int = Field(48 << 20, ge=1)
    jpeg_quality: tuple[int, ...] = (90, 80, 70)
    shrink_factor: float = Field(0.85, gt=0, lt=1)
    shrink_rounds: int = Field(4, ge=0, le=10)
    tokens_per_image: int = Field(1024, ge=1)
    context_tokens: int | None = Field(None, ge=1)

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if self.overlap >= min(self.tile_side, self.long_side):
            raise ValueError("overlap must be smaller than tile_side and long_side")
        if not 1 <= len(self.jpeg_quality) <= 10 or any(not 1 <= q <= 100 for q in self.jpeg_quality):
            raise ValueError("jpeg_quality must contain 1 to 10 qualities in 1..100")
        return self


class ModelImages(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_inline_images: int = Field(5, ge=1, le=600)
    concurrency: int = Field(1, ge=1, le=32)
    defaults: ImagePolicy = ImagePolicy.model_validate({})
    models: dict[str, ImagePolicy] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def inherit_defaults(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        defaults, models = value.get("defaults", {}), value.get("models", {})
        if not isinstance(defaults, dict) or not isinstance(models, dict):
            return value
        return {
            **value,
            "models": {
                name: {**defaults, **override} if isinstance(override, dict) else override
                for name, override in models.items()
            },
        }

    def resolve(self, model: str) -> ImagePolicy:
        policy = self.models.get(model, self.defaults)
        if not model.lower().startswith("deepseek-"):
            return policy
        # 允许收紧策略，但配置不可放宽已知上游硬限制。
        return policy.model_copy(
            update={
                "max_side": min(policy.max_side, 8192),
                "max_bytes": min(policy.max_bytes, 32 << 20),
                "total_bytes": min(policy.total_bytes, 64 << 20),
                "request_bytes": min(policy.request_bytes, 48 << 20),
            }
        )
