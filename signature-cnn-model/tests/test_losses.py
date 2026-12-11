"""The APRF-style loss: masking, detached trust, and that it trains."""

import torch

from sigcnn.lab import INPUT_H, INPUT_W
from sigcnn.losses import signature_loss
from sigcnn.model import SignatureNet, SignatureOutput


def _output(logit_colour, weights=None):
    n = logit_colour.shape[0]
    return SignatureOutput(
        logit=torch.zeros(n),
        logit_shape=torch.zeros(n),
        logit_colour=logit_colour,
        weights=torch.full((n, 2, 4, 4), 0.5) if weights is None else weights,
    )


def test_the_colour_streams_answer_is_ignored_when_the_crop_has_no_colour():
    target, colour = torch.tensor([1.0, 0.0]), torch.tensor([0.0, 0.0])
    a = signature_loss(_output(torch.tensor([5.0, 5.0])), target, colour)
    b = signature_loss(_output(torch.tensor([-5.0, -5.0])), target, colour)
    assert torch.isclose(a.total, b.total) and a.aux_colour == 0 and a.consistency == b.consistency


def test_the_colour_streams_answer_counts_when_the_crop_has_colour():
    target, colour = torch.tensor([1.0]), torch.tensor([1.0])
    right = signature_loss(_output(torch.tensor([5.0])), target, colour)
    wrong = signature_loss(_output(torch.tensor([-5.0])), target, colour)
    assert wrong.aux_colour > right.aux_colour


def test_the_trust_weights_get_no_gradient_from_the_consistency_term():
    weights = torch.full((1, 2, 4, 4), 0.5, requires_grad=True)
    stream = torch.tensor([3.0], requires_grad=True)
    parts = signature_loss(_output(stream, weights), torch.tensor([1.0]), torch.tensor([1.0]))
    parts.consistency.backward()
    assert weights.grad is None and stream.grad is not None  # the stream is pulled towards the answer, the gate is not


def test_unsigned_crops_can_count_more():
    out, target, colour = _output(torch.zeros(2)), torch.tensor([1.0, 0.0]), torch.ones(2)
    out.logit = torch.tensor([2.0, 2.0])  # right on the signed crop, wrong on the unsigned one
    plain = signature_loss(out, target, colour)
    weighted = signature_loss(out, target, colour, sample_weight=torch.tensor([1.0, 3.0]))
    assert weighted.main > plain.main


def test_a_few_steps_lower_the_loss_on_a_toy_batch():
    # A drawn bar for "signed", blank paper for "unsigned": the network must learn that much within a few steps.
    torch.manual_seed(0)
    x = torch.zeros(8, 3, INPUT_H, INPUT_W)
    x[:4, 0, 50:70, 60:320] = 1.0
    x[:4, 1, 50:70, 60:320] = 0.8
    target, colour = torch.tensor([1.0] * 4 + [0.0] * 4), torch.tensor([1.0, 0.0] * 4)
    model = SignatureNet()
    optimiser = torch.optim.AdamW(model.parameters(), lr=3e-3)
    first = None
    for _ in range(15):
        parts = signature_loss(model(x, colour), target, colour)
        optimiser.zero_grad()
        parts.total.backward()
        optimiser.step()
        first = first if first is not None else float(parts.total.detach())
    assert float(parts.total.detach()) < first
    assert all(torch.isfinite(v) for v in (parts.main, parts.aux_shape, parts.aux_colour, parts.consistency))
