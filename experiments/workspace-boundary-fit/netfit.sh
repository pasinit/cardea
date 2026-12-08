#!/bin/bash
# Fit test for ADR-042: private loopback + unix-socket bridges to a squid allow-list.
set -u
sudo tee /etc/squid/conf.d/zz-fit.conf >/dev/null <<'SQ'
http_port 127.0.10.2:3128 name=ws
acl ws_port myportname ws
acl ws_registries dstdomain pypi.org files.pythonhosted.org
acl SSL_ports port 443
http_access allow ws_port ws_registries CONNECT SSL_ports
http_access deny ws_port
SQ
# make our rules win: prepend include before default deny
sudo sed -i 's#^include /etc/squid/conf.d/\*.conf#include /etc/squid/conf.d/*.conf#' /etc/squid/squid.conf
sudo ip addr add 127.0.10.2/32 dev lo 2>/dev/null || true
sudo systemctl restart squid; sleep 2
# host-side relay: socket-activated systemd-socket-proxyd
sudo tee /etc/systemd/system/fit-proxy.socket >/dev/null <<'U'
[Socket]
ListenStream=/run/fit/proxy.sock
SocketMode=0666
[Install]
WantedBy=sockets.target
U
sudo tee /etc/systemd/system/fit-proxy.service >/dev/null <<'U'
[Unit]
Requires=fit-proxy.socket
After=fit-proxy.socket
[Service]
ExecStart=/usr/lib/systemd/systemd-socket-proxyd 127.0.10.2:3128
PrivateTmp=yes
U
sudo mkdir -p /run/fit; sudo systemctl daemon-reload; sudo systemctl restart fit-proxy.socket
# a host listener the sandbox must NOT reach
python3 -m http.server 9999 --bind 127.0.0.1 >/dev/null 2>&1 & HOSTSRV=$!
sleep 1
curl -s -o /dev/null -w "host-side own check of 9999: %{http_code}\n" http://127.0.0.1:9999/
mkdir -p /tmp/ws && cd /tmp/ws
cat > inner.sh <<'IN'
set -u
socat TCP-LISTEN:3128,bind=127.0.0.1,fork,reuseaddr UNIX-CONNECT:/sock/proxy.sock & 
sleep 0.5
echo "--- interfaces:"; cat /proc/net/dev | awk 'NR>2{print $1}'
python3 -m http.server 8000 --bind 127.0.0.1 >/dev/null 2>&1 &
sleep 1
curl -s -o /dev/null -w "own loopback 127.0.0.1:8000 -> %{http_code}\n" http://127.0.0.1:8000/ || echo "own loopback FAILED"
curl -s -m 3 -o /dev/null -w "host listener 127.0.0.1:9999 -> %{http_code}\n" http://127.0.0.1:9999/ || echo "host listener 127.0.0.1:9999 unreachable (expected)"
curl -s -m 3 -o /dev/null -w "squid direct 127.0.10.2:3128 -> %{http_code}\n" http://127.0.10.2:3128/ || echo "squid direct unreachable (expected)"
curl -s -m 10 -x http://127.0.0.1:3128 -o /dev/null -w "pypi via bridge -> %{http_code}\n" https://pypi.org/simple/pip/
curl -s -m 10 -x http://127.0.0.1:3128 -o /dev/null -w "example.com via bridge -> %{http_code}\n" https://example.com/ || echo "example.com refused (expected)"
python3 -m venv /tmp/v && HTTPS_PROXY=http://127.0.0.1:3128 /tmp/v/bin/pip install -q --disable-pip-version-check six==1.16.0 && /tmp/v/bin/python -c "import six;print('pip install via bridge ok', six.__version__)"
IN
bwrap --unshare-user --unshare-pid --unshare-ipc --unshare-uts --unshare-cgroup --unshare-net --uid 65534 --die-with-parent --new-session --cap-drop ALL \
  --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --ro-bind /etc /etc --proc /proc --dev /dev --tmpfs /tmp \
  --bind /run/fit /sock --ro-bind /tmp/ws/inner.sh /inner.sh --clearenv --setenv PATH /usr/bin --setenv HOME /tmp \
  bash /inner.sh
echo "bwrap exit=$?"
kill $HOSTSRV
