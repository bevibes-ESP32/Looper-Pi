
#!/usr/bin/env bash
set -Eeuo pipefail

# ==========================================================
# VETTA LOOP STATION
# Raspberry Pi 4 - Audio system preparation
# Raspberry Pi OS Lite 64 bits
# ==========================================================

LOG="/var/log/vetta-audio-setup.log"

if [[ $EUID -ne 0 ]]; then
    echo "Lance ce script avec sudo : sudo bash \"$0\""
    exit 1
fi

# Retrouver l'utilisateur SSH qui a lancé sudo
TARGET_USER="${SUDO_USER:-}"

if [[ -z "$TARGET_USER" || "$TARGET_USER" == "root" ]]; then
    echo "Impossible d'identifier ton utilisateur normal."
    echo "Lance le script depuis ta session SSH avec sudo."
    exit 1
fi

TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"

if [[ -z "$TARGET_HOME" ]]; then
    echo "Utilisateur introuvable : $TARGET_USER"
    exit 1
fi

exec > >(tee -a "$LOG") 2>&1

echo "=================================================="
echo " VETTA LOOP STATION - PREPARATION AUDIO"
echo "=================================================="
echo "Utilisateur : $TARGET_USER"
echo "Architecture : $(dpkg --print-architecture)"
echo "Distribution : $(. /etc/os-release && echo "$PRETTY_NAME")"

if [[ "$(dpkg --print-architecture)" != "arm64" ]]; then
    echo "ERREUR : cette installation attend un OS ARM64."
    exit 1
fi

echo
echo "[1/8] Mise à jour du système"

apt-get update
apt-get full-upgrade -y

echo
echo "[2/8] Installation des composants audio"

export DEBIAN_FRONTEND=noninteractive

apt-get install -y \
    jackd2 \
    libjack-jackd2-dev \
    alsa-utils \
    alsa-ucm-conf \
    libasound2-dev \
    libasound2-plugins \
    usbutils \
    bluez \
    libbluetooth-dev \
    rfkill

echo
echo "[3/8] Installation des outils de développement"

apt-get install -y \
    build-essential \
    cmake \
    git \
    curl \
    wget \
    jq \
    pkg-config \
    htop \
    nano \
    tmux \
    python3 \
    python3-dev \
    python3-venv \
    python3-pip \
    python3-bleak \
    python3-numpy \
    python3-yaml \
    python3-serial

echo
echo "[4/8] Configuration des permissions audio"

getent group audio >/dev/null || groupadd audio

usermod -aG audio "$TARGET_USER"

mkdir -p /etc/security/limits.d

cat > /etc/security/limits.d/99-vetta-audio.conf <<'LIMITS'
@audio - rtprio 95
@audio - memlock unlimited
@audio - nice -19
LIMITS

echo "Permissions temps réel configurées."

echo
echo "[5/8] Configuration de JACK2"

# Le serveur JACK sera lancé manuellement après identification
# de la carte audio. Ne pas lancer JACK en root.

if command -v jackd >/dev/null 2>&1; then
    jackd --version || true
else
    echo "ATTENTION : jackd introuvable après installation."
fi

echo
echo "[6/8] Configuration Bluetooth"

if systemctl cat bluetooth.service >/dev/null 2>&1; then
    systemctl enable bluetooth.service
    systemctl start bluetooth.service
fi

if command -v rfkill >/dev/null 2>&1; then
    rfkill unblock bluetooth || true
fi

echo
echo "[7/8] Désactivation des services non nécessaires"

# Ne jamais désactiver SSH, le réseau ou Bluetooth.
# Ces services ne sont arrêtés que s'ils sont installés.

disable_optional_service() {
    local service="$1"

    if systemctl cat "$service" >/dev/null 2>&1; then
        echo "Désactivation de $service"
        systemctl disable --now "$service" || true
    fi
}

# Inutile sur une station audio sans modem ni imprimante
disable_optional_service ModemManager.service
disable_optional_service cups.service
disable_optional_service cups-browsed.service

echo
echo "[8/8] Optimisation des journaux système"

mkdir -p /etc/systemd/journald.conf.d

cat > /etc/systemd/journald.conf.d/vetta-audio.conf <<'JOURNAL'
[Journal]
SystemMaxUse=50M
RuntimeMaxUse=20M
Compress=yes
JOURNAL

systemctl restart systemd-journald

echo
echo "=================================================="
echo " INSTALLATION TERMINEE"
echo "=================================================="

echo
echo "Utilisateur audio : $TARGET_USER"
echo "Groupes :"
id "$TARGET_USER"

echo
echo "Version du noyau :"
uname -a

echo
echo "Cartes ALSA détectées :"
cat /proc/asound/cards || true

echo
echo "Périphériques de lecture :"
aplay -l || true

echo
echo "Périphériques d'enregistrement :"
arecord -l || true

echo
echo "Périphériques USB :"
lsusb || true

echo
echo "Bluetooth :"
bluetoothctl show || true

echo
echo "JACK :"
jackd --version || true

echo
echo "Journal d'installation : $LOG"
echo
echo "IMPORTANT : redémarre le Raspberry Pi."
echo "sudo reboot"
