# Provider logos

The menu bar and its popover show each provider's logo next to its accounts, so you can tell at a glance whose numbers you're reading. The logos identify those products only. They remain the property of their owners, and ccswap isn't affiliated with or endorsed by Anthropic, OpenAI, Google, xAI or the OpenCode team.

The files live in `src/ccswap/menubar_web/logos/` and load from the package, never from the network. Each file is the company's own published artwork, unmodified. The popover is a web page and uses SVG where the company publishes one. The menu bar is drawn by macOS, whose SVG renderer flattens Antigravity's blurred gradient, so it uses the PNG from the same press kit. Two logos carry transparent padding, so both places draw them larger to match the others' visual weight, without changing the files:

| Provider | Display scale |
| --- | --- |
| Codex | 1.15 |
| Antigravity | 1.32 |
| OpenCode | 0.9 (the file is a filled tile, so it draws a little smaller) |

## Sources

Checked 2026-11-18.

| File | Provider | Source | Changes |
| --- | --- | --- | --- |
| `claude.svg` | Claude Code | [claude.ai/favicon.svg](https://claude.ai/favicon.svg), Anthropic's site icon. Its one fill, `#D97757`, is the primary accent in [Anthropic's brand guidelines](https://github.com/anthropics/skills/blob/8a1541c4a3ffa5a20a5a91de0dcf3f0bab1d1ef4/skills/brand-guidelines/SKILL.md). | None |
| `codex.png` | Codex | The official Codex app, `Contents/Resources/app.asar`, `webview/assets/codex-app-ga-logo-3e5209898ca3.png`. Copied from [CodexBar](https://github.com/steipete/CodexBar/blob/main/docs/spend-chart-brand-icons.md), which extracted it from app version `26.928.31416`, signing team `2DC432GLL2`. The hash below matches the one CodexBar pinned. | None |
| `antigravity.svg` | Antigravity (popover) | [Antigravity press assets](https://antigravity.google/press/), "Icon - Full Color", SVG: `antigravity.google/assets/image/brand/antigravity-icon__full-color.svg`. Identical to the copy in the press kit zip. | None |
| `grok.svg` | Grok (light menu bar and popover) | [svgl.app](https://svgl.app/library/grok-light.svg), entry "Grok" (light), linked to grok.com. The same mark as in [grok.com's site icon](https://grok.com/images/favicon.svg). Checked 2027-01-02. | None |
| `grok-dark.svg` | Grok (dark menu bar and popover) | [svgl.app](https://svgl.app/library/grok-dark.svg), entry "Grok" (dark). Checked 2027-01-02. | None |
| `opencode.svg` | OpenCode (menu bar, light popover) | [svgl.app](https://svgl.app/library/opencode.svg), entry "OpenCode" (light), linked to opencode.ai. Matches the mark in [OpenCode's brand assets](https://opencode.ai/brand). Checked 2026-12-21. | None |
| `opencode-dark.svg` | OpenCode (dark popover) | [svgl.app](https://svgl.app/library/opencode-dark.svg), entry "OpenCode" (dark). Checked 2026-12-21. | None |
| `antigravity.png` | Antigravity (menu bar) | The same press assets, "Icon - Full Color", PNG (540×540): `antigravity.google/assets/image/brand/antigravity-icon__full-color.png`. Identical to the copy in the press kit zip. | None |

| File | SHA-256 |
| --- | --- |
| `claude.svg` | `b150888bc7257af83e3b85d3c2be4294f88986026f8168f6c12fc1fde6697350` |
| `codex.png` | `8e82b26c98a10e45798ce48124515720657f7735fb8d0853b3f087eaa8a6b74e` |
| `antigravity.svg` | `d775965ea1f8060538c15f758a3e22487317211fcb6051333b5e023f35aa726f` |
| `grok.svg` | `a127a7cd42b0450f7d3827a331b0730aab49fd99c3fe920d172475b9ffc83992` |
| `grok-dark.svg` | `b20648e2f111d7fbc91f58b22d1e76e9885b68a163cb5a1010f7f11bf5840491` |
| `opencode.svg` | `5a44ee78769508c7226d8ac35b7b9738f929176a6c63b15f594a617afbc82a72` |
| `opencode-dark.svg` | `e29bbe33380ad1c1ada9134b52f229d30e9776d60481512c9d81f2bb6f37def9` |
| `antigravity.png` | `e0cd08ccd10cd8d08ccf0ba449823ee88495825c0841619618100d3ab089f51e` |

`tests/test_brand.py` checks every file in the folder against these hashes. Adding or replacing a file means updating its rows here, or the test fails.
