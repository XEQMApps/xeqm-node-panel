# XEQM Node Panel

A web control panel for running up to 12 XEQM service nodes on one Ubuntu 24.04 server.

## Install

### Easy: when you create a VPS (no SSH)

Recommended VPS: Ubuntu 24.04, 6 vCPU, 12 GB RAM, 200 GB SSD (runs 12 nodes).

1. When creating the server, paste this into your provider's **User data** box (also called "Cloud-init" or "Startup script"). Change the setup code to words of your own (12+ characters).

   ```bash
   #!/bin/bash
   export XEQM_SETUP_CODE="change-these-words"
   curl -fsSL https://raw.githubusercontent.com/XEQMApps/xeqm-node-panel/main/install.sh | bash
   ```

2. If your provider has its own firewall, allow TCP 22, 80, 443 and 9110-9230.
3. After about 5 minutes, open `https://<server IP>`, enter the setup code, then choose a user name and password. The code works once, within 24 hours.

### Manual: over SSH

```
git clone https://github.com/XEQMApps/xeqm-node-panel.git /root/xeqm/panel
cd /root/xeqm/panel
sudo ./init.sh
```

`init.sh` installs Docker and Apache, creates `/root/xeqm`, finds the server's public IP, pulls the node image, sets up HTTPS with a login, opens the firewall and starts the panel. At the end it prints the address, user name and password. The login is also saved in `/root/xeqm/panel-login.txt`.

Then open the panel and:

1. **Server > Settings:** add your wallet address and a Node ID.
2. **Set up:** pick a slot and choose **New node**, or use **Import backup** to bring nodes back from a backup file.
3. **Server > Export backup:** download your nodes' keys to your computer and keep the file safe.

## Backups

A node's identity is two small files, `key_ed25519` and `key_bls`. **Export backup** checks every node's keys and downloads them as one `.tar.gz` file. **Import backup** (in Set up) uploads that file on this server or a new one; then **Restore all** puts each node back in its own slot, and **Start restored nodes** starts them. The server also keeps dated copies: one every day and one before every purge. A key backup holds only those two files per node and never any blockchain.

## Blockchain: one copy, in master

**Master** is a parked node that is not a service node. It is the only one that syncs from the network; sn01–sn12 copy master's chain when they are created (or with **Control > Sync with master**), so they never sync from zero and never pin the CPU together. For a migration there is one chain to move: **Server > Export backup > Export blockchain** packs master's chain into a file, and **Set up > Import backup > Upload blockchain** puts it into master on the new server.

To update: `cd /root/xeqm/panel && git pull && sudo ./init.sh`. Running it again never touches node keys or data.
**Panel login:** the address shows only a login box until you log in. Change the user name or password in **Server > Settings > Panel login**; the password is stored only as a hash. Forgot it? `sudo ./init.sh --new-login` prints a new one and logs out every session.

**Login protection:** 3 wrong passwords within 10 minutes block that IP from the panel for 1 minute (fail2ban). SSH is not affected. To lift a block early: `sudo fail2ban-client set apache-auth unbanip <IP>`.

## Where things are

| Path | What |
|---|---|
| `/root/xeqm/xeqm.cfg` | The only config file (mode 600) |
| `/root/xeqm/nodes/snNN/data/` | Node data. `key_ed25519` and `key_bls` are the node's identity |
| `/root/xeqm/backups/keys/` | Dated key backups: daily, before a purge, exported and imported |
| `/root/xeqm/logs/` | Panel and action logs, saved node logs |

Node *n* (`snNN`) uses P2P port `9100+10n`, admin RPC `9101+10n` (local only) and quorumnet `9102+10n`.

**Never run the same node keys on two servers at once.**

## Code

- `init.sh`: server setup
- `server/xeqm_panel.py`: back end (Python 3 standard library), listens on `127.0.0.1:8088`
- `panel/`: front end (`index.html`, `app.js`, `style.css`)
