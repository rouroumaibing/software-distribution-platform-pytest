"""Minimal release-package build command for Build-type smoke tasks.

hub wraps every Build task with a postflight that enforces the release package
contract (``docs/hub/features/release-package-contract.md`` §2-§3): exactly one
``*.tar.gz`` directly under ``$SDP_ARTIFACT_DIR``, holding ``charts/<chart>.tgz``
(single top-level dir with ``Chart.yaml`` + ``values.yaml``) and ``images/*.tar``.
A Build task that only echoes a marker fails postflight even though its user
script succeeded, so smoke Build tasks must produce a valid package.
"""

from __future__ import annotations


def build_package_args(marker: str) -> list[str]:
    """Return ``sh -c`` args that echo ``marker`` and emit a contract-valid package.

    Uses only BusyBox primitives (tar/gzip/mkdir/cat/rm) so it works in the
    task image used by the API fixtures.
    """
    # Keep the script ASCII and avoid double interpolation of shell variables.
    return [
        "-c",
        "\n".join(
            [
                "set -e",
                f"echo {marker}",
                'DIR="${SDP_ARTIFACT_DIR:-/workspace}"',
                'WORK="$DIR/.sdp-e2e-build"',
                'rm -rf "$WORK"',
                'mkdir -p "$WORK/package/charts" "$WORK/package/images" "$WORK/chart/e2e"',
                'cat > "$WORK/chart/e2e/Chart.yaml" <<\'EOF\'',
                "apiVersion: v2",
                "name: e2e",
                "version: 0.1.0",
                "EOF",
                'cat > "$WORK/chart/e2e/values.yaml" <<\'EOF\'',
                "image:",
                "  imageAddr: busybox:latest",
                "EOF",
                'tar -czf "$WORK/package/charts/e2e-0.1.0.tgz" -C "$WORK/chart" e2e',
                'tar -cf "$WORK/package/images/e2e.tar" -C "$WORK/chart/e2e" Chart.yaml',
                'tar -czf "$DIR/e2e-0.1.0.tar.gz" -C "$WORK/package" charts images',
                'rm -rf "$WORK"',
            ]
        ),
    ]
