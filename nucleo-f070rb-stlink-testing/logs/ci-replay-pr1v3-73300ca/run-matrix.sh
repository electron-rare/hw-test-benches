#!/bin/bash
# Replays the Linux jobs of stlink's CI (.github/workflows/c-cpp.yml) for the compilers given
# in COMPILERS, on the source tree mounted at /w/src, in a throwaway container. Logs go to /w/out.
# Same steps as the workflow: Debug configure, build, ctest; Release configure, build.
set -uo pipefail
export DEBIAN_FRONTEND=noninteractive
mkdir -p /w/out
apt-get update -qq > /w/out/apt.log 2>&1 || { echo "APT_UPDATE_FAILED"; exit 2; }
apt-get install -y -qq --no-install-recommends make cmake pkg-config libusb-1.0-0-dev libgtk-4-dev libc6-dev $COMPILERS \
  >> /w/out/apt.log 2>&1 || { echo "APT_INSTALL_FAILED"; tail -5 /w/out/apt.log; exit 2; }
if [ -n "${CMAKE_RELEASE:-}" ]; then
  # GitHub's runner images ship a newer CMake than apt does on 22.04: take the official release, checked by its SHA-256 file
  apt-get install -y -qq --no-install-recommends curl ca-certificates >> /w/out/apt.log 2>&1
  cd /opt && curl -sSLO https://github.com/Kitware/CMake/releases/download/v$CMAKE_RELEASE/cmake-$CMAKE_RELEASE-linux-x86_64.tar.gz \
    && curl -sSLO https://github.com/Kitware/CMake/releases/download/v$CMAKE_RELEASE/cmake-$CMAKE_RELEASE-SHA-256.txt \
    && grep "linux-x86_64.tar.gz$" cmake-$CMAKE_RELEASE-SHA-256.txt | sha256sum -c - > /w/out/cmake-sha.log 2>&1 \
    && tar -xzf cmake-$CMAKE_RELEASE-linux-x86_64.tar.gz || { echo "CMAKE_RELEASE_FAILED"; exit 2; }
  export PATH=/opt/cmake-$CMAKE_RELEASE-linux-x86_64/bin:$PATH; cd /
fi
. /etc/os-release; echo "IMAGE $PRETTY_NAME, $(cmake --version | head -1)"
fail=0
for cc in $COMPILERS; do
  export CC=$cc; b=/b-$cc; mkdir -p $b/debug $b/release
  $cc --version | head -1 | sed "s/^/VERSION $cc: /"
  (cd $b/debug && cmake /w/src -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Debug > /w/out/$cc-debug-configure.log 2>&1); rc=$?; echo "RESULT $cc debug configure rc=$rc"; [ $rc -eq 0 ] || fail=1
  (cd $b/debug && cmake --build . --target all --parallel 4 > /w/out/$cc-debug-build.log 2>&1); rc=$?; echo "RESULT $cc debug build rc=$rc warnings=$(grep -ci 'warning' /w/out/$cc-debug-build.log)"; [ $rc -eq 0 ] || fail=1
  (cd $b/debug && ctest --force-new-ctest-process --parallel 4 > /w/out/$cc-debug-ctest.log 2>&1); rc=$?; echo "RESULT $cc debug ctest rc=$rc $(grep -E 'tests passed|tests failed' /w/out/$cc-debug-ctest.log)"; [ $rc -eq 0 ] || fail=1
  (cd $b/release && cmake /w/src -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release > /w/out/$cc-release-configure.log 2>&1); rc=$?; echo "RESULT $cc release configure rc=$rc"; [ $rc -eq 0 ] || fail=1
  (cd $b/release && cmake --build . --target all --parallel 4 > /w/out/$cc-release-build.log 2>&1); rc=$?; echo "RESULT $cc release build rc=$rc warnings=$(grep -ci 'warning' /w/out/$cc-release-build.log)"; [ $rc -eq 0 ] || fail=1
done
echo "DONE fail=$fail"
exit $fail
