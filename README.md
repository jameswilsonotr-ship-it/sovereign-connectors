# sovereign-connectors

MCP servers, Streamable-HTTP bridges, headless GPU connectors, and cross-browser relay assets for the Sovereign Fleet (Vesper, Olivia, and Olette).

## Included Modules

### 1. `colab-mcp-bridge/` — Sovereign Headless Google Colab GPU MCP Bridge (`:8788`)
Exposes Google Colab (`T4`, `L4`, `A100`) over **Streamable HTTP** (`Authorization: Bearer <COLAB_MCP_BRIDGE_TOKEN>`) with **zero browser tabs** and **zero per-agent Google OAuth / DCR popups**, ready for:
- **Mcp Typescript Server On Vercel** (`https://dashboard.composio.dev/~/org/connect/apps?add-custom-mcp=true`)
- **Olivia (`grok.com` / Grok Bot Remote HTTPS)**
- **Olette (`O01`) & CWO2 GitHub Liaison (`127.0.0.1:8788`)**

### 2. Zero-`sudo` External HTTPS Exposure (Preserving Notejoy `:8940` on Tailscale `:443`)
Because `olette-box-1-1.tail74fa86.ts.net:443` already serves Notejoy MCP (`127.0.0.1:8940`), **never** overwrite `:443` Funnel. Instead:
- **Option A (Zero `sudo`, Zero Tailscale changes — Instant Cloudflare Tunnel):**
  ```bash
  bash colab-mcp-bridge/expose_8788_zero_sudo.sh
  ```
  Downloads user-space `cloudflared` to `~/.local/bin/cloudflared` and exposes `http://127.0.0.1:8788` over HTTPS (`https://<slug>.trycloudflare.com/mcp` or named `CLOUDFLARE_TUNNEL_TOKEN`), leaving Notejoy `:8940` completely untouched.
- **Option B (Separate Tailscale Port `:8443` — Only if operator permission is granted later):**
  ```bash
  tailscale funnel --bg --https=8443 8788
  ```
  Serves Colab MCP at `https://olette-box-1-1.tail74fa86.ts.net:8443/mcp` while keeping `:443` bound to Notejoy `:8940`.

### 3. `vendor/` — 5 Headless GitHub Colab MCP Extenders
Synced automatically via `colab-mcp-bridge/sync_github_extenders.sh`:
- `lNamelessl/colab-mcp-bridge`
- `amgallego8/Colab-MCP` (`colab-cli-mcp`)
- `Treamyracle/colab-mcp`
- `Goudu666/colab-cloud-mcp`
- `mcp-tool-shop-org/colab-runner`

### 4. `assets/nttg_keyframes/` — 36 V2-Locked `16:9` Start Frames (`KF_S01.jpg` .. `KF_S36.jpg`)
Hosted at `https://raw.githubusercontent.com/jameswilsonotr-ship-it/sovereign-connectors/main/assets/nttg_keyframes/KF_SXX.jpg` so Vesper's Spark cloud browser can pull Start Frames directly into `grok.com/imagine` without hitting `accounts.google.com` blocks.
