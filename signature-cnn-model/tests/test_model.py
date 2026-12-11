"""Shapes, the fusion's rules, and the size of the architecture."""

import pytest
import torch

from sigcnn.lab import INPUT_H, INPUT_W
from sigcnn.model import AdaptiveStreamFusion, SignatureNet, parameter_count


@pytest.fixture
def model():
    torch.manual_seed(0)
    return SignatureNet().eval()


def _batch(n=4):
    torch.manual_seed(1)
    return torch.rand(n, 3, INPUT_H, INPUT_W), torch.tensor([1.0, 0.0, 1.0, 0.0][:n])


def test_outputs_have_the_expected_shapes(model):
    x, colour = _batch()
    out = model(x, colour)
    assert out.logit.shape == out.logit_shape.shape == out.logit_colour.shape == (4,)
    assert out.weights.shape == (4, 2, INPUT_H // 4, INPUT_W // 4)
    assert out.colour_trust.shape == (4,)


def test_the_trust_weights_sum_to_one_at_every_position(model):
    x, colour = _batch()
    weights = model(x, colour).weights
    assert torch.allclose(weights.sum(dim=1), torch.ones_like(weights[:, 0]), atol=1e-6)


def test_a_crop_without_colour_gives_the_colour_stream_no_weight(model):
    x, colour = _batch()
    out = model(x, colour)
    assert out.weights[1, 1].max() < 1e-6 and out.weights[3, 1].max() < 1e-6  # has_colour 0
    assert out.weights[0, 1].min() > 0.0  # has_colour 1: learned, never forced to 0


def test_without_colour_the_answer_ignores_the_colour_channels(model):
    x, _ = _batch(2)
    no_colour = torch.zeros(2)
    other = x.clone()
    other[:, 1:] = torch.randn_like(other[:, 1:]) * 3
    assert torch.allclose(model(x, no_colour).logit, model(other, no_colour).logit, atol=1e-4)


def test_the_fusion_scales_each_stream_by_its_weight():
    torch.manual_seed(2)
    fusion = AdaptiveStreamFusion(8, 4)
    shape, colour = torch.randn(2, 8, 5, 7), torch.randn(2, 8, 5, 7)
    fused, weights = fusion(shape, colour, torch.ones(2))
    assert fused.shape == (2, 16, 5, 7)
    assert torch.allclose(fused[:, :8], shape * weights[:, :1]) and torch.allclose(fused[:, 8:], colour * weights[:, 1:])


def test_any_crop_size_divisible_by_four_runs():
    # The heads pool globally, so the input size is not fixed by the weights.
    out = SignatureNet().eval()(torch.rand(1, 3, 96, 288), torch.ones(1))
    assert out.weights.shape == (1, 2, 24, 72)


def test_the_architecture_has_about_143k_parameters():
    model = SignatureNet()
    assert 140_000 <= parameter_count(model) <= 146_000
    assert parameter_count(model, inference_only=False) - parameter_count(model) == 2 * (64 + 1)  # stream heads


def test_wrong_input_channels_are_refused(model):
    with pytest.raises(ValueError):
        model(torch.rand(1, 1, INPUT_H, INPUT_W), torch.ones(1))
