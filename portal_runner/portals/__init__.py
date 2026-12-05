from __future__ import annotations


def get_portal(name: str):
    from .github import GitHubPortal
    from .mock import MockPortal
    registry = {"github": GitHubPortal, "mock": MockPortal}
    if name not in registry:
        raise SystemExit(f"unknown portal '{name}'. Known: {', '.join(registry)}")
    return registry[name]
