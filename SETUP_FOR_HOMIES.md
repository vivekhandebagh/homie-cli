# Setting up Homie (macOS, Windows, Linux)

About 5 minutes. You need the group secret from whoever started your group,
unless that's you, in which case setup makes one for you to share.

## 1. Install Docker Desktop

Only needed to **share** your machine. You can send jobs without it.

- Download: https://www.docker.com/products/docker-desktop/
- Open it and wait until it says it's running.
- **Windows:** the installer sets up WSL2 if needed (it may ask you to restart). Keep the default *Linux containers* mode.
- **Linux:** Docker Engine works too; add yourself to the `docker` group.

## 2. Install homie

**macOS / Linux** (Terminal):
```bash
curl -fsSL https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.sh | bash -s -- --secret YOUR_GROUP_SECRET
```

**Windows** (PowerShell; right-click it and choose *Run as administrator* so it can open the firewall ports):
```powershell
$env:HOMIE_SECRET = "YOUR_GROUP_SECRET"; irm https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.ps1 | iex
```

Leave out the secret (`| bash` on its own, or skip the `$env:` part) to have
setup ask for it, or make a new one if you're first.

What the installer does:
- Installs `homie` in its own environment with `uv`, `pipx`, or a private
  virtualenv, so your system Python is untouched. If you don't have Python
  3.10+, it installs `uv`, which brings its own.
- Puts the `homie` command on your PATH. **Open a new terminal afterwards.**
- **Windows, as administrator:** opens UDP 5555 and TCP 5556 in the firewall
  (private networks only), and switches a *Public* wifi profile to *Private*.
- Runs `homie setup`, then `homie doctor`.

## 3. Check and start

```bash
homie doctor   # everything should be ✓ or ·; follow the → hints for the rest
homie up       # share this machine; leave it running
homie peers    # in another terminal: see who's online
```

Quick test from any machine:
```bash
echo "print('hello from a homie')" > hello.py
homie run hello.py
```

## Troubleshooting

`homie doctor` checks most of these for you and prints the fix.

**Nobody shows up in `homie peers`**
- Everyone must be on the same wifi (or the same Tailscale network, see [examples/07-tailscale](examples/07-tailscale/)) with the same secret.
- **macOS:** allow *Local Network* access for your terminal app when asked, or in System Settings → Privacy & Security → Local Network. Also click *Allow* when the firewall asks whether Python may accept incoming connections.
- **Windows:** the wifi must be a *Private* network (Settings → Network & internet → Wi-Fi → your network), and the firewall must allow homie: click *Allow* on the first-run prompt, or re-run the installer as administrator.
- Guest, campus and hotel wifi often block devices from talking to each other. Add a friend by IP instead (`homie add 192.168.1.42`; one side is enough), or use Tailscale.

**Docker shows as unavailable**
- Make sure Docker Desktop is running.
- Homie finds Docker the same way the `docker` command does (Docker Desktop, colima, OrbStack, Rancher Desktop), so if `docker ps` works, homie should too.
- **Windows:** if `homie doctor` says *Windows containers*, right-click the Docker tray icon → *Switch to Linux containers*.

**`homie: command not found`**
- Open a new terminal. If it's still missing, `homie doctor` (run with its full path, which the installer printed) shows the folder to add to PATH.

**GPU not used**
- NVIDIA: `homie doctor` should say the GPU is usable from Docker. On Linux that needs the NVIDIA Container Toolkit; on Windows a current NVIDIA driver plus Docker Desktop's WSL2 backend.
- Apple Silicon: Docker can't reach Apple GPUs. To share yours with friends you trust, run `homie config --allow-native`; those jobs then run without the Docker sandbox.

**Sharing your own Docker image** (`--image`)
- If you build on an Apple Silicon Mac, friends on regular Windows or Linux PCs can't run it ("exec format error"). Build for both:
  `docker buildx build --platform linux/amd64,linux/arm64 -t you/image:tag --push .`
- Usually you don't need your own image: homie installs your `requirements.txt` on each peer.

**Shell scripts fail with `$'\r': command not found`**
- The `.sh` file has Windows line endings. Save it with LF endings, or add `*.sh text eol=lf` to your project's `.gitattributes`.

**Stopping jobs cleanly on Windows native runs**
- Docker jobs get `SIGTERM` on every OS. A native run on a Windows peer gets Ctrl+Break instead, which Python sees as `signal.SIGBREAK`. Handle both if you checkpoint on shutdown.

## Updating

Run the install command again. Your settings in `~/.homie` are kept.
