# mini-claude (mc)

A terminal AI coding assistant inspired by Claude Code, designed to run on low-spec devices (including Android via Termux). Single-file Python CLI with tool-use, streaming, and multi-provider routing.

## Pollinations integration

mc uses **[pollinations.ai](https://pollinations.ai)** as one of its model providers via the OpenAI-compatible endpoint at `https://gen.pollinations.ai/v1`. Configured aliases include:

- `pol-deepseek` — DeepSeek V3
- `pol-qwen-coder` — Qwen2.5 Coder
- `pol-mistral`, `pol-mistral-s` — Mistral
- `pol-minimax` — MiniMax M2.7
- `pol-llama` — Llama-4 Scout
- `pol-nova` — Nova Fast
- `pol-gemma` — Gemma
- `pol-qwen-vl` — Qwen Vision

API keys live in `~/.mini-claude/config.json` per-user, and mc respects the Pollinations rate-limit headers — on `429` responses it backs off and rotates between configured keys instead of hammering the endpoint.

## Features

- Tool-use loop (Read / Write / Edit / Grep / Glob / Bash) similar to Claude Code
- Streaming with reasoning-content support (DeepSeek R1, Qwen3 Thinking)
- Auto-compact when context fills
- Paste handling via `/p` for long terminal-unfriendly inputs
- Multi-provider routing across pollinations.ai, GitHub Models, Mistral, Puter, Luna, and others
- Inline status bar, banner, panel UI

## Usage

```bash
git clone https://github.com/alishergiyasov100-boop/mini-claude
cd mini-claude
chmod +x mc
./mc
```

Then `/model pol-deepseek` (or any other `pol-*` alias) to use Pollinations.

## Credit

Built with [pollinations.ai](https://pollinations.ai) — free, open AI generation.

[![Built With pollinations.ai](https://img.shields.io/badge/Built%20with-Pollinations-8a2be2?style=for-the-badge)](https://pollinations.ai)
