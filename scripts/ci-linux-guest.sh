#!/usr/bin/env bash
# Run the pending Linux cases in a disposable offline systemd guest from the same checkout.
set -euo pipefail

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp"/{lists/partial,archives/partial,packages,seed}
PYTHONPATH=tests/support python3 -B -c 'import bin_render; print(bin_render.text("run-and-wake",bin_render.PERSONAL),end="")' >"$tmp/run-and-wake"
tar -cf "$tmp/seed/tests.tar" tests/{support,heavy-gate,run-and-wake,le-verify-clean} dot_local/bin/executable_{heavy-gate,le-verify-clean} -C "$tmp" run-and-wake
sed -n 's/^guest //p' "$1" >"$tmp/seed/pending"
cd "$tmp"
findmnt -T . -o FSTYPE -n |grep -x tmpfs
printf '%s\n' 'deb https://deb.debian.org/debian bookworm main' >sources.list
set -- -o Dir::Etc::sourcelist="$tmp/sources.list" -o Dir::Etc::sourceparts=- -o Dir::State::lists="$tmp/lists" -o Dir::Cache="$tmp" -o Acquire::Languages=none -o Acquire::Retries=1 -o Debug::NoLocking=true
apt-get "$@" update --error-on=any
apt-get "$@" -y --no-install-recommends --download-only install qemu-system-x86 genisoimage ovmf
apt-get "$@" download bubblewrap/bookworm dbus-user-session/bookworm git/bookworm
for f in archives/*.deb; do dpkg-deb -x "$f" packages; done
cp *.deb seed/
export PATH="$tmp/packages/usr/bin:$PATH" LD_LIBRARY_PATH="$tmp/packages/usr/lib/x86_64-linux-gnu:$tmp/packages/lib/x86_64-linux-gnu:$tmp/packages/usr/lib/x86_64-linux-gnu/pulseaudio"
qemu-system-x86_64 --version

curl -fsSL --retry 2 https://cloud.debian.org/images/cloud/trixie/20261217-2695/debian-13-genericcloud-amd64-20261217-2695.qcow2 -o disk
echo '95353a3ba8480eb3560ccbb6cff82738d9d0fb066cc30fff9ce8d6978468f8cb82d5b935b8f150d3f481f33dba62be6b2236e7a79111e33569762269867a2e42  disk' |sha512sum -c -
printf 'instance-id: ci-nine\nlocal-hostname: ci-nine\n' > seed/meta-data
cat >seed/checks <<'END'
#!/bin/bash
exec </dev/null >/dev/ttyS1 2>&1
set -eu
trap 'echo GUEST_END; systemctl poweroff --no-block' EXIT
echo GUEST_BEGIN
trap 'echo "guest setup error at line $LINENO"' ERR
mount -o ro /dev/vdb /mnt
if ! id ciuser >/dev/null 2>&1; then
  for f in /mnt/*.deb; do dpkg-deb -x "$f" /; done
  useradd -m ciuser
fi
uid=$(id -u ciuser)
cd /home/ciuser
tar xf /mnt/tests.tar
chmod +x run-and-wake
chown -R ciuser:ciuser .
systemctl daemon-reload
systemctl start user@"$uid".service
runuser -u ciuser -- env XDG_RUNTIME_DIR=/run/user/"$uid" systemd-run --user --quiet --wait --pipe --working-directory="$PWD" --setenv=XDG_RUNTIME_DIR=/run/user/"$uid" --setenv=RUN_AND_WAKE_SCRIPT="$PWD/run-and-wake" bash -c '
export PYTHONPATH=tests/le-verify-clean:tests/run-and-wake
git --version
systemd-run --version |head -1
systemd-run --user --scope --quiet --collect --expand-environment=no --property=OOMPolicy=continue -- true || exit 1
python3 /mnt/run.py
'
echo GUEST_SUCCESS
END
cat >seed/run.py <<'END'
import pathlib
import sys
import unittest


class Report(unittest.TextTestResult):
    def addSuccess(self, test):
        super().addSuccess(test)
        print("PASS", test.id(), file=sys.stderr, flush=True)


names = pathlib.Path("/mnt/pending").read_text().splitlines()
suite = unittest.defaultTestLoader.loadTestsFromNames(names)
result = unittest.TextTestRunner(resultclass=Report, verbosity=0).run(suite)
sys.exit(0 if result.wasSuccessful() and not result.skipped and result.testsRun == len(names) else 1)
END
printf 'version: 2\nethernets: {}\n' >seed/network-config
cp seed/checks seed/user-data
genisoimage -quiet -o seed.iso -V cidata -J -R seed
cp "$tmp/packages/usr/share/OVMF/OVMF_VARS_4M.fd" vars.fd

timeout 840 qemu-system-x86_64 \
  -machine q35 -cpu max -accel tcg -smp 2 -m 2048 -L "$tmp/packages/usr/share/qemu" \
  -drive if=pflash,format=raw,readonly=on,file="$tmp/packages/usr/share/OVMF/OVMF_CODE_4M.fd" \
  -drive if=pflash,format=raw,file=vars.fd -vga none -display none -no-reboot -nic none \
  -drive if=virtio,file=disk,format=qcow2 \
  -drive if=virtio,file=seed.iso,format=raw,readonly=on \
  -serial null -serial stdio | tr -d '\r' | tee results
grep -qx GUEST_SUCCESS results
test "$(tail -1 results)" = GUEST_END
