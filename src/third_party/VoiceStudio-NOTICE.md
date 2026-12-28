# VoiceStudio integration

Source: https://github.com/debpalash/VoiceStudio

Pinned revision: `4da51ddb4841e04e1e9878f9934fde46c21389f9`.

The optional headless service imports the upstream GPT-SoVITS adapter, expression
capabilities and sentence chunker from the installed source tree. It uses the
upstream WebSocket `start` / binary PCM16 / `done` protocol. Native api_v2 streaming,
model-selection reuse, local reference mapping and noise reduction are QQBot
extensions. It is a focused integration, not the full VoiceStudio desktop app.

VoiceStudio is AGPL-3.0-only. Its copyright and full license remain in the
installed source tree; a copy of its license is included here. The integration
service source is provided in `voice_runtime/voicestudio_bridge.py` beside the
runtime, and is distributed under AGPL-3.0-only. Model weights retain their
original licenses and attribution; no model weights are included in this package.

Upstream `sentence_chunker.py` credits Patter (MIT), Copyright (c) 2026 Patter
Contributors; its original source header is preserved in the installed tree.
