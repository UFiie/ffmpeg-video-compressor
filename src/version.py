# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""应用单一版本源与项目仓库常量。"""

from __future__ import annotations

APP_NAME = "VideoCompressor"
APP_DISPLAY_NAME = "Video Compressor"
APP_VERSION = "1.13"
APP_TAG = f"v{APP_VERSION}"

GITHUB_REPO = "UFiie/ffmpeg-video-compressor"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_REPO}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
