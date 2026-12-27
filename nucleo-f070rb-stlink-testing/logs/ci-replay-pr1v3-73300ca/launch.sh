#!/bin/bash
# Replays stlink's Linux CI jobs for the rebased PR 1 tree on three Ubuntu images, plus one
# known-bad tree (SIGPIPE line removed) that must fail in ctest. One log folder per run.
set -u
D=/tmp/stlink-ci-replay7
cd $D || exit 2
one() { # tree tag image compilers cmake_release
  mkdir -p out-$2-$1
  docker run --rm --name stlink-ci7-$2-$1 -e COMPILERS="$4" -e CMAKE_RELEASE="$5" -v $D/$1:/w/src:ro \
    -v $D/run-matrix.sh:/w/run-matrix.sh:ro -v $D/out-$2-$1:/w/out \
    $3 bash /w/run-matrix.sh > out-$2-$1/OUT.txt 2>&1 < /dev/null
  echo "rc=$?" >> out-$2-$1/OUT.txt
}
rep() { # tree
  mkdir -p out-repeat-$1
  docker run --rm --name stlink-ci7-repeat-$1 -e REPEAT=30 -v $D/$1:/w/src:ro -v $D/run-repeat.sh:/w/run-repeat.sh:ro \
    -v $D/out-repeat-$1:/w/out ubuntu:24.04 bash /w/run-repeat.sh > out-repeat-$1/OUT.txt 2>&1 < /dev/null
  echo "rc=$?" >> out-repeat-$1/OUT.txt
}
( rep mutant; rep pr1v3 ) &
one pr1v3 u2404 ubuntu:24.04 "gcc-13 gcc-14 clang-16 clang-17 clang-18" "" &
one pr1v3 u2204cmake423 ubuntu:22.04 "gcc-11 gcc-12 clang-14 clang-15" 4.2.3 &
one pr1v3 u2604 ubuntu:26.04 "gcc-15 clang-20 clang-21 clang-22" "" &
wait
echo ALL_DONE > ALL_DONE
