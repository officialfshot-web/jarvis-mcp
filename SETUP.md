# Setting up Jarvis

Jarvis has two halves:

| Where | What runs | Needs |
|---|---|---|
| **Linux VM** (Ubuntu 24.04+, 2 cores, 4 GB) | MCP server, HUD, alerts, autonomy, local math | Python 3.12+, systemd, a domain on Cloudflare |
| **Windows PC** (10/11) | small PowerShell agent + SSH reverse tunnel + click/OCR/YouTube scripts | Python 3.12+ (`py`), OpenSSH client, Chrome |

The PC never opens a port to the internet. The VM reaches it through the SSH tunnel. Claude reaches the VM through a Cloudflare tunnel, guarded by a 64-character bearer token.

---

## Fastest way: let an AI coding agent do it

Open **Claude Code** or **Codex** on the VM (for the VM half) and on the PC (for the PC half). Paste the prompt below. It asks you for every secret and never invents one.

<details>
<summary><b>📋 Copy this prompt</b></summary>

```text
You are installing "Jarvis" from this repository (https://github.com/officialfshot-web/jarvis-mcp).
Read SETUP.md, README.md and docs/ARCHITECTURE.md first. Follow SETUP.md's manual steps exactly, in order.

Rules:
- First tell me which half you are on (Linux VM or Windows PC) and do only that half.
- Ask me for every secret or site-specific value (domain, LAN IPs, API keys, ntfy topics, PIN, city/coordinates).
  Never invent one and never print a secret back to me. Generate JARVIS_TOKEN and the PC token yourself with a
  cryptographic RNG and tell me where you stored them.
- Secrets go only in /etc/jarvis-mcp.env (chmod 600) on the VM and %USERPROFILE%\.jarvis\pc-token on the PC.
  Site values go in /opt/jarvis-mcp/local.json (copy from local.example.json). Never commit either.
- After each numbered step, run its "Check" and show me the one-line result. Stop and ask if a check fails.
- Do not open any port to the internet. Do not disable the token or IP checks in server.py.
- At the end, run the "Final check" section and give me a short list of what is working and what is not.
```

</details>

---

## Manual steps: Linux VM

**1. User and code**
```bash
sudo adduser --disabled-password --gecos "" jarvis
echo 'jarvis ALL=(ALL) NOPASSWD:ALL' | sudo tee /etc/sudoers.d/90-jarvis   # deploy.sh and self-repair use sudo
sudo git clone https://github.com/officialfshot-web/jarvis-mcp /opt/jarvis-mcp
sudo python3 -m venv /opt/jarvis-mcp/venv
sudo /opt/jarvis-mcp/venv/bin/pip install -r /opt/jarvis-mcp/requirements.txt
sudo -u jarvis mkdir -p /home/jarvis/work/data /home/jarvis/jarvis/logs
```
Check: `/opt/jarvis-mcp/venv/bin/python -c "import mcp, uvicorn, jwt; print('ok')"`

**2. Secrets and site settings**
```bash
sudo cp /opt/jarvis-mcp/deploy/jarvis-mcp.env.example /etc/jarvis-mcp.env && sudo chmod 600 /etc/jarvis-mcp.env
sudo cp /opt/jarvis-mcp/local.example.json /opt/jarvis-mcp/local.json
sudo chown root:jarvis /opt/jarvis-mcp/local.json && sudo chmod 640 /opt/jarvis-mcp/local.json
```
- Fill in `/etc/jarvis-mcp.env`. You need at least `JARVIS_TOKEN`, `JARVIS_HOSTS`, `JARVIS_PC_TOKEN` and `GROQ_API_KEY`.
- Edit `local.json` with your domain, LAN IPs, city and coordinates.

Check: `sudo grep -c '=.\+' /etc/jarvis-mcp.env` prints at least 4.

**3. Services**
```bash
sudo cp /opt/jarvis-mcp/deploy/systemd/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now jarvis-mcp jarvis-hud jarvis-alerts.timer jarvis-watchdog.timer jarvis-selftest.timer jarvis-brief.timer jarvis-worker.timer
```
Check: `curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8765/mcp` prints `401` (alive, token required).

**4. Optional local model** (fallback when the free cloud models are rate-limited)
```bash
curl -fsSL https://ollama.com/install.sh | sh && ollama pull qwen2.5:1.5b && ollama pull nomic-embed-text
```

**5. Cloudflare tunnel**
- Install `cloudflared` and run `cloudflared tunnel create jarvis`.
- Copy `deploy/cloudflared-config.example.yml` to `/etc/cloudflared/config.yml` and fill it in.
- Route the DNS names: `cloudflared tunnel route dns jarvis jarvis.your-domain` (same for `hud`).
- Put a **Cloudflare Access** login in front of `hud.your-domain` and `*.your-domain`. Do *not* put it in front of `jarvis.your-domain`; that endpoint is protected by the token.

Check: `curl -s -o /dev/null -w '%{http_code}\n' -X POST https://jarvis.your-domain/mcp` prints `403` (reachable, refused without the token).

**6. Connect Claude**
- **Claude Code:**
  ```bash
  claude mcp add --transport http jarvis https://jarvis.your-domain/mcp --header "Authorization: Bearer <JARVIS_TOKEN>"
  ```
  Requests from Claude Code come from *your* IP, so also add it to `JARVIS_ALLOWED_IPS`.
- **claude.ai / desktop / mobile:** add a custom connector with the URL `https://jarvis.your-domain/mcp` and the same bearer token. These requests come from Anthropic's ranges, which are allowed by default.

---

## Manual steps: Windows PC

**7. Python packages**
```powershell
py -m pip install -r pc\requirements.txt
```

**8. Agent, tunnel and scripts**
```powershell
$j = "$env:USERPROFILE\.jarvis"; New-Item -ItemType Directory -Force $j, "$env:USERPROFILE\jarvis", "$env:USERPROFILE\jarvis-worker\recipes" | Out-Null
Copy-Item pc\windows\agent.ps1, pc\windows\tunnel.ps1, pc\windows\start-jarvis-pc.vbs $j
Copy-Item pc\uiclick.py, pc\ocrclick.py, pc\winctl.py, pc\yt.py "$env:USERPROFILE\jarvis"
Set-Content "$j\pc-token" '<same value as JARVIS_PC_TOKEN on the VM>' -NoNewline
Set-Content "$j\vm-host" 'jarvis@<VM LAN IP>' -NoNewline
```
- Create an SSH key (`ssh-keygen -t ed25519`) and add the public key to `/home/jarvis/.ssh/authorized_keys` on the VM. The tunnel runs with `BatchMode`, so it must log in without a password.
- For each YouTube command (`play_url play_home favorites search pause resume toggle next volume status stop`), copy `pc/yt_recipe_template.ps1` to `%USERPROFILE%\jarvis-worker\recipes\yt_<cmd>.ps1` and replace `<cmd>`.

**9. Start at logon**
```powershell
Copy-Item "$env:USERPROFILE\.jarvis\start-jarvis-pc.vbs" ([Environment]::GetFolderPath('Startup'))
& "$env:USERPROFILE\.jarvis\start-jarvis-pc.vbs"
```
Check, on the VM: `curl -s -H "Authorization: Bearer <JARVIS_PC_TOKEN>" http://127.0.0.1:8766/ping` prints `{"ok":true,...}`.
- A second PC (the Victus) needs its own token (`JARVIS_PC_TOKEN_VICTUS` in `/etc/jarvis-mcp.env`) and its own port, the same at both ends: its `agent.ps1` listens on `http://localhost:8767/` and its `tunnel.ps1` uses `-R 127.0.0.1:8767:localhost:8767` (the agent rejects a Host port that differs from its own). PC tools take `pc="lenovo"|"victus"` (default lenovo).

---

## Final check

In Claude, call **`lab_status`**. It should list the VM, services, network hosts and `PC: online`. Then try `free_task("open notepad")` and "play me one of my favorite songs". Music needs a one-time sign-in to YouTube Music in the Chrome window that `yt.py` opens.

## Updating

Edit the code in `/opt/jarvis-mcp`, then run `sudo /opt/jarvis-mcp/deploy.sh "what changed"`. It tests a copy on port 8799, commits, pushes and restarts, and rolls back if the tests fail.
