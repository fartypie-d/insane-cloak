"""실제 브라우저 테스트가 프로덕션과 같은 CDP 프록시 경로를 쓰게 한다."""
from __future__ import annotations

import mcp_server
from session import SessionRegistry


def guarded_registry(base_cdp_url: str, **kwargs) -> SessionRegistry:
    """내부 SOCKS 가드가 부착된 CDP URL로 실제 세션 레지스트리를 만든다."""
    return SessionRegistry(cdp_url=mcp_server.session_cdp_url(base_cdp_url), **kwargs)
