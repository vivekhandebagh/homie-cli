# 08 · How a group finds itself

You never have to list every machine. Each one learns about the others in three ways:

1. **Broadcast**, on a home network: every couple of seconds each machine says "I'm here" to the whole network.
2. **`homie add`**: send that message straight to an address, for machines that broadcasts can't reach (Tailscale, VPNs, other networks).
3. **Gossip**: every message also lists the addresses the sender knows, so learning about one machine teaches you about all of its friends.

And anyone who hears from you answers you directly, so adding only has to happen on one side.

## Joining a group: add one person

```
           you
            │  homie add alice
            ▼
  alice ◄──────► bob ◄──────► raj
```

```bash
$ homie add alice
✓ Added alice (100.64.0.11)

$ homie peers          # a few seconds later
  NAME   IP           ...
  alice  100.64.0.11
  bob    100.64.0.12
  raj    100.64.0.13
```

alice told you about bob and raj, and they hear about you from alice, so they connect to you directly too. When someone new joins through anyone in the group, everyone finds them.

## Everyone can send jobs, even without sharing

`homie run` and `homie peers` work without `homie up` running: they announce themselves to the machines you've added, get the group back, and go. They're never listed as machines to run jobs on.

## Keeping a group connected

- **Leaving:** a machine that stops answering drops off everyone's list after about 10 seconds.
- **Changing addresses:** machines are identified by name, and the address used is wherever its messages actually come from. A laptop that moves networks keeps working once anyone can reach it again.
- **If the one friend you added is offline**, you can't find the others. Add two or three people, or an always-on machine ([09-servers](../09-servers/)), so there's always a way in.
- **Not finding someone?** Check you're using the same group secret (`homie whoami`), and run `homie doctor` on both machines for firewall problems. Messages signed with the wrong secret are silently ignored.

## Trying it on one computer

Each `HOMIE_HOME` is a separate machine. Give each a different port so they can't hear each other's broadcasts, and connect them by gossip instead:

```bash
for n in alice bob carol; do
  mkdir -p /tmp/$n
  printf "name: $n\ngroup_secret: try-mesh\ndiscovery_port: %s\nworker_port: %s\n" \
    $((6000 + RANDOM % 1000)) $((7000 + RANDOM % 1000)) > /tmp/$n/config.yaml
done
port() { grep discovery_port /tmp/$1/config.yaml | cut -d' ' -f2; }

HOMIE_HOME=/tmp/alice homie serve &
HOMIE_HOME=/tmp/bob   homie add 127.0.0.1:$(port alice) && HOMIE_HOME=/tmp/bob homie serve &
HOMIE_HOME=/tmp/carol homie add 127.0.0.1:$(port alice)
HOMIE_HOME=/tmp/carol homie peers     # alice and bob, though carol only added alice
```
