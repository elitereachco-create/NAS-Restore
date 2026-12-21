#!/bin/sh
# Runs inside a throwaway virtual machine. $1 = create | init, $2 = extra mkfs options.
# Disk layout and names follow QNAP QTS: small mirrors for the system, partition 3 for data.
set -ex
LEVEL=${LEVEL:-5}; CHUNK=${CHUNK:-512}
DISKS=$(ls /dev/sd? | head -"${N:-3}")
P3=$(for d in $DISKS; do echo "${d}3"; done); P1=$(for d in $DISKS; do echo "${d}1"; done)
if [ "$1" = create ]; then
  for d in $DISKS; do sgdisk -o -n1:2048:+16M -n2:0:+8M -n3:0:-8193K -n4:0:0 "$d"; done
  udevadm settle || sleep 2
fi
vgchange -an || true; mdadm --stop --scan || true  # Linux starts existing arrays by itself
OPTS="--run --force --metadata=1.0"; BITMAP="--bitmap=none"
case "$LEVEL" in 0|linear) DATA_BITMAP="";; *) DATA_BITMAP=$BITMAP;; esac
[ "$LEVEL" = 1 ] || [ "$LEVEL" = linear ] || COPT="--chunk=$CHUNK"
yes | mdadm --create /dev/md9 $OPTS $BITMAP --level=1 --raid-devices="${N:-3}" $P1
yes | mdadm --create /dev/md1 $OPTS $DATA_BITMAP --level="$LEVEL" $COPT --raid-devices="${N:-3}" $P3
mdadm --wait /dev/md1 || true
udevadm settle || true; vgchange -an || true  # the old volumes come back to life on their own
pvcreate -ff -y /dev/md1; vgcreate vg288 /dev/md1
lvcreate -y -Wn -Zn -n lv544 -L 8M vg288; lvcreate -y -Wn -Zn -n lv1 -l 100%FREE vg288
mkfs.ext4 -K -F -q -b 4096 -I 256 -L DataVol1 $2 /dev/vg288/lv1
mkdir -p /mnt1; mount /dev/vg288/lv1 /mnt1
if [ "$1" = create ]; then cp -a /payload/files/. /mnt1/
else mkdir -p /mnt1/.system /mnt1/Public /mnt1/@Recycle; echo new > /mnt1/.system/setup.conf; fi
sync; umount /mnt1; vgchange -an vg288; mdadm --stop /dev/md1 /dev/md9; sync
