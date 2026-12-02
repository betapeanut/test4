#!/usr/bin/env bash
set -euo pipefail

tag="v${PINOKIONET_VERSION:?}"
label="pinokiod@${ENGINE:?}"
names=(macos-arm64-home-v2 macos-x64-home-v2 windows-x64-home-v1 linux-x64-home-v1 linux-arm64-home-v1)
fields=author,isDraft,isPrerelease,assets
if ! release=$(gh release view "$tag" --json "$fields"); then
  gh release create "$tag" --draft --target "$GITHUB_SHA" --title "$tag" --notes ""
  release=$(gh release view "$tag" --json "$fields")
fi
jq -e '.isPrerelease == false and (.isDraft == false or .author.login == "github-actions[bot]")' <<< "$release" >/dev/null

artifacts=$(gh api "repos/$GH_REPO/actions/runs/$GITHUB_RUN_ID/artifacts?per_page=100" --jq '.artifacts')
cd "$(mktemp -d "$RUNNER_TEMP/publish.XXXXXX")"
for name in "${names[@]}"; do
  file="$name.zip"
  asset=$(jq -c --arg file "$file" '.assets[] | select(.name == $file)' <<< "$release")
  if [[ -n "$asset" ]] && jq -e '.state == "uploaded" and .size > 0' <<< "$asset" >/dev/null; then
    if ! jq -e --arg label "$label" '.label == $label and (.digest // "" | test("^sha256:[0-9a-f]{64}$"))' <<< "$asset" >/dev/null; then
      echo "$tag/$file has incompatible release metadata" >&2
      exit 1
    fi
    continue
  fi
  artifact=$(jq -ce --arg name "$name" 'map(select(.name == $name and .expired == false)) | select(length == 1) | .[0]' <<< "$artifacts")
  id=$(jq -er '.id | numbers' <<< "$artifact")
  digest=$(jq -er '.digest | select(test("^sha256:[0-9a-f]{64}$"))' <<< "$artifact")
  gh api "repos/$GH_REPO/actions/artifacts/$id/zip" > "$file"
  echo "${digest#sha256:}  $file" | sha256sum --check
done

# Only incomplete uploads may be replaced. Verify every new ZIP before uploading any.
for name in "${names[@]}"; do
  file="$name.zip"
  [[ -f "$file" ]] || continue
  if jq -e --arg file "$file" 'any(.assets[]; .name == $file)' <<< "$release" >/dev/null; then
    gh release upload "$tag" "$file#$label" --clobber
  else
    gh release upload "$tag" "$file#$label"
  fi
done
if jq -e '.isDraft' <<< "$release" >/dev/null; then
  gh release edit "$tag" --draft=false
fi
