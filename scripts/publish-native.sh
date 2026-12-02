#!/usr/bin/env bash
set -euo pipefail
engine=$(npm view "pinokionet@$PINOKIONET_VERSION" dependencies.pinokiod)
[[ "$engine" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && "$PINOKIONET_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
tag="v$PINOKIONET_VERSION"
assets=$(gh api "repos/$GH_REPO/actions/runs/$GITHUB_RUN_ID/artifacts" --jq '.artifacts')
if ! gh release view "$tag" --json tagName >/dev/null 2>&1; then
  gh release create "$tag" --target "$GITHUB_SHA" --title "$tag" --notes "" || gh release view "$tag" --json tagName >/dev/null
fi
release=$(gh release view "$tag" --json isDraft,isPrerelease,assets)
jq -e '.isDraft == false and .isPrerelease == false' <<< "$release" >/dev/null
while read -r runner file; do
  if jq -e --arg f "$file" 'any(.assets[]; .name == $f and .state == "uploaded" and .size > 0)' <<< "$release" >/dev/null; then continue; fi
  artifact=$(jq -cer --arg name "native-home-$runner" 'map(select(.name == $name and .expired == false)) | select(length == 1) | .[0]' <<< "$assets")
  id=$(jq -r .id <<< "$artifact")
  digest=$(jq -r .digest <<< "$artifact")
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
  gh api "repos/$GH_REPO/actions/artifacts/$id/zip" > "$RUNNER_TEMP/$file"
  echo "${digest#sha256:}  $RUNNER_TEMP/$file" | sha256sum --check
  gh release upload "$tag" "$RUNNER_TEMP/$file#pinokiod@$engine"
done <<'TARGETS'
ubuntu-22.04 linux-x64-home-v1.zip
ubuntu-24.04-arm linux-arm64-home-v1.zip
windows-2022 windows-x64-home-v1.zip
TARGETS
