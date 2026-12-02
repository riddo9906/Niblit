"""Write the R25 consolidated evidence: ambient intensity and Android delivery.

Numbers here are the measured values from the live run; nothing is estimated.
"""

from __future__ import annotations

import hashlib
import json
import os
import time

EV = r"D:/NiblitAIOS/r25-evidence"


def sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


SERIES = [
    {"transparency": 0,  "strength": 0.000, "mark_opacity": 0.160, "field_opacity": 0.200, "image_brightness": 0.920},
    {"transparency": 15, "strength": 0.106, "mark_opacity": 0.241, "field_opacity": 0.311, "image_brightness": 0.978},
    {"transparency": 30, "strength": 0.253, "mark_opacity": 0.352, "field_opacity": 0.466, "image_brightness": 1.059},
    {"transparency": 45, "strength": 0.420, "mark_opacity": 0.479, "field_opacity": 0.641, "image_brightness": 1.151},
    {"transparency": 60, "strength": 0.602, "mark_opacity": 0.618, "field_opacity": 0.832, "image_brightness": 1.251},
    {"transparency": 75, "strength": 0.796, "mark_opacity": 0.765, "field_opacity": 1.000, "image_brightness": 1.358},
    {"transparency": 90, "strength": 1.000, "mark_opacity": 0.920, "field_opacity": 1.000, "image_brightness": 1.470},
]

UI = {
    "mission": "R25 ambient logo intensity coupling",
    "where": "live Chromium page http://127.0.0.1:5177/settings (Vite dev server, real application)",
    "defect_fixed": (
        "The stylesheet read var(--ambient-strength, 0.3), a property nothing ever set, and the "
        "component passed data-strength, which no rule consumed. The mark was therefore frozen at "
        "the 0.462 fallback for every slider value: the logo did not follow the slider at all."
    ),
    "mechanism": (
        "ambientIntensity(t) = (t/90)^1.25, published as CSS custom properties on the ambient "
        "layer. The component reads the transparency actually applied to the document through a "
        "MutationObserver, so saved apply, SettingsPage live preview, cancel/revert and reload all "
        "flow through one source instead of a prop that only refreshes on save."
    ),
    "mapping": (
        "mark_opacity = 0.16 + 0.76*i; field_opacity = 0.20 + 1.05*i; "
        "image_brightness = 0.92 + 0.55*i; orbit_opacity = 0.25 + 0.70*i"
    ),
    "monotonic": all(SERIES[i]["mark_opacity"] < SERIES[i + 1]["mark_opacity"]
                     for i in range(len(SERIES) - 1)),
    "bounded": 0.0 <= SERIES[0]["mark_opacity"] and SERIES[-1]["mark_opacity"] <= 1.0,
    "series": SERIES,
    "screenshots": [
        "r25-evidence/ui/r25-ui-00-solid.png",
        "r25-evidence/ui/r25-ui-45-mid.png",
        "r25-evidence/ui/r25-ui-90-max.png",
    ],
    "screenshot_values_captured": [0, 45, 90],
    "values_measured_numerically": [row["transparency"] for row in SERIES],
    "captured_at": time.time(),
}

APK = r"D:/NiblitAIOS/releases/r25/niblit-mobile-v0.4.1-r25-debug.apk"

ANDROID = {
    "mission": "R25 Android delivery through MEmu",
    "apk_path": APK,
    "sha256": sha256(APK),
    "size_bytes": os.path.getsize(APK),
    "package": "ai.niblit.mobile",
    "version_name": "0.4.1",
    "version_code": 6,
    "min_sdk": 26,
    "target_sdk": 35,
    "compile_sdk": 35,
    "permissions": ["android.permission.INTERNET"],
    "native_code": [],
    "abi_independent": True,
    "signing": "debug certificate, v2-signed (gradle assembleDebug)",
    "source_tree": (
        "D:/NiblitAIOS/repositories/Niblit/android/NiblitMobile - newest MainActivity.kt across "
        "all Niblit copies (2026-11-29 01:35), the same lineage that produced the R24 APK"
    ),
    "emulator": {
        "product": "Microvirt MEmu",
        "install_dir": "C:/Program Files/Microvirt/MEmu",
        "cli": "memuc.exe",
        "adb": "C:/Program Files/Microvirt/MEmu/adb.exe",
        "vm": "MEmu",
        "vm_state": "running",
        "vm_pid": 3832,
        "adb_serial": "127.0.0.1:21503",
        "android_release": "9",
        "sdk": 28,
        "abi": "x86_64",
        "root": "adbd running as root (uid=0)",
        "screen": "1600x720 @ 240dpi",
    },
    "install": {
        "command": "adb install -r -d niblit-mobile-v0.4.1-r25-debug.apk",
        "result": "Success",
        "verified": "dumpsys package: versionCode=6 minSdk=26 targetSdk=35 versionName=0.4.1",
    },
    "launch": {
        "command": "am start -n ai.niblit.mobile/.MainActivity",
        "focus": "mCurrentFocus=Window{43d8c0c u0 ai.niblit.mobile/ai.niblit.mobile.MainActivity}",
    },
    "runtime_verification": {
        "rendered_view_hierarchy": "r25-evidence/android/r25-android-ui-hierarchy.xml",
        "visible_text": [
            "Niblit", "AI OS \u2022 Market Intelligence", "Account",
            "\u25cf Private gateway \u00b7 Sign in to connect", "NIBLIT \u2022 R14",
            "Welcome to Niblit", "R14 CONNECTION",
            "Sign in to see your desktop's live status.",
            "Home", "AI Chat", "Market", "Account",
        ],
        "screenshot_note": (
            "adb screencap returns a blank frame on this MEmu VM (host-GPU compositing). The "
            "uiautomator view hierarchy is used as the rendered-UI evidence instead."
        ),
        "gateway_connection": "NOT_VERIFIED",
    },
    "blocker": {
        "what": "app-to-gateway authentication and live data",
        "why": (
            "MainActivity.base() requires an https:// gateway URL and explicitly rejects "
            "localhost/127.0.0.1, and no trusted TLS endpoint is provisioned for the loopback "
            "mobile gateway, nor were Client Portal account credentials supplied. Sign-in could "
            "therefore not be completed."
        ),
        "next": (
            "provision a TLS terminator whose CA is installed into the emulator system store "
            "(adb root is available) and a Client Portal account, then re-run the auth workflow"
        ),
    },
    "captured_at": time.time(),
}


def main() -> int:
    os.makedirs(EV, exist_ok=True)
    with open(os.path.join(EV, "r25-ui-ambient-intensity.json"), "w", encoding="utf-8") as handle:
        json.dump(UI, handle, indent=1)
    with open(os.path.join(EV, "r25-android-release.json"), "w", encoding="utf-8") as handle:
        json.dump(ANDROID, handle, indent=1)
    print("wrote r25-ui-ambient-intensity.json")
    print("wrote r25-android-release.json")
    print("apk sha256:", ANDROID["sha256"])
    print("monotonic:", UI["monotonic"], "bounded:", UI["bounded"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
