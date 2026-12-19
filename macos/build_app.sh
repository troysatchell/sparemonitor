#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_VERSION="1.0.1"
BUILD_NUMBER="11"
BUILD_DIR="${ROOT}/build/SpareMonitor.app"
DMG_PATH="${ROOT}/build/SpareMonitor-${APP_VERSION}.dmg"
LEGACY_APP="/Applications/Mindboard.app"

NO_INSTALL=0
RELEASE_MODE=0
MAKE_DMG=0
APP_DEST="/Applications/SpareMonitor.app"
CUSTOM_DEST_SET=0

usage() {
  cat <<'USAGE'
Usage: ./macos/build_app.sh [OPTIONS] [APP_DEST]

Options:
  --no-install    Build to build/SpareMonitor.app without copying to /Applications
  --release       Build Universal (arm64+x86_64), omit MindboardRepoPath, require
                  Developer ID Application inside-out hardened-runtime signing
  --dmg           Package build/SpareMonitor-1.0.1.dmg (notarizes + staples if
                  NOTARY_PROFILE env var is set)
  -h, --help      Show this help message

Environment:
  SPAREMONITOR_PYTHON_RUNTIME   Path to relocatable Python dir or .tar.gz/.tar.zst
                                to bundle into Contents/Resources/python/
  SPAREMONITOR_PYTHON_URL       Optional URL to download a relocatable Python archive
  NOTARY_PROFILE                Keychain profile for xcrun notarytool submit (--dmg)
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --no-install)
      NO_INSTALL=1
      shift
      ;;
    --release)
      RELEASE_MODE=1
      shift
      ;;
    --dmg)
      MAKE_DMG=1
      RELEASE_MODE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      APP_DEST="$1"
      CUSTOM_DEST_SET=1
      shift
      ;;
  esac
done

TMP_STAGE="$(mktemp -d "${TMPDIR:-/tmp}/sparemonitor-build.XXXXXX")"
trap 'chmod -R u+w "${TMP_STAGE}" 2>/dev/null || true; rm -rf "${TMP_STAGE}"' EXIT

[ -d "${BUILD_DIR}" ] && chmod -R u+w "${BUILD_DIR}" 2>/dev/null || true
rm -rf "${BUILD_DIR}" "${ROOT}/build/Mindboard.app"
mkdir -p "${BUILD_DIR}/Contents/MacOS" "${BUILD_DIR}/Contents/Resources/runtime/scripts"

compile_swift_binary() {
  local src_file="$1"
  local out_file="$2"
  shift 2
  local extra_flags=("$@")

  if [ "${RELEASE_MODE}" -eq 1 ]; then
    local arm_bin="${TMP_STAGE}/$(basename "${out_file}").arm64"
    local x64_bin="${TMP_STAGE}/$(basename "${out_file}").x86_64"
    swiftc -O -target arm64-apple-macos13.0 "${extra_flags[@]}" "${src_file}" -o "${arm_bin}"
    swiftc -O -target x86_64-apple-macos13.0 "${extra_flags[@]}" "${src_file}" -o "${x64_bin}"
    lipo -create -output "${out_file}" "${arm_bin}" "${x64_bin}"
  else
    swiftc -O "${extra_flags[@]}" "${src_file}" -o "${out_file}"
  fi
  chmod 755 "${out_file}"
}

echo "→ Compiling native Swift SpareMonitor app (release=${RELEASE_MODE})..."
compile_swift_binary \
  "${ROOT}/macos/MindboardApp.swift" \
  "${BUILD_DIR}/Contents/MacOS/SpareMonitor" \
  -framework Cocoa \
  -framework WebKit \
  -framework Speech \
  -framework AVFoundation \
  -framework Security \
  -lsqlite3

echo "→ Extracting & pre-compiling SpareMonitorAXDispatch helper..."
AX_SRC="${TMP_STAGE}/SpareMonitorAXDispatch.swift"
PYTHONPATH="${ROOT}" python3 -c "from pathlib import Path; from mindboard.dispatch import _SWIFT_AX_DISPATCH_SRC; Path('${AX_SRC}').write_text(_SWIFT_AX_DISPATCH_SRC, encoding='utf-8')"
compile_swift_binary \
  "${AX_SRC}" \
  "${BUILD_DIR}/Contents/MacOS/SpareMonitorAXDispatch" \
  -framework Cocoa \
  -framework ApplicationServices

echo "→ Generating custom AppIcon.icns & bundling browser_agent.js..."
python3 "${ROOT}/macos/make_icon.py" "${BUILD_DIR}/Contents/Resources/AppIcon.icns"
PYTHONPATH="${ROOT}" python3 -c "from pathlib import Path; from mindboard.browser_bridge import BROWSER_AGENT_JS; Path('${BUILD_DIR}/Contents/Resources/browser_agent.js').write_text(BROWSER_AGENT_JS, encoding='utf-8')"

echo "→ Bundling SpareMonitor Python runtime (mindboard/, web/, claude hook)..."
RUNTIME_DIR="${BUILD_DIR}/Contents/Resources/runtime"
rsync -a \
  --exclude='__pycache__/' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  --exclude='.DS_Store' \
  "${ROOT}/mindboard/" "${RUNTIME_DIR}/mindboard/"
rsync -a \
  --exclude='.DS_Store' \
  --exclude='__pycache__/' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  --exclude='assets/recording-*' \
  --exclude='assets/*.session.json' \
  --exclude='assets/*.cursor.json' \
  --exclude='assets/*.mp4' \
  --exclude='assets/*.mov' \
  "${ROOT}/web/" "${RUNTIME_DIR}/web/"
cp "${ROOT}/scripts/claude_mindboard_hook.py" "${RUNTIME_DIR}/scripts/claude_mindboard_hook.py"
chmod 755 "${RUNTIME_DIR}/scripts/claude_mindboard_hook.py"

WEB_BUNDLE_MB="$(du -sm "${RUNTIME_DIR}/web" | awk '{print $1}')"
if [ "${WEB_BUNDLE_MB}" -gt 25 ]; then
  echo "ERROR: Bundled runtime/web is ${WEB_BUNDLE_MB} MB (> 25 MB limit). Check web/assets for stray media." >&2
  exit 1
fi

# Optional relocatable Python runtime bundling (for zero-dependency clean-Mac distribution)
PY_SRC="${SPAREMONITOR_PYTHON_RUNTIME:-}"
if [ -z "${PY_SRC}" ] && [ -n "${SPAREMONITOR_PYTHON_URL:-}" ]; then
  echo "→ Downloading relocatable Python runtime from SPAREMONITOR_PYTHON_URL..."
  PY_ARCHIVE="${TMP_STAGE}/python-runtime.tar.gz"
  curl -fsSL "${SPAREMONITOR_PYTHON_URL}" -o "${PY_ARCHIVE}"
  PY_SRC="${PY_ARCHIVE}"
fi

if [ -n "${PY_SRC}" ]; then
  PY_DEST="${BUILD_DIR}/Contents/Resources/python"
  mkdir -p "${PY_DEST}"
  if [ -d "${PY_SRC}" ]; then
    echo "→ Bundling relocatable Python directory from ${PY_SRC}..."
    rsync -a --exclude='__pycache__/' --exclude='*.pyc' "${PY_SRC%/}/" "${PY_DEST}/"
  elif [ -f "${PY_SRC}" ]; then
    echo "→ Extracting relocatable Python archive from ${PY_SRC}..."
    EXTRACT_DIR="${TMP_STAGE}/py-extract"
    mkdir -p "${EXTRACT_DIR}"
    case "${PY_SRC}" in
      *.tar.zst|*.tzst)
        tar --zstd -xf "${PY_SRC}" -C "${EXTRACT_DIR}"
        ;;
      *.tar.gz|*.tgz|*.tar.xz|*.tar)
        tar -xf "${PY_SRC}" -C "${EXTRACT_DIR}"
        ;;
      *)
        echo "Unsupported SPAREMONITOR_PYTHON_RUNTIME archive format: ${PY_SRC}" >&2
        exit 1
        ;;
    esac
    if [ -x "${EXTRACT_DIR}/python/bin/python3" ]; then
      rsync -a "${EXTRACT_DIR}/python/" "${PY_DEST}/"
    elif [ -x "${EXTRACT_DIR}/bin/python3" ]; then
      rsync -a "${EXTRACT_DIR}/" "${PY_DEST}/"
    else
      echo "Extracted Python runtime missing bin/python3 under ${EXTRACT_DIR}" >&2
      exit 1
    fi
  else
    echo "SPAREMONITOR_PYTHON_RUNTIME path does not exist: ${PY_SRC}" >&2
    exit 1
  fi
  if [ ! -x "${PY_DEST}/bin/python3" ]; then
    echo "Bundled Python runtime missing executable ${PY_DEST}/bin/python3" >&2
    exit 1
  fi
  find "${PY_DEST}" \( -name '__pycache__' -o -name '*.pyc' -o -name '*.pyo' \) -exec rm -rf {} + 2>/dev/null || true
fi

if [ "${RELEASE_MODE}" -eq 1 ] && [ ! -x "${BUILD_DIR}/Contents/Resources/python/bin/python3" ]; then
  if [ "${ALLOW_SYSTEM_PYTHON_RELEASE:-0}" != "1" ]; then
    echo "ERROR: --release / --dmg requires a bundled relocatable Python runtime in Contents/Resources/python/bin/python3." >&2
    echo "       Pass SPAREMONITOR_PYTHON_RUNTIME=<path> or SPAREMONITOR_PYTHON_URL=<url> (or ALLOW_SYSTEM_PYTHON_RELEASE=1 for local dev testing)." >&2
    exit 1
  fi
fi

REPO_PLIST_BLOCK=""
if [ "${RELEASE_MODE}" -eq 0 ]; then
  REPO_PLIST_BLOCK="  <key>MindboardRepoPath</key>
  <string>${ROOT}</string>"
fi

cat > "${BUILD_DIR}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleDisplayName</key>
  <string>SpareMonitor</string>
  <key>CFBundleExecutable</key>
  <string>SpareMonitor</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIconName</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>ai.mindboard.app</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>SpareMonitor</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${APP_VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${BUILD_NUMBER}</string>
  <key>LSApplicationCategoryType</key>
  <string>public.app-category.productivity</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppleEventsUsageDescription</key>
  <string>SpareMonitor sends your replies directly to Antigravity, Cursor, Devin, and VS Code.</string>
  <key>NSMicrophoneUsageDescription</key>
  <string>SpareMonitor listens on push-to-talk (⌃⌥Space) so you can navigate projects and docs hands-free.</string>
  <key>NSSpeechRecognitionUsageDescription</key>
  <string>SpareMonitor uses on-device macOS Speech Recognition to turn spoken commands into instant canvas navigation.</string>
${REPO_PLIST_BLOCK}
</dict>
</plist>
EOF

# Sign inside-out (strictly leaves-first: dylibs/so -> python executables -> helper -> app bundle)
APP_ENTITLEMENTS="${ROOT}/macos/SpareMonitor.entitlements"
PY_ENTITLEMENTS="${ROOT}/macos/Python.entitlements"
DEV_ID="$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(Developer ID Application:[^"]*\)".*/\1/p' | head -n 1 || true)"

# Ensure zero Finder extended attributes or stray bytecode inside bundle prior to sealing,
# and lock Contents/Resources/runtime read-only (a-w) so even external Python invocations without -B cannot create __pycache__ and break the code-signature seal.
find "${BUILD_DIR}" \( -name '__pycache__' -o -name '*.pyc' -o -name '*.pyo' -o -name '.DS_Store' \) -exec rm -rf {} + 2>/dev/null || true
xattr -cr "${BUILD_DIR}" 2>/dev/null || true
chmod -R a-w "${RUNTIME_DIR}"

sign_inside_out() {
  local identity="$1"
  shift
  local use_timestamp=0
  for flag in "$@"; do
    if [ "${flag}" = "--timestamp" ]; then
      use_timestamp=1
    fi
  done

  local ts_flags=()
  if [ "${use_timestamp}" -eq 1 ]; then
    ts_flags=(--timestamp)
  fi

  local app_flags=(--force)
  local py_exe_flags=(--force)
  if [ "${identity}" != "-" ]; then
    app_flags+=(--options runtime --entitlements "${APP_ENTITLEMENTS}")
    py_exe_flags+=(--options runtime --entitlements "${PY_ENTITLEMENTS}")
    if [ "${use_timestamp}" -eq 1 ]; then
      app_flags+=(--timestamp)
      py_exe_flags+=(--timestamp)
    fi
  fi

  # 1. Shared libraries & C-extension bundles first (no entitlements on non-executables)
  if [ -d "${BUILD_DIR}/Contents/Resources/python" ]; then
    while IFS= read -r -d '' lib; do
      if file "${lib}" | grep -q "Mach-O"; then
        codesign --force ${ts_flags[@]+"${ts_flags[@]}"} --sign "${identity}" "${lib}"
      fi
    done < <(find "${BUILD_DIR}/Contents/Resources/python" -type f \( -name '*.dylib' -o -name '*.so' -o -name '*.so.*' \) -print0)

    # 2. Bundled Python Mach-O executables second (with Python Hardened Runtime entitlements)
    while IFS= read -r -d '' exe; do
      local fdesc
      fdesc="$(file "${exe}")"
      if echo "${fdesc}" | grep -q "Mach-O" && echo "${fdesc}" | grep -q "executable"; then
        codesign "${py_exe_flags[@]}" --sign "${identity}" "${exe}"
      fi
    done < <(find "${BUILD_DIR}/Contents/Resources/python" -type f -perm -111 ! -name '*.dylib' ! -name '*.so' ! -name '*.so.*' -print0)
  fi

  # 3. Helper binary third
  codesign "${app_flags[@]}" --sign "${identity}" "${BUILD_DIR}/Contents/MacOS/SpareMonitorAXDispatch"
  # 4. Outer .app bundle last
  codesign "${app_flags[@]}" --sign "${identity}" "${BUILD_DIR}"
}

if [ "${RELEASE_MODE}" -eq 1 ]; then
  if [ -z "${DEV_ID}" ]; then
    echo "ERROR: --release / --dmg requires a 'Developer ID Application' codesigning identity in Keychain." >&2
    exit 1
  fi
  echo "→ Signing release build inside-out with hardened runtime & entitlements: ${DEV_ID}"
  sign_inside_out "${DEV_ID}" --options runtime --timestamp
  codesign --verify --deep --strict --verbose=2 "${BUILD_DIR}"
else
  SIGN_ID="${DEV_ID}"
  if [ -z "${SIGN_ID}" ]; then
    SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(Apple Development:[^"]*\)".*/\1/p' | head -n 1 || true)"
  fi
  if [ -n "${SIGN_ID}" ]; then
    echo "→ Signing with stable identity & entitlements: ${SIGN_ID}"
    sign_inside_out "${SIGN_ID}" >/dev/null 2>&1 || sign_inside_out - >/dev/null 2>&1 || true
  else
    echo "→ Signing with ad-hoc identity..."
    sign_inside_out - >/dev/null 2>&1 || true
  fi
fi

if [ "${MAKE_DMG}" -eq 1 ]; then
  echo "→ Creating DMG at ${DMG_PATH}..."
  DMG_STAGE="${TMP_STAGE}/dmg-root"
  mkdir -p "${DMG_STAGE}"
  ditto "${BUILD_DIR}" "${DMG_STAGE}/SpareMonitor.app"
  ln -s /Applications "${DMG_STAGE}/Applications"
  rm -f "${DMG_PATH}"
  hdiutil create \
    -volname "SpareMonitor" \
    -srcfolder "${DMG_STAGE}" \
    -ov \
    -format UDZO \
    "${DMG_PATH}" >/dev/null

  if [ -n "${DEV_ID}" ]; then
    echo "→ Signing DMG with ${DEV_ID}..."
    codesign --force --timestamp --sign "${DEV_ID}" "${DMG_PATH}"
  fi

  if [ -n "${NOTARY_PROFILE:-}" ]; then
    echo "→ Submitting DMG for notarization (profile: ${NOTARY_PROFILE})..."
    NOTARY_JSON="${TMP_STAGE}/notary-result.json"
    xcrun notarytool submit "${DMG_PATH}" --keychain-profile "${NOTARY_PROFILE}" --wait --output-format json > "${NOTARY_JSON}"
    cat "${NOTARY_JSON}"
    if ! python3 -c "import json, sys; d = json.load(open('${NOTARY_JSON}')); sys.exit(0 if d.get('status') == 'Accepted' else 1)"; then
      echo "ERROR: Apple notarization did not return status=Accepted!" >&2
      exit 1
    fi
    echo "→ Stapling notarization ticket to DMG..."
    xcrun stapler staple "${DMG_PATH}"
    xcrun stapler validate "${DMG_PATH}"
    spctl -a -t open --context context:primary-signature -vv "${DMG_PATH}"
  fi
  echo "✓ Built DMG: ${DMG_PATH}"
fi

if [ "${NO_INSTALL}" -eq 1 ]; then
  echo "✓ Built ${BUILD_DIR} (--no-install: skipped installing to ${APP_DEST})"
  exit 0
fi

echo "→ Installing to ${APP_DEST}..."
[ -d "${APP_DEST}" ] && chmod -R u+w "${APP_DEST}" 2>/dev/null || true
rm -rf "${APP_DEST}"
ditto "${BUILD_DIR}" "${APP_DEST}"

# Clean up legacy Mindboard.app bundle when installing to SpareMonitor.app so Spotlight/Finder show one app
if [ "${APP_DEST}" = "/Applications/SpareMonitor.app" ] && [ -d "${LEGACY_APP}" ]; then
  echo "→ Removing legacy ${LEGACY_APP}..."
  /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -u "${LEGACY_APP}" >/dev/null 2>&1 || true
  rm -rf "${LEGACY_APP}"
fi

# Update LaunchAgent if present and pointing to legacy Mindboard.app path
LAUNCH_AGENT="${HOME}/Library/LaunchAgents/ai.mindboard.app.plist"
if [ -f "${LAUNCH_AGENT}" ] && grep -q "/Applications/Mindboard.app/Contents/MacOS/Mindboard" "${LAUNCH_AGENT}"; then
  sed -i '' "s|/Applications/Mindboard.app/Contents/MacOS/Mindboard|${APP_DEST}/Contents/MacOS/SpareMonitor|g" "${LAUNCH_AGENT}"
  echo "→ Updated LaunchAgent (${LAUNCH_AGENT}) to ${APP_DEST}"
fi

# Register with LaunchServices & Spotlight immediately
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "${APP_DEST}" >/dev/null 2>&1 || true
mdimport "${APP_DEST}" >/dev/null 2>&1 || true

echo "✓ Installed ${APP_DEST} (searchable in Spotlight as 'SpareMonitor')"
