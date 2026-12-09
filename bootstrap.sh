# system restore bootstrap script

set -euo pipefail

echo -e "\n\033[1;36m[+] Initializing Arbitrator Node Restoration...\033[0m"

# base packages and dev tools
echo -e "\033[1;33m[+] Updating packages & installing system dependencies...\033[0m"
sudo apt update
sudo apt install -y git python3-pip python3-venv uhubctl rtl-sdr librtlsdr-dev curl wget

# blacklist linux tv kernel drivers to prevent tuner locks
echo -e "\033[1;33m[+] Configuring TV kernel driver blacklist...\033[0m"
cat << 'EOF' | sudo tee /etc/modprobe.d/blacklist-rtl.conf > /dev/null
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
EOF

# restricted sudo rule for readsb service management only
echo -e "\033[1;33m[+] Configuring service-specific sudo rule for readsb...\033[0m"
echo "$USER ALL=(ALL) NOPASSWD: /bin/systemctl start readsb, /bin/systemctl stop readsb, /bin/systemctl restart readsb, /bin/systemctl status readsb, /usr/bin/systemctl start readsb, /usr/bin/systemctl stop readsb, /usr/bin/systemctl restart readsb, /usr/bin/systemctl status readsb" | sudo tee /etc/sudoers.d/010_"$USER"-readsb > /dev/null
sudo rm -f /etc/sudoers.d/010_"$USER"-nopasswd

# python virtual environment setup
echo -e "\033[1;33m[+] Configuring Python virtual environment...\033[0m"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/backend"

if [ ! -d "venv" ]; then
    python3 -m venv venv
fi

source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# tailscale installation
if ! command -v tailscale &> /dev/null; then
    echo -e "\033[1;33m[+] Installing Tailscale...\033[0m"
    curl -fsSL https://tailscale.com/install.sh | sh
    sudo tailscale up --ssh
else
    echo -e "\033[1;32m[+] Tailscale already installed.\033[0m"
fi

# readsb ads-b decoder daemon
if ! command -v readsb &> /dev/null; then
    echo -e "\033[1;33m[+] Installing readsb ADS-B decoder daemon...\033[0m"
    bash -c "$(wget -nv -O - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)"
fi

# configure receiver service in standby
echo -e "\033[1;33m[+] Configuring SDR receiver service...\033[0m"
sudo systemctl enable readsb || true
sudo systemctl stop readsb || true

echo -e "\n\033[1;32m[✓] Arbitrator restored.\033[0m"
echo -e "• SDR Receiver state:  \033[1;33mSTANDBY (OFF)\033[0m"
echo -e "• Turn receiver ON:     \033[1;36msudo systemctl start readsb\033[0m"
echo -e "• Turn receiver OFF:    \033[1;36msudo systemctl stop readsb\033[0m"
echo -e "• SQLite flight logs:   \033[1;36mbackend/arbitrator_history.db\033[0m"
echo -e "• Run backend server:   \033[1;34mcd backend && source venv/bin/activate && uvicorn main:app --host 0.0.0.0 --port 8000\033[0m\n"
