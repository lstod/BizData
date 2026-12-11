"""AC-1: server/signer.py mints the Format's token with the standard library and nothing else.

The token is ``v1.<kid>.<sub>.<exp>.<tag>``, split on dots by a single-quoted SQL body, so the
signer has to refuse any kid or sub that could carry a dot, or anything else outside
``[A-Za-z0-9_-]``. The tag is checked here by recomputing it independently, with ``hmac`` over
the body's ASCII bytes; that Postgres's pgcrypto arrives at the same tag is
test_caller_token.py's job. Needs no database.

Ceval imports BizData into its own virtualenv and the Lambda's requirements do not change, so
the import check runs in a fresh interpreter: importing server.signer must not pull in the MCP
SDK or psycopg, even indirectly.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from conftest import REPO_ROOT, sign
from server import signer

KEY = bytes(range(32))
NOW = 1_797_016_117


def test_shape_and_tag():
    """AC-1: v1.<kid>.<sub>.<exp>.<tag>, exp = now + ttl, a 43-character base64url tag
    without padding, and that tag is HMAC-SHA256 of the body under the key."""
    token = signer.mint("person-7", key=KEY, kid="k1", ttl=60, now=NOW)
    version, kid, sub, exp, tag = token.split(".")
    assert (version, kid, sub, exp) == ("v1", "k1", "person-7", str(NOW + 60))
    assert len(tag) == 43 and "=" not in tag
    assert set(tag) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert token == sign(f"v1.k1.person-7.{NOW + 60}", KEY)


def test_tag_depends_on_every_part_and_the_key():
    """AC-1: changing the key, kid, sub or expiry changes the tag."""
    base = signer.mint("person-7", key=KEY, kid="k1", now=NOW).rsplit(".", 1)[1]
    variants = [
        signer.mint("person-7", key=bytes(range(1, 33)), kid="k1", now=NOW),
        signer.mint("person-7", key=KEY, kid="k2", now=NOW),
        signer.mint("person-8", key=KEY, kid="k1", now=NOW),
        signer.mint("person-7", key=KEY, kid="k1", now=NOW + 1),
    ]
    assert base not in {v.rsplit(".", 1)[1] for v in variants}


def test_default_lifetime_is_sixty_seconds():
    """The Format's default lifetime: 60 s, and the signer will not mint past Postgres's
    300 s ceiling."""
    assert signer.mint("a", key=KEY, kid="k", now=NOW).split(".")[3] == str(NOW + 60)
    assert signer.mint("a", key=KEY, kid="k", ttl=300, now=NOW).split(".")[3] == str(NOW + 300)
    for ttl in (0, -1, 301):
        with pytest.raises(ValueError):
            signer.mint("a", key=KEY, kid="k", ttl=ttl, now=NOW)


@pytest.mark.parametrize("sub", ["", "person.7", "person 7", "person/7", "pérson", "a" * 129, "x\n"])
def test_refuses_a_sub_outside_the_alphabet(sub):
    """AC-1: a sub that is empty, too long, or has anything outside [A-Za-z0-9_-] is
    refused, so a dot can only ever be a separator."""
    with pytest.raises(ValueError, match="sub"):
        signer.mint(sub, key=KEY, kid="k1", now=NOW)


@pytest.mark.parametrize("kid", ["", "k.1", "k 1", "k:1", "a" * 33])
def test_refuses_a_kid_outside_the_alphabet(kid):
    """AC-1: the same for the kid, which is at most 32 characters."""
    with pytest.raises(ValueError, match="kid"):
        signer.mint("person-7", key=KEY, kid=kid, now=NOW)


def test_accepts_the_longest_parts_and_a_cognito_sub():
    """AC-1: the bounds are inclusive, and a Cognito sub (a UUID) fits."""
    signer.mint("a" * 128, key=KEY, kid="b" * 32, now=NOW)
    signer.mint("6c1e0a52-9d3f-4b8e-a1f0-2b7c9e4d5a61", key=KEY, kid="prod-2026_12", now=NOW)


def test_refuses_a_short_key():
    """The key table refuses a secret under 32 bytes; so does the signer."""
    with pytest.raises(ValueError, match="key"):
        signer.mint("person-7", key=KEY[:31], kid="k1", now=NOW)


def test_dev_token_with_auth_off(monkeypatch):
    """AC-1: dev_token signs with the dev key under kid dev."""
    monkeypatch.delenv("BIZDATA_AUTH", raising=False)
    token = signer.dev_token("bizdata-checks")
    body = token.rsplit(".", 1)[0]
    assert body.startswith(f"v1.{signer.DEV_KID}.bizdata-checks.")
    assert token == sign(body, signer.DEV_KEY)
    assert len(signer.DEV_KEY) == 32


def test_dev_token_refuses_with_auth_on(monkeypatch):
    """AC-1: with auth on, dev_token raises rather than mint."""
    monkeypatch.setenv("BIZDATA_AUTH", "1")
    with pytest.raises(RuntimeError, match="BIZDATA_AUTH"):
        signer.dev_token("bizdata-checks")


def test_standard_library_only():
    """AC-1: in a fresh interpreter, importing server.signer loads neither the MCP SDK nor
    psycopg (nor anything else from site-packages)."""
    probe = (
        "import sys, sysconfig\n"
        "before = set(sys.modules)\n"
        "import server.signer\n"
        "site = sysconfig.get_paths()['purelib']\n"
        "loaded = sorted(n for n in set(sys.modules) - before\n"
        "                if (getattr(sys.modules[n], '__file__', None) or '').startswith(site))\n"
        "print('mcp' in sys.modules, 'psycopg' in sys.modules, loaded)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip() == "False False []", result.stdout
