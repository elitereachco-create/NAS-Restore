#!/bin/sh
# Mirror disk whose volume is stored in scattered pieces (LVM thin pool), then initialized again. Built by a real
# Linux kernel in a throwaway virtual machine. Run from the repository root:
#   docker run --rm -v "$PWD/tests:/tests" -v "$PWD/work:/work" debian:bookworm sh /tests/fakenas/thin.sh
set -e
export DEBIAN_FRONTEND=noninteractive LIBGUESTFS_BACKEND=direct LIBGUESTFS_MEMSIZE=600 LIBGUESTFS_BACKEND_SETTINGS=force_tcg
command -v guestfish >/dev/null || { apt-get update -qq; apt-get install -y -qq --no-install-recommends guestfish libguestfs-tools \
  mdadm lvm2 thin-provisioning-tools gdisk e2fsprogs python3 xz-utils linux-image-$(dpkg --print-architecture) >/dev/null; }
W=/work/thin; T=$(mktemp -d); rm -rf "$W"; mkdir -p "$W/before" "$T/p/files"
python3 /tests/fakenas/payload.py "$T/p/files" "$W/truth.json"
cat > "$T/p/vm.sh" <<'V'
set -ex
modprobe dm-thin-pool || true
if [ "$1" = create ]; then sgdisk -o -n1:2048:+16M -n2:0:+8M -n3:0:-8193K -n4:0:0 /dev/sda; udevadm settle || sleep 2; fi
vgchange -an || true; mdadm --stop --scan || true
yes | mdadm --create /dev/md1 --run --force --metadata=1.0 --bitmap=none --level=1 --raid-devices=2 /dev/sda3 missing
udevadm settle || true; vgchange -an || true
pvcreate -ff -y /dev/md1; vgcreate vg1 /dev/md1
lvcreate -y -Wn -Zn -n lv544 -L 8M vg1
# QNAP ships LVM 2.02.138. Only LVM 2.3.10 and later erases the old map when a pool is created, so that is off here.
lvcreate -y --config allocation/zero_metadata=0 --type thin-pool -Zy --poolmetadatasize 8M --poolmetadataspare n -c 64k -l 90%FREE -n tp1 vg1
lvcreate -y -V 300M -T vg1/tp1 -n lv1
mkfs.ext4 -F -q -b 4096 -I 256 -E nodiscard -L DataVol1 /dev/vg1/lv1
mkdir -p /mnt1 /mnt2; mount -o nodiscard /dev/vg1/lv1 /mnt1
if [ "$1" = create ]; then
  lvcreate -y -V 300M -T vg1/tp1 -n lv2; mkfs.ext4 -F -q -E nodiscard -L DataVol2 /dev/vg1/lv2; mount /dev/vg1/lv2 /mnt2
  # System files come first on a real NAS. The new volume takes the pieces that held the oldest file records.
  mkdir -p /mnt1/.qpkg/app; for i in $(seq 600); do echo "$i" > "/mnt1/.qpkg/app/$i"; done; sync
  n=0; (cd /payload/files; find . -type d) | while read -r d; do mkdir -p "/mnt1/$d"; done
  (cd /payload/files; find . -type f | sort -r) > /tmp/list
  while read -r f; do  # two volumes growing in turns is what scatters the pieces
    n=$((n + 1)); cp -p "/payload/files/$f" "/mnt1/$f"
    case "$f" in *archive*) [ $((n % 60)) = 0 ] || continue;; esac
    dd if=/dev/zero bs=100k count=2 status=none | tr '\0' 'j' > "/mnt2/junk$n"; sync
  done < /tmp/list
  (cd /payload/files; find . -depth -type d) | while read -r d; do touch -r "/payload/files/$d" "/mnt1/$d"; done
  umount /mnt2
else mkdir -p /mnt1/.system /mnt1/Public /mnt1/@Recycle; echo new > /mnt1/.system/setup.conf; fi
sync; umount /mnt1; lvs -a -o+seg_type vg1; vgchange -an vg1; mdadm --stop /dev/md1; sync
V
truncate -s 64M "$T/payload.img"; mke2fs -q -F -t ext4 -d "$T/p" "$T/payload.img"
vm() { # folder, argument for vm.sh
  guestfish --format=raw -a "$1/disk1.img" -a "$T/payload.img" <<EOF
run
debug sh "mkdir -p /payload && mount /dev/sdb /payload && sh /payload/vm.sh $2 2>&1 && umount /payload && echo VM-OK"
EOF
}
truncate -s 500M "$W/before/disk1.img"; vm "$W/before" create | tee "$W/before.log" | tail -12; grep -q VM-OK "$W/before.log"
cp -r --sparse=always "$W/before" "$W/quick"; vm "$W/quick" init | tee "$W/quick.log" | tail -12; grep -q VM-OK "$W/quick.log"
