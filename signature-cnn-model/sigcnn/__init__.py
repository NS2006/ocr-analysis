"""Signature crop classifier: is the vendor's or the employee's signing space signed?

A two-stream CNN over a Lab image of the crop, the shape stream on lightness and the colour stream on the two colour
axes, joined by an adaptive fusion that weighs each stream per position (after APRF in LitePulse). Synthetic data
only: never train or tune it on real contracts.
"""

from sigcnn.lab import INPUT_H, INPUT_W, to_input
from sigcnn.losses import LossParts, signature_loss
from sigcnn.model import AdaptiveStreamFusion, SignatureNet, SignatureOutput

__all__ = [
    "INPUT_H",
    "INPUT_W",
    "AdaptiveStreamFusion",
    "LossParts",
    "SignatureNet",
    "SignatureOutput",
    "signature_loss",
    "to_input",
]
