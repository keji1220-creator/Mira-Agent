# Third-party notices

## Hermes Agent

This distribution contains modified portions of Hermes Agent.

Copyright (c) 2025 Nous Research

- Upstream project: https://github.com/NousResearch/hermes-agent
- Verified upstream baseline:
  `629d8b843d8d8507925fd35344f57de776cb1490`
- Release context: post-v0.12.0 and pre-v0.13.0; the upstream package version
  in that snapshot remained `0.12.0`
- License: MIT License
- Complete original text:
  `THIRD_PARTY_LICENSES/HERMES_AGENT-MIT.txt`
- In-tree original text: `agent-runtime/LICENSE`

The code has been modified and extended by this project's maintainers. Hermes
Agent and Nous Research names are used only for attribution. This project is
not affiliated with, sponsored by, or endorsed by Nous Research.

Mira-specific modifications and additions are maintained by `YU JIASHENG`
under the repository's top-level MIT License. Mira-Agent is an independent
personal project currently maintained on a non-commercial basis. This is a
description of the maintainer's current activity, not a restriction on the
commercial-use rights granted by the applicable MIT licenses. The Python
distribution carries the same project license as `MIRA_AGENT_LICENSE.txt`.

## Core code ports

Some runtime files retain modified ports of narrowly scoped fixes from other
open-source projects. The source references below are fixed versions that
contain the relevant upstream change and license.

| Modified Mira-Agent locations | Upstream project and source reference | License copy |
| --- | --- | --- |
| `agent-runtime/agent/anthropic_adapter.py`, `agent-runtime/cli.py`, `agent-runtime/gateway/config.py`, `agent-runtime/gateway/platforms/api_server.py`, `base.py`, `matrix.py`, and `telegram.py`, `agent-runtime/gateway/run.py`, `agent-runtime/gateway/stream_consumer.py`, `agent-runtime/run_agent.py`, and matching tests | `openclaw/openclaw`, `a08b65a90a454fbfe2ea4025f5bcdab08640d983` | `THIRD_PARTY_LICENSES/OPENCLAW-MIT.txt` |
| `agent-runtime/agent/redact.py`, `agent-runtime/gateway/platforms/base.py`, `agent-runtime/tests/agent/test_redact.py`, and `agent-runtime/tests/gateway/test_platform_base.py` | `nearai/ironclaw`, `db33ea3b92147c3dfe943bd5b9252ecdbdac7e29` | `THIRD_PARTY_LICENSES/IRONCLAW-MIT.txt` |
| `agent-runtime/cron/scheduler.py` | `nanocoai/nanoclaw`, `f3644f123e0cb72ffb095d4661780e10072848fc` | `THIRD_PARTY_LICENSES/NANOCLAW-MIT.txt` |
| `agent-runtime/agent/prompt_builder.py`, `agent-runtime/agent/error_classifier.py`, `agent-runtime/hermes_cli/config.py`, `agent-runtime/tools/tool_output_limits.py`, and `agent-runtime/tests/agent/test_error_classifier.py` | `anomalyco/opencode`, `f8c6ddd4cb08aab493fcaab69d44c5085083152e` | `THIRD_PARTY_LICENSES/OPENCODE-MIT.txt` |
| `agent-runtime/hermes_cli/models.py`, `agent-runtime/tools/mcp_tool.py`, and `agent-runtime/tools/delegate_tool.py` | `Kilo-Org/kilocode`, `5be897cec3403e38575c8c6920532ae53db207a8` | `THIRD_PARTY_LICENSES/KILOCODE-MIT.txt` |
| `agent-runtime/agent/usage_pricing.py` | `cline/cline`, `bbc0a3ce2f35ce9b43653e344a6319bfef82264d` | `THIRD_PARTY_LICENSES/CLINE-APACHE-2.0.txt` |

## Skill and other third-party material

The following included skill material is adapted from separately licensed
projects. Source references identify the versions used during the provenance
review.

| Included path | Upstream project and source reference | License copy |
| --- | --- | --- |
| `agent-runtime/skills/creative/baoyu-comic/` and `baoyu-infographic/` | Source snapshot `JimLiu/baoyu-skills` v1.56.1, `2e68aa64a453e0ad7b134fe1a4f717d2ff689458`; the corresponding works are licensed under the formal MIT file added at `348dc826123c306999b511d8c0417e4642ea82eb` | `THIRD_PARTY_LICENSES/JIMLIU_BAOYU_SKILLS-MIT.txt` |
| `agent-runtime/skills/creative/architecture-diagram/` | `Cocoon-AI/architecture-diagram-generator`, `aff12bcf0f861995362e90273060acd0b68a1702` | `THIRD_PARTY_LICENSES/COCOON_AI_ARCHITECTURE_DIAGRAM-MIT.txt` |
| `agent-runtime/skills/creative/popular-web-designs/` | `VoltAgent/awesome-design-md`, `76bde6c5ab434e389f469f910fbc9d3d6f15286e` | `THIRD_PARTY_LICENSES/VOLTAGENT_AWESOME_DESIGN_MD-MIT.txt` |
| `agent-runtime/skills/creative/design-md/` | `google-labs-code/design.md`, `8ecd4645b957e6a683a05fb9c79cd6c9028873d0` | `THIRD_PARTY_LICENSES/GOOGLE_DESIGN_MD-APACHE-2.0.txt` |
| `agent-runtime/skills/software-development/requesting-code-review/`, `subagent-driven-development/`, `systematic-debugging/`, `test-driven-development/`, and `writing-plans/` | `obra/superpowers`, `e4a2375cb705ca5800f0833528ce36a3faf9017a` | `THIRD_PARTY_LICENSES/OBRA_SUPERPOWERS-MIT.txt` |
| `agent-runtime/skills/creative/sketch/`, `agent-runtime/skills/software-development/spike/`, and the two GSD-attributed references under `subagent-driven-development/references/` | `gsd-build/get-shit-done`, `107a83ebf7e26da3c77b6b87d64fdee246eb1a7d` | `THIRD_PARTY_LICENSES/GSD_GET_SHIT_DONE-MIT.txt` |
| Writing and reference material under `agent-runtime/skills/research/research-paper-writing/`, `mlops/evaluation/lm-evaluation-harness/`, `mlops/evaluation/weights-and-biases/`, `mlops/inference/llama-cpp/`, `mlops/inference/outlines/`, `mlops/inference/vllm/`, `mlops/models/audiocraft/`, `mlops/models/segment-anything/`, `mlops/research/dspy/`, `mlops/training/trl-fine-tuning/`, and `mlops/training/unsloth/` | `Orchestra-Research/AI-Research-SKILLs`, `22bca4dbc2a8319f0819d053b30045e467985eff` | `THIRD_PARTY_LICENSES/ORCHESTRA_RESEARCH_AI_RESEARCH_SKILLS-MIT.txt` |
| `agent-runtime/skills/social-media/xurl/` | `openclaw/openclaw`, `9a94194329de9b880c1698acf06224e4e5e83fae`; `xdevplatform/xurl`, `4a56f8ea01c6daf6cb8b738f40bfd56db432d210` | `THIRD_PARTY_LICENSES/OPENCLAW-MIT.txt`; `THIRD_PARTY_LICENSES/XDEVPLATFORM_XURL-MIT.txt` |
| `agent-runtime/skills/research/blogwatcher/` | `Hyaxia/blogwatcher`, `b446362d1063eb52c72f12e0e29e31ee558deedc`; `JulienTant/blogwatcher-cli`, `baa1b5e389318939b516721e0b4d02c6239f8707` | `THIRD_PARTY_LICENSES/BLOGWATCHER-MIT.txt` |

The `requesting-code-review` adaptation also credits MorAlekss through Hermes
Agent pull request
[`NousResearch/hermes-agent#4459`](https://github.com/NousResearch/hermes-agent/pull/4459);
that contribution is distributed as part of Hermes Agent under the retained
Nous Research MIT license.

The `research-paper-writing` skill remains, but third-party conference template
bundles are not redistributed. Users must obtain and verify the applicable
year's bundle through the official venue sources listed by that skill.

Websites, screenshots, logos, fonts, sample audio, and research PDFs are not
redistributed unless their source and redistribution permission were
separately verified.

Binary Python dependencies are not committed to this source preview. Anyone
distributing a self-contained `.app` or DMG must generate and review a license
inventory for the exact dependency bundle.
