"""이미지에 고정한 MCP SDK와 기존 엔진 런타임 의존성을 검증한다."""
import importlib.metadata
import sys


# 검증 명령은 최신 소스를 /srv에 읽기 전용 마운트한다.
if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")


def test_mcp_importable():
    """MCP SDK를 이미지에서 임포트할 수 있다."""
    import mcp

    assert mcp is not None


def test_base_image_version():
    """베이스 이미지의 cloakbrowser 버전이 지정한 버전이다."""
    assert importlib.metadata.version("cloakbrowser") == "0.5.7"


def test_chromium_binary_present():
    """베이스 이미지에 Chromium 바이너리가 설치되어 있다."""
    import cloakbrowser

    binary_info = cloakbrowser.binary_info()
    print(f"Chromium 버전: {binary_info['version']}")
    assert binary_info["installed"] is True


def test_runtime_versions_pinned():
    """보안 경계 런타임 의존성은 이미지에 정확한 버전으로 고정된다."""
    expected_versions = {
        "mcp": "2.0.0",
        "curl_cffi": "0.15.0",
        "PyYAML": "6.0.3",
        "yt-dlp": "2026.7.4",
        "beautifulsoup4": "4.15.0",
        "pypdf": "6.14.2",
        "pytest": "8.3.5",
    }

    for package_name, expected_version in expected_versions.items():
        assert importlib.metadata.version(package_name) == expected_version


def test_engine_runtime_importable():
    """기존 엔진이 사용하는 런타임 의존성을 모두 임포트할 수 있다."""
    import bs4
    import curl_cffi
    import playwright
    import pypdf
    import yaml
    import yt_dlp

    assert all((curl_cffi, bs4, pypdf, yaml, yt_dlp, playwright))


def test_api_modules_importable():
    """워크트리에 마운트한 API 모듈이 이미지 런타임에서 임포트된다."""
    import cdp_bridge
    import cloak_executor
    import server

    assert all((server, cloak_executor, cdp_bridge))
