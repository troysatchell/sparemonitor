#!/usr/bin/env python3
"""Generate crisp adaptive macOS Light + Dark AppIcon (Assets.car + AppIcon.icns) for SpareMonitor."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_CH_D = (
    "M31.4 45.2L33.6 37.5C34.5 34.5 35.9 32.2 37.67 30.64C44.76 23.76 52.39 17.36 60.88 12.27"
    "C66.96 8.74 73.63 5.51 80.80 5.38C85.20 4.73 88.70 10.16 85.48 13.59C78.22 22.88 69.30 30.79 59.56 37.39"
    "C49.98 43.83 39.54 49.08 28.46 52.35L27.98 50.72C38.89 47.50 49.18 42.32 58.61 35.98"
    "C68.20 29.48 76.99 21.70 84.14 12.55C86.48 10.14 83.82 6.54 80.80 7.08C73.94 7.22 67.57 10.36 61.75 13.73"
    "C53.38 18.75 45.85 25.07 38.86 31.86L35.6 42.2L31.4 45.2Z"
)
_OOZE_D = (
    "M32.4 41.8L33.2 37.2C34.1 34.2 35.4 31.8 37.23 30.19C44.36 23.28 52.03 16.84 60.56 11.73"
    "C66.74 8.14 73.52 4.87 80.80 4.75C85.70 4.07 89.52 10.17 85.98 13.97C78.68 23.32 69.70 31.28 59.91 37.91"
    "C50.28 44.39 39.78 49.67 28.63 52.96L28.63 52.96C39.70 49.50 50.11 44.09 59.64 37.51"
    "C69.29 30.79 78.11 22.78 85.40 13.53C88.57 10.16 85.12 4.84 80.80 5.48C73.65 5.61 67.00 8.84 60.94 12.36"
    "C52.44 17.41 44.91 23.94 37.88 30.85C36.3 33.2 35.0 35.4 33.9 38.4L32.4 41.8Z"
)
_BODY_D = (
    "M8 50L15.5 21H25.2L30.8 27.9C32.5 30.0 34.4 31.0 36.78 29.72C43.98 22.83 51.81 16.54 60.37 11.41"
    "C66.60 7.79 73.45 4.50 80.80 4.38C86.00 3.68 90.00 10.17 86.28 14.20C78.96 23.59 69.85 31.45 59.95 37.97"
    "C50.24 44.29 39.67 49.38 28.47 52.41L28.45 52.34C39.53 49.06 49.97 43.81 59.55 37.38"
    "C69.28 30.78 78.20 22.87 85.46 13.58C88.67 10.16 85.18 4.75 80.80 5.40C73.64 5.53 66.97 8.76 60.89 12.29"
    "C52.40 17.37 44.77 23.78 37.68 30.65C35.9 32.2 34.5 34.5 33.6 37.5L31.4 45.2"
    "C24.2 50.2 16.5 52.5 8 50ZM22.8 30.2L19.5 43.2C23.4 42.2 27.6 39.8 31.2 36.8L22.8 30.2Z"
)

_F1_D = (
    "M28 50.8C48.5 44.8 70.5 30.2 84.2 12.6C86.2 10.0 84.8 7.0 80.8 7.0"
    "C70.2 7.0 54.5 16.5 38.8 31.8L35.6 42.2C43.5 34.5 50.5 29.2 50.5 29.2"
    "C57.4 24.0 64.6 18.6 71.1 16.5C72.35 16.1 72.65 17.05 71.65 18.55"
    "C65.0 28.6 50.4 41.0 28 50.8Z"
)
_SLIT_D = (
    "M50.5 29.2C57.4 24.0 64.6 18.6 71.1 16.5C72.35 16.1 72.65 17.05 71.65 18.55"
    "L70.5 19.0C64.6 21.1 57.6 24.9 50.5 29.2Z"
)
_F2_D = "M36.5 43.8C50.2 37.2 63.4 27.4 71.4 18.2C72.6 16.8 71.6 15.2 69.2 15.6C62.0 16.8 50.5 23.8 39.8 34.2L36.5 43.8Z"
_F3_D = "M41.8 39.2C50.8 34.4 59.2 28.0 64.4 22.0C65.1 21.1 64.4 20.1 62.8 20.5C57.8 21.6 50.2 26.2 43.4 33.0L41.8 39.2Z"

ICON_SVG_DARK_MONO = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024" fill="none">
  <defs>
    <linearGradient id="sm-bg" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#22242C"/>
      <stop offset="48%" stop-color="#15161C"/>
      <stop offset="100%" stop-color="#0C0D11"/>
    </linearGradient>
    <linearGradient id="sm-rim" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.20"/>
      <stop offset="35%" stop-color="#FFFFFF" stop-opacity="0.06"/>
      <stop offset="100%" stop-color="#FFFFFF" stop-opacity="0.02"/>
    </linearGradient>
    <filter id="sm-tile-shadow" x="20" y="40" width="984" height="984" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="18" stdDeviation="22" flood-color="#000000" flood-opacity="0.42"/>
    </filter>
    <filter id="sm-mark-shadow" x="-10" y="-10" width="112" height="80" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="1.4" stdDeviation="1.6" flood-color="#000000" flood-opacity="0.34"/>
    </filter>
    <clipPath id="sm-ch"><path d="{_CH_D}"/></clipPath>
    <filter id="sm-ooze" x="0" y="0" width="92" height="60" filterUnits="userSpaceOnUse">
      <feGaussianBlur stdDeviation="0.38"/>
    </filter>
    <mask id="sm-slit" maskUnits="userSpaceOnUse" x="0" y="0" width="92" height="60">
      <rect width="92" height="60" fill="#FFFFFF"/>
      <path d="{_SLIT_D}" fill="#000000"/>
    </mask>
  </defs>
  <rect x="100" y="100" width="824" height="824" rx="185" fill="url(#sm-bg)" filter="url(#sm-tile-shadow)"/>
  <rect x="101.5" y="101.5" width="821" height="821" rx="183.5" stroke="url(#sm-rim)" stroke-width="3"/>
  <g transform="translate(87 121) scale(9.0 13.65)" filter="url(#sm-mark-shadow)">
    <g clip-path="url(#sm-ch)"><path d="{_OOZE_D}" fill="#FFFFFF" opacity="0.65" filter="url(#sm-ooze)"/></g>
    <path d="{_BODY_D}" fill-rule="evenodd" fill="#FFFFFF"/>
    <path d="{_F1_D}" fill="#FFFFFF"/>
    <g mask="url(#sm-slit)">
      <path d="{_F2_D}" fill="#FFFFFF" opacity="0.6"/>
      <path d="{_F3_D}" fill="#FFFFFF" opacity="0.32"/>
    </g>
  </g>
</svg>
"""

ICON_SVG_DARK_FIRE = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024" fill="none">
  <defs>
    <linearGradient id="sm-bg" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#22242C"/>
      <stop offset="48%" stop-color="#15161C"/>
      <stop offset="100%" stop-color="#0C0D11"/>
    </linearGradient>
    <radialGradient id="sm-ember" cx="635" cy="395" r="370" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#DF2B20" stop-opacity="0.22"/>
      <stop offset="48%" stop-color="#F45B49" stop-opacity="0.06"/>
      <stop offset="100%" stop-color="#DF2B20" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="sm-rim" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.20"/>
      <stop offset="35%" stop-color="#FFFFFF" stop-opacity="0.06"/>
      <stop offset="100%" stop-color="#FFFFFF" stop-opacity="0.02"/>
    </linearGradient>
    <clipPath id="sm-tile-clip"><rect x="100" y="100" width="824" height="824" rx="185"/></clipPath>
    <filter id="sm-tile-shadow" x="20" y="40" width="984" height="984" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="18" stdDeviation="22" flood-color="#000000" flood-opacity="0.42"/>
    </filter>
    <filter id="sm-mark-shadow" x="-10" y="-10" width="112" height="80" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="1.4" stdDeviation="1.6" flood-color="#000000" flood-opacity="0.34"/>
    </filter>
    <clipPath id="sm-ch"><path d="{_CH_D}"/></clipPath>
    <filter id="sm-ooze" x="0" y="0" width="92" height="60" filterUnits="userSpaceOnUse">
      <feGaussianBlur stdDeviation="0.38"/>
    </filter>
    <mask id="sm-slit" maskUnits="userSpaceOnUse" x="0" y="0" width="92" height="60">
      <rect width="92" height="60" fill="#FFFFFF"/>
      <path d="{_SLIT_D}" fill="#000000"/>
    </mask>
  </defs>
  <rect x="100" y="100" width="824" height="824" rx="185" fill="url(#sm-bg)" filter="url(#sm-tile-shadow)"/>
  <g clip-path="url(#sm-tile-clip)"><rect x="100" y="100" width="824" height="824" fill="url(#sm-ember)"/></g>
  <rect x="101.5" y="101.5" width="821" height="821" rx="183.5" stroke="url(#sm-rim)" stroke-width="3"/>
  <g transform="translate(87 121) scale(9.0 13.65)" filter="url(#sm-mark-shadow)">
    <g clip-path="url(#sm-ch)"><path d="{_OOZE_D}" fill="#FFFFFF" opacity="0.76" filter="url(#sm-ooze)"/></g>
    <path d="{_BODY_D}" fill-rule="evenodd" fill="#FFFFFF"/>
    <path d="{_F1_D}" fill="#DF2B20"/>
    <g mask="url(#sm-slit)">
      <path d="{_F2_D}" fill="#F45B49"/>
      <path d="{_F3_D}" fill="#FDBA74"/>
    </g>
  </g>
</svg>
"""

ICON_SVG_LIGHT_FIRE = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024" fill="none">
  <defs>
    <linearGradient id="sm-bg" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF"/>
      <stop offset="56%" stop-color="#F7F6F4"/>
      <stop offset="100%" stop-color="#EAE8E4"/>
    </linearGradient>
    <radialGradient id="sm-ember-wide" cx="628" cy="408" r="395" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#DF2B20" stop-opacity="0.34"/>
      <stop offset="36%" stop-color="#F45B49" stop-opacity="0.20"/>
      <stop offset="68%" stop-color="#FDBA74" stop-opacity="0.08"/>
      <stop offset="100%" stop-color="#DF2B20" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="sm-ember-core" cx="605" cy="435" r="215" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FF5A36" stop-opacity="0.26"/>
      <stop offset="55%" stop-color="#F45B49" stop-opacity="0.08"/>
      <stop offset="100%" stop-color="#F45B49" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="sm-rim" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.95"/>
      <stop offset="50%" stop-color="#000000" stop-opacity="0.06"/>
      <stop offset="100%" stop-color="#000000" stop-opacity="0.14"/>
    </linearGradient>
    <clipPath id="sm-tile-clip"><rect x="100" y="100" width="824" height="824" rx="185"/></clipPath>
    <filter id="sm-tile-shadow" x="20" y="40" width="984" height="984" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="18" stdDeviation="22" flood-color="#000000" flood-opacity="0.28"/>
    </filter>
    <filter id="sm-mark-shadow" x="-10" y="-10" width="112" height="80" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="1.0" stdDeviation="1.2" flood-color="#7F1D1D" flood-opacity="0.14"/>
    </filter>
    <clipPath id="sm-ch"><path d="{_CH_D}"/></clipPath>
    <filter id="sm-ooze" x="0" y="0" width="92" height="60" filterUnits="userSpaceOnUse">
      <feGaussianBlur stdDeviation="0.38"/>
    </filter>
    <mask id="sm-slit" maskUnits="userSpaceOnUse" x="0" y="0" width="92" height="60">
      <rect width="92" height="60" fill="#FFFFFF"/>
      <path d="{_SLIT_D}" fill="#000000"/>
    </mask>
  </defs>
  <rect x="100" y="100" width="824" height="824" rx="185" fill="url(#sm-bg)" filter="url(#sm-tile-shadow)"/>
  <g clip-path="url(#sm-tile-clip)">
    <rect x="100" y="100" width="824" height="824" fill="url(#sm-ember-wide)"/>
    <rect x="100" y="100" width="824" height="824" fill="url(#sm-ember-core)"/>
  </g>
  <rect x="101.5" y="101.5" width="821" height="821" rx="183.5" stroke="url(#sm-rim)" stroke-width="3"/>
  <g transform="translate(87 121) scale(9.0 13.65)" filter="url(#sm-mark-shadow)">
    <g clip-path="url(#sm-ch)"><path d="{_OOZE_D}" fill="#181A22" opacity="0.76" filter="url(#sm-ooze)"/></g>
    <path d="{_BODY_D}" fill-rule="evenodd" fill="#181A22"/>
    <path d="{_F1_D}" fill="#DF2B20"/>
    <g mask="url(#sm-slit)">
      <path d="{_F2_D}" fill="#F45B49"/>
      <path d="{_F3_D}" fill="#FDBA74"/>
    </g>
  </g>
</svg>
"""

ICON_SVG_LIGHT_MONO = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024" fill="none">
  <defs>
    <linearGradient id="sm-bg" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF"/>
      <stop offset="56%" stop-color="#F7F6F4"/>
      <stop offset="100%" stop-color="#EAE8E4"/>
    </linearGradient>
    <linearGradient id="sm-rim" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.95"/>
      <stop offset="50%" stop-color="#000000" stop-opacity="0.06"/>
      <stop offset="100%" stop-color="#000000" stop-opacity="0.14"/>
    </linearGradient>
    <filter id="sm-tile-shadow" x="20" y="40" width="984" height="984" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="18" stdDeviation="22" flood-color="#000000" flood-opacity="0.24"/>
    </filter>
    <filter id="sm-mark-shadow" x="-10" y="-10" width="112" height="80" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="1.0" stdDeviation="1.2" flood-color="#000000" flood-opacity="0.12"/>
    </filter>
    <clipPath id="sm-ch"><path d="{_CH_D}"/></clipPath>
    <filter id="sm-ooze" x="0" y="0" width="92" height="60" filterUnits="userSpaceOnUse">
      <feGaussianBlur stdDeviation="0.38"/>
    </filter>
    <mask id="sm-slit" maskUnits="userSpaceOnUse" x="0" y="0" width="92" height="60">
      <rect width="92" height="60" fill="#FFFFFF"/>
      <path d="{_SLIT_D}" fill="#000000"/>
    </mask>
  </defs>
  <rect x="100" y="100" width="824" height="824" rx="185" fill="url(#sm-bg)" filter="url(#sm-tile-shadow)"/>
  <rect x="101.5" y="101.5" width="821" height="821" rx="183.5" stroke="url(#sm-rim)" stroke-width="3"/>
  <g transform="translate(87 121) scale(9.0 13.65)" filter="url(#sm-mark-shadow)">
    <g clip-path="url(#sm-ch)"><path d="{_OOZE_D}" fill="#141518" opacity="0.65" filter="url(#sm-ooze)"/></g>
    <path d="{_BODY_D}" fill-rule="evenodd" fill="#141518"/>
    <path d="{_F1_D}" fill="#141518"/>
    <g mask="url(#sm-slit)">
      <path d="{_F2_D}" fill="#141518" opacity="0.6"/>
      <path d="{_F3_D}" fill="#141518" opacity="0.32"/>
    </g>
  </g>
</svg>
"""

ICON_SVG_CRIMSON_MONO = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024" fill="none">
  <defs>
    <linearGradient id="sm-bg" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#8A1C2F"/>
      <stop offset="52%" stop-color="#681322"/>
      <stop offset="100%" stop-color="#430B15"/>
    </linearGradient>
    <linearGradient id="sm-rim" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.28"/>
      <stop offset="40%" stop-color="#FFFFFF" stop-opacity="0.08"/>
      <stop offset="100%" stop-color="#000000" stop-opacity="0.18"/>
    </linearGradient>
    <filter id="sm-tile-shadow" x="20" y="40" width="984" height="984" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="18" stdDeviation="22" flood-color="#000000" flood-opacity="0.40"/>
    </filter>
    <filter id="sm-mark-shadow" x="-10" y="-10" width="112" height="80" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="1.4" stdDeviation="1.6" flood-color="#24040A" flood-opacity="0.38"/>
    </filter>
    <clipPath id="sm-ch"><path d="{_CH_D}"/></clipPath>
    <filter id="sm-ooze" x="0" y="0" width="92" height="60" filterUnits="userSpaceOnUse">
      <feGaussianBlur stdDeviation="0.38"/>
    </filter>
    <mask id="sm-slit" maskUnits="userSpaceOnUse" x="0" y="0" width="92" height="60">
      <rect width="92" height="60" fill="#FFFFFF"/>
      <path d="{_SLIT_D}" fill="#000000"/>
    </mask>
  </defs>
  <rect x="100" y="100" width="824" height="824" rx="185" fill="url(#sm-bg)" filter="url(#sm-tile-shadow)"/>
  <rect x="101.5" y="101.5" width="821" height="821" rx="183.5" stroke="url(#sm-rim)" stroke-width="3"/>
  <g transform="translate(87 121) scale(9.0 13.65)" filter="url(#sm-mark-shadow)">
    <g clip-path="url(#sm-ch)"><path d="{_OOZE_D}" fill="#FFFFFF" opacity="0.65" filter="url(#sm-ooze)"/></g>
    <path d="{_BODY_D}" fill-rule="evenodd" fill="#FFFFFF"/>
    <path d="{_F1_D}" fill="#FFFFFF"/>
    <g mask="url(#sm-slit)">
      <path d="{_F2_D}" fill="#FFFFFF" opacity="0.62"/>
      <path d="{_F3_D}" fill="#FFFFFF" opacity="0.34"/>
    </g>
  </g>
</svg>
"""

ICON_SVG_FLAME_MONO = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024" fill="none">
  <defs>
    <linearGradient id="sm-bg" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#F04432"/>
      <stop offset="52%" stop-color="#D9291C"/>
      <stop offset="100%" stop-color="#A8180F"/>
    </linearGradient>
    <linearGradient id="sm-rim" x1="512" y1="100" x2="512" y2="924" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.34"/>
      <stop offset="40%" stop-color="#FFFFFF" stop-opacity="0.10"/>
      <stop offset="100%" stop-color="#000000" stop-opacity="0.18"/>
    </linearGradient>
    <filter id="sm-tile-shadow" x="20" y="40" width="984" height="984" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="18" stdDeviation="22" flood-color="#000000" flood-opacity="0.36"/>
    </filter>
    <filter id="sm-mark-shadow" x="-10" y="-10" width="112" height="80" filterUnits="userSpaceOnUse">
      <feDropShadow dx="0" dy="1.4" stdDeviation="1.6" flood-color="#4A0904" flood-opacity="0.32"/>
    </filter>
    <clipPath id="sm-ch"><path d="{_CH_D}"/></clipPath>
    <filter id="sm-ooze" x="0" y="0" width="92" height="60" filterUnits="userSpaceOnUse">
      <feGaussianBlur stdDeviation="0.38"/>
    </filter>
    <mask id="sm-slit" maskUnits="userSpaceOnUse" x="0" y="0" width="92" height="60">
      <rect width="92" height="60" fill="#FFFFFF"/>
      <path d="{_SLIT_D}" fill="#000000"/>
    </mask>
  </defs>
  <rect x="100" y="100" width="824" height="824" rx="185" fill="url(#sm-bg)" filter="url(#sm-tile-shadow)"/>
  <rect x="101.5" y="101.5" width="821" height="821" rx="183.5" stroke="url(#sm-rim)" stroke-width="3"/>
  <g transform="translate(87 121) scale(9.0 13.65)" filter="url(#sm-mark-shadow)">
    <g clip-path="url(#sm-ch)"><path d="{_OOZE_D}" fill="#FFFFFF" opacity="0.65" filter="url(#sm-ooze)"/></g>
    <path d="{_BODY_D}" fill-rule="evenodd" fill="#FFFFFF"/>
    <path d="{_F1_D}" fill="#FFFFFF"/>
    <g mask="url(#sm-slit)">
      <path d="{_F2_D}" fill="#FFFFFF" opacity="0.62"/>
      <path d="{_F3_D}" fill="#FFFFFF" opacity="0.34"/>
    </g>
  </g>
</svg>
"""

ICON_SVG_DARK = ICON_SVG_DARK_MONO
ICON_SVG_LIGHT = ICON_SVG_LIGHT_MONO
ICON_SVG = ICON_SVG_LIGHT_MONO

# Borderless pure-black monochrome template mark for macOS NSStatusBar (isTemplate = true).
# Exact Mac App Icon vertical proportion (scale_y / scale_x = 13.65 / 9.0 = 1.5167),
# optically sized inside 420x380 -> 21x19 pt (@1x 21x19, @2x 42x38, @3x 63x57) with no blur
# so the outer rim channel and layered inner flame stay razor sharp at menu bar scale.
_STATUS_BAR_PT_W = 21
_STATUS_BAR_PT_H = 19
_STATUS_BAR_MASTER_W = _STATUS_BAR_PT_W * 20  # 420 px supersampled master
_STATUS_BAR_MASTER_H = _STATUS_BAR_PT_H * 20  # 380 px supersampled master

ICON_SVG_STATUS_BAR = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_STATUS_BAR_MASTER_W} {_STATUS_BAR_MASTER_H}" width="{_STATUS_BAR_MASTER_W}" height="{_STATUS_BAR_MASTER_H}" fill="none">
  <defs>
    <mask id="sm-sb-slit" maskUnits="userSpaceOnUse" x="0" y="0" width="92" height="60">
      <rect width="92" height="60" fill="#FFFFFF"/>
      <path d="{_SLIT_D}" fill="#000000"/>
    </mask>
  </defs>
  <g transform="translate(-16.12 -13.34) scale(4.72066 7.15982)">
    <path d="{_BODY_D}" fill-rule="evenodd" fill="#000000"/>
    <path d="{_F1_D}" fill="#000000"/>
    <g mask="url(#sm-sb-slit)">
      <path d="{_F2_D}" fill="#000000" opacity="0.6"/>
      <path d="{_F3_D}" fill="#000000" opacity="0.32"/>
    </g>
  </g>
</svg>
"""

SWIFT_RENDERER = r"""
import AppKit
import WebKit

struct RenderJob {
    let svgPath: String
    let outPath: String
    let width: Int
    let height: Int
}

let args = Array(CommandLine.arguments.dropFirst())
var jobs: [RenderJob] = []
if args.count == 2 {
    jobs.append(RenderJob(svgPath: args[0], outPath: args[1], width: 1024, height: 1024))
} else if args.count >= 4 && args.count % 4 == 0 {
    var i = 0
    while i < args.count {
        guard let w = Int(args[i + 2]), let h = Int(args[i + 3]), w > 0, h > 0 else { exit(2) }
        jobs.append(RenderJob(svgPath: args[i], outPath: args[i + 1], width: w, height: h))
        i += 4
    }
} else {
    fputs("Usage: render.swift <svg> <out> [<w> <h> ...]\n", stderr)
    exit(2)
}

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)

final class BatchSnapDelegate: NSObject, WKNavigationDelegate {
    let jobs: [RenderJob]
    var index = 0
    let wv: WKWebView

    init(_ jobs: [RenderJob]) {
        self.jobs = jobs
        self.wv = WKWebView(frame: NSRect(x: 0, y: 0, width: jobs[0].width, height: jobs[0].height))
        super.init()
        self.wv.setValue(false, forKey: "drawsBackground")
        self.wv.navigationDelegate = self
    }

    func startNext() {
        guard index < jobs.count else {
            exit(0)
        }
        let job = jobs[index]
        guard let svg = try? String(contentsOfFile: job.svgPath, encoding: .utf8) else {
            fputs("Failed to read SVG: \(job.svgPath)\n", stderr)
            exit(1)
        }
        wv.frame = NSRect(x: 0, y: 0, width: job.width, height: job.height)
        let html = "<!doctype html><html><body style=\"margin:0;padding:0;background:transparent;overflow:hidden;\">\(svg)</body></html>"
        wv.loadHTMLString(html, baseURL: nil)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        let job = jobs[index]
        let cfg = WKSnapshotConfiguration()
        cfg.rect = NSRect(x: 0, y: 0, width: job.width, height: job.height)
        cfg.snapshotWidth = NSNumber(value: job.width)
        webView.takeSnapshot(with: cfg) { img, err in
            guard let img = img,
                  let tiff = img.tiffRepresentation,
                  let rep = NSBitmapImageRep(data: tiff),
                  let data = rep.representation(using: .png, properties: [:]) else {
                fputs("Failed to snapshot icon: \(String(describing: err))\n", stderr)
                exit(1)
            }
            do {
                try data.write(to: URL(fileURLWithPath: job.outPath))
            } catch {
                fputs("Failed to write PNG: \(error)\n", stderr)
                exit(1)
            }
            self.index += 1
            self.startNext()
        }
    }
}

let delegate = BatchSnapDelegate(jobs)
delegate.startNext()
app.run()
"""

_MAC_SIZES = [
    (16, "16x16", "1x"),
    (32, "16x16", "2x"),
    (32, "32x32", "1x"),
    (64, "32x32", "2x"),
    (128, "128x128", "1x"),
    (256, "128x128", "2x"),
    (256, "256x256", "1x"),
    (512, "256x256", "2x"),
    (512, "512x512", "1x"),
    (1024, "512x512", "2x"),
]


def render_svg_batch(jobs: list[tuple[str, Path, int, int]]) -> None:
    """Render one or more (svg_text, out_png, width, height) jobs in a single native WKWebView pass."""
    if not jobs:
        return
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        swift_file = tmp_dir / "render.swift"
        swift_file.write_text(SWIFT_RENDERER, encoding="utf-8")
        cmd = ["swift", str(swift_file)]
        for idx, (svg_text, out_png, width, height) in enumerate(jobs):
            svg_file = tmp_dir / f"icon_{idx}.svg"
            svg_file.write_text(svg_text, encoding="utf-8")
            out_png.parent.mkdir(parents=True, exist_ok=True)
            cmd.extend([str(svg_file), str(out_png), str(width), str(height)])
        subprocess.run(cmd, check=True)


def render_master_png(
    out_png: Path,
    svg_text: str = ICON_SVG_LIGHT,
    width: int = 1024,
    height: int = 1024,
) -> None:
    """Render a supersampled transparent PNG via native macOS WKWebView."""
    render_svg_batch([(svg_text, out_png, width, height)])


def _build_icns_from_master(master_png: Path, out_icns: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir()
        for px, sz, sc in _MAC_SIZES:
            suffix = "@2x" if sc == "2x" else ""
            name = f"icon_{sz}{suffix}.png"
            subprocess.run(
                ["sips", "-z", str(px), str(px), str(master_png), "--out", str(iconset / name)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        out_icns.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out_icns)], check=True)


def _write_status_bar_templates(master_statusbar: Path, resources_dir: Path) -> None:
    """Emit @1x, @2x, and @3x monochrome template PNGs for NSStatusBar."""
    for scale, suffix in ((1, ""), (2, "@2x"), (3, "@3x")):
        w = _STATUS_BAR_PT_W * scale
        h = _STATUS_BAR_PT_H * scale
        out = resources_dir / f"StatusBarIconTemplate{suffix}.png"
        subprocess.run(
            ["sips", "-z", str(h), str(w), str(master_statusbar), "--out", str(out)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def build_adaptive_assets(resources_dir: Path, out_icns: Path | None = None) -> None:
    """Compile adaptive macOS Light + Dark AppIcon (Assets.car + AppIcon.icns) and StatusBarIconTemplate into resources_dir."""
    resources_dir.mkdir(parents=True, exist_ok=True)
    icns_target = out_icns or (resources_dir / "AppIcon.icns")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        master_light = tmp_dir / "master_light.png"
        master_dark = tmp_dir / "master_dark.png"
        master_statusbar = tmp_dir / "master_statusbar.png"
        render_svg_batch([
            (ICON_SVG_LIGHT, master_light, 1024, 1024),
            (ICON_SVG_DARK, master_dark, 1024, 1024),
            (ICON_SVG_STATUS_BAR, master_statusbar, _STATUS_BAR_MASTER_W, _STATUS_BAR_MASTER_H),
        ])
        _write_status_bar_templates(master_statusbar, resources_dir)
        # Bundle 512x512 runtime Dock icons so SpareMonitor.app can also flip live on in-app Light/Dark toggle
        subprocess.run(
            ["sips", "-z", "512", "512", str(master_light), "--out", str(resources_dir / "AppIconLight.png")],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            ["sips", "-z", "512", "512", str(master_dark), "--out", str(resources_dir / "AppIconDark.png")],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        actool = shutil.which("actool") or (
            "/Applications/Xcode.app/Contents/Developer/usr/bin/actool"
            if Path("/Applications/Xcode.app/Contents/Developer/usr/bin/actool").exists()
            else None
        )

        if actool:
            xcassets = tmp_dir / "Assets.xcassets"
            appiconset = xcassets / "AppIcon.appiconset"
            appiconset.mkdir(parents=True)
            (xcassets / "Contents.json").write_text(
                json.dumps({"info": {"author": "xcode", "version": 1}}, indent=2), encoding="utf-8"
            )
            images = []
            for px, sz, sc in _MAC_SIZES:
                # Light / default appearance
                light_fn = f"icon_light_{sz}_{sc}.png"
                subprocess.run(
                    ["sips", "-z", str(px), str(px), str(master_light), "--out", str(appiconset / light_fn)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                images.append({"filename": light_fn, "idiom": "mac", "scale": sc, "size": sz})

                # Dark appearance
                dark_fn = f"icon_dark_{sz}_{sc}.png"
                subprocess.run(
                    ["sips", "-z", str(px), str(px), str(master_dark), "--out", str(appiconset / dark_fn)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                images.append({
                    "appearances": [{"appearance": "luminosity", "value": "dark"}],
                    "filename": dark_fn,
                    "idiom": "mac",
                    "scale": sc,
                    "size": sz,
                })

            (appiconset / "Contents.json").write_text(
                json.dumps({"images": images, "info": {"author": "xcode", "version": 1}}, indent=2),
                encoding="utf-8",
            )
            partial_plist = tmp_dir / "partial.plist"
            subprocess.run(
                [
                    actool,
                    str(xcassets),
                    "--compile",
                    str(resources_dir),
                    "--platform",
                    "macosx",
                    "--minimum-deployment-target",
                    "13.0",
                    "--app-icon",
                    "AppIcon",
                    "--output-partial-info-plist",
                    str(partial_plist),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            # Keep actool's adaptive Light+Dark Assets.car, and write default Light Mono fallback AppIcon.icns
            _build_icns_from_master(master_light, icns_target)
        else:
            _build_icns_from_master(master_light, icns_target)


def build_icns(out_icns: Path) -> None:
    """Backward-compatible entrypoint: compiles Assets.car + AppIcon.icns into out_icns.parent."""
    build_adaptive_assets(out_icns.parent, out_icns=out_icns)


if __name__ == "__main__":
    target = Path(sys.argv[1])
    mode = sys.argv[2] if len(sys.argv) > 2 else "light-mono"
    if target.suffix.lower() == ".png":
        svg_map = {
            "default": ICON_SVG_LIGHT_MONO,
            "dark": ICON_SVG_DARK_MONO,
            "light": ICON_SVG_LIGHT_MONO,
            "dark-mono": ICON_SVG_DARK_MONO,
            "light-mono": ICON_SVG_LIGHT_MONO,
            "mono": ICON_SVG_LIGHT_MONO,
            "dark-fire": ICON_SVG_DARK_FIRE,
            "light-fire": ICON_SVG_LIGHT_FIRE,
            "crimson": ICON_SVG_CRIMSON_MONO,
            "flame": ICON_SVG_FLAME_MONO,
            "status-bar": ICON_SVG_STATUS_BAR,
            "menubar": ICON_SVG_STATUS_BAR,
        }
        if mode in ("status-bar", "menubar"):
            render_master_png(target, ICON_SVG_STATUS_BAR, _STATUS_BAR_MASTER_W, _STATUS_BAR_MASTER_H)
        else:
            render_master_png(target, svg_map.get(mode, ICON_SVG_LIGHT_MONO))
    elif target.is_dir():
        build_adaptive_assets(target)
    else:
        build_icns(target)
