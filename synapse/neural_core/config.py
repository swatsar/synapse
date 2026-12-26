"""Configuration for the experimental own hybrid neural core."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from synapse.neural_core.tokenizer import VOCAB_SIZE

PROTOCOL_VERSION = "1.0"


@dataclass(frozen=True)
class CoreConfig:
    """Small from-scratch hybrid core configuration (bytes -> next byte)."""

    vocab_size: int = VOCAB_SIZE
    dim: int = 48
    layers: int = 2
    heads: int = 4
    max_seq_len: int = 128
    experts: int = 4
    expert_hidden: int = 64
    top_k: int = 1
    dropout: float = 0.0
    moe_aux_weight: float = 0.01
    value_loss_weight: float = 0.2
    world_loss_weight: float = 0.1
    rope: bool = False
    rope_theta: float = 10_000.0
    kv_heads: int = 0
    kv_latent_dim: int = 0
    mtp_steps: int = 0
    qk_clip_tau: float = 0.0
    moe_shared_expert: bool = False
    moe_z_loss_weight: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "vocab_size",
            "dim",
            "layers",
            "heads",
            "max_seq_len",
            "experts",
            "expert_hidden",
            "top_k",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.dim % self.heads != 0:
            raise ValueError("dim must be divisible by heads")
        if self.max_seq_len < 8:
            raise ValueError("max_seq_len must be at least 8")
        if self.top_k > self.experts:
            raise ValueError("top_k cannot exceed experts")
        if not 0.0 <= self.dropout < 1.0:
            raise ValueError("dropout must be in [0, 1)")
        for name in ("moe_aux_weight", "value_loss_weight", "world_loss_weight"):
            weight = getattr(self, name)
            if not isinstance(weight, (int, float)) or isinstance(weight, bool):
                raise ValueError(f"{name} must be a number")
            if weight < 0.0:
                raise ValueError(f"{name} must be non-negative")
        for name in ("rope", "moe_shared_expert"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean")
        if not isinstance(self.rope_theta, (int, float)) or isinstance(self.rope_theta, bool):
            raise ValueError("rope_theta must be a number")
        if float(self.rope_theta) <= 0.0:
            raise ValueError("rope_theta must be positive")
        if self.rope and (self.dim // self.heads) % 2 != 0:
            raise ValueError("RoPE requires an even attention head dimension")
        for name in ("kv_heads", "kv_latent_dim", "mtp_steps"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.kv_heads and (self.kv_heads > self.heads or self.heads % self.kv_heads != 0):
            raise ValueError("kv_heads must divide heads and not exceed heads")
        if self.kv_heads and self.kv_latent_dim:
            raise ValueError("kv_latent_dim and kv_heads are mutually exclusive")
        if self.kv_latent_dim and self.kv_latent_dim < 1:
            raise ValueError("kv_latent_dim must be positive when enabled")
        if self.mtp_steps > 4:
            raise ValueError("mtp_steps cannot exceed 4")
        for name in ("qk_clip_tau", "moe_z_loss_weight"):
            weight = getattr(self, name)
            if not isinstance(weight, (int, float)) or isinstance(weight, bool):
                raise ValueError(f"{name} must be a number")
            if float(weight) < 0.0:
                raise ValueError(f"{name} must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"protocol_version": PROTOCOL_VERSION}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CoreConfig":
        payload = dict(data)
        payload.pop("protocol_version", None)
        allowed = cls.__dataclass_fields__.keys()
        filtered = {key: value for key, value in payload.items() if key in allowed}
        return cls(**filtered)


DEFAULT_CORE_CONFIG = CoreConfig()
TINY_CORE_CONFIG = CoreConfig(
    dim=16,
    layers=1,
    heads=2,
    max_seq_len=64,
    experts=2,
    expert_hidden=24,
    top_k=1,
)


__all__ = [
    "CoreConfig",
    "DEFAULT_CORE_CONFIG",
    "PROTOCOL_VERSION",
    "TINY_CORE_CONFIG",
]
