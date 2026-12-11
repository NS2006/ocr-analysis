"""Two-stream CNN with adaptive stream fusion: is a signing space signed?

    ink (L)  -> shape stream  --\
                                 adaptive fusion (per position) -> trunk -> P(signed)
    a, b     -> colour stream --/

The shape stream learns stroke shape (curves, loops, pressure) and works on any scan; the colour stream learns where
the ink changes colour (a pen against a stamp of another colour). The fusion follows APRF in LitePulse: a quality
estimator shared by both streams scores each one at every position of the feature map, a softmax across the two
turns the scores into trust weights that sum to 1, and each stream is scaled by its weight. Where pen and stamp
differ in colour the colour stream can earn the weight; where they do not (a grey scan, faded ink, similar shades)
the weight moves to shape. A crop without colour gets no colour weight by rule (`has_colour`), not by learning.

Unlike APRF, whose three face regions share one encoder and are summed, the two streams come from different encoders,
so they are scaled and concatenated rather than added. Each stream also has its own head, used only in training
(`SignatureOutput.logit_shape`, `logit_colour`), so neither can be left untrained by the gate.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
from torch import nn

STREAM_CHANNELS = 32  # both streams end at this width, so one quality estimator scores both
QUALITY_HIDDEN = 16
MASKED = -1.0e4  # a score no softmax gives weight to (finite, so an exported graph never meets inf - inf)


def conv_bn_relu(cin: int, cout: int) -> nn.Sequential:
    """3x3 convolution, batch norm, ReLU; size kept. The bias is the batch norm's."""
    return nn.Sequential(nn.Conv2d(cin, cout, 3, padding=1, bias=False), nn.BatchNorm2d(cout), nn.ReLU(inplace=True))


def avg_max_pool(x: torch.Tensor) -> torch.Tensor:
    """(B, C, H, W) to (B, 2C): the average says how much of the crop looks like a feature, the maximum whether it
    shows anywhere (a small signature covers a tenth of the crop, which an average alone would dilute)."""
    return torch.cat([x.mean(dim=(2, 3)), x.amax(dim=(2, 3))], dim=1)


class AdaptiveStreamFusion(nn.Module):
    """APRF-style trust per position: (B, C, H, W) shape and colour features to (B, 2C, H, W) fused features and
    (B, 2, H, W) weights (shape first), which sum to 1 at every position."""

    def __init__(self, channels: int = STREAM_CHANNELS, hidden: int = QUALITY_HIDDEN) -> None:
        super().__init__()
        # Linear(C -> hidden) + ReLU + Linear(hidden -> 1) as in APRF, applied at every position as 1x1 convolutions,
        # and shared by both streams so their scores are on one scale.
        self.quality = nn.Sequential(nn.Conv2d(channels, hidden, 1), nn.ReLU(inplace=True), nn.Conv2d(hidden, 1, 1))

    def forward(
        self, shape: torch.Tensor, colour: torch.Tensor, has_colour: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        scores = torch.cat([self.quality(shape), self.quality(colour)], dim=1)
        no_colour = (1.0 - has_colour.to(scores.dtype)).view(-1, 1, 1, 1)
        mask = torch.cat([torch.zeros_like(no_colour), no_colour * MASKED], dim=1)
        weights = torch.softmax(scores + mask, dim=1)
        fused = torch.cat([shape * weights[:, :1], colour * weights[:, 1:]], dim=1)
        return fused, weights


@dataclass
class SignatureOutput:
    logit: torch.Tensor  # (B,) the answer: sigmoid gives P(signed)
    logit_shape: torch.Tensor  # (B,) the shape stream's own answer, for training only
    logit_colour: torch.Tensor  # (B,) the colour stream's own answer, for training only (masked when no colour)
    weights: torch.Tensor  # (B, 2, H, W) trust per position: [:, 0] shape, [:, 1] colour

    @property
    def colour_trust(self) -> torch.Tensor:
        """(B,) the colour stream's average weight over the crop: how far colour decided it."""
        return self.weights[:, 1].mean(dim=(1, 2))


class SignatureNet(nn.Module):
    """Input (B, 3, 128, 384): ink, a, b (`sigcnn.lab.to_input`), and has_colour (B,) as 0 or 1. About 143k
    parameters.

        shape:  Conv 1->16, pool, Conv 16->32, pool                    -> 32 x 32 x 96
        colour: Conv 2->8, pool, Conv 8->16, pool, 1x1 Conv 16->32     -> 32 x 32 x 96
        fusion: trust per position, scale, concatenate                 -> 64 x 32 x 96
        trunk:  Conv 64->64, Conv 64->64, pool, Conv 64->96             -> 96 x 16 x 48
        head:   avg || max pool (192) -> dropout -> 32 -> 1
    The last convolution sees about 46 pixels of the 128-pixel height, some three lines of text: enough to tell a
    looping pen stroke from a printed letter, a stamp's ring or a signing line."""

    def __init__(self, dropout: float = 0.3) -> None:
        super().__init__()
        self.shape = nn.Sequential(conv_bn_relu(1, 16), nn.MaxPool2d(2), conv_bn_relu(16, STREAM_CHANNELS), nn.MaxPool2d(2))
        self.colour = nn.Sequential(
            conv_bn_relu(2, 8),
            nn.MaxPool2d(2),
            conv_bn_relu(8, 16),
            nn.MaxPool2d(2),
            nn.Conv2d(16, STREAM_CHANNELS, 1, bias=False),  # to the shape stream's width, so one estimator scores both
            nn.BatchNorm2d(STREAM_CHANNELS),
        )
        self.fusion = AdaptiveStreamFusion()
        self.trunk = nn.Sequential(
            conv_bn_relu(2 * STREAM_CHANNELS, 64), conv_bn_relu(64, 64), nn.MaxPool2d(2), conv_bn_relu(64, 96)
        )
        self.head = nn.Sequential(nn.Dropout(dropout), nn.Linear(2 * 96, 32), nn.ReLU(inplace=True), nn.Linear(32, 1))
        self.head_shape = nn.Linear(2 * STREAM_CHANNELS, 1)
        self.head_colour = nn.Linear(2 * STREAM_CHANNELS, 1)

    def forward(self, x: torch.Tensor, has_colour: torch.Tensor) -> SignatureOutput:
        if x.ndim != 4 or x.shape[1] != 3:
            raise ValueError(f"expected (B, 3, H, W) ink, a, b; got {tuple(x.shape)}")
        shape = self.shape(x[:, :1])
        colour = self.colour(x[:, 1:])
        fused, weights = self.fusion(shape, colour, has_colour)
        logit = self.head(avg_max_pool(self.trunk(fused))).squeeze(1)
        return SignatureOutput(
            logit=logit,
            logit_shape=self.head_shape(avg_max_pool(shape)).squeeze(1),
            logit_colour=self.head_colour(avg_max_pool(colour)).squeeze(1),
            weights=weights,
        )


def parameter_count(model: nn.Module, inference_only: bool = True) -> int:
    """Trainable parameters; with `inference_only` the per-stream heads, used only in training, are left out."""
    skip = {"head_shape", "head_colour"} if inference_only else set()
    return sum(p.numel() for name, p in model.named_parameters() if p.requires_grad and name.split(".")[0] not in skip)
