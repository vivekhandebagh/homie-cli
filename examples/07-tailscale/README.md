# 07 · Friends in different houses, over Tailscale

On a home network, homie finds everyone automatically by broadcasting. Broadcasts don't leave your network, so for friends elsewhere you connect over [Tailscale](https://tailscale.com): a free VPN that gives every computer a stable address (`100.x.y.z`) and encrypts everything between them.

## Setup (once)

**1. Everyone installs Tailscale** and joins the same tailnet: one person creates it and invites the others ([Share a machine](https://tailscale.com/kb/1084/sharing) or invite users). Check you can see each other:

```bash
tailscale status
100.101.102.103  bobs-pc     bob@     windows  -
100.88.12.7      raj-desktop raj@     linux    -
```

**2. Everyone uses the same group secret** (`homie setup`), as on a home network.

**3. One person adds one friend:**

```bash
homie add bobs-pc          # a Tailscale name (MagicDNS)...
homie add 100.101.102.103  # ...or the 100.x address
```

That's all. Bob doesn't need to add you back: your machine announces itself to bob, bob answers, and you each learn about everyone else the other knows (see [08-mesh](../08-mesh/)). `homie add` works while `homie up` is running.

```bash
$ homie peers
  NAME  IP               CPU   RAM      GPU                   RUNS          STATUS
  bob   100.101.102.103  4%    28.0 GB  RTX 4090 (22G free)   docker+cuda   ● idle
  raj   100.88.12.7      1%    12.4 GB  -                     docker        ● idle

$ homie run --gpu train.py      # runs on bob's 4090, over Tailscale
```

## Commands

```bash
homie add bobs-pc 100.88.12.7      # several at once
homie add bobs-pc:5600             # if they changed homie's port
homie list-direct                  # what you've added
homie remove bobs-pc
homie doctor                       # shows your Tailscale address and name for friends to add
```

## Things to know

- **It's not slower than you'd think.** Tailscale connects machines directly when it can; code is sent once and cached, and only changed files are resent. Big datasets still take as long as your upload speed allows the first time.
- **Firewalls.** macOS asks once to allow incoming connections for Python: click Allow. On Windows, run the installer as administrator, or `homie doctor` prints the commands: Windows often treats the Tailscale adapter as a *Public* network, so homie adds a rule for Tailscale's addresses (`100.64.0.0/10`) on every profile.
- **Names need MagicDNS** (on by default in new tailnets). Without it, use the 100.x addresses.
- **Mixing works.** Friends on your home network are still found by broadcast, and friends on Tailscale through `homie add`, in the same group.
- **Other VPNs** (WireGuard, ZeroTier, a VPS tunnel) work the same way: `homie add <their VPN address>`. Each machine must be able to reach the other on UDP 5555 and TCP 5556.
