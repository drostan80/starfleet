#!/usr/bin/env bash
# Publish the Android app at /ui/apk/starfleet.apk, with version.json beside it (Settings, "Android
# app" reads it). The number comes from the APK itself: raise versionCode and versionName in
# ui/android/app/build.gradle first.
#   scripts/publish_apk.sh [file.apk]    default: the release build; the one before is kept
set -euo pipefail
cd "$(dirname "$0")/.."
APK=${1:-ui/android/app/build/outputs/apk/release/app-release.apk}
TINY=tiny@192.168.1.77; DIR=/opt/appdata/starfleet-apk
KEY=0cdaa11c90f11aeb7a506e4f40903fa89a782dd5c430b2e338dfadba2614204a
TOOLS=$(ls -d ~/Android/Sdk/build-tools/* | sort -V | tail -1)
"$TOOLS/apksigner" verify --print-certs "$APK" | grep -q "$KEY" || { echo "not signed with the release key"; exit 1; }
VERSION=$("$TOOLS/aapt2" dump badging "$APK" | sed -n "s/^package:.*versionName='\([^']*\)'.*/\1/p")
[ -n "$VERSION" ] || { echo "no version in the APK"; exit 1; }
SUM=$(sha256sum "$APK" | cut -d' ' -f1)
scp -q "$APK" $TINY:/tmp/starfleet.apk.new
ssh $TINY "set -e; cd $DIR
  if [ \"\$(sha256sum < starfleet.apk | cut -d' ' -f1)\" != $SUM ]; then
    cp -n starfleet.apk starfleet.apk.bak-\$(date +%Y%m%d-%H%M)-pre-$VERSION; cat /tmp/starfleet.apk.new > starfleet.apk
  fi
  rm /tmp/starfleet.apk.new
  printf '{\"version\": \"%s\", \"published\": \"%s\"}\n' '$VERSION' \"\$(date -u -r starfleet.apk +%Y-%m-%dT%H:%M:%SZ)\" > version.json
  cat version.json; docker exec starfleet_web sha256sum /ui/apk/starfleet.apk"
