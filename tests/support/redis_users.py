"""A users file of Redis as the tests read it."""

from pathlib import Path

from support.repository_root import REPOSITORY_ROOT

RULES_FILE = REPOSITORY_ROOT / "docker" / "redis" / "users.acl"


def rules_by_user(users_file: Path = RULES_FILE) -> dict[str, list[str]]:
    """The rules of each line of a users file, by default ``docker/redis/users.acl``."""
    lines = (line.split() for line in users_file.read_text().splitlines())
    return {name: rules for _keyword, name, *rules in lines}
