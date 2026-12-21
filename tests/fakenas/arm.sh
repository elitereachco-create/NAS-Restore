#!/bin/sh
# Mirror disk from an ARM QNAP: 32 KB blocks. Needs Linux 6.19 or newer to mount them.
#   docker run --rm --privileged -v "$PWD/tests:/tests" -v "$PWD/work:/work" debian:bookworm sh /tests/fakenas/arm.sh
set -ex
command -v sgdisk >/dev/null || { apt-get update -qq; apt-get install -y -qq --no-install-recommends gdisk e2fsprogs python3 >/dev/null; }
W=/work/arm32k; rm -rf "$W"; mkdir -p "$W/quick" /tmp/files /mnt/v
rm -rf /tmp/files; mkdir /tmp/files; python3 /tests/fakenas/payload.py /tmp/files "$W/truth.json"
D=$W/quick/disk1.img; truncate -s 512M "$D"; sgdisk -o -n1:2048:+16M -n2:0:+8M -n3:0:-8193K -n4:0:0 "$D"
START=$(sgdisk -i3 "$D" | awk '/First sector/ {print $3}'); COUNT=$(sgdisk -i3 "$D" | awk '/Partition size/ {print $3}')
format() { mkfs.ext4 -F -q -b 32768 -I 256 -L DataVol1 -E nodiscard,offset=$((START * 512)) "$D" $((COUNT * 512 / 32768 * 32))k
  mount -o "loop,offset=$((START * 512))" "$D" /mnt/v; }
format; mkdir -p /mnt/v/.qpkg/app; for i in $(seq 150); do echo $i > /mnt/v/.qpkg/app/$i; done  # system files come first on a real NAS
cp -a /tmp/files/. /mnt/v/; sync; umount /mnt/v
sleep 4; format; mkdir /mnt/v/.system /mnt/v/Public; echo new > /mnt/v/.system/setup.conf; sync; umount /mnt/v
