#!/usr/bin/env bash
# XEQM Node Panel: one-time server setup. Safe to run again (that is also how you update).
#
#   sudo ./init.sh               set up or update
#   sudo ./init.sh --new-login   start the first-time setup again: new setup code, old login removed, everyone logged out
#
# What it does: installs Docker and Apache, sets up this folder for data (config, 12 node slots, logs, backups;
# all in .gitignore, so git pull never touches them),
# finds the public IP, pulls the node image, sets up HTTPS with a first-time setup code,
# opens the firewall and starts the panel. It never touches node keys or data that already exist.
set -euo pipefail

PANEL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$PANEL_DIR"   # code and data live in one folder: the git clone, /root/xeqm-node-panel
LOGIN_FILE="$ROOT/panel-login.txt"
CERT_DIR=/etc/ssl/xeqm-panel
NEW_LOGIN=0
[[ "${1:-}" == "--new-login" ]] && NEW_LOGIN=1

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWarning:\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Run as root: sudo $0"
[[ -f "$PANEL_DIR/server/xeqm_panel.py" ]] || die "Run this from the panel folder (server/xeqm_panel.py not found)."

say "Checking the server"
. /etc/os-release
[[ "$ID" == "ubuntu" ]] || warn "Made for Ubuntu 24.04. This is $PRETTY_NAME."
[[ "$(uname -m)" == "x86_64" ]] || die "The XEQM node image needs x86_64. This server is $(uname -m)."
cpus=$(nproc); mem_gb=$(awk '/MemTotal/{printf "%d", $2/1024/1024}' /proc/meminfo); disk_gb=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
echo "CPU $cpus, memory ${mem_gb} GB, free disk ${disk_gb} GB"
if (( cpus < 8 || mem_gb < 23 || disk_gb < 300 )); then
  warn "Below the recommended size for 12 nodes (8 vCPU, 24 GB, 300 GB). Fewer nodes will fit."
fi

say "Installing packages (Docker, Apache, rsync, firewall)"
export DEBIAN_FRONTEND=noninteractive
# A new server often runs its own updates for the first minutes; wait for them instead of failing.
APT=(apt-get -o DPkg::Lock::Timeout=900)
"${APT[@]}" update -qq
PKGS=(apache2 apache2-utils openssl rsync ufw python3 ca-certificates curl fail2ban)
# Keep a Docker that is already installed. Servers set up with get.docker.com have docker-ce and containerd.io,
# which conflict with Ubuntu's docker.io package ("pkgProblemResolver::Resolve generated breaks").
if command -v docker >/dev/null; then
  echo "Docker is already installed ($(docker --version 2>/dev/null | cut -d, -f1)). Keeping it."
else
  PKGS+=(docker.io)
fi
"${APT[@]}" install -y -qq "${PKGS[@]}" >/dev/null
systemctl enable --now docker >/dev/null

say "Setting up $ROOT"
install -d -m 700 "$ROOT"   # root only: node keys live here
if [[ -f /root/xeqm/xeqm.cfg && "$ROOT" != /root/xeqm ]]; then
  warn "Found data from an older version in /root/xeqm. This version keeps everything in $ROOT and does not use /root/xeqm."
fi
ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
if [[ -z "$ip" ]] || [[ "$ip" =~ ^(10\.|172\.(1[6-9]|2[0-9]|3[01])\.|192\.168\.|127\.) ]]; then
  ip=$(curl -4 -fsS --max-time 10 https://api.ipify.org || true)
fi
[[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "Could not find this server's public IPv4 address."
echo "Public IP: $ip"
XEQM_ROOT="$ROOT" python3 "$PANEL_DIR/server/xeqm_panel.py" --init-config --public-ip "$ip"
cfg_ip=$(XEQM_ROOT="$ROOT" python3 "$PANEL_DIR/server/xeqm_panel.py" --get server.public_ip)
image=$(XEQM_ROOT="$ROOT" python3 "$PANEL_DIR/server/xeqm_panel.py" --get server.image)

say "Pulling the node image ($image)"
docker pull "$image" || warn "Could not pull $image now. Use Tools > Update node image in the panel later."

# Session Router is on by default (the switch in the panel's header turns it off). Each running node gets a relay.
if [[ "$(XEQM_ROOT="$ROOT" python3 "$PANEL_DIR/server/xeqm_panel.py" --get server.session_router)" == "on" ]]; then
  say "Session Router relay"
  XEQM_ROOT="$ROOT" python3 "$PANEL_DIR/server/xeqm_panel.py" --install-relay \
    || warn "Could not download Session Router now. Nodes run fine without it; turn it off and on in the panel to try again."
fi

say "Panel login"
# First-time setup: the browser asks for a setup code, then the owner chooses a user name and password (stored only as
# a hash). The code is the one in XEQM_SETUP_CODE (from the VPS "User data" box) or five words made up here, which are
# shown at the end and saved in /root/xeqm-setup-code.txt. It works once, until it is used. --new-login starts over.
code=""; setup=0; user=""
waiting=0; [[ -f "$ROOT/setup-code.txt" ]] && waiting=1   # a setup code that has not been used yet
if [[ $NEW_LOGIN -eq 1 || ( ! -f "$LOGIN_FILE" && ( -n "${XEQM_SETUP_CODE:-}" || $waiting -eq 0 ) ) ]]; then
  code=$(XEQM_ROOT="$ROOT" python3 "$PANEL_DIR/server/xeqm_panel.py" --new-setup) || die "Could not make a setup code."
  setup=1
  echo "Made a new setup code. Any old login is removed and every open session is logged out."
elif [[ ! -f "$LOGIN_FILE" ]]; then
  setup=1
  echo "A setup code is still waiting to be used (see /root/xeqm-setup-code.txt). Lost it? sudo ./init.sh --new-login"
else
  XEQM_ROOT="$ROOT" python3 "$PANEL_DIR/server/xeqm_panel.py" --hash-login   # older versions kept the password in plain text
  chmod 600 "$LOGIN_FILE"
  user=$(sed -n 's/^user=//p' "$LOGIN_FILE")
  [[ -n "$user" ]] || die "$LOGIN_FILE has no user= line. Start setup again: sudo ./init.sh --new-login"
fi
rm -f /etc/apache2/xeqm-panel.htpasswd   # older versions logged in through Apache; the panel has its own login page now

say "HTTPS certificate"
install -d -m 755 "$CERT_DIR"
cert_text=$(openssl x509 -in "$CERT_DIR/cert.pem" -noout -text 2>/dev/null || true)
if [[ "$cert_text" != *"IP Address:$cfg_ip"* ]]; then
  openssl req -x509 -newkey rsa:2048 -sha256 -days 825 -nodes -subj "/CN=$cfg_ip" \
    -addext "subjectAltName=IP:$cfg_ip" -keyout "$CERT_DIR/key.pem" -out "$CERT_DIR/cert.pem" 2>/dev/null
  chmod 600 "$CERT_DIR/key.pem"
  echo "Made a self-signed certificate for $cfg_ip. Browsers will warn once; that is expected without a domain name."
fi
# A free, trusted Let's Encrypt certificate for this IP can be added later in Server > SSL certificate. Once it is,
# the panel leaves the marker file use-letsencrypt, and every later run keeps using it while it is valid for this IP.
LE_LIVE=/etc/letsencrypt/live/xeqm-panel
ACME_ROOT=/var/www/xeqm-acme
install -d -m 755 "$ACME_ROOT" "$ACME_ROOT/.well-known" "$ACME_ROOT/.well-known/acme-challenge"
chmod 755 "$ACME_ROOT/.well-known" "$ACME_ROOT/.well-known/acme-challenge"   # Apache must read these
CERT_FILE="$CERT_DIR/cert.pem"; KEY_FILE="$CERT_DIR/key.pem"
if [[ -f "$CERT_DIR/use-letsencrypt" && -f "$LE_LIVE/fullchain.pem" ]] \
   && openssl x509 -in "$LE_LIVE/fullchain.pem" -noout -checkend 0 >/dev/null 2>&1 \
   && [[ "$(openssl x509 -in "$LE_LIVE/fullchain.pem" -noout -text 2>/dev/null)" == *"IP Address:$cfg_ip"* ]]; then
  CERT_FILE="$LE_LIVE/fullchain.pem"; KEY_FILE="$LE_LIVE/privkey.pem"
  echo "Using the Let's Encrypt certificate for $cfg_ip."
fi

say "Apache"
a2enmod -q ssl proxy proxy_http headers rewrite >/dev/null
cat > /etc/apache2/sites-available/xeqm-panel.conf <<EOF
# XEQM Node Panel. Written by init.sh; changes are replaced on the next run.
<VirtualHost *:80>
    # Let's Encrypt checks this server over plain HTTP before it issues a certificate (Server > SSL certificate).
    Alias /.well-known/acme-challenge/ $ACME_ROOT/.well-known/acme-challenge/
    <Directory $ACME_ROOT>
        Options None
        AllowOverride None
        Require all granted
    </Directory>
    RewriteEngine On
    RewriteCond %{REQUEST_URI} !^/\.well-known/acme-challenge/
    RewriteRule ^ https://%{HTTP_HOST}%{REQUEST_URI} [R=301,L]
</VirtualHost>

<VirtualHost *:443>
    ServerName $cfg_ip
    SSLEngine on
    SSLCertificateFile    $CERT_FILE
    SSLCertificateKeyFile $KEY_FILE
    SSLProtocol all -SSLv3 -TLSv1 -TLSv1.1

    # The panel shows its own login box and sends nothing else until the login is right.
    ProxyPreserveHost On
    ProxyRequests Off
    ProxyPass        / http://127.0.0.1:8088/ timeout=120
    ProxyPassReverse / http://127.0.0.1:8088/
    RequestHeader set X-Forwarded-Proto "https"

    Header always set X-Frame-Options "DENY"
    Header always set X-Content-Type-Options "nosniff"
    Header always set Referrer-Policy "no-referrer"
    ServerSignature Off
</VirtualHost>
EOF
grep -q '^ServerTokens Prod' /etc/apache2/conf-available/security.conf || sed -i 's/^ServerTokens .*/ServerTokens Prod/' /etc/apache2/conf-available/security.conf
echo "ServerName $cfg_ip" > /etc/apache2/conf-available/xeqm-servername.conf
a2enconf -q xeqm-servername >/dev/null
a2dissite -q 000-default >/dev/null 2>&1 || true
a2ensite -q xeqm-panel >/dev/null
apache2ctl configtest 2>&1 | grep -v "Syntax OK" || true
systemctl enable apache2 >/dev/null
systemctl restart apache2

say "Login protection"
# The panel itself locks an IP out for 1 minute after 3 wrong passwords within 10 minutes, and says so in the
# login box. It writes every failed try to /var/log/xeqm-panel-auth.log. fail2ban watches that log as a backstop:
# 20 tries within 10 minutes (someone hammering, not a person mistyping) block that IP at the firewall for 10 minutes,
# on ports 80 and 443 only, so SSH is never blocked by it.
touch /var/log/xeqm-panel-auth.log; chmod 600 /var/log/xeqm-panel-auth.log
cat > /etc/logrotate.d/xeqm-panel <<'EOF'
# XEQM Node Panel login log. Written by init.sh.
/var/log/xeqm-panel-auth.log {
    su root adm
    weekly
    maxsize 10M
    rotate 8
    compress
    missingok
    notifempty
    create 600 root root
}
EOF
cat > /etc/fail2ban/filter.d/xeqm-panel.conf <<'EOF'
# XEQM Node Panel login log. Written by init.sh.
[Definition]
failregex = ^ login (?:failed|refused \(locked\)) from <HOST>$
datepattern = ^%%Y-%%m-%%d %%H:%%M:%%S
EOF
cat > /etc/fail2ban/jail.d/xeqm-panel.local <<'EOF'
# XEQM Node Panel. Written by init.sh; changes are replaced on the next run.
[xeqm-panel]
enabled  = true
filter   = xeqm-panel
port     = http,https
logpath  = /var/log/xeqm-panel-auth.log
backend  = polling
maxretry = 20
findtime = 10m
bantime  = 10m
ignoreip = 127.0.0.1/8 ::1
EOF
systemctl enable fail2ban >/dev/null 2>&1 || true
if systemctl restart fail2ban && sleep 2 && fail2ban-client status xeqm-panel >/dev/null 2>&1; then
  echo "3 wrong passwords within 10 minutes lock that IP out of the panel for 1 minute."
else
  warn "fail2ban did not start. The panel's own lockout still works. Check: journalctl -u fail2ban -n 30"
fi

say "Panel service"
cat > /etc/systemd/system/xeqm-panel.service <<EOF
[Unit]
Description=XEQM Node Panel
After=network-online.target docker.service
Wants=network-online.target docker.service

[Service]
Environment=XEQM_ROOT=$ROOT
ExecStart=/usr/bin/python3 $PANEL_DIR/server/xeqm_panel.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable xeqm-panel >/dev/null
systemctl restart xeqm-panel

say "Firewall"
ssh_port=$(sshd -T 2>/dev/null | awk '/^port / && !seen {print $2; seen=1}' || true); ssh_port=${ssh_port:-22}
ufw allow "$ssh_port/tcp" >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
for n in $(seq 1 12); do
  ufw allow $((9100 + 10 * n))/tcp >/dev/null   # P2P
  ufw allow $((9102 + 10 * n))/tcp >/dev/null   # quorumnet
  ufw allow $((1190 + n))/udp >/dev/null         # Session Router relay (when it is on)
done
ufw --force enable >/dev/null
echo "Open: SSH $ssh_port, 80, 443, and the P2P, quorumnet and Session Router (UDP) ports of the 12 slots. Admin RPC ports stay closed."

sleep 2
if curl -fsS --max-time 5 -o /dev/null http://127.0.0.1:8088/login.js; then ok=1; else ok=0; fi

cat <<EOF

$(printf '\033[1;32m')XEQM Node Panel is ready.$(printf '\033[0m')

  Open      https://$cfg_ip
$(if [[ $setup -eq 1 ]]; then
  if [[ -n "$code" ]]; then echo "  Setup code  $code"; echo "              (also in /root/xeqm-setup-code.txt)"
  elif [[ -n "${XEQM_SETUP_CODE:-}" ]]; then echo "  Setup code  the one you put in User data"
  else echo "  Setup code  in /root/xeqm-setup-code.txt"; fi
  echo "  Enter the setup code, then choose your user name and password."
  echo "  The code works once. Lost it? sudo ./init.sh --new-login"
else
  echo "  User      $user"
  echo "  Password  the one you chose (stored only as a hash). Forgot it? sudo ./init.sh --new-login"
fi)

The browser warns about the certificate the first time, because it is made by this server.
Choose to continue. Then in the panel:
  1. Server > Settings: add your wallet address and a Node ID.
  2. Set up > Master: start master (or upload a blockchain into it) and let it sync.
     It is the one copy of the blockchain that syncs; new nodes copy it, so they do not sync from zero.
  3. Set up: choose New node, or Import backup to bring nodes back from a backup file.
  4. Server > Export backup: download your nodes' keys and keep the file safe.

Update later with:  cd $PANEL_DIR && git pull && sudo ./init.sh
EOF
[[ $ok -eq 1 ]] || warn "The panel service is not answering yet. Check: journalctl -u xeqm-panel -n 50"
