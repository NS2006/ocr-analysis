"""Training loss, in LitePulse's structure: the main answer, each stream's own answer, and a consistency term that
asks each stream to agree with the fused answer only as far as the fusion trusted it.

    L = BCE(z, y) + aux * [BCE(z_shape, y) + m * BCE(z_colour, y)]
                  + consistency * mean_r E[ w_r * (p_r - sg[p])^2 ]

z: logits, p: their sigmoid, y: 1 signed / 0 unsigned, m: 1 when the crop has colour (the colour stream says nothing
without it, like APRF's teacher-cache mask), w_r: stream r's weight averaged over the crop, sg: stop-gradient.

Two differences from APRF, both deliberate:
- The trust weights in the consistency term are detached. Left in, the gate could lower this loss by taking weight from
  whichever stream disagrees, which pushes it towards trusting one stream everywhere (gate collapse).
- Agreement is measured on probabilities, not logits: a confident logit runs to +-10, and squared it would drown the
  main loss. Shape and colour see different clues and may rightly disagree, so the term stays small.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn.functional as F

from sigcnn.model import SignatureOutput

AUX_WEIGHT = 0.3
CONSISTENCY_WEIGHT = 0.1


@dataclass
class LossParts:
    total: torch.Tensor
    main: torch.Tensor
    aux_shape: torch.Tensor
    aux_colour: torch.Tensor
    consistency: torch.Tensor

    def as_floats(self) -> dict[str, float]:
        return {name: float(value.detach()) for name, value in vars(self).items()}


def _masked_mean(values: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    return (values * mask).sum() / mask.sum().clamp(min=1.0)


def signature_loss(
    out: SignatureOutput,
    target: torch.Tensor,
    has_colour: torch.Tensor,
    sample_weight: torch.Tensor | None = None,
    aux_weight: float = AUX_WEIGHT,
    consistency_weight: float = CONSISTENCY_WEIGHT,
) -> LossParts:
    """`target` (B,) 1.0 signed, 0.0 unsigned; `has_colour` (B,) 0 or 1; `sample_weight` (B,) optional, e.g. to
    count the rarer unsigned crops more."""
    target = target.to(out.logit.dtype)
    colour = has_colour.to(out.logit.dtype)
    weight = torch.ones_like(target) if sample_weight is None else sample_weight.to(out.logit.dtype)

    def bce(logit: torch.Tensor) -> torch.Tensor:
        return F.binary_cross_entropy_with_logits(logit, target, reduction="none") * weight

    main = bce(out.logit).mean()
    aux_shape = bce(out.logit_shape).mean()
    aux_colour = _masked_mean(bce(out.logit_colour), colour)

    trust = out.weights.mean(dim=(2, 3)).detach()  # (B, 2): shape, colour
    fused = torch.sigmoid(out.logit).detach()
    agree_shape = (trust[:, 0] * (torch.sigmoid(out.logit_shape) - fused) ** 2).mean()
    agree_colour = _masked_mean(trust[:, 1] * (torch.sigmoid(out.logit_colour) - fused) ** 2, colour)
    consistency = (agree_shape + agree_colour) / 2

    total = main + aux_weight * (aux_shape + aux_colour) + consistency_weight * consistency
    return LossParts(total, main, aux_shape, aux_colour, consistency)
