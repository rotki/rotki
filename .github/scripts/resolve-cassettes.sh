#!/usr/bin/env bash
# Resolve once per PR so all pytest groups replay the same revision, even during a push.
set -euo pipefail

upstream=rotki/test-caching
repo=$upstream
refs=$(git ls-remote --heads "https://github.com/$upstream.git" "refs/heads/$TARGET_BRANCH" "refs/heads/$SOURCE_BRANCH")
branch_sha() {
    awk -v ref="refs/heads/$1" '$2 == ref { print $1 }' <<< "$refs"
}
base=$(branch_sha "$TARGET_BRANCH")
if [[ -z "$base" ]]; then
    echo "::error::Missing cassette base $TARGET_BRANCH"
    exit 1
fi

sha=$(branch_sha "$SOURCE_BRANCH")
if [[ -z "$sha" && -z "$AUTHOR" ]]; then
    # A branch push has no pull request author or fork to check.
    sha=$base
elif [[ -z "$sha" ]]; then
    # A fork or its branch can be absent. Any other API error must fail the check.
    branch=$(jq -nr --arg branch "$SOURCE_BRANCH" '$branch | @uri')
    status=$(curl --silent --show-error --globoff --retry 3 \
        -o "$RUNNER_TEMP/cassette-ref.json" -w '%{http_code}' \
        -H "Authorization: Bearer $GH_TOKEN" "https://api.github.com/repos/$AUTHOR/test-caching/git/ref/heads/$branch")
    case "$status" in
        404) sha=$base ;;
        200)
            repo="$AUTHOR/test-caching"
            sha=$(jq -er '.object.sha' "$RUNNER_TEMP/cassette-ref.json")
            pr_sha=$(gh api --method GET "repos/$upstream/pulls" -f state=open \
                -f head="$AUTHOR:$SOURCE_BRANCH" -f base="$TARGET_BRANCH" --jq '.[0].head.sha')
            if [[ "$pr_sha" != "$sha" ]]; then
                echo "::error::Expected an open cassette PR for $AUTHOR:$SOURCE_BRANCH against $TARGET_BRANCH"
                exit 1
            fi
            ;;
        *) echo "::error::Cassette branch lookup failed (HTTP $status)"; exit 1 ;;
    esac
fi

if [[ "$sha" != "$base" ]]; then
    ancestor=$(gh api "repos/$repo/compare/$base...$sha" --jq .merge_base_commit.sha)
    if [[ "$ancestor" != "$base" ]]; then
        echo "::error::Cassette branch $SOURCE_BRANCH is not rebased on $TARGET_BRANCH"
        exit 1
    fi
fi
echo "Using $repo at $sha"
echo "repository=$repo" >> "$GITHUB_OUTPUT"
echo "sha=$sha" >> "$GITHUB_OUTPUT"
