#!/bin/bash
# Host setup for the ADR-042 workspace network policy, on a DISPOSABLE Debian 13 host.
#
#   sudo bash host-setup.sh KERNEL_ACCOUNT SOURCE_TREE
#
# KERNEL_ACCOUNT is the unprivileged account that plays the kernel (it creates the tool
# endpoint sockets and calls the helper through sudo); SOURCE_TREE is a checkout of this
# repository. It installs what the kit's `workspace` profile needs, from the kit's own files:
#
#   - bubblewrap, socat, squid, make, git, curl, uv (the pinned release);
#   - the source tree's `apps/api/src` at /opt/cardea (the preview tool runs from it);
#   - the root helper, its host file and sudoers rule;
#   - the kit's squid.conf and the cardea-proxy-workspace relay units (socket-activated);
#   - the worker caches' own filesystem: a sparse ext4 image of CARDEA_CACHE_GIB GiB (16 by
#     default) mounted at /var/lib/cardea-host/cache by the kit's mount unit;
#   - the worker accounts, if missing.
#
# Then, as KERNEL_ACCOUNT (the endpoint socket directory comes from the helper's first call), in
# apps/api after `uv sync`:
#
#   PYTHONPATH=src .venv/bin/python tests/hosts/test_confined_debian.py |
#     sudo tee /etc/cardea-host-workers.json >/dev/null && sudo chmod 0644 /etc/cardea-host-workers.json
#   CARDEA_CONFINED_DEBIAN=1 CARDEA_WORKSPACE_DEBIAN=1 .venv/bin/python -m pytest \
#     tests/hosts/test_confined_debian.py
#
# It replaces /etc/squid/squid.conf (the old file is kept beside it) and is not meant for a
# host that serves anything else.
set -eu
account=${1:?kernel account}
source=${2:?source tree}
kit=$source/deploy/small-host/cardea
uv_version=0.13.7

export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq bubblewrap socat squid make git curl ca-certificates
for user in cardea-worker; do
  id "$user" >/dev/null 2>&1 || useradd --system --user-group --shell /usr/sbin/nologin "$user"
done
if [ ! -x /usr/local/bin/uv ]; then
  curl -LsSf "https://astral.sh/uv/$uv_version/install.sh" |
    env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi

install -d /opt/cardea/apps/api
rm -rf /opt/cardea/apps/api/src
cp -a "$source/apps/api/src" /opt/cardea/apps/api/src

install -m 0755 -o root -g root "$source/apps/api/src/cardea/hosts/launcher.py" /usr/libexec/cardea-host
printf '{"kernel_uid": %s}\n' "$(id -u "$account")" >/etc/cardea-host.json
chmod 0644 /etc/cardea-host.json
echo "$account ALL=(root) NOPASSWD: /usr/libexec/cardea-host \"\"" >/etc/sudoers.d/cardea-host
chmod 0440 /etc/sudoers.d/cardea-host
visudo -cf /etc/sudoers.d/cardea-host
install -d -m 0711 /var/lib/cardea-host

[ -e /etc/squid/squid.conf.orig ] || cp /etc/squid/squid.conf /etc/squid/squid.conf.orig
install -m 0644 "$kit/squid-workers.conf" /etc/squid/squid.conf
squid -k parse -f /etc/squid/squid.conf
systemctl enable --now squid
systemctl restart squid

install -m 0644 "$kit/cardea-proxy-workspace.socket" /etc/systemd/system/
install -m 0644 "$kit/cardea-proxy-workspace.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cardea-proxy-workspace.socket

# The caches' filesystem (ADR-042): agents fill caches, and the disk under the kernel's store
# must not be the one they fill. Formatted under another name and moved in, never again.
cache_image=/var/lib/cardea-host-cache.img
cache_unit='var-lib-cardea\x2dhost-cache.mount'
if [ ! -e "$cache_image" ]; then
  rm -f "$cache_image.partial"
  truncate -s "${CARDEA_CACHE_GIB:-16}G" "$cache_image.partial"
  chmod 0600 "$cache_image.partial"
  mkfs.ext4 -q -F -m 0 -L cardea-cache "$cache_image.partial"
  mv "$cache_image.partial" "$cache_image"
fi
install -m 0644 "$kit/$cache_unit" "/etc/systemd/system/$cache_unit"
systemctl daemon-reload
systemctl enable --now "$cache_unit"
findmnt /var/lib/cardea-host/cache

# The helper refuses to start units unless / and /run propagate shared (the default).
findmnt -o TARGET,PROPAGATION -T / || true
findmnt -o TARGET,PROPAGATION -T /run || true
echo "host ready for $account"
