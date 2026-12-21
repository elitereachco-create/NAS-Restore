#!/bin/sh
# Builds the fake NAS disks with real Linux RAID, LVM and ext4. Run from the repository root:
#   docker run --rm -v "$PWD/tests:/tests" -v "$PWD/work:/work" debian:bookworm sh /tests/fakenas/build.sh
set -e
export DEBIAN_FRONTEND=noninteractive LIBGUESTFS_BACKEND=direct LIBGUESTFS_MEMSIZE=600 LIBGUESTFS_BACKEND_SETTINGS=force_tcg
command -v guestfish >/dev/null || { apt-get update -qq; apt-get install -y -qq --no-install-recommends \
  guestfish libguestfs-tools mdadm lvm2 gdisk e2fsprogs python3 xz-utils linux-image-$(dpkg --print-architecture) >/dev/null; }
SIZE=${SIZE:-160M}; N=${N:-3}; NAME=${NAME:-raid5}
W=/work/$NAME; T=$(mktemp -d); rm -rf "$W"; mkdir -p "$W" $T/p/files; python3 /tests/fakenas/payload.py $T/p/files "$W/truth.json"; cp /tests/fakenas/nas.sh $T/p/
truncate -s 64M $T/payload.img; mke2fs -q -F -t ext4 -d $T/p $T/payload.img
vm() { # folder, arguments for nas.sh
  dir=$1; shift; set -- "$dir" "$*"
  PAY=$(printf 'abcdefghij' | cut -c$((N + 1)))  # the payload disk comes right after the NAS disks
  drives=""; for i in $(seq 1 "$N"); do drives="$drives -a $1/disk$i.img"; done
  cp --sparse=always "$T/payload.img" "$1/payload.img"  # one VM locks its disks, so each needs its own copy
  guestfish --format=raw $drives -a "$1/payload.img" <<EOF || touch "$1/failed"
run
debug sh "mkdir -p /payload && mount -o ro /dev/sd$PAY /payload && N=$N LEVEL=${LEVEL:-5} CHUNK=${CHUNK:-512} sh /payload/nas.sh $2 2>&1"
EOF
  rm "$1/payload.img"; [ ! -e "$1/failed" ]
}
mkdir -p "$W/before"; for i in $(seq 1 "$N"); do truncate -s "$SIZE" "$W/before/disk$i.img"; done
vm "$W/before" create
cp -r --sparse=always "$W/before" "$W/quick"; vm "$W/quick" init > "$W/quick.log" 2>&1 || { cat "$W/quick.log"; exit 1; }
if [ "$NAME" = raid5 ]; then
  cp -r --sparse=always "$W/before" "$W/full"; vm "$W/full" init -Elazy_itable_init=0 > "$W/full.log" 2>&1 || { cat "$W/full.log"; exit 1; }
fi
ls -ls "$W"/*
