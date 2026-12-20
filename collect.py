"""Read Instagram Insights, archive weekly data and build the static dashboard."""
import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, time as clock, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
ZONE = ZoneInfo("America/Sao_Paulo")
DAY = timedelta(days=1)
WEEK = 7 * DAY
CHECK_START = date(2026, 12, 8)
METRICS = {
    "views": "views",
    "reach": "reach",
    "total_interactions": "interactions",
    "comments": "comments",
    "profile_links_taps": "profile_button_taps",
}


class GraphError(Exception):
    def __init__(self, status, code=None):
        super().__init__(f"HTTP {status}, código Meta {code or 'indisponível'}")
        self.status = status
        self.code = code


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Graph:
    def __init__(self, token, version):
        self.token = token
        self.version = version
        self.opener = build_opener(NoRedirect())
        self.missing = set()

    def get(self, path, **params):
        url = f"https://graph.facebook.com/{self.version}/{path}"
        if params:
            url += "?" + urlencode(params)

        request = Request(
            url,
            headers={"Authorization": f"Bearer {self.token}"},
        )

        for attempt in range(3):
            try:
                with self.opener.open(request, timeout=25) as response:
                    payload = json.load(response)

                if "error" in payload:
                    raise GraphError(400, payload["error"].get("code"))

                return payload

            except HTTPError as error:
                try:
                    code = json.load(error).get("error", {}).get("code")
                except (ValueError, OSError):
                    code = None

                if attempt == 2 or (
                    error.code not in {429, 500, 502, 503, 504}
                    and code not in {4, 17, 32, 613, 80002}
                ):
                    raise GraphError(error.code, code) from None

            except (URLError, TimeoutError):
                if attempt == 2:
                    raise RuntimeError(
                        "Falha de conexão com a API da Meta."
                    ) from None

            time.sleep(2 ** attempt)

    def pages(self, path, **params):
        cursors = set()

        while True:
            payload = self.get(path, **params)
            yield payload["data"]

            paging = payload.get("paging", {})
            if not paging.get("next"):
                return

            after = paging.get("cursors", {}).get("after")
            if not after or after in cursors:
                raise RuntimeError("A Meta retornou uma paginação incompleta.")

            cursors.add(after)
            params["after"] = after

    def insights(self, node, names, *, context, **params):
        try:
            return self.get(
                f"{node}/insights",
                metric=",".join(names),
                **params,
            )["data"]

        except GraphError as error:
            if error.code not in {10, 100, 200, 3006}:
                raise

            if len(names) == 1:
                self.missing.add((context, names[0], error.code))
                return []

        return [
            item
            for name in names
            for item in self.insights(
                node,
                [name],
                context=context,
                **params,
            )
        ]


def integer(value):
    return value if type(value) is int else None


def insights_total(item, media=False):
    value = integer(item.get("total_value", {}).get("value"))

    if value is None and media and len(item.get("values", [])) == 1:
        value = integer(item["values"][0].get("value"))

    return value


def breakdown(item):
    result = {}

    for group in item.get("total_value", {}).get("breakdowns", []):
        for entry in group.get("results", []):
            values = entry.get("dimension_values", [])
            value = integer(entry.get("value"))

            if len(values) == 1 and value is not None:
                result[values[0]] = value

    return result


def midnight(day):
    return datetime.combine(day, clock.min, ZONE)


def account_metrics(graph, account, start, stop):
    params = {
        "period": "day",
        "metric_type": "total_value",
        "since": int(midnight(start).timestamp()),
        "until": int(midnight(stop).timestamp()) - 1,
    }

    metrics = {}
    probes = {}

    for item in graph.insights(
        account,
        list(METRICS),
        context="conta",
        **params,
    ):
        name = item["name"]

        if name in METRICS:
            value = insights_total(item)
            if value is not None:
                metrics[METRICS[name]] = value

    for metric, dimension in [
        ("follows_and_unfollows", "follow_type"),
        ("views", "media_product_type"),
        ("reach", "media_product_type"),
        ("total_interactions", "media_product_type"),
        ("comments", "media_product_type"),
        ("profile_links_taps", "contact_button_type"),
    ]:
        items = graph.insights(
            account,
            [metric],
            context="detalhamento",
            breakdown=dimension,
            **params,
        )

        if items:
            probes[metric] = breakdown(items[0])

    follows = probes.get("follows_and_unfollows", {})
    follow_key = os.getenv("META_NEW_FOLLOWERS_BUCKET")

    if follow_key in follows:
        metrics["new_followers"] = follows[follow_key]
    elif "FOLLOWER" in follows:
        metrics["new_followers"] = follows["FOLLOWER"]
    elif "FOLLOW" in follows:
        metrics["new_followers"] = follows["FOLLOW"]

    link_key = os.getenv("META_PROFILE_LINK_BUCKET")

    if link_key in probes.get("profile_links_taps", {}):
        metrics["profile_clicks"] = probes["profile_links_taps"][link_key]
    else:
        items = graph.insights(
            account,
            ["website_clicks"],
            context="link do perfil",
            **params,
        )

        if items:
            value = insights_total(items[0])
            if value is not None:
                metrics["profile_clicks"] = value

    buckets = probes.get("views", {})

    if (
        buckets
        and not ({"REEL", "REELS"} <= set(buckets))
        and not (
            "FEED" in buckets
            and {"POST", "CAROUSEL_CONTAINER"} & set(buckets)
        )
        and sum(buckets.values()) == metrics.get("views")
    ):
        metrics["organic_views"] = sum(
            value
            for key, value in buckets.items()
            if key != "AD"
        )

    if metrics.get("reach", 0) > 0 and "interactions" in metrics:
        metrics["engagement"] = (
            metrics["interactions"] / metrics["reach"] * 100
        )

    split = {"organic": {}, "paid": {}}
    for raw_name, out_key in [
        ("views", "views"),
        ("reach", "reach"),
        ("total_interactions", "interactions"),
        ("comments", "comments"),
    ]:
        b = probes.get(raw_name)
        if b:
            paid_val = b.get("AD", 0)
            split["paid"][out_key] = paid_val
            if out_key == "reach" and metrics.get("reach") is not None:
                split["organic"][out_key] = max(0, metrics["reach"] - paid_val)
            else:
                split["organic"][out_key] = sum(v for k, v in b.items() if k != "AD")

    for mode in ("organic", "paid"):
        s = split[mode]
        if s.get("reach", 0) > 0 and "interactions" in s:
            s["engagement"] = s["interactions"] / s["reach"] * 100

    return metrics, probes, split


def captured_media(graph, item, story=False):
    product = item.get("media_product_type")
    kind = "story" if story else "reel" if product == "REELS" else "post"
    stamp = datetime.fromisoformat(item["timestamp"]).astimezone(ZONE)
    title = " ".join((item.get("caption") or "").split())[:140]
    kind_label = {
        "post": "Post",
        "reel": "Reel",
        "story": "Story",
    }[kind]

    featured = {
        "type": kind,
        "date": stamp.date().isoformat(),
        "published_at": stamp.strftime("%d/%m/%Y %H:%M"),
        "title": title or f"{kind_label} · {stamp:%d/%m às %Hh%M}",
    }

    image = item.get("thumbnail_url") or (item.get("media_url") if item.get("media_type") != "VIDEO" else None)
    if image:
        featured["image"] = image

    if not story and item.get("permalink"):
        featured["url"] = item["permalink"]

    like_count = integer(item.get("like_count"))
    if like_count is not None:
        featured["likes"] = like_count

    field_names = {
        "views": "views",
        "reach": "reach",
        "total_interactions": "interactions",
        "likes": "likes",
        "shares": "shares",
    }

    if story:
        field_names["link_clicks"] = "story_clicks"

    insights = graph.insights(
        item["id"],
        list(field_names),
        context=kind,
    )

    for result in insights:
        key = field_names.get(result["name"])
        value = insights_total(result, media=True)

        if key and value is not None:
            featured[key] = value

    return featured


def story_coverage(polls, start, stop):
    points = [datetime.fromisoformat(stamp) for stamp in polls]
    before = max(
        (point for point in points if point <= start),
        default=None,
    )
    after = min(
        (point for point in points if point >= stop),
        default=None,
    )

    if before is None or after is None:
        return False

    points = sorted(
        point
        for point in points
        if before <= point <= after
    )

    return all(
        second - first <= timedelta(hours=8)
        for first, second in zip(points, points[1:])
    )


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def build(state):
    public = sorted(
        state["weeks"].values(),
        key=lambda row: row["start"],
    )

    packed = json.dumps(
        {
            "weeks": public,
            "updatedAt": state.get("updatedAt"),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")

    source = (
        ROOT / "Dashboard-Redes-Sociais-AutoZone-FY2027.html"
    ).read_text(encoding="utf-8")

    template = (
        '<script id="live-data" type="application/json">'
        '{"weeks":[]}</script>'
    )

    if source.count(template) != 1:
        raise RuntimeError(
            "Marcador de dados do HTML ausente ou duplicado."
        )

    tagged = (
        '<script id="live-data" type="application/json">'
        f"{packed}</script>"
    )

    atomic_write(
        ROOT / "index.html",
        source.replace(template, tagged),
    )


def weekly_rows(graph, state, account, now, backfill):
    today = now.date()
    current = today - (today.weekday() + 1) % 7 * DAY

    starts = {current - i * WEEK for i in range(2)}
    oldest = current - (backfill - 1) * WEEK

    starts.update(
        current - i * WEEK
        for i in range(backfill)
        if (current - i * WEEK).isoformat() not in state["weeks"]
        or any(
            h.get("type") in {"post", "reel"} and ("likes" not in h or "shares" not in h)
            for h in state["weeks"].get((current - i * WEEK).isoformat(), {}).get("highlights", [])
        )
    )

    starts = sorted(
        day
        for day in starts
        if day >= oldest and (today - day).days < 90
    )

    feed = {}

    try:
        for page in graph.pages(
            f"{account}/media",
            fields="id,caption,media_product_type,permalink,timestamp,media_type,media_url,thumbnail_url,like_count,comments_count",
            limit=100,
        ):
            for item in page:
                day = datetime.fromisoformat(
                    item["timestamp"]
                ).astimezone(ZONE).date()

                if day >= starts[0]:
                    feed[item["id"]] = (day, item)

    except GraphError as error:
        if error.code not in {10, 100, 200}:
            raise

        graph.missing.add(("conta", "media", error.code))
        feed = None

    for start in starts:
        start_key = start.isoformat()
        stop = start + WEEK
        end = min(stop, today) - DAY
        previous = state["weeks"].get(start_key, {})

        if start >= today:
            continue

        if start < today:
            metrics, probes, split = account_metrics(
                graph,
                account,
                start,
                min(stop, today),
            )
            state["probes"][start_key] = probes
        else:
            metrics = previous.get("metrics", {})
            split = previous.get("split", {})

        if start == current:
            metrics["followers"] = state["followers"]
        elif previous.get("metrics", {}).get("followers") is not None:
            metrics["followers"] = previous["metrics"]["followers"]

        counts = previous.get("counts", {}).copy()
        highlights = [
            item
            for item in previous.get("highlights", [])
            if item["type"] != "story"
        ]

        if feed is not None:
            contents = [
                item
                for day, item in feed.values()
                if start <= day <= end
            ]

            reels = sum(
                item.get("media_product_type") == "REELS"
                for item in contents
            )

            counts.update(
                feed=len(contents),
                post=len(contents) - reels,
                reel=reels,
            )

            highlights = [
                captured_media(graph, item)
                for item in contents
            ]

        stories = [
            entry
            for entry in state["stories"].values()
            if start_key <= entry["date"] <= end.isoformat()
        ]

        if stories or story_coverage(
            state["polls"],
            midnight(start),
            midnight(stop),
        ):
            counts["stories"] = len(stories)

        top = []

        for kind in ("post", "reel", "story"):
            ranked = sorted(
                (
                    entry
                    for entry in highlights + stories
                    if entry["type"] == kind
                ),
                key=lambda entry: (
                    entry.get("views", -1),
                    entry["date"],
                ),
                reverse=True,
            )

            top.extend(ranked)

            if kind == "story":
                best = max(
                    (
                        item
                        for item in ranked
                        if "story_clicks" in item
                    ),
                    key=lambda item: item["story_clicks"],
                    default=None,
                )

                if best and best not in top:
                    top.append(best)

        partial = (
            end < stop - DAY
            or now < midnight(stop) + timedelta(hours=48)
        )

        state["weeks"][start_key] = {
            "start": start_key,
            "end": end.isoformat(),
            "period": "API Meta",
            "label": start.strftime("%d/%m/%y"),
            "source": "Instagram Insights",
            "partial": partial,
            "metrics": metrics,
            "split": split,
            "counts": counts,
            "storiesCaptured": len(stories),
            "highlights": top,
        }

        if partial:
            state["weeks"][start_key]["collectionWarning"] = (
                "Fechamento sujeito a atraso da Meta"
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument("--discover", action="store_true")
    parser.add_argument(
        "--backfill",
        type=int,
        choices=range(2, 14),
        default=13,
    )

    args = parser.parse_args()
    archive = ROOT / "state/archive.json"

    state = (
        json.loads(archive.read_text())
        if archive.exists()
        else {
            "weeks": {},
            "stories": {},
            "polls": [],
            "probes": {},
        }
    )

    if args.build_only:
        build(state)
        return

    token = os.getenv("META_TOKEN")
    account = os.getenv("META_IG_ACCOUNT_ID", "")
    version = os.getenv("META_GRAPH_VERSION") or "v27.0"

    if not token or not re.fullmatch(r"v\d+\.\d+", version):
        parser.error(
            "Defina META_TOKEN e use uma versão no formato v27.0."
        )

    graph = Graph(token, version)

    if args.discover:
        for page in graph.pages(
            "me/assigned_instagram_accounts",
            fields="id,username",
        ):
            for item in page:
                print(
                    f'{item.get("username", "Instagram")} '
                    f'· ID {item["id"]}'
                )
        return

    if not re.fullmatch(r"\d+", account):
        parser.error(
            "Defina META_IG_ACCOUNT_ID ou execute --discover "
            "com o token unificado."
        )

    if state.get("account", account) != account:
        parser.error("O histórico existente pertence a outra conta.")

    now = datetime.now(ZONE)
    profile = graph.get(
        account,
        fields="id,username,followers_count",
    )

    state["account"] = profile["id"]
    state["followers"] = integer(profile.get("followers_count"))

    try:
        stories = [
            item
            for page in graph.pages(
                f"{account}/stories",
                fields="id,timestamp,media_type,media_url,thumbnail_url",
                limit=100,
            )
            for item in page
        ]

        for item in stories:
            entry = captured_media(graph, item, story=True)
            record = state["stories"].get(item["id"], {})
            state["stories"][item["id"]] = record | entry

        state["polls"].append(now.isoformat(timespec="seconds"))

    except GraphError as error:
        if error.code not in {10, 100, 200}:
            raise

        graph.missing.add(("conta", "stories", error.code))

    weekly_rows(graph, state, account, now, args.backfill)

    if not any(
        "views" in row["metrics"]
        for row in state["weeks"].values()
    ):
        if graph.missing:
            print(
                "Consultas recusadas:",
                sorted(graph.missing),
                file=sys.stderr,
            )

        raise RuntimeError(
            "Nenhuma semana retornou visualizações. "
            "Confira o acesso a Insights e a conta."
        )

    state["updatedAt"] = now.isoformat(timespec="seconds")

    atomic_write(
        archive,
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
    )

    build(state)

    for context, metric, code in sorted(graph.missing):
        print(
            f"Consulta sem acesso ou incompatível: "
            f"{context} / {metric} (Meta {code})"
        )

    probe = state["probes"].get(CHECK_START.isoformat(), {})
    if probe:
        print(
            "Detalhamentos de conciliação registrados "
            "em state/archive.json."
        )

    print(f"Painel atualizado com {len(state['weeks'])} semanas.")


if __name__ == "__main__":
    try:
        main()
    except (GraphError, RuntimeError) as error:
        sys.exit(str(error))
