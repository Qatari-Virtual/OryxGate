"""Server-rendered pages. No JavaScript; every dynamic value is escaped."""

from html import escape

LOGO_URL = "https://i.imgur.com/LR6wanO.png"

STYLE = """
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:1.25rem;background:linear-gradient(160deg,#431022,#5c162d) fixed;color:#241f31;font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{width:100%;max-width:25rem;background:#fff;border-radius:20px;padding:2.25rem 2rem;box-shadow:0 20px 50px rgba(0,0,0,.3)}
header{text-align:center;margin-bottom:1.75rem}
header img{display:block;margin:0 auto 1rem;max-width:13rem;max-height:5rem;width:auto;height:auto}
h1{margin:0;font-size:1.3rem;color:#5c162d}
header p{margin:.25rem 0 0;color:#5f5a66}
label{display:block;font-size:.875rem;font-weight:600;margin-bottom:.35rem}
input{width:100%;margin-bottom:1.1rem;padding:.75rem .9rem;font:inherit;color:inherit;background:#f7f4f6;border:1px solid #e2d8dd;border-radius:12px}
input:focus{background:#fff;border-color:#7b2342;outline:3px solid rgba(123,35,66,.2)}
button{width:100%;margin-top:.35rem;padding:.8rem;font:inherit;font-weight:600;color:#fff;background:linear-gradient(160deg,#431022,#651a33);border:0;border-radius:999px;cursor:pointer}
button:hover{filter:brightness(1.2)}
button:focus-visible{outline:3px solid rgba(123,35,66,.45);outline-offset:2px}
.error{padding:.65rem .85rem;margin-bottom:1.1rem;font-size:.9rem;color:#8a1230;background:#fdecef;border:1px solid #f3c2cc;border-radius:12px}
"""


def _page(title: str, subtitle: str, body: str) -> str:
    """Wrap page content. `subtitle` is plain text; `body` is trusted markup."""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)} · Qatari Virtual</title><style>{STYLE}</style></head>"
        f'<body><main><header><img src="{LOGO_URL}" alt="Qatari Virtual">'
        f"<h1>{escape(title)}</h1><p>{escape(subtitle)}</p></header>{body}</main></body></html>"
    )


def _hidden(values: dict[str, str]) -> str:
    return "".join(
        f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">' for k, v in values.items()
    )


def login_page(*, csrf: str, next_url: str, app_name: str, email: str = "", error: str = "") -> str:
    alert = f'<div class="error" role="alert">{escape(error)}</div>' if error else ""
    return _page(
        "Sign in",
        f"Continue to {app_name}",
        f'{alert}<form method="post" action="/login">'
        f"{_hidden({'csrf_token': csrf, 'next': next_url})}"
        '<label for="email">Email</label>'
        f'<input id="email" name="email" type="email" autocomplete="username" required value="{escape(email)}">'
        '<label for="password">Password</label>'
        '<input id="password" name="password" type="password" autocomplete="current-password" required>'
        '<button type="submit">Sign in</button></form>',
    )


def account_page(*, csrf: str, callsign: str, name: str) -> str:
    return _page(
        "Signed in",
        f"{name} ({callsign})",
        f'<form method="post" action="/logout">{_hidden({"csrf_token": csrf})}'
        '<button type="submit">Sign out</button></form>',
    )


def logout_page(values: dict[str, str]) -> str:
    return _page(
        "Sign out?",
        "This ends your Qatari Virtual sign-in on this browser.",
        f'<form method="post" action="/logout">{_hidden(values)}'
        '<button type="submit">Sign out</button></form>',
    )


def message_page(title: str, message: str) -> str:
    return _page(title, message, "")
