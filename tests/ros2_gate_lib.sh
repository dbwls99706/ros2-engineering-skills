# shellcheck shell=bash
# Classified ROS gates. Every gate ends in exactly one line
#   [EXECUTED|SKIPPED|EXCLUDED|FAILED] <gate> <distro>[: <reason>]
# and one row in $GATE_RESULTS. Only EXECUTED is a pass; gate_summary fails
# the suite when any gate FAILED or when no gate executed at all.
#
# A gate command signals "could not run" with exit code 77 and a first stdout
# line "SKIP: unreleased <apt-package>" or "SKIP: import <module>". The library,
# not the gate, decides whether that skip is allowed:
#   * unreleased: only when the image build recorded the package as having no
#     apt candidate for this distro (/opt/ros2-test-unreleased.txt). A package
#     that exists but failed to install never reaches here: the build fails.
#   * import: only on Rolling, for gates that create no node. Elsewhere an
#     import failure of a released dependency is a FAILED gate.
# Gates that create a node are EXCLUDED on Rolling (its middleware libraries do
# not load in this image), as in run_ros2_container_tests.sh.
GATE_RESULTS="${GATE_RESULTS:-/ws/gate-results.tsv}"
GATE_UNRELEASED="${GATE_UNRELEASED:-/opt/ros2-test-unreleased.txt}"

gate_record() {
    local status="$1" name="$2" reason="${3:-}" seconds="${4:-0}"
    printf '%s\t%s\t%s\t%s\t%s\n' "$status" "$name" "$ROS_DISTRO" "$seconds" "$reason" >> "$GATE_RESULTS"
    printf '[%s] %s %s%s\n' "$status" "$name" "$ROS_DISTRO" "${reason:+: $reason}"
}

# gate_or_skip <name> <node|tool> <limit-seconds> <command...>
gate_or_skip() {
    local name="$1" kind="$2" limit="$3"
    shift 3
    case "$kind" in node|tool) ;; *) gate_record FAILED "$name" "unknown gate kind $kind"; return 0 ;; esac
    if [[ "$kind" == node && "$ROS_DISTRO" == rolling ]]; then
        gate_record EXCLUDED "$name" 'creates a node; Rolling middleware libraries do not load here'
        return 0
    fi
    printf '=== gate %s (%s, limit %ss) ===\n' "$name" "$kind" "$limit"
    local out rc start
    out="$(mktemp)"
    start=$SECONDS
    set +e
    timeout --signal=TERM --kill-after=10s "${limit}s" "$@" > "$out" 2>&1
    rc=$?
    set -e
    cat "$out"
    local elapsed=$((SECONDS - start)) skip pkg
    if [[ $rc -eq 0 ]]; then
        gate_record EXECUTED "$name" '' "$elapsed"
    elif [[ $rc -eq 77 ]]; then
        skip="$(grep -m1 '^SKIP: ' "$out" | cut -c7- || true)"
        case "$skip" in
            'unreleased '*)
                pkg="${skip#unreleased }"
                if [[ -f "$GATE_UNRELEASED" ]] && grep -qxF -- "$pkg" "$GATE_UNRELEASED"; then
                    gate_record SKIPPED "$name" "$skip (no apt candidate for $ROS_DISTRO)" "$elapsed"
                else
                    gate_record FAILED "$name" "skip refused: $pkg has an apt candidate or was not checked" "$elapsed"
                fi ;;
            'import '*)
                if [[ "$ROS_DISTRO" == rolling && "$kind" == tool ]]; then
                    gate_record SKIPPED "$name" "$skip" "$elapsed"
                else
                    gate_record FAILED "$name" "skip refused on $ROS_DISTRO: $skip" "$elapsed"
                fi ;;
            *) gate_record FAILED "$name" 'exit 77 without a recognised SKIP line' "$elapsed" ;;
        esac
    elif [[ $rc -eq 124 || $rc -eq 137 ]]; then
        gate_record FAILED "$name" "timed out after ${limit}s (exit $rc)" "$elapsed"
    else
        gate_record FAILED "$name" "exit $rc" "$elapsed"
    fi
    rm -f "$out"
    return 0
}

gate_summary() {
    local executed skipped excluded failed
    executed=$(awk -F'\t' '$1=="EXECUTED"' "$GATE_RESULTS" 2>/dev/null | wc -l)
    skipped=$(awk -F'\t' '$1=="SKIPPED"' "$GATE_RESULTS" 2>/dev/null | wc -l)
    excluded=$(awk -F'\t' '$1=="EXCLUDED"' "$GATE_RESULTS" 2>/dev/null | wc -l)
    failed=$(awk -F'\t' '$1=="FAILED"' "$GATE_RESULTS" 2>/dev/null | wc -l)
    printf 'Gate summary for %s: EXECUTED=%s SKIPPED=%s EXCLUDED=%s FAILED=%s (only EXECUTED is a pass)\n' \
        "$ROS_DISTRO" "$executed" "$skipped" "$excluded" "$failed"
    if [[ $failed -gt 0 ]]; then
        awk -F'\t' '$1=="FAILED" {print "  FAILED " $2 ": " $5}' "$GATE_RESULTS"
        return 1
    fi
    # SKIPPED and EXCLUDED gates are not passes, so neither is a distribution
    # where they are all there is.
    if [[ $executed -eq 0 ]]; then
        echo 'No gate executed.' >&2
        return 1
    fi
    return 0
}
