# XEQM Node Panel

A web control panel for running up to 12 XEQM service nodes on one Ubuntu 24.04 server.

![Version](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2FXEQMApps%2Fxeqm-node-panel%2Fmain%2Fpanel.json&query=%24.version&label=version&color=blue)

<p>
  <img src="docs/panel-setup.png" alt="Set up page: master and 12 synced nodes" width="49%">
  <img src="docs/panel-keys.png" alt="Keys list with a Copy button for each registration command" width="49%">
</p>

## Install

**No command line?** Follow the online tutorial at **[xeqm.app/panel.html](https://xeqm.app/panel.html)**. It walks you through renting a server and installing the panel from your browser, without SSH.

**With SSH:** log in to the server as root, then run:

```
cd /root
git clone https://github.com/XEQMApps/xeqm-node-panel.git
cd xeqm-node-panel
./init.sh
```

`init.sh` installs Docker and Apache, sets up the folder for node data, finds the server's public IP, pulls the node image, sets up HTTPS, opens the firewall and starts the panel. At the end it prints the panel address and a setup code (five words, also saved in `/root/xeqm-setup-code.txt`).

Open the address in your browser, accept the certificate warning (the certificate is self-signed until you add a free one in **Server > SSL certificate**), enter the setup code, and choose your user name and password. The code works once.

Everything lives in `/root/xeqm-node-panel`: the panel code and, next to it, the node data, keys, config, backups and logs. The data is in `.gitignore`, so `git pull` never touches it. **Do not delete or re-clone this folder**: it holds your node keys. Export a backup first.

Then open the panel and:

1. **Server > Settings:** add your wallet address and a Node ID.
2. **Set up:** pick a slot and choose **New node**, or use **Import backup** to bring nodes back from a backup file.
3. **Server > Export backup:** download your nodes' keys to your computer and keep the file safe.

## Backups

A node's identity is two small files, `key_ed25519` and `key_bls`. **Export backup** checks every node's keys and downloads them as one `.tar.gz` file. **Import backup** (in Set up) uploads that file on this server or a new one; then **Restore all** puts each node back in its own slot, and **Start restored nodes** starts them. The server also keeps dated copies: one every week (Sunday 03:00 by default; Server > Settings > Key backups) and one before every purge. A key backup holds only those two files per node and never any blockchain.

## Blockchain: one copy, in master

**Master** is a parked node that is not a service node. It is the only one that syncs from the network; sn01–sn12 copy master's chain when they are created (or with **Control > Sync with master**), so they never sync from zero and never pin the CPU together. For a migration there is one chain to move: **Server > Export backup > Export blockchain** packs master's chain into a file, and **Set up > Import backup > Upload XEQM master backup** puts it into master on the new server.

**Session Router:** on by default. Each running node gets a Session Router relay (XEQM's private onion-routing network) in its own container, on UDP port 1190 + slot (1191–1202). The switch at the top of the panel turns it off; nodes keep running and earning either way, because XEQM does not require it yet. The header shows how many nodes are connected to their relay.

**Reports and alerts:** **Status > Reports** has two kinds of Telegram messages, each with its own schedule. **Node results:** your Node ID and each node 01–12 with its allowed downtime in blocks (2880 = the full 48 hours), or FREE, AWAITING, DOWN or NOT REGISTERED. **Alerts:** sent only when something is wrong, such as a node decommissioned or deregistered, a node restarted by the health check, or a failed backup. Preview buttons show either one on the page without sending it; Send buttons send it now. The panel asks the network itself through master or a synced node on this server; no explorer or website is used. Every Telegram schedule is off after a new install: turn on the ones you want there. Server > Settings > Telegram only holds the Chat ID and Bot token.

**Scrape:** **Status > Scrape** reads each node's allowed downtime from the public XEQM explorer, as a second opinion next to Reports. It can include nodes on your other servers. The explorer is often down, so Scrape never raises alerts, and its Telegram schedule (every 15 minutes to every 12 hours) is off until you turn it on. When the explorer is down the message is just "Explorer down".

**Android app:** **Server > App access** makes a key for the XEQM Panel Android app, shown once as a QR code you scan with the phone's camera. The app shows all your servers' nodes, allowed downtime, master, alerts and estimated rewards, and notifies you when a node goes down. App keys can only read status: they can't start or stop nodes, change settings, or see keys. Revoke a key there at any time. The app has its own repository: [xeqm-mobile-panel](https://github.com/XEQMApps/xeqm-mobile-panel).

**Update:** **Server > Updates** checks GitHub for a newer panel and installs it with one click (it runs `git pull` and `init.sh` for you; the panel restarts and the page reloads). The node image is updated there too. By hand: `cd /root/xeqm-node-panel && git pull && ./init.sh`. Neither touches node keys or data.

**Panel login:** the address shows only a login box until you log in. Change the user name or password in **Server > Settings > Panel login**; the password is stored only as a hash. Forgot it? `/root/xeqm-node-panel/init.sh --new-login` removes the login, logs out every session and prints a new setup code.

**Login protection:** 3 wrong passwords within 10 minutes lock that IP out of the login for 1 minute. As a backstop, fail2ban blocks an IP that fails 20 times within 10 minutes from the panel for 10 minutes. SSH is not affected. To lift a fail2ban block early: `sudo fail2ban-client set xeqm-panel unbanip <IP>`.

## Where things are

| Path | What |
|---|---|
| `/root/xeqm-node-panel/xeqm.cfg` | The only config file (mode 600) |
| `/root/xeqm-node-panel/nodes/snNN/data/` | Node data. `key_ed25519` and `key_bls` are the node's identity |
| `/root/xeqm-node-panel/backups/keys/` | Dated key backups: weekly, before a purge, exported and imported |
| `/root/xeqm-node-panel/logs/` | Panel and action logs, saved node logs |

Node *n* (`snNN`) uses P2P port `9100+10n`, admin RPC `9101+10n` (local only) and quorumnet `9102+10n`.

**Never run the same node keys on two servers at once.**

## Code

- `init.sh`: server setup
- `panel.json`: program globals (version, default node image, seed node, Session Router release pin, developer contact and tip address)
- `server/xeqm_panel.py`: back end (Python 3 standard library), listens on `127.0.0.1:8088`
- `panel/`: front end (`index.html`, `app.js`, `style.css`) 
