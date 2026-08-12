"""이미지에 고정한 MCP SDK와 기존 엔진 런타임 의존성을 검증한다."""
import importlib.metadata
import os
from pathlib import Path
import re
import sys

import pytest
from packaging.requirements import Requirement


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
    """이미지의 단일 핀 목록과 실제 설치 버전이 정확히 일치한다."""
    runtime_requirements_path = Path("/srv/requirements.txt")
    repository_requirements_path = Path(__file__).resolve().parents[1] / "requirements.txt"
    if runtime_requirements_path.is_file():
        requirements_path = runtime_requirements_path
    else:
        requirements_path = repository_requirements_path

    assert requirements_path.is_file(), (
        "/srv/requirements.txt와 저장소의 insane-api/requirements.txt를 모두 찾을 수 없습니다."
    )

    requirement_versions = {}
    for line in requirements_path.read_text(encoding="utf-8").splitlines():
        requirement = line.strip()
        if not requirement or requirement.startswith("#"):
            continue
        package_name, version = requirement.split("==", maxsplit=1)
        requirement_versions[package_name] = version

    assert requirement_versions, "requirements.txt에 고정된 패키지가 없습니다."
    for package_name, expected_version in requirement_versions.items():
        assert importlib.metadata.version(package_name) == expected_version


def test_pinned_requirements_dependency_closure():
    """핀 목록에서 실제 사용되는 전이 의존성이 목록 밖으로 새지 않는다."""
    runtime_requirements_path = Path("/srv/requirements.txt")
    repository_requirements_path = Path(__file__).resolve().parents[1] / "requirements.txt"
    requirements_path = (
        runtime_requirements_path
        if runtime_requirements_path.is_file()
        else repository_requirements_path
    )
    assert requirements_path.is_file(), "폐포 검증에 필요한 requirements.txt를 찾을 수 없습니다."

    pinned_requirements = []
    for line in requirements_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            pinned_requirements.append(Requirement(line))

    def normalize_name(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    pinned_names = {normalize_name(requirement.name) for requirement in pinned_requirements}
    active_extras = {
        normalize_name(requirement.name): set(requirement.extras)
        for requirement in pinned_requirements
    }
    packages_to_check = set(pinned_names)
    missing_names = set()

    while packages_to_check:
        package_name = packages_to_check.pop()
        extras = active_extras.get(package_name, set()) or {""}
        for requirement_text in importlib.metadata.requires(package_name) or ():
            requirement = Requirement(requirement_text)
            if requirement.marker is not None and not any(
                requirement.marker.evaluate({"extra": extra}) for extra in extras
            ):
                continue

            dependency_name = normalize_name(requirement.name)
            if dependency_name not in pinned_names:
                missing_names.add(dependency_name)
                continue

            previous_extras = active_extras.setdefault(dependency_name, set())
            new_extras = set(requirement.extras) - previous_extras
            if new_extras:
                previous_extras.update(new_extras)
                packages_to_check.add(dependency_name)

    assert not missing_names, (
        "requirements.txt의 핀된 패키지 의존성이 목록 밖으로 누락되었습니다: "
        + ", ".join(sorted(missing_names))
    )


def test_dockerfile_installs_single_requirements_list():
    """저장소에서만 Dockerfile이 단일 핀 목록을 설치하는 구조를 검증한다."""
    dockerfile_override = os.environ.get("INSANE_DOCKERFILE")
    project_root = Path(__file__).resolve().parents[2]
    dockerfile_path = (
        Path(dockerfile_override)
        if dockerfile_override
        else project_root / "insane-api" / "Dockerfile"
    )
    if not dockerfile_path.is_file():
        pytest.skip(
            "INSANE_DOCKERFILE이 지정되지 않았고 저장소의 Dockerfile도 찾을 수 없습니다."
        )

    dockerfile = dockerfile_path.read_text(encoding="utf-8")
    assert re.search(
        r"^COPY requirements\.txt /srv/requirements\.txt$", dockerfile, re.MULTILINE
    ), "Dockerfile은 requirements.txt를 소스보다 먼저 /srv에 복사해야 합니다."
    assert re.search(
        r"^RUN pip install --no-cache-dir --root-user-action=ignore -r /srv/requirements\.txt$",
        dockerfile,
        re.MULTILINE,
    ), "Dockerfile은 /srv/requirements.txt 단일 핀 목록을 설치해야 합니다."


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
