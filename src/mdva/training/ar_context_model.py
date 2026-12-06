"""AR U-Net candidate with downsampled full-disk attention at the bottleneck."""

from __future__ import annotations

import math

import torch
from torch import nn
from torch.nn import functional as F

from .ar_bfloat16 import PRECISION, use_bfloat16
from .ar_precision import POLICY, guard
from .models import UNet


REFERENCE = 'https://arxiv.org/abs/1711.07971'


class FullDiskContext(nn.Module):
    """Each bottleneck position can attend to all cells of a pooled full-disk grid."""

    def __init__(self, channels, width=32):
        super().__init__()
        self.query = nn.Conv2d(channels,width,1,bias=False)
        self.key = nn.Conv2d(channels,width,1,bias=False)
        self.value = nn.Conv2d(channels,width,1,bias=False)
        self.out = nn.Conv2d(width,channels,1,bias=False)
        self.scale = 1/math.sqrt(width)
        nn.init.zeros_(self.out.weight)

    def forward(self, feature):
        with torch.autocast(feature.device.type,enabled=False):
            full = feature.float()
            pooled = F.avg_pool2d(full,4)
            q = self.query(full).flatten(2).transpose(1,2)
            k = self.key(pooled).flatten(2)
            v = self.value(pooled).flatten(2).transpose(1,2)
            weights = ((q@k)*self.scale).softmax(dim=-1)
            context = (weights@v).transpose(1,2).reshape(full.shape[0],q.shape[-1],*full.shape[-2:])
            return (full+self.out(context)).to(feature.dtype)


class ContextUNet(nn.Module):
    def __init__(self, width):
        super().__init__()
        self.base = guard(UNet(width=width))
        self.context = FullDiskContext(width*16)
        self.base.encoders[-1].register_forward_hook(self._add_context)

    def _add_context(self, _module, _inputs, output):
        return self.context(output)

    def forward(self, image):
        return self.base(image)


def architecture(config):
    if config['model']!='unet' or config['category']!='AR' or config['ar_precision_policy']!=POLICY:
        raise ValueError('候选仅与已登记AR U-Net共享基线配置')
    model = ContextUNet(config['width'])
    bfloat = config.get('compute_revision')==PRECISION
    if bfloat:
        model = use_bfloat16(model)
    return model, {'implementation':'MDVA U-Net with a full-disk pooled bottleneck attention residual',
        'reference':REFERENCE,'local_skip_connections_changed':False,'context_initialized_as_identity':True,
        'pool_kernel':4,'context_compute':'FP32','base_precision_policy':POLICY,
        'convolution_autocast':'bfloat16' if bfloat else 'float16',
        'parameters':sum(p.numel() for p in model.parameters())}
