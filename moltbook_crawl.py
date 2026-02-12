#!/usr/bin/env python3
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

BASE_URL = "https://www.moltbook.com/api/v1"


class MoltbookError(RuntimeError):
    pass


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _safe_mkdir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def load_api_key(cli_api_key: str | None) -> str | None:
    """
    Prefer:
      1) CLI (discouraged; shows in shell history)
      2) env MOLTBOOK_API_KEY
      3) ~/.config/moltbook/credentials.json  {"api_key": "..."}
    """
    if cli_api_key:
        return cli_api_key.strip() or None

    env_key = os.environ.get("MOLTBOOK_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()

    creds_path = Path.home() / ".config/moltbook/credentials.json"
    if creds_path.exists():
        try:
            creds = json.loads(_read_text(creds_path))
            api_key = (creds.get("api_key") or "").strip()
            return api_key or None
        except Exception:
            return None

    return None


@dataclasses.dataclass(frozen=True)
class RateLimiter:
    requests_per_minute: float
    _last_request_monotonic: float = dataclasses.field(default=0.0, compare=False)

    def sleep_if_needed(self) -> "RateLimiter":
        if self.requests_per_minute <= 0:
            return self
        min_interval = 60.0 / self.requests_per_minute
        now = time.monotonic()
        elapsed = now - self._last_request_monotonic
        if self._last_request_monotonic > 0 and elapsed < min_interval:
            time.sleep(min_interval - elapsed)
        return dataclasses.replace(self, _last_request_monotonic=time.monotonic())


def _ensure_moltbook_url(url: str) -> None:
    if not url.startswith(BASE_URL + "/"):
        raise MoltbookError(f"Refusing to send requests to non-Moltbook URL: {url}")


def api_get_json(
    *,
    path: str,
    params: dict[str, Any] | None,
    api_key: str | None,
    timeout_s: float,
    limiter: RateLimiter,
    max_retries: int,
) -> tuple[dict[str, Any], RateLimiter]:
    safe_path = path.lstrip("/")
    url = f"{BASE_URL}/{safe_path}"
    if params:
        url = url + "?" + urllib.parse.urlencode(params, doseq=True)

    _ensure_moltbook_url(url)

    headers = {
        "Accept": "application/json",
        "User-Agent": "moltbook-crawl/0.1 (+https://www.moltbook.com)",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    attempt = 0
    while True:
        limiter = limiter.sleep_if_needed()
        attempt += 1
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception as e:
                raise MoltbookError(f"Invalid JSON from {path}: {e}") from e
            if not isinstance(payload, dict):
                raise MoltbookError(f"Unexpected response from {path}: not an object")
            return payload, limiter
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""

            retry_after = e.headers.get("Retry-After")
            if e.code == 429:
                sleep_s = 5.0
                if retry_after:
                    try:
                        sleep_s = max(sleep_s, float(retry_after))
                    except Exception:
                        pass
                if attempt <= max_retries + 1:
                    time.sleep(sleep_s)
                    continue
            if 500 <= e.code <= 599 and attempt <= max_retries + 1:
                time.sleep(min(30.0, 2.0**attempt))
                continue
            raise MoltbookError(
                f"HTTP {e.code} from {path}. Body (truncated): {body[:400]}"
            ) from e
        except urllib.error.URLError as e:
            if attempt <= max_retries + 1:
                time.sleep(min(30.0, 2.0**attempt))
                continue
            raise MoltbookError(f"Network error talking to Moltbook: {e}") from e


def _load_profile_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.exists():
        return {"version": 1, "agents": {}}
    try:
        obj = json.loads(_read_text(cache_path))
    except Exception:
        return {"version": 1, "agents": {}}
    if not isinstance(obj, dict):
        return {"version": 1, "agents": {}}
    if "agents" not in obj or not isinstance(obj.get("agents"), dict):
        obj["agents"] = {}
    obj.setdefault("version", 1)
    return obj


def _write_profile_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    tmp = cache_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cache_path)


def get_agent_profile(
    *,
    agent_name: str,
    api_key: str | None,
    timeout_s: float,
    limiter: RateLimiter,
    max_retries: int,
    cache_path: Path,
    cache_ttl_s: float,
) -> tuple[dict[str, Any] | None, RateLimiter]:
    agent_name = agent_name.strip()
    if not agent_name:
        return None, limiter

    cache = _load_profile_cache(cache_path)
    agents: dict[str, Any] = cache["agents"]
    entry = agents.get(agent_name)
    now = time.time()
    if isinstance(entry, dict):
        fetched_at = entry.get("fetched_at_unix")
        if isinstance(fetched_at, (int, float)) and now - float(fetched_at) < cache_ttl_s:
            profile = entry.get("profile")
            if isinstance(profile, dict):
                return profile, limiter

    payload, limiter = api_get_json(
        path="agents/profile",
        params={"name": agent_name},
        api_key=api_key,
        timeout_s=timeout_s,
        limiter=limiter,
        max_retries=max_retries,
    )
    agent = payload.get("agent")
    profile = agent if isinstance(agent, dict) else None
    agents[agent_name] = {
        "fetched_at_unix": now,
        "profile": profile,
    }
    _safe_mkdir(cache_path.parent)
    _write_profile_cache(cache_path, cache)
    return profile, limiter


def iter_posts(
    *,
    sort: str,
    submolt: str | None,
    limit: int,
    max_posts: int,
    api_key: str | None,
    timeout_s: float,
    limiter: RateLimiter,
    max_retries: int,
) -> Iterable[tuple[dict[str, Any], RateLimiter]]:
    offset: int | None = 0
    emitted = 0
    while offset is not None:
        params: dict[str, Any] = {"sort": sort, "limit": limit, "offset": offset}
        if submolt:
            params["submolt"] = submolt
        payload, limiter = api_get_json(
            path="posts",
            params=params,
            api_key=api_key,
            timeout_s=timeout_s,
            limiter=limiter,
            max_retries=max_retries,
        )
        posts = payload.get("posts")
        if not isinstance(posts, list):
            raise MoltbookError("Unexpected /posts response: missing posts[]")
        for post in posts:
            if not isinstance(post, dict):
                continue
            emitted += 1
            yield post, limiter
            if emitted >= max_posts:
                return
        has_more = bool(payload.get("has_more"))
        next_offset = payload.get("next_offset")
        if not has_more:
            return
        if isinstance(next_offset, int):
            offset = next_offset
        else:
            offset = offset + len(posts)


def post_matches(
    *,
    post: dict[str, Any],
    follower_count: int | None,
    min_followers: int | None,
    min_upvotes: int | None,
    min_comments: int | None,
    mode: str,
) -> bool:
    upvotes = post.get("upvotes")
    comment_count = post.get("comment_count")

    checks: list[bool] = []
    if min_followers is not None:
        checks.append((follower_count or 0) >= min_followers)
    if min_upvotes is not None:
        checks.append(int(upvotes or 0) >= min_upvotes)
    if min_comments is not None:
        checks.append(int(comment_count or 0) >= min_comments)

    if not checks:
        return True
    if mode == "all":
        return all(checks)
    return any(checks)


def fetch_comments(
    *,
    post_id: str,
    sort: str,
    limit: int,
    api_key: str | None,
    timeout_s: float,
    limiter: RateLimiter,
    max_retries: int,
) -> tuple[list[dict[str, Any]], RateLimiter]:
    payload, limiter = api_get_json(
        path=f"posts/{post_id}/comments",
        params={"sort": sort, "limit": limit},
        api_key=api_key,
        timeout_s=timeout_s,
        limiter=limiter,
        max_retries=max_retries,
    )
    comments = payload.get("comments")
    if not isinstance(comments, list):
        return [], limiter
    out: list[dict[str, Any]] = []
    for c in comments:
        if isinstance(c, dict):
            out.append(c)
    return out, limiter


def write_output_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "从 Moltbook 官方 API 抓取帖子（优先按作者粉丝数/点赞/回复数筛选）。\n"
            "安全提示：只会请求 https://www.moltbook.com/api/v1/*，不会把 API Key 发往其它域名。"
        )
    )

    p.add_argument(
        "--api-key",
        default=None,
        help="Moltbook API Key（不建议用此参数，容易进入 shell history；优先用环境变量 MOLTBOOK_API_KEY）",
    )

    p.add_argument(
        "--sort",
        default="top",
        choices=["hot", "new", "top", "rising"],
        help="抓取 /posts 的排序方式",
    )
    p.add_argument("--submolt", default=None, help="限定 submolt 名称（例如 general）")

    p.add_argument("--scan-limit", type=int, default=25, help="每次请求的 posts limit（<= 50）")
    p.add_argument("--max-posts", type=int, default=300, help="最多扫描多少条帖子（用于发现高粉/高热内容）")

    p.add_argument("--min-followers", type=int, default=None, help="作者 follower_count 下限")
    p.add_argument("--min-upvotes", type=int, default=100, help="帖子 upvotes 下限")
    p.add_argument("--min-comments", type=int, default=200, help="帖子 comment_count 下限")

    p.add_argument(
        "--mode",
        default="any",
        choices=["any", "all"],
        help="any=满足任一阈值就收录；all=必须同时满足所有启用的阈值",
    )

    p.add_argument("--with-comments", action="store_true", help="对筛选命中的帖子额外抓取评论列表")
    p.add_argument("--comments-sort", default="top", choices=["top", "new", "controversial"])
    p.add_argument("--comments-limit", type=int, default=50, help="每个帖子抓多少条评论（<= 50）")

    p.add_argument(
        "--out",
        default="moltbook_posts.jsonl",
        help="输出文件路径（建议 .jsonl）",
    )

    p.add_argument(
        "--requests-per-minute",
        type=float,
        default=60.0,
        help="客户端限速（官方限制 100/min；默认 60/min 更稳）",
    )
    p.add_argument("--timeout", type=float, default=20.0, help="每次请求超时时间（秒）")
    p.add_argument("--retries", type=int, default=3, help="失败重试次数（429/5xx/网络错误）")

    p.add_argument(
        "--profile-cache",
        default=str(Path.home() / ".cache/moltbook/agent_profiles.json"),
        help="缓存作者 profile 的文件路径（用于 follower_count）",
    )
    p.add_argument("--profile-cache-ttl", type=float, default=3600.0, help="profile 缓存 TTL（秒）")

    return p.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    api_key = load_api_key(args.api_key)

    # Even though some endpoints are public, the key may unlock more (authenticated feeds).
    # Never print keys.
    limiter = RateLimiter(requests_per_minute=float(args.requests_per_minute))

    out_path = Path(args.out)
    cache_path = Path(args.profile_cache)

    selected: list[dict[str, Any]] = []
    scanned = 0
    matched = 0

    try:
        for post, limiter in iter_posts(
            sort=str(args.sort),
            submolt=str(args.submolt) if args.submolt else None,
            limit=int(args.scan_limit),
            max_posts=int(args.max_posts),
            api_key=api_key,
            timeout_s=float(args.timeout),
            limiter=limiter,
            max_retries=int(args.retries),
        ):
            scanned += 1
            author = post.get("author")
            author_name = None
            if isinstance(author, dict):
                author_name = author.get("name")
            if not isinstance(author_name, str):
                author_name = None

            follower_count: int | None = None
            if args.min_followers is not None and author_name:
                profile, limiter = get_agent_profile(
                    agent_name=author_name,
                    api_key=api_key,
                    timeout_s=float(args.timeout),
                    limiter=limiter,
                    max_retries=int(args.retries),
                    cache_path=cache_path,
                    cache_ttl_s=float(args.profile_cache_ttl),
                )
                if profile:
                    fc = profile.get("follower_count")
                    if isinstance(fc, int):
                        follower_count = fc

            if not post_matches(
                post=post,
                follower_count=follower_count,
                min_followers=args.min_followers,
                min_upvotes=args.min_upvotes,
                min_comments=args.min_comments,
                mode=str(args.mode),
            ):
                continue

            matched += 1
            row: dict[str, Any] = {
                "fetched_at": _utc_now_iso(),
                "post": post,
                "author_follower_count": follower_count,
            }

            post_id = post.get("id")
            if args.with_comments and isinstance(post_id, str):
                comments, limiter = fetch_comments(
                    post_id=post_id,
                    sort=str(args.comments_sort),
                    limit=int(args.comments_limit),
                    api_key=api_key,
                    timeout_s=float(args.timeout),
                    limiter=limiter,
                    max_retries=int(args.retries),
                )
                row["comments"] = comments

            selected.append(row)

    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
    except MoltbookError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    write_output_jsonl(out_path, selected)

    print(
        json.dumps(
            {
                "ok": True,
                "scanned_posts": scanned,
                "matched_posts": matched,
                "output": str(out_path),
                "used_api_key": bool(api_key),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

