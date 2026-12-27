#!/bin/zsh
set -eu
cd "${0:A:h}/.."

derived_data=${WALK_BUILD_DIR:-"$PWD/build/apple"}
xcodegen generate --spec apple/project.yml
xcodebuild -project apple/Walk.xcodeproj -scheme Walk -configuration Debug \
  -destination 'generic/platform=iOS' -derivedDataPath "$derived_data" CODE_SIGNING_ALLOWED=NO build
test -d "$derived_data/Build/Products/Debug-iphoneos/Walk.app/Watch/WalkWatch.app"
