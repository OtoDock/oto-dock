"""Who may keep an answer, read through the install's own address: a gateway in front of it may change headers."""
from __future__ import annotations

from lib.scenario import check, scenario


def _rule(http, path: str) -> tuple[int, str]:
    status, _body, headers = http.raw("GET", path)
    return status, next((v for k, v in headers.items() if k.lower() == "cache-control"), "")


@scenario("claim-answers-say-private", layer="claims", needs=("wizard",),
          about="Every answer but the dashboard's own files says that no shared cache may keep it.")
def answers_say_private(ctx, broken: bool = False):
    """Data, pages, a link that is not there and addresses with nothing behind them say ``private``.
    A wake word file keeps its year and a file of the app kit its own rule.
    Broken: a file of the dashboard stands in for a person's."""
    owner = ctx.owner
    paths = ["/kws-assets/encoder/tokens.txt"] if broken else [
        "/", "/health", "/auth/me", "/v1/agents", f"/v1/agents/{ctx.agent}/files", "/v1/media/none.png",
        "/s/none", "/s/none/media/x.png", "/v1/none.png", "/assets/none.js"]
    for path in paths:
        status, rule = _rule(owner, path)
        words = [w.strip() for w in rule.split(",")]
        check("private" in words and "public" not in words, f"GET {path} ({status}) says {rule!r}")
    status, rule = _rule(owner, "/kws-assets/encoder/tokens.txt")
    check(status == 200 and "immutable" in rule and "private" not in rule, f"the engine's file says {rule!r}")
    status, rule = _rule(owner, "/ui-kit/otodock-tokens.css")
    check(status == 200 and rule.strip().lower() == "no-cache", f"the kit's file says {rule!r}")
