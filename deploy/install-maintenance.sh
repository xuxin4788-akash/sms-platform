#!/usr/bin/env bash
set -euo pipefail
trap 'echo "运维安装失败，第 ${LINENO} 行，退出码 $?" >&2' ERR
umask 022
cd /opt/sms-platform
test "$EUID" = 0
systemctl is-active sms-verified-backup.timer
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
bash deploy/builder-cache.sh check
python3 -I -B deploy/maintenance.py disk
python3 -I -B deploy/maintenance.py preview
systemd-analyze verify deploy/sms-{builder-cache,disk}.{service,timer}
units=/etc/systemd/system
install -m 644 deploy/sms-{builder-cache,disk}.{service,timer} "$units/"
install -d "$units/sms-verified-backup.service.d" /etc/systemd/journald.conf.d
printf '%s\n' '[Service]' 'ExecStartPost=/usr/bin/python3 -I -B /opt/sms-platform/deploy/maintenance.py expire' |
    install -m 644 /dev/stdin "$units/sms-verified-backup.service.d/90-retention.conf"
printf '%s\n' '[Journal]' 'SystemMaxUse=1G' 'RuntimeMaxUse=1G' |
    install -m 644 /dev/stdin /etc/systemd/journald.conf.d/90-sms-size.conf
systemctl daemon-reload
systemctl show -p ExecStartPost sms-verified-backup.service | grep -F 'maintenance.py expire'
systemctl restart systemd-journald
systemctl is-active systemd-journald
systemctl enable --now sms-disk.timer sms-builder-cache.timer
systemctl start sms-disk.service
systemctl list-timers 'sms-*' --no-pager
journalctl --disk-usage
