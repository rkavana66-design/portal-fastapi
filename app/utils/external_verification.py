"""
Verifies a student's external profile links.

- GitHub: checked against GitHub's public API (the account must exist and be a
  personal account).
- LeetCode: checked against LeetCode's public profile data (an unofficial
  endpoint, so it can change or block requests).
- LinkedIn: only the link format can be checked. Ownership cannot be proven
  without "Sign in with LinkedIn" (OAuth), so it stays "self_reported".
- Portfolio: the link must be well formed and the site must load. Requests to
  private / internal addresses are blocked. Ownership is "self_reported".
"""

import ipaddress
import os
import re
import socket
from typing import Optional
from urllib.parse import urlparse, urljoin

try:
    import httpx
    HAS_HTTPX = True
except Exception:
    HAS_HTTPX = False

REQUEST_TIMEOUT = 8  # seconds — never let a slow external site hang a request
USER_AGENT = "placement-portal-verification"
MAX_BODY_BYTES = 300_000
MAX_REDIRECTS = 3


# ---------- shared helpers ----------
def _normalize_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    return url


def _parse(url: Optional[str]):
    try:
        parsed = urlparse(_normalize_url(url) or "")
    except Exception:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return parsed


def _is_well_formed_url(url: str) -> bool:
    return _parse(url) is not None


def _host_matches(host: Optional[str], domain: str) -> bool:
    host = (host or "").lower()
    return host == domain or host.endswith("." + domain)


def _path_segments(parsed) -> list:
    return [s for s in parsed.path.split("/") if s]


def _name_parts(name: Optional[str]) -> list:
    return [p for p in re.sub(r"[^a-zA-Z ]", "", (name or "").lower()).split() if len(p) > 1]


def _names_match(account_name: Optional[str], other_name: Optional[str]) -> Optional[bool]:
    wanted = _name_parts(account_name)
    other = " ".join(_name_parts(other_name))
    if not wanted or not other:
        return None
    return all(part in other for part in wanted)


# ---------- a) GitHub ----------
_GITHUB_USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_GITHUB_RESERVED = {
    "orgs", "settings", "features", "topics", "marketplace", "sponsors", "about",
    "pricing", "login", "join", "explore", "notifications", "issues", "pulls",
    "search", "apps", "enterprise", "collections", "trending", "events", "new",
}


def _parse_github_username(url: str) -> Optional[str]:
    parsed = _parse(url)
    if parsed is None or not _host_matches(parsed.hostname, "github.com"):
        return None
    segments = _path_segments(parsed)
    if not segments:
        return None
    name = segments[0]
    if name.lower() in _GITHUB_RESERVED or not _GITHUB_USERNAME_RE.match(name):
        return None
    return name


def verify_github_profile(
    github_url: Optional[str],
    account_name: Optional[str] = None,
    verification_code: Optional[str] = None,
) -> dict:
    """
    github_verified is True only if the account exists and is a personal account.
    github_name_matches compares the GitHub profile name with account_name (if given).
    github_ownership_proven is True only if verification_code appears in the GitHub bio.
    """
    result = {
        "github_verified": False,
        "github_username": None,
        "github_public_repos": None,
        "github_name_matches": None,
        "github_ownership_proven": False,
        "github_error": None,
    }
    if not github_url:
        return result

    username = _parse_github_username(github_url)
    if not username:
        result["github_error"] = "That is not a valid GitHub profile link."
        return result

    if not HAS_HTTPX:
        print("[EXTERNAL_VERIFICATION] 'httpx' library not available — cannot call GitHub API.")
        result["github_error"] = "The server cannot reach GitHub right now."
        return result

    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"  # raises the rate limit from 60 to 5000 per hour

    try:
        resp = httpx.get(
            f"https://api.github.com/users/{username}",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
    except Exception as e:
        print(f"[EXTERNAL_VERIFICATION] GitHub check failed: {e}")
        result["github_error"] = "Could not reach GitHub. Try again later."
        return result

    if resp.status_code == 200:
        data = resp.json()
        if data.get("type") != "User":
            result["github_error"] = "That link is an organization, not a personal account."
            return result
        result["github_verified"] = True
        result["github_username"] = data.get("login") or username
        result["github_public_repos"] = data.get("public_repos")
        result["github_name_matches"] = _names_match(account_name, data.get("name"))
        if verification_code:
            result["github_ownership_proven"] = verification_code in (data.get("bio") or "")
    elif resp.status_code == 404:
        result["github_error"] = "No GitHub account with that name."
    elif resp.status_code in (403, 429):
        print(f"[EXTERNAL_VERIFICATION] GitHub rate limit hit (HTTP {resp.status_code}).")
        result["github_error"] = "GitHub is limiting requests right now. Try again later."
    else:
        print(f"[EXTERNAL_VERIFICATION] GitHub API returned {resp.status_code} for '{username}'.")
        result["github_error"] = f"GitHub answered with an error (HTTP {resp.status_code})."

    return result


# ---------- b) LeetCode ----------
_LEETCODE_USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
_LEETCODE_RESERVED = {
    "problems", "contest", "explore", "discuss", "study-plan", "studyplan", "tag",
    "company", "assessment", "interview", "store", "subscribe", "accounts",
    "problemset", "list", "submissions", "playground", "premium",
}

_LEETCODE_QUERY = """
query userPublicProfile($username: String!) {
  matchedUser(username: $username) {
    username
    submitStatsGlobal { acSubmissionNum { difficulty count } }
  }
  userContestRanking(username: $username) { rating }
}
"""


def _parse_leetcode_username(url: str) -> Optional[str]:
    parsed = _parse(url)
    if parsed is None or not _host_matches(parsed.hostname, "leetcode.com"):
        return None
    segments = _path_segments(parsed)
    if not segments:
        return None
    if segments[0].lower() == "u":
        if len(segments) < 2:
            return None
        name = segments[1]
    else:
        name = segments[0]
    if name.lower() in _LEETCODE_RESERVED or not _LEETCODE_USERNAME_RE.match(name):
        return None
    return name


def verify_leetcode_profile(leetcode_url: Optional[str]) -> dict:
    """
    leetcode_verified is True only if LeetCode confirms that the account exists.
    This uses LeetCode's unofficial public endpoint, so it can break or be
    rate limited; in that case the profile is reported as NOT verified.
    """
    result = {
        "leetcode_verified": False,
        "leetcode_username": None,
        "leetcode_rating": None,
        "leetcode_solved": None,
        "leetcode_error": None,
    }
    if not leetcode_url:
        return result

    username = _parse_leetcode_username(leetcode_url)
    if not username:
        result["leetcode_error"] = "That is not a valid LeetCode profile link."
        return result

    if not HAS_HTTPX:
        print("[EXTERNAL_VERIFICATION] 'httpx' library not available — cannot call LeetCode.")
        result["leetcode_error"] = "The server cannot reach LeetCode right now."
        return result

    try:
        resp = httpx.post(
            "https://leetcode.com/graphql",
            json={"query": _LEETCODE_QUERY, "variables": {"username": username}},
            headers={
                "Content-Type": "application/json",
                "Referer": f"https://leetcode.com/u/{username}/",
                "User-Agent": "Mozilla/5.0 (compatible; placement-portal-verification)",
            },
            timeout=REQUEST_TIMEOUT,
        )
    except Exception as e:
        print(f"[EXTERNAL_VERIFICATION] LeetCode check failed: {e}")
        result["leetcode_error"] = "Could not reach LeetCode. Try again later."
        return result

    if resp.status_code != 200:
        print(f"[EXTERNAL_VERIFICATION] LeetCode answered HTTP {resp.status_code}.")
        result["leetcode_error"] = f"LeetCode did not answer (HTTP {resp.status_code}). Try again later."
        return result

    try:
        data = (resp.json() or {}).get("data") or {}
    except Exception:
        result["leetcode_error"] = "LeetCode sent an answer we could not read."
        return result

    matched = data.get("matchedUser")
    if not matched:
        result["leetcode_error"] = "No LeetCode account with that name."
        return result

    result["leetcode_verified"] = True
    result["leetcode_username"] = matched.get("username") or username

    ranking = data.get("userContestRanking") or {}
    rating = ranking.get("rating")
    if rating is not None:
        try:
            result["leetcode_rating"] = int(round(float(rating)))
        except (TypeError, ValueError):
            pass

    try:
        for item in (matched.get("submitStatsGlobal") or {}).get("acSubmissionNum") or []:
            if item.get("difficulty") == "All":
                result["leetcode_solved"] = item.get("count")
                break
    except Exception:
        pass

    return result


# ---------- c) LinkedIn ----------
def verify_linkedin_profile(linkedin_url: Optional[str]) -> dict:
    """Only the link format is checked. Ownership cannot be proven without OAuth."""
    result = {"linkedin_verified": "self_reported", "linkedin_url": None}
    parsed = _parse(linkedin_url) if linkedin_url else None
    if parsed is None or not _host_matches(parsed.hostname, "linkedin.com"):
        return result
    segments = _path_segments(parsed)
    if len(segments) >= 2 and segments[0].lower() in ("in", "pub"):
        result["linkedin_url"] = _normalize_url(linkedin_url)
    return result


# ---------- d) Portfolio ----------
def _host_is_public(host: str, port: int) -> bool:
    """False if the host resolves to a private, loopback or otherwise internal address."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified):
            return False
    return True


def _safe_fetch_status(url: str) -> Optional[int]:
    """
    Returns the final HTTP status code, or None if the site could not be checked.
    Follows a few redirects, and refuses to connect to private/internal addresses.
    """
    if not HAS_HTTPX:
        return None

    current = _normalize_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        try:
            parsed = _parse(current)
            if parsed is None:
                return None
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if port not in (80, 443):
                return None
            if not _host_is_public(parsed.hostname, port):
                return None

            with httpx.stream(
                "GET", current,
                headers={"User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
            ) as resp:
                status = resp.status_code
                if status in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        return status
                    current = urljoin(current, location)
                    continue
                read = 0
                for chunk in resp.iter_bytes():
                    read += len(chunk)
                    if read >= MAX_BODY_BYTES:
                        break
                return status
        except Exception as e:
            print(f"[EXTERNAL_VERIFICATION] Portfolio check failed: {e}")
            return None
    return None

def verify_portfolio_url(portfolio_url: Optional[str]) -> dict:
    """The link must be well formed; portfolio_reachable says whether the site loads."""
    result = {"portfolio_verified": "self_reported", "portfolio_url": None, "portfolio_reachable": None}
    if portfolio_url and _is_well_formed_url(portfolio_url):
        normalized = _normalize_url(portfolio_url)
        result["portfolio_url"] = normalized
        status = _safe_fetch_status(normalized)
        result["portfolio_reachable"] = None if status is None else (200 <= status < 400)
    return result

