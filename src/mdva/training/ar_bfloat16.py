"""Run guarded AR convolutions in BF16 inside the frozen training loop."""

from __future__ import annotations

from types import MethodType

import torch

from .ar_precision import architecture as guarded_unet


PRECISION = 'bfloat16_convolution_v1'


def use_bfloat16(model):
    original = model.forward

    def forward(self, image):
        if image.device.type!='cuda':
            return original(image)
        with torch.autocast('cuda',dtype=torch.bfloat16):
            return original(image)

    model.forward = MethodType(forward, model)
    return model


def architecture(config):
    model, provenance = guarded_unet(config)
    if config.get('compute_revision')==PRECISION:
        model = use_bfloat16(model)
        provenance = {**provenance,'compute_revision':PRECISION,
                      'convolution_autocast':'bfloat16','nonfinite_retry':'float32'}
    return model,provenance
