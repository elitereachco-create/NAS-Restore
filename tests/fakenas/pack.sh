#!/bin/sh
# Turns finished fake NAS disks into the small archives used by the tests. Run from the repository root.
set -e
for set in ${*:-raid5-quick raid5-full raid1-quick raid6-quick raid10-quick raid0-quick linear-quick arm32k-quick thin-quick}; do
  name=${set%-*}; kind=${set#*-}; dir=$(mktemp -d)
  cp "work/$name/$kind"/disk*.img "work/$name/truth.json" "$dir/"
  (cd "$dir" && COPYFILE_DISABLE=1 tar -cf - disk*.img truth.json) | xz -6 > "tests/fixtures/$set.tar.xz"
  rm -r "$dir"
done
ls -l tests/fixtures
