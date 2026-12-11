# Message to send your friends

Replace `YOUR_GROUP_SECRET` with your group's secret (`homie whoami` doesn't
show it; it's `group_secret` in `~/.homie/config.yaml`). Send the secret
privately: anyone with it can run code on the group's machines.

---

**Join my homie compute group** 🏠

We can run code on each other's machines when one of us needs more power (or a GPU).

1. Install Docker Desktop and open it: https://www.docker.com/products/docker-desktop/
   (only needed to share your machine; you can send jobs without it)

2. Install homie.

   Mac/Linux, in Terminal:
   ```
   curl -fsSL https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.sh | bash -s -- --secret YOUR_GROUP_SECRET
   ```

   Windows, in PowerShell (*Run as administrator*):
   ```
   $env:HOMIE_SECRET = "YOUR_GROUP_SECRET"; irm https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.ps1 | iex
   ```

3. Open a new terminal and run `homie up`. Leave it running to share your machine.

If something's off, run `homie doctor`: it says what's wrong and how to fix it.
Full guide: https://github.com/vivekhandebagh/homie-cli/blob/shabd-main/SETUP_FOR_HOMIES.md
